"""Multi-threaded, zero-split, zero-miss Google Drive download engine v2."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from requests.adapters import HTTPAdapter

from core.config import (
    FOLDER_MIME,
    GOOGLE_EXPORT_FORMATS,
    SHORTCUT_MIME,
    SPEED_WORKERS,
    estimate_eta_seconds,
    format_duration_vi,
    format_network_error_vi,
    get_config_dir,
    maybe_enable_ipv4_fallback,
    sanitize_filename,
)
from core.drive_auth import DriveAuthManager
from core.drive_parser import DriveTarget, is_valid_drive_id, parse_single_link
from core.notifier import notify_desktop
from core.public_scraper import (
    extract_filename_from_headers,
    list_public_folder,
    probe_public_item,
    resolve_public_download_response,
)


class BandwidthLimiter:
    """Thread-safe token bucket rate limiter (bytes/sec)."""

    def __init__(self, max_bytes_per_sec: float = 0.0) -> None:
        self.rate = max_bytes_per_sec
        self._lock = threading.Lock()
        self._tokens = max_bytes_per_sec
        self._last = time.monotonic()

    def set_limit_mbps(self, mbps: float) -> None:
        with self._lock:
            self.rate = max(0.0, mbps * 1024 * 1024)
            self._tokens = self.rate
            self._last = time.monotonic()

    def consume(self, nbytes: int, stop_check: Callable[[], bool]) -> None:
        if nbytes <= 0:
            return
        while True:
            if stop_check():
                return
            with self._lock:
                rate = self.rate
                if rate <= 0:
                    return
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                cap = max(rate, float(nbytes))
                self._tokens = min(cap, self._tokens + elapsed * rate)
                if self._tokens >= nbytes:
                    self._tokens -= nbytes
                    return
                needed = (nbytes - self._tokens) / rate
            time.sleep(min(0.1, max(0.005, needed)))


def compute_file_md5(path: Path) -> str:
    """Compute hex MD5 checksum of a local file using 1 MiB buffered reads."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class FileTask:
    file_id: str
    name: str
    mime_type: str
    size: int
    local_dir: Path
    relative_path: str = ""
    md5_checksum: str = ""
    export_mime: Optional[str] = None
    export_ext: str = ""
    local_path: Optional[Path] = None
    is_duplicate_renamed: bool = False
    reported_bytes: int = 0
    status: str = "pending"  # pending | downloading | done | skipped | error | paused | cancelled
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "mime_type": self.mime_type,
            "size": self.size,
            "local_dir": str(self.local_dir),
            "relative_path": self.relative_path,
            "md5_checksum": self.md5_checksum,
            "export_mime": self.export_mime,
            "export_ext": self.export_ext,
            "local_path": str(self.local_path) if self.local_path else "",
            "is_duplicate_renamed": self.is_duplicate_renamed,
            "reported_bytes": self.reported_bytes,
            "status": self.status,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileTask":
        raw_local_path = data.get("local_path") or ""
        return cls(
            file_id=str(data.get("file_id") or ""),
            name=str(data.get("name") or ""),
            mime_type=str(data.get("mime_type") or ""),
            size=int(data.get("size") or 0),
            local_dir=Path(data.get("local_dir") or "."),
            relative_path=str(data.get("relative_path") or ""),
            md5_checksum=str(data.get("md5_checksum") or ""),
            export_mime=data.get("export_mime"),
            export_ext=str(data.get("export_ext") or ""),
            local_path=Path(raw_local_path) if raw_local_path else None,
            is_duplicate_renamed=bool(data.get("is_duplicate_renamed", False)),
            reported_bytes=max(0, int(data.get("reported_bytes") or 0)),
            status=str(data.get("status") or "pending"),
            error_message=str(data.get("error_message") or ""),
        )


@dataclass
class _RunToken:
    gen: int = 0
    stop_event: threading.Event = field(default_factory=threading.Event)
    reason: str = ""  # "" | "paused" | "cancelled" | "removed"


@dataclass
class DownloadJob:
    job_id: str
    target: DriveTarget
    dest_root: str
    speed_mode: str = "max"
    duplicate_mode: str = "rename"
    export_google_docs: bool = True
    verify_md5: bool = True
    notify_on_done: bool = True
    status: str = "queued"  # queued | scanning | downloading | paused | done | cancelled | error
    title: str = ""
    output_path: str = ""
    total_files: int = 0
    completed_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    duplicate_files: int = 0
    total_bytes: int = 0
    downloaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: float = 0.0
    elapsed_sec: float = 0.0
    error_message: str = ""
    created_at: float = field(default_factory=time.time)
    selected_ids: Optional[set[str]] = None
    interrupted_by_shutdown: bool = field(default=False, repr=False)
    account_email: str = ""
    tasks: list[FileTask] = field(default_factory=list, repr=False)
    failed_tasks: list[FileTask] = field(default_factory=list, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    run_gen: int = field(default=0, repr=False)
    _run_token: _RunToken = field(default_factory=_RunToken, repr=False)
    path_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    used_names: dict[Path, set[str]] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        pct = 0.0
        if self.total_bytes > 0:
            pct = min(100.0, (self.downloaded_bytes / self.total_bytes) * 100.0)
        elif self.total_files > 0:
            pct = min(100.0, ((self.completed_files + self.skipped_files) / self.total_files) * 100.0)
        if self.status == "done":
            pct = 100.0

        return {
            "job_id": self.job_id,
            "url": self.target.original_url,
            "item_id": self.target.item_id,
            "status": self.status,
            "title": self.title or self.target.item_id,
            "output_path": self.output_path or self.dest_root,
            "total_files": self.total_files,
            "completed_files": self.completed_files,
            "skipped_files": self.skipped_files,
            "failed_files": self.failed_files,
            "duplicate_files": self.duplicate_files,
            "total_bytes": self.total_bytes,
            "downloaded_bytes": self.downloaded_bytes,
            "percent": round(pct, 1),
            "speed_bps": self.speed_bps,
            "eta_sec": round(self.eta_sec, 1),
            "elapsed_sec": round(self.elapsed_sec, 1),
            "error_message": self.error_message,
            "can_retry_failed": len(self.failed_tasks) > 0 or self.status == "error",
            "speed_mode": self.speed_mode,
            "duplicate_mode": self.duplicate_mode,
            "export_google_docs": self.export_google_docs,
            "verify_md5": self.verify_md5,
            "account_email": self.account_email,
        }

    def to_history_dict(self) -> dict[str, Any]:
        """Serialize job plus resumable per-file tasks and selection while unfinished."""
        d = self.to_dict()
        if self.status in ("queued", "scanning", "downloading", "paused", "error") or self.failed_files > 0:
            if self.selected_ids is not None:
                d["selected_ids"] = sorted(self.selected_ids)
            if self.tasks:
                d["tasks"] = [t.to_dict() for t in self.tasks]
        return d


def resolve_unique_path(
    directory: Path,
    filename: str,
    used_names: dict[Path, set[str]],
    duplicate_mode: str = "rename",
) -> tuple[Optional[Path], bool]:
    """
    Resolve a collision-free path inside `directory`.
    Returns (target_path, was_renamed).
    """
    if directory not in used_names:
        existing: set[str] = set()
        if directory.exists():
            for p in directory.iterdir():
                if not p.name.endswith((".part", ".part.meta", ".part.meta.tmp")):
                    existing.add(p.name.lower())
        used_names[directory] = existing

    seen = used_names[directory]
    candidate = filename
    key = candidate.lower()

    if key not in seen:
        seen.add(key)
        return directory / candidate, False

    if duplicate_mode == "skip":
        return None, False

    if duplicate_mode in ("overwrite", "smart_sync"):
        return directory / candidate, False

    stem, ext = os.path.splitext(filename)
    idx = 1
    while True:
        candidate = f"{stem} ({idx}){ext}"
        if candidate.lower() not in seen:
            seen.add(candidate.lower())
            return directory / candidate, True
        idx += 1


class DownloadManager:
    """Manages queued Drive download jobs, multi-stream range downloads, pause/resume, MD5 verification, and instant cancel."""

    DOWNLOAD_CHUNK_SIZE = 256 * 1024        # 256 KiB socket read chunks
    MULTISTREAM_MIN_SIZE = 32 * 1024 * 1024  # 32 MiB threshold for parallel HTTP Range streams
    MULTISTREAM_MAX_STREAMS = 8              # Up to 8 parallel streams per large file (IDM-style)
    SCAN_MAX_WORKERS = 4                     # Parallel subfolder scanning threads

    @classmethod
    def choose_stream_count(cls, file_size: int, workers: int, total_tasks: int) -> int:
        """Select optimal parallel HTTP Range stream count for a file download."""
        if file_size < cls.MULTISTREAM_MIN_SIZE or workers <= 1:
            return 1
        if total_tasks <= 1:
            return min(cls.MULTISTREAM_MAX_STREAMS, max(2, workers))
        if total_tasks <= 3:
            return min(4, max(2, workers))
        if file_size >= 128 * 1024 * 1024:
            return min(3, max(2, workers // 2))
        return 1

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        get_api_key: Callable[[], str],
        max_speed_mbps: float = 0.0,
        custom_workers: int = 6,
        reserve_bandwidth_pct: int = 20,
        history_path: Optional[Path] = None,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self.get_api_key = get_api_key
        self.custom_workers = max(1, min(16, custom_workers))
        self.reserve_bandwidth_pct = max(0, min(60, reserve_bandwidth_pct))
        self._user_max_mbps = float(max_speed_mbps or 0)
        self._auto_limiter_active = False
        self.limiter = BandwidthLimiter(max_bytes_per_sec=self._user_max_mbps * 1024 * 1024)
        self._history_path = history_path or (get_config_dir() / "history.json")
        self._history_lock = threading.Lock()
        self._last_history_save = 0.0
        self._log_path = get_config_dir() / "app.log"
        self._log_lock = threading.Lock()
        self._log_write_count = 0
        self._jobs: dict[str, DownloadJob] = {}
        self._job_order: list[str] = []
        self._lock = threading.Lock()
        self._queue_cond = threading.Condition(self._lock)
        self._pending_queue: list[tuple[str, bool]] = []
        self._active_job_id: Optional[str] = None
        mgr_self = self

        class _QueueCompat:
            def empty(self) -> bool:
                with mgr_self._queue_cond:
                    return not mgr_self._pending_queue

            def join(self) -> None:
                with mgr_self._queue_cond:
                    while mgr_self._pending_queue or mgr_self._active_job_id is not None:
                        mgr_self._queue_cond.wait(timeout=0.5)

        self._queue = _QueueCompat()
        self._workers_cond = threading.Condition()
        self._live_workers: int = self.custom_workers
        self._thread_local = threading.local()
        self._load_history()
        self._worker = threading.Thread(target=self._run_loop, daemon=True)
        self._worker.start()

    def set_speed_limit_mbps(self, mbps: float) -> None:
        self._user_max_mbps = max(0.0, float(mbps or 0))
        self._auto_limiter_active = False
        self.limiter.set_limit_mbps(self._user_max_mbps)

    def set_tuning(
        self, custom_workers: int, reserve_pct: int, speed_mode: Optional[str] = None
    ) -> None:
        """Dynamically update download concurrency & speed mode for active and queued jobs."""
        new_custom = max(1, min(16, int(custom_workers or 6)))
        self.custom_workers = new_custom
        self.reserve_bandwidth_pct = max(0, min(60, int(reserve_pct if reserve_pct is not None else 20)))

        active_downloading = False
        left_auto_mode = False
        old_workers = self._live_workers
        target_workers = old_workers
        with self._lock:
            for job in self._jobs.values():
                if job.status in ("queued", "scanning", "downloading", "paused"):
                    if speed_mode:
                        if job.speed_mode == "auto" and speed_mode != "auto":
                            left_auto_mode = True
                        job.speed_mode = speed_mode
            active_job = self._jobs.get(self._active_job_id or "") if self._active_job_id else None
            if active_job and active_job.status == "downloading":
                active_downloading = True
                eff_mode = speed_mode or active_job.speed_mode
                if eff_mode == "custom":
                    target_workers = new_custom
                elif eff_mode in SPEED_WORKERS:
                    target_workers = SPEED_WORKERS[eff_mode]
                else:
                    target_workers = new_custom if speed_mode == "custom" else max(1, min(16, old_workers))
            elif (speed_mode or "") == "custom":
                target_workers = new_custom
            elif speed_mode and speed_mode in SPEED_WORKERS:
                target_workers = SPEED_WORKERS[speed_mode]

        self._live_workers = max(1, min(16, target_workers))
        if speed_mode and speed_mode != "auto" and (left_auto_mode or self._auto_limiter_active):
            self.limiter.set_limit_mbps(self._user_max_mbps)
            self._auto_limiter_active = False
        with self._workers_cond:
            self._workers_cond.notify_all()
        if active_downloading and self._live_workers != old_workers:
            self._log(
                "info",
                f"Đã cập nhật số luồng tải xuống thành {self._live_workers} luồng (áp dụng ngay).",
            )

    def _probe_auto_bandwidth(self) -> tuple[int, float]:
        """Measure true wire throughput to Google CDN (excluding handshake latency) and reserve headroom."""
        try:
            sess = self._get_http_session()
            resp = sess.get(
                "https://dl.google.com/dl/android/studio/ide-zips/2023.1.1.26/android-studio-2023.1.1.26-windows.exe",
                headers={"Range": "bytes=0-4194303"},
                stream=True,
                timeout=4,
            )
            t0: Optional[float] = None
            received = 0
            probe_start = time.monotonic()
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                if t0 is None:
                    # Start timing AFTER first payload packet arrives to exclude DNS/TCP/TLS RTT
                    t0 = time.monotonic()
                    continue
                received += len(chunk)
                if received >= 3 * 1024 * 1024 or (time.monotonic() - t0) >= 1.5:
                    break
                if (time.monotonic() - probe_start) >= 3.0:
                    break
            resp.close()
            if t0 is None or received <= 0:
                return 6, 0.0
            dt = max(0.05, time.monotonic() - t0)
            measured_mbps = (received / (1024 * 1024)) / dt
            if measured_mbps <= 0.3:
                return 4, 0.0
            usable_mbps = measured_mbps * (1.0 - (self.reserve_bandwidth_pct / 100.0))
            workers = (
                10 if usable_mbps >= 40 else (8 if usable_mbps >= 20 else (6 if usable_mbps >= 8 else 4))
            )
            self._log(
                "info",
                f"Tự động đo mạng: ~{measured_mbps:.1f} MB/s → dùng {workers} luồng, giới hạn {usable_mbps:.1f} MB/s (chừa {self.reserve_bandwidth_pct}% cho app khác).",
            )
            return workers, usable_mbps
        except Exception:
            return 6, 0.0

    def _log(self, level: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        entry = {"ts": ts, "level": level, "message": message}
        self.on_event("log", entry)
        try:
            with self._log_lock:
                with self._log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._log_write_count += 1
                if self._log_write_count % 50 == 0:
                    self._trim_log_file()
        except Exception:
            pass

    def _trim_log_file(self, max_lines: int = 1000) -> None:
        if not self._log_path.exists():
            return
        lines = self._log_path.read_text(encoding="utf-8").splitlines()
        if len(lines) > max_lines + 200:
            self._log_path.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")

    def get_recent_logs(self, limit: int = 150) -> list[dict[str, str]]:
        if not self._log_path.exists():
            return []
        try:
            lines = self._log_path.read_text(encoding="utf-8").splitlines()[-limit:]
            out: list[dict[str, str]] = []
            for ln in reversed(lines):
                try:
                    out.append(json.loads(ln))
                except Exception:
                    pass
            return out
        except Exception:
            return []

    def clear_logs(self) -> None:
        with self._log_lock:
            self._log_path.unlink(missing_ok=True)

    def export_logs(self, dest_path: str) -> None:
        entries = self.get_recent_logs(limit=2000)
        text = "\n".join(
            f"[{e.get('ts', '')}] [{e.get('level', '').upper()}] {e.get('message', '')}"
            for e in reversed(entries)
        )
        Path(dest_path).write_text(text, encoding="utf-8")

    def _save_history(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and (now - self._last_history_save) < 1.5:
            return
        with self._history_lock:
            if not force and (now - self._last_history_save) < 1.5:
                return
            try:
                with self._lock:
                    data = [
                        self._jobs[jid].to_history_dict()
                        for jid in self._job_order[:100]
                        if jid in self._jobs
                    ]
                self._history_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._history_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self._history_path)
                self._last_history_save = time.monotonic()
            except Exception:
                pass

    def flush_history(self) -> None:
        """Persist current download queue state atomically right away."""
        self._save_history(force=True)

    def _load_history(self) -> None:
        if not self._history_path.exists():
            return
        try:
            items = json.loads(self._history_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                target = parse_single_link(item.get("url") or item.get("item_id", ""))
                if not target:
                    continue
                raw_status = item.get("status", "done")
                interrupted = raw_status in ("queued", "scanning", "downloading")
                status = "paused" if interrupted else raw_status

                raw_selected = item.get("selected_ids")
                selected_ids = (
                    {str(x) for x in raw_selected if x}
                    if isinstance(raw_selected, list)
                    else None
                )
                raw_tasks = item.get("tasks") or []
                tasks = [FileTask.from_dict(t) for t in raw_tasks if isinstance(t, dict)]
                if interrupted:
                    for t in tasks:
                        if t.status in ("pending", "downloading"):
                            t.status = "paused"

                jid = item.get("job_id") or uuid.uuid4().hex[:10]
                job = DownloadJob(
                    job_id=jid,
                    target=target,
                    dest_root=item.get("output_path") or "",
                    speed_mode=item.get("speed_mode", "max"),
                    duplicate_mode=item.get("duplicate_mode", "rename"),
                    export_google_docs=bool(item.get("export_google_docs", True)),
                    verify_md5=bool(item.get("verify_md5", True)),
                    status=status,
                    title=item.get("title", target.item_id),
                    output_path=item.get("output_path", ""),
                    total_files=int(item.get("total_files", 0)),
                    completed_files=int(item.get("completed_files", 0)),
                    skipped_files=int(item.get("skipped_files", 0)),
                    failed_files=int(item.get("failed_files", 0)),
                    duplicate_files=int(item.get("duplicate_files", 0)),
                    total_bytes=int(item.get("total_bytes", 0)),
                    downloaded_bytes=int(item.get("downloaded_bytes", 0)),
                    elapsed_sec=float(item.get("elapsed_sec", 0.0)),
                    error_message=item.get("error_message", ""),
                    selected_ids=selected_ids,
                    interrupted_by_shutdown=interrupted,
                    account_email=item.get("account_email") or "",
                    tasks=tasks,
                    failed_tasks=[t for t in tasks if t.status == "error"],
                )
                if job.status == "paused":
                    job.pause_event.set()
                self._jobs[jid] = job
                self._job_order.append(jid)
        except Exception:
            pass

    def get_interrupted_job_ids(self) -> list[str]:
        """Return and consume IDs of download jobs interrupted by unexpected shutdown/power loss."""
        with self._lock:
            out: list[str] = []
            for jid in reversed(self._job_order):
                job = self._jobs.get(jid)
                if job and job.interrupted_by_shutdown and job.status == "paused":
                    job.interrupted_by_shutdown = False
                    out.append(jid)
            return out

    def _emit_jobs(self, force_save: bool = True) -> None:
        with self._lock:
            payload = [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]
        self.on_event("jobs", payload)
        self._save_history(force=force_save)

    def _get_http_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._thread_local.session = sess
        return sess

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @classmethod
    def _cleanup_part_files(cls, part_path: Path) -> None:
        cls._safe_unlink(part_path)
        cls._safe_unlink(part_path.with_name(part_path.name + ".meta"))
        cls._safe_unlink(part_path.with_name(part_path.name + ".meta.tmp"))

    @staticmethod
    def _part_meta_matches(raw: Any, task: FileTask) -> bool:
        if not isinstance(raw, dict):
            return False
        return (
            raw.get("file_id") == task.file_id
            and raw.get("size") == task.size
            and (raw.get("md5_checksum") or "") == (task.md5_checksum or "")
        )

    @staticmethod
    def _write_part_meta(state_path: Path, tmp_state_path: Path, payload: dict[str, Any]) -> None:
        tmp_state_path.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp_state_path, state_path)

    @staticmethod
    def _parse_content_range_start(headers: Any) -> Optional[int]:
        if not headers:
            return None
        val = headers.get("Content-Range") or headers.get("content-range")
        if not val:
            return None
        m = re.match(r"^\s*bytes\s+(\d+)-(\d+|\*)/(\d+|\*)\s*$", str(val), re.IGNORECASE)
        return int(m.group(1)) if m else None

    @staticmethod
    def _wait_stoppable(
        delay: float,
        stop_event: Optional[threading.Event] = None,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Sleep up to `delay` seconds, returning True immediately when stopped."""
        deadline = time.monotonic() + max(0.0, delay)
        while True:
            if (stop_event is not None and stop_event.is_set()) or (stop_check is not None and stop_check()):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            step = min(0.05, remaining) if stop_check is not None else remaining
            if stop_event is not None:
                if stop_event.wait(timeout=step):
                    return True
            else:
                time.sleep(step)

    def _pin_account_email(self, account_email: str = "") -> str:
        email = (account_email or "").strip().lower()
        if not email and hasattr(self.auth, "get_active_email"):
            email = (self.auth.get_active_email() or "").strip().lower()
        return email

    def scan_preview(
        self,
        target: DriveTarget,
        dest_root: str,
        export_google_docs: bool = True,
        account_email: str = "",
    ) -> dict[str, Any]:
        """Scan a Drive link without downloading, returning file list and stats for preview/filtering."""
        dummy_job = DownloadJob(
            job_id="preview",
            target=target,
            dest_root=dest_root,
            export_google_docs=export_google_docs,
            account_email=self._pin_account_email(account_email),
        )
        api_key = self.get_api_key()
        if self._token_for(dummy_job.account_email) or api_key:
            tasks = self._scan_via_api(dummy_job, None, api_key, emit=False)
        else:
            tasks = self._scan_via_public(dummy_job, emit=False)

        ext_counts: dict[str, int] = {}
        ext_bytes: dict[str, int] = {}
        folder_set: set[str] = set()
        files_out: list[dict[str, Any]] = []
        total_bytes = 0
        for t in tasks:
            ext = os.path.splitext(t.name)[1].lower() or (t.export_ext or "khác")
            ext_counts[ext] = ext_counts.get(ext, 0) + 1
            ext_bytes[ext] = ext_bytes.get(ext, 0) + t.size
            rel = t.relative_path or t.name
            if "/" in rel:
                folder_set.add(rel.rsplit("/", 1)[0])
            total_bytes += t.size
            files_out.append(
                {
                    "id": t.file_id,
                    "name": t.name,
                    "rel": rel,
                    "ext": ext,
                    "size": t.size,
                }
            )

        return {
            "title": dummy_job.title or target.item_id,
            "url": target.original_url,
            "total_files": len(tasks),
            "total_folders": len(folder_set),
            "total_bytes": total_bytes,
            "extensions": ext_counts,
            "ext_bytes": ext_bytes,
            "files": files_out,
        }

    def _token_for(self, account_email: str = "") -> Optional[str]:
        if account_email and hasattr(self.auth, "get_access_token_for_account"):
            return self.auth.get_access_token_for_account(account_email)
        return self.auth.get_access_token()

    def _refresh_for(self, account_email: str = "") -> Optional[str]:
        if account_email:
            return self.auth.force_refresh_token(account_email)
        return self.auth.force_refresh_token()

    def enqueue(
        self,
        targets: list[DriveTarget],
        dest_root: str,
        speed_mode: str = "max",
        duplicate_mode: str = "rename",
        export_google_docs: bool = True,
        verify_md5: bool = True,
        notify_on_done: bool = True,
        selected_ids: Optional[set[str]] = None,
        account_email: str = "",
    ) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        pinned_email = self._pin_account_email(account_email)
        with self._queue_cond:
            for t in targets:
                jid = uuid.uuid4().hex[:10]
                job = DownloadJob(
                    job_id=jid,
                    target=t,
                    dest_root=dest_root,
                    speed_mode=speed_mode,
                    duplicate_mode=duplicate_mode,
                    export_google_docs=export_google_docs,
                    verify_md5=verify_md5,
                    notify_on_done=notify_on_done,
                    selected_ids=selected_ids,
                    account_email=pinned_email,
                    title=f"Đang chuẩn bị ({t.item_id[:8]}...)",
                )
                self._jobs[jid] = job
                self._job_order.insert(0, jid)
                self._pending_queue.append((jid, False))
                added.append(job.to_dict())
            self._queue_cond.notify_all()
        self._log("info", f"Đã thêm {len(added)} link vào hàng đợi.")
        self._emit_jobs()
        return added

    def pause_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "scanning", "downloading"):
                return False
            job.pause_event.set()
            job._run_token.reason = "paused"
            job._run_token.stop_event.set()
            job.run_gen += 1
            job.status = "paused"
            job.speed_bps = 0.0
            job.eta_sec = 0.0
            self._pending_queue = [(j, r) for j, r in self._pending_queue if j != job_id]
            for t in job.tasks:
                if t.status in ("pending", "downloading"):
                    t.status = "paused"
            self._log("warn", f"Đã tạm dừng (giữ file .part): {job.title}")
        with self._workers_cond:
            self._workers_cond.notify_all()
        self._emit_jobs()
        return True

    def resume_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status != "paused":
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job._run_token = _RunToken(gen=job.run_gen)
            job.status = "queued"
            if not any(j == job_id for j, _ in self._pending_queue):
                self._pending_queue.append((job_id, False))
            self._queue_cond.notify_all()
            self._log("info", f"Tiếp tục tải: {job.title}")
        self._emit_jobs()
        return True

    def prioritize_job(self, job_id: str, preempt: bool = False) -> bool:
        """Move a queued/paused/error download job to the front of the queue (optionally preempting active job)."""
        preempt_active_id: Optional[str] = None
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status in ("done", "cancelled", "scanning", "downloading"):
                return False
            retry_only = False
            if job.status in ("paused", "error"):
                job.pause_event.clear()
                job.cancel_event.clear()
                job._run_token = _RunToken(gen=job.run_gen)
                retry_only = job.status == "error" and len(job.failed_tasks) > 0
                job.error_message = ""
                job.status = "queued"
            self._pending_queue = [(j, r) for j, r in self._pending_queue if j != job_id]
            self._pending_queue.insert(0, (job_id, retry_only))
            if preempt and self._active_job_id and self._active_job_id != job_id:
                preempt_active_id = self._active_job_id
            self._queue_cond.notify_all()
        if preempt_active_id:
            self.pause_job(preempt_active_id)
        self._log("info", f"Ưu tiên tải trước: {job.title}")
        self._emit_jobs()
        return True

    def retry_failed(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or (not job.failed_tasks and job.status != "error"):
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job._run_token = _RunToken(gen=job.run_gen)
            job.error_message = ""
            job.status = "queued"
            retry_only = len(job.failed_tasks) > 0
            self._pending_queue = [(j, r) for j, r in self._pending_queue if j != job_id]
            self._pending_queue.append((job_id, retry_only))
            self._queue_cond.notify_all()
            if retry_only:
                self._log("info", f"Thử lại {len(job.failed_tasks)} file lỗi cho '{job.title}'")
            else:
                self._log("info", f"Thử lại tải '{job.title}'")
        self._emit_jobs()
        return True

    def cancel_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job:
                return False
            was_paused = job.status == "paused"
            job.cancel_event.set()
            job._run_token.reason = "cancelled"
            job._run_token.stop_event.set()
            job.run_gen += 1
            self._pending_queue = [(j, r) for j, r in self._pending_queue if j != job_id]
            if job.status in ("queued", "scanning", "downloading", "paused"):
                job.status = "cancelled"
                job.speed_bps = 0.0
                job.eta_sec = 0.0
                for t in job.tasks:
                    if t.status in ("pending", "downloading", "paused"):
                        t.status = "cancelled"
                        if was_paused and t.local_path is not None:
                            part_path = t.local_path.with_name(t.local_path.name + ".part")
                            self._cleanup_part_files(part_path)
                self._log("warn", f"Huỷ tức thì: {job.title or job.target.item_id}")
        with self._workers_cond:
            self._workers_cond.notify_all()
        self._emit_jobs()
        return True

    def remove_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status in ("queued", "scanning", "downloading"):
                job.cancel_event.set()
                job._run_token.reason = "removed"
                job._run_token.stop_event.set()
                job.run_gen += 1
            self._pending_queue = [(j, r) for j, r in self._pending_queue if j != job_id]
            self._jobs.pop(job_id, None)
            if job_id in self._job_order:
                self._job_order.remove(job_id)
        with self._workers_cond:
            self._workers_cond.notify_all()
        self._emit_jobs()

    def clear_completed(self) -> None:
        with self._lock:
            to_remove = [
                jid
                for jid, job in self._jobs.items()
                if job.status in ("done", "cancelled", "error")
            ]
            for jid in to_remove:
                self._jobs.pop(jid, None)
                if jid in self._job_order:
                    self._job_order.remove(jid)
        self._emit_jobs()

    def get_all_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]

    def get_job_files(self, job_id: str) -> dict[str, Any]:
        """Return per-file download status list for an active or historical job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"ok": False, "error": "Không tìm thấy mục tải."}
            out_path = job.output_path or job.dest_root
            job_status = job.status
            tasks_snap = list(job.tasks)

        files_out: list[dict[str, Any]] = []
        counts = {"all": 0, "downloading": 0, "done": 0, "pending": 0, "skipped": 0, "error": 0}

        if tasks_snap:
            for idx, t in enumerate(tasks_snap):
                st = t.status
                counts["all"] += 1
                if st == "downloading":
                    counts["downloading"] += 1
                elif st == "done":
                    counts["done"] += 1
                elif st == "skipped":
                    counts["skipped"] += 1
                elif st == "error":
                    counts["error"] += 1
                else:
                    counts["pending"] += 1

                done_b = min(t.size, t.reported_bytes) if t.size > 0 else t.reported_bytes
                if st in ("done", "skipped") and t.size > 0:
                    done_b = t.size
                files_out.append(
                    {
                        "id": t.file_id or f"f_{idx}",
                        "name": t.name,
                        "rel": t.relative_path or t.name,
                        "size": t.size,
                        "downloaded": max(0, done_b),
                        "status": st,
                        "error": t.error_message,
                        "local_path": str(t.local_path) if t.local_path else "",
                    }
                )
        elif out_path:
            # Fallback for jobs restored from upload/download history JSON
            p = Path(out_path)
            if p.is_file():
                sz = p.stat().st_size
                files_out.append(
                    {
                        "id": "disk_0",
                        "name": p.name,
                        "rel": p.name,
                        "size": sz,
                        "downloaded": sz,
                        "status": "done",
                        "error": "",
                        "local_path": str(p),
                    }
                )
                counts["all"] = 1
                counts["done"] = 1
            elif p.is_dir():
                for root_dir, _, filenames in os.walk(p):
                    for fn in sorted(filenames):
                        if fn.endswith((".part", ".part.meta", ".part.meta.tmp")):
                            continue
                        fp = Path(root_dir) / fn
                        try:
                            sz = fp.stat().st_size
                        except Exception:
                            sz = 0
                        try:
                            rel = str(fp.relative_to(p)).replace("\\", "/")
                        except Exception:
                            rel = fn
                        files_out.append(
                            {
                                "id": f"disk_{len(files_out)}",
                                "name": fn,
                                "rel": rel,
                                "size": sz,
                                "downloaded": sz,
                                "status": "done",
                                "error": "",
                                "local_path": str(fp),
                            }
                        )
                        counts["all"] += 1
                        counts["done"] += 1
                        if len(files_out) >= 3000:
                            break
                    if len(files_out) >= 3000:
                        break

        return {
            "ok": True,
            "job_id": job_id,
            "status": job_status,
            "output_path": out_path,
            "counts": counts,
            "files": files_out,
        }

    def _run_loop(self) -> None:
        while True:
            with self._queue_cond:
                while not self._pending_queue:
                    self._queue_cond.wait()
                job_id, retry_only = self._pending_queue.pop(0)
                job = self._jobs.get(job_id)
                if not job or job.cancel_event.is_set() or job.pause_event.is_set():
                    self._queue_cond.notify_all()
                    continue
                self._active_job_id = job_id
            try:
                self._process_job(job, retry_only=retry_only)
            except Exception as exc:
                if (
                    job
                    and not job.cancel_event.is_set()
                    and not job.pause_event.is_set()
                    and job.status not in ("paused", "cancelled")
                ):
                    job.status = "error"
                    job.error_message = str(exc)
                    self._log("error", f"Lỗi tải {job.title}: {exc}")
                    self._emit_jobs()
            finally:
                with self._queue_cond:
                    if self._active_job_id == job_id:
                        self._active_job_id = None
                    self._queue_cond.notify_all()

    def _is_stopped(self, job: DownloadJob) -> bool:
        return job.cancel_event.is_set() or job.pause_event.is_set()

    def _is_run_stopped(self, job: DownloadJob, run_token: Optional[_RunToken] = None) -> bool:
        if run_token is not None and (run_token.stop_event.is_set() or job.run_gen != run_token.gen):
            return True
        return job.cancel_event.is_set() or job.pause_event.is_set()

    def _is_run_cancelled(self, job: DownloadJob, run_token: Optional[_RunToken] = None) -> bool:
        if run_token is not None:
            if run_token.reason == "cancelled":
                return True
            if run_token.reason in ("paused", "removed"):
                return False
            if job.run_gen != run_token.gen:
                return False
        return job.cancel_event.is_set()

    def _process_job(self, job: DownloadJob, retry_only: bool = False) -> None:
        with self._lock:
            if job.cancel_event.is_set() or job.pause_event.is_set():
                return
            job.run_gen += 1
            run_token = _RunToken(gen=job.run_gen)
            job._run_token = run_token

        start_time = time.time()
        prev_elapsed = job.elapsed_sec
        api_key = self.get_api_key()

        def _seed_used_names_from_tasks(task_list: list[FileTask]) -> None:
            with job.path_lock:
                for t in task_list:
                    if t.local_path is None:
                        continue
                    parent = t.local_path.parent
                    if parent not in job.used_names:
                        existing: set[str] = set()
                        try:
                            for entry in parent.iterdir():
                                if not entry.name.lower().startswith(".") and ".part" not in entry.name.lower():
                                    existing.add(entry.name.lower())
                        except OSError:
                            pass
                        job.used_names[parent] = existing
                    job.used_names[parent].add(t.local_path.name.lower())

        if retry_only and job.failed_tasks:
            final_tasks = list(job.failed_tasks)
            for t in final_tasks:
                t.status = "pending"
                t.error_message = ""
                t.reported_bytes = 0
            job.failed_tasks = []
            job.failed_files = 0
            _seed_used_names_from_tasks(job.tasks or final_tasks)
        elif not retry_only and job.tasks:
            # Resuming an interrupted or paused job with previously scanned FileTasks:
            # skip re-scanning and avoid renaming already-finished files to "... (1)".
            final_tasks = []
            for t in job.tasks:
                t.local_dir.mkdir(parents=True, exist_ok=True)
                if t.local_path is None:
                    fname = sanitize_filename(t.name)
                    if t.export_ext and not fname.lower().endswith(t.export_ext):
                        fname += t.export_ext
                    t.local_path = t.local_dir / fname

                if t.status in ("done", "skipped"):
                    if t.status == "skipped" or t.local_path.exists():
                        continue
                    t.status = "pending"
                    t.reported_bytes = 0
                    t.error_message = ""
                    final_tasks.append(t)
                    continue

                part_path = t.local_path.with_name(t.local_path.name + ".part")
                if (
                    t.local_path.exists()
                    and not part_path.exists()
                    and t.size > 0
                    and t.local_path.stat().st_size == t.size
                    and (
                        not (job.verify_md5 and t.md5_checksum)
                        or compute_file_md5(t.local_path) == t.md5_checksum
                    )
                ):
                    t.status = "done"
                    t.reported_bytes = t.size
                    t.error_message = ""
                    continue

                t.status = "pending"
                t.error_message = ""
                t.reported_bytes = 0
                final_tasks.append(t)

            done_tasks = [t for t in job.tasks if t.status == "done"]
            skipped_tasks = [t for t in job.tasks if t.status == "skipped"]
            job.total_files = len(job.tasks)
            job.completed_files = len(done_tasks)
            job.skipped_files = len(skipped_tasks)
            job.failed_files = 0
            job.failed_tasks = []
            job.duplicate_files = sum(1 for t in job.tasks if t.is_duplicate_renamed)
            job.total_bytes = sum(t.size for t in job.tasks if t.size > 0)
            job.downloaded_bytes = sum(
                (t.size if t.size > 0 else t.reported_bytes)
                for t in (done_tasks + skipped_tasks)
            )

            _seed_used_names_from_tasks(job.tasks)
            if not final_tasks:
                with self._lock:
                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        return
                    job.status = "done"
                    job.elapsed_sec = time.time() - start_time
                self._log(
                    "success",
                    f"Hoàn tất '{job.title}': {job.completed_files + job.skipped_files}/{job.total_files} file.",
                )
                self._emit_jobs()
                return
        else:
            job.status = "scanning"
            self._emit_jobs()
            has_api = bool(self._token_for(job.account_email) or api_key)

            try:
                if has_api:
                    tasks = self._scan_via_api(job, None, api_key, run_token=run_token)
                else:
                    tasks = self._scan_via_public(job, run_token=run_token)
            except Exception as exc:
                with self._lock:
                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        return
                    if self._is_stopped(job):
                        job.status = "paused" if job.pause_event.is_set() else "cancelled"
                        should_emit_stop = True
                    else:
                        job.status = "error"
                        job.error_message = format_network_error_vi(exc)
                        should_emit_stop = False
                if not should_emit_stop:
                    self._log("error", f"Không thể quét link {job.target.item_id}: {exc}")
                self._emit_jobs()
                return

            if self._is_run_stopped(job, run_token):
                with self._lock:
                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        return
                    job.status = "paused" if job.pause_event.is_set() else "cancelled"
                self._emit_jobs()
                return

            if job.selected_ids is not None:
                tasks = [t for t in tasks if t.file_id in job.selected_ids]

            if not tasks:
                with self._lock:
                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        return
                    job.status = "done"
                    job.elapsed_sec = time.time() - start_time
                self._log("warn", f"{job.title}: Không có file nào để tải.")
                self._emit_jobs()
                return

            with job.path_lock:
                job.used_names = {}
                used_names = job.used_names
            all_tasks: list[FileTask] = []
            final_tasks = []
            dup_count = 0
            skipped_sync = 0
            already_bytes = 0

            for task in tasks:
                task.local_dir.mkdir(parents=True, exist_ok=True)
                fname = sanitize_filename(task.name)
                if task.export_ext and not fname.lower().endswith(task.export_ext):
                    fname += task.export_ext
                with job.path_lock:
                    resolved, was_renamed = resolve_unique_path(
                        task.local_dir, fname, used_names, duplicate_mode=job.duplicate_mode
                    )
                if resolved is None:
                    skipped_sync += 1
                    task.status = "skipped"
                    task.local_path = task.local_dir / fname
                    all_tasks.append(task)
                    continue

                # Smart Sync: skip if local file exists & matches size/MD5
                if job.duplicate_mode == "smart_sync" and resolved.exists() and task.size > 0:
                    if resolved.stat().st_size == task.size:
                        if not (job.verify_md5 and task.md5_checksum) or (
                            compute_file_md5(resolved) == task.md5_checksum
                        ):
                            skipped_sync += 1
                            already_bytes += task.size
                            task.status = "skipped"
                            task.local_path = resolved
                            task.reported_bytes = task.size
                            all_tasks.append(task)
                            continue

                if was_renamed:
                    dup_count += 1
                task.local_path = resolved
                task.is_duplicate_renamed = was_renamed
                task.status = "pending"
                final_tasks.append(task)
                all_tasks.append(task)

            with self._lock:
                job.tasks = all_tasks

            job.total_files = len(final_tasks) + skipped_sync
            job.skipped_files = skipped_sync
            job.duplicate_files = dup_count
            job.total_bytes = sum(t.size for t in final_tasks if t.size > 0) + already_bytes
            job.downloaded_bytes = already_bytes
            job.completed_files = 0
            job.failed_files = 0
            job.failed_tasks = []

            if not final_tasks:
                with self._lock:
                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        return
                    job.status = "done"
                    job.elapsed_sec = time.time() - start_time
                self._log("success", f"Đồng bộ '{job.title}': Đủ {skipped_sync}/{job.total_files} file (không có file mới).")
                self._emit_jobs()
                return

        with self._lock:
            if run_token.stop_event.is_set() or job.run_gen != run_token.gen or self._is_stopped(job):
                return
            job.status = "downloading"
        self._log(
            "info",
            f"Bắt đầu tải '{job.title}': {len(final_tasks)} file"
            + (f" ({job.skipped_files} file đã có)" if job.skipped_files else "")
            + (f" ({job.duplicate_files} file trùng tên '... (1)')" if job.duplicate_files else ""),
        )
        self._emit_jobs()

        if job.speed_mode == "auto":
            workers, auto_mbps = self._probe_auto_bandwidth()
            if self._user_max_mbps > 0:
                self.limiter.set_limit_mbps(self._user_max_mbps)
                self._auto_limiter_active = False
            elif auto_mbps > 0:
                self.limiter.set_limit_mbps(auto_mbps)
                self._auto_limiter_active = True
            else:
                self.limiter.set_limit_mbps(0.0)
                self._auto_limiter_active = False
        elif job.speed_mode == "custom":
            workers = self.custom_workers
            self.limiter.set_limit_mbps(self._user_max_mbps)
            self._auto_limiter_active = False
        else:
            workers = SPEED_WORKERS.get(job.speed_mode, 6)
            self.limiter.set_limit_mbps(self._user_max_mbps)
            self._auto_limiter_active = False
        self._live_workers = max(1, min(16, int(workers or 6)))
        progress_lock = threading.Lock()
        transfer_start = time.time()
        last_emit = [transfer_start]
        speed_window = [transfer_start, 0]
        session_bytes = [0]
        ema_speed = [0.0]

        def on_chunk(nbytes: int, counted_for_speed: bool = True) -> None:
            if counted_for_speed and self._is_run_stopped(job, run_token):
                return
            with progress_lock:
                job.downloaded_bytes = max(0, job.downloaded_bytes + nbytes)
                if counted_for_speed and nbytes > 0:
                    speed_window[1] += nbytes
                    session_bytes[0] += nbytes
                now = time.time()
                dt = now - speed_window[0]
                if dt >= 0.5:
                    inst = speed_window[1] / dt
                    if inst > 0:
                        ema_speed[0] = inst if ema_speed[0] <= 0 else (0.3 * inst + 0.7 * ema_speed[0])
                    elif ema_speed[0] > 0:
                        ema_speed[0] *= 0.85
                    job.speed_bps = ema_speed[0]
                    speed_window[0] = now
                    speed_window[1] = 0
                remaining = max(0, job.total_bytes - job.downloaded_bytes)
                job.eta_sec = estimate_eta_seconds(
                    remaining, ema_speed[0], session_bytes[0], now - transfer_start
                )
                job.elapsed_sec = prev_elapsed + (now - start_time)
                if now - last_emit[0] >= 0.2:
                    last_emit[0] = now
                    self._emit_jobs(force_save=False)

        total_tasks = len(final_tasks)
        max_pool_workers = 16
        pending_idx = 0
        active_futures: dict[Any, FileTask] = {}

        def _on_future_done(_fut: Any) -> None:
            with self._workers_cond:
                self._workers_cond.notify_all()

        with ThreadPoolExecutor(max_workers=max_pool_workers) as pool:
            try:
                while True:
                    done_batch: list[tuple[Any, FileTask]] = []
                    with self._workers_cond:
                        while not self._is_run_stopped(job, run_token):
                            limit = max(1, min(max_pool_workers, int(self._live_workers or 6)))
                            if pending_idx >= total_tasks or len(active_futures) >= limit:
                                break
                            t = final_tasks[pending_idx]
                            pending_idx += 1
                            fut = pool.submit(
                                self._download_one,
                                job,
                                t,
                                api_key,
                                on_chunk,
                                self.choose_stream_count(t.size, limit, total_tasks),
                                run_token,
                            )
                            active_futures[fut] = t
                            fut.add_done_callback(_on_future_done)

                        for f in list(active_futures.keys()):
                            if f.done():
                                done_batch.append((f, active_futures.pop(f)))

                        should_stop = self._is_run_stopped(job, run_token)
                        finished_all = pending_idx >= total_tasks and not active_futures
                        if not done_batch and not should_stop and not finished_all:
                            self._workers_cond.wait(timeout=0.5)

                    for fut, task in done_batch:
                        try:
                            ok, err = fut.result()
                        except Exception as exc:
                            ok, err = False, str(exc)
                        with progress_lock:
                            if ok:
                                if task.status == "skipped":
                                    job.skipped_files += 1
                                else:
                                    job.completed_files += 1
                                    task.status = "done"
                                task.error_message = ""
                            else:
                                if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                                    pass
                                elif job.cancel_event.is_set():
                                    task.status = "cancelled"
                                elif job.pause_event.is_set():
                                    task.status = "paused"
                                else:
                                    task.status = "error"
                                    task.error_message = err or f"Lỗi tải '{task.name}'"
                                    job.failed_files += 1
                                    job.failed_tasks.append(task)
                                    if err:
                                        self._log("error", err)
                            job.elapsed_sec = prev_elapsed + (time.time() - start_time)

                    if done_batch and not (run_token.stop_event.is_set() or job.run_gen != run_token.gen):
                        self._emit_jobs(force_save=False)

                    if self._is_run_stopped(job, run_token) or (pending_idx >= total_tasks and not active_futures):
                        break
            finally:
                for f in list(active_futures.keys()):
                    f.cancel()

        with self._lock:
            if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                return
            job.speed_bps = 0.0
            job.eta_sec = 0.0
            job.elapsed_sec = prev_elapsed + (time.time() - start_time)

            if job.cancel_event.is_set():
                job.status = "cancelled"
                terminal = "cancelled"
            elif job.pause_event.is_set():
                job.status = "paused"
                terminal = "paused"
            elif job.failed_files > 0:
                job.status = "error"
                done_total = job.completed_files + job.skipped_files
                if done_total > 0:
                    job.error_message = (
                        f"Hoàn tất một phần: {done_total}/{job.total_files} file "
                        f"({job.failed_files} lỗi)"
                    )
                    terminal = "partial"
                else:
                    job.error_message = f"Thất bại {job.failed_files}/{job.total_files} file"
                    terminal = "error"
            else:
                job.status = "done"
                terminal = "done"

        if terminal in ("cancelled", "paused"):
            self._emit_jobs()
            return

        if terminal == "partial":
            self._log("warn", f"'{job.title}': {job.error_message}")
            if job.notify_on_done:
                notify_desktop("DriveFlow — Tải xong một phần", f"{job.title}: {job.error_message}")
        elif terminal == "error":
            self._log("error", f"'{job.title}': {job.error_message}")
        else:
            done_total = job.completed_files + job.skipped_files
            msg = f"Hoàn tất '{job.title}': {done_total}/{job.total_files} file trong {format_duration_vi(job.elapsed_sec)}"
            self._log("success", msg)
            if job.notify_on_done:
                notify_desktop("DriveFlow — Tải xong", msg)
        self._emit_jobs()
        with self._queue_cond:
            is_empty = not self._pending_queue
        if is_empty:
            self.on_event("queue_idle", {"status": job.status})

    def _api_get_json(
        self,
        path: str,
        params: dict[str, Any],
        api_key: str,
        stop_check: Optional[Callable[[], bool]] = None,
        account_email: str = "",
    ) -> dict[str, Any]:
        """Execute a Drive v3 REST GET using requests.Session with retries, 401 refresh, and IPv4 fallback."""
        sess = self._get_http_session()
        url = f"https://www.googleapis.com/drive/v3/{path.lstrip('/')}"
        last_exc: Optional[Exception] = None

        for attempt in range(4):
            if stop_check and stop_check():
                raise RuntimeError("Đã dừng quét.")
            try:
                token = self._token_for(account_email)
                headers: dict[str, str] = {}
                req_params = {k: v for k, v in params.items() if v is not None}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                elif api_key:
                    req_params["key"] = api_key

                resp = sess.get(url, headers=headers, params=req_params, timeout=(10, 30))
                if resp.status_code == 401 and token:
                    self._refresh_for(account_email)
                    raise RuntimeError("HTTP 401 (đang làm mới token)")
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_exc = exc
                if stop_check and stop_check():
                    raise
                if maybe_enable_ipv4_fallback(exc):
                    self._log(
                        "warn",
                        "Phát hiện kết nối IPv6 không phản hồi (WinError 10060) — tự động chuyển sang IPv4 ổn định.",
                    )
                if attempt < 3:
                    delay = (1.2 ** attempt) + random.uniform(0.1, 0.4)
                    if self._wait_stoppable(delay, stop_check=stop_check):
                        raise RuntimeError("Đã dừng quét.") from exc
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _scan_via_api(
        self,
        job: DownloadJob,
        service: Any,
        api_key: str,
        emit: bool = True,
        run_token: Optional[_RunToken] = None,
    ) -> list[FileTask]:
        def stop_check() -> bool:
            return self._is_run_stopped(job, run_token)

        if not is_valid_drive_id(job.target.item_id, allow_root=True):
            raise ValueError(f"Invalid Drive ID: {job.target.item_id!r}")
        meta = self._api_get_json(
            f"files/{job.target.item_id}",
            {
                "fields": "id,name,mimeType,size,md5Checksum,shortcutDetails",
                "supportsAllDrives": "true",
            },
            api_key,
            stop_check=stop_check,
            account_email=job.account_email,
        )
        if meta.get("mimeType") == SHORTCUT_MIME:
            target_id = (meta.get("shortcutDetails") or {}).get("targetId")
            if target_id:
                if not is_valid_drive_id(str(target_id), allow_root=True):
                    raise ValueError(f"Invalid Drive shortcut target ID: {target_id!r}")
                meta = self._api_get_json(
                    f"files/{target_id}",
                    {
                        "fields": "id,name,mimeType,size,md5Checksum",
                        "supportsAllDrives": "true",
                    },
                    api_key,
                    stop_check=stop_check,
                    account_email=job.account_email,
                )

        root_name = sanitize_filename(meta.get("name") or job.target.item_id)
        job.title = root_name

        if meta.get("mimeType") != FOLDER_MIME:
            job.output_path = str(Path(job.dest_root) / root_name)
            task = self._meta_to_task(meta, Path(job.dest_root), root_name, job.export_google_docs)
            return [task] if task else []

        root_dir = Path(job.dest_root) / root_name
        job.output_path = str(root_dir)
        if emit:
            self._emit_jobs()

        tasks: list[FileTask] = []
        scan_lock = threading.Lock()
        visited_folders: set[str] = {str(meta["id"])}
        scan_state = [time.monotonic()]
        first_error: list[Exception] = []

        def list_one_folder(
            folder_id: str, local_dir: Path, rel_prefix: str
        ) -> list[tuple[str, Path, str]]:
            if stop_check():
                return []
            if not is_valid_drive_id(folder_id, allow_root=True):
                raise ValueError(f"Invalid Drive folder ID: {folder_id!r}")
            page_token: Optional[str] = None
            subfolders: list[tuple[str, Path, str]] = []

            while True:
                if stop_check():
                    return []
                resp = self._api_get_json(
                    "files",
                    {
                        "q": f"'{folder_id}' in parents and trashed = false",
                        "fields": "nextPageToken, files(id, name, mimeType, size, md5Checksum, shortcutDetails)",
                        "pageSize": 1000,
                        "pageToken": page_token,
                        "supportsAllDrives": "true",
                        "includeItemsFromAllDrives": "true",
                    },
                    api_key,
                    stop_check=stop_check,
                    account_email=job.account_email,
                )
                page_tasks: list[FileTask] = []
                for item in resp.get("files", []):
                    mime = item.get("mimeType", "")
                    if mime == SHORTCUT_MIME:
                        sc = item.get("shortcutDetails") or {}
                        item_id = sc.get("targetId")
                        mime = sc.get("targetMimeType", mime)
                        if not item_id or not is_valid_drive_id(str(item_id), allow_root=True):
                            continue
                        item = {**item, "id": item_id, "mimeType": mime}
                    elif not is_valid_drive_id(str(item.get("id") or ""), allow_root=True):
                        continue

                    if mime == FOLDER_MIME:
                        with scan_lock:
                            if item["id"] in visited_folders:
                                continue
                            visited_folders.add(item["id"])
                        sub_name = sanitize_filename(item.get("name") or item["id"])
                        next_rel = f"{rel_prefix}/{sub_name}" if rel_prefix else sub_name
                        subfolders.append((item["id"], local_dir / sub_name, next_rel))
                    else:
                        fname = item.get("name") or item["id"]
                        rel = f"{rel_prefix}/{fname}" if rel_prefix else fname
                        task = self._meta_to_task(item, local_dir, rel, job.export_google_docs)
                        if task:
                            page_tasks.append(task)

                if page_tasks:
                    should_emit = False
                    with scan_lock:
                        tasks.extend(page_tasks)
                        if emit:
                            job.total_files = len(tasks)
                            job.total_bytes += sum(t.size for t in page_tasks)
                            now = time.monotonic()
                            if now - scan_state[0] >= 0.35:
                                scan_state[0] = now
                                should_emit = True
                    if should_emit:
                        self._emit_jobs()

                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            return subfolders

        with ThreadPoolExecutor(max_workers=self.SCAN_MAX_WORKERS) as pool:
            pending = {pool.submit(list_one_folder, meta["id"], root_dir, "")}
            while pending:
                if stop_check():
                    for fut in pending:
                        fut.cancel()
                    break
                done_batch, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in done_batch:
                    try:
                        subs = fut.result()
                    except Exception as exc:
                        if not first_error:
                            first_error.append(exc)
                        continue
                    if not stop_check():
                        for sub_id, sub_path, sub_rel in subs:
                            pending.add(pool.submit(list_one_folder, sub_id, sub_path, sub_rel))

        if first_error and not stop_check():
            raise first_error[0]

        tasks.sort(key=lambda t: (t.relative_path or t.name).lower())
        return tasks

    def _meta_to_task(
        self, meta: dict[str, Any], local_dir: Path, rel_path: str, export_google_docs: bool
    ) -> Optional[FileTask]:
        mime = meta.get("mimeType", "")
        if mime in GOOGLE_EXPORT_FORMATS:
            if not export_google_docs:
                return None
            exp_mime, exp_ext = GOOGLE_EXPORT_FORMATS[mime]
            return FileTask(
                file_id=meta["id"],
                name=meta.get("name") or meta["id"],
                mime_type=mime,
                size=0,
                local_dir=local_dir,
                relative_path=rel_path,
                export_mime=exp_mime,
                export_ext=exp_ext,
            )
        if mime.startswith("application/vnd.google-apps."):
            return None
        return FileTask(
            file_id=meta["id"],
            name=meta.get("name") or meta["id"],
            mime_type=mime,
            size=int(meta.get("size") or 0),
            local_dir=local_dir,
            relative_path=rel_path,
            md5_checksum=meta.get("md5Checksum") or "",
        )

    def _scan_via_public(
        self, job: DownloadJob, emit: bool = True, run_token: Optional[_RunToken] = None
    ) -> list[FileTask]:
        sess = self._get_http_session()
        mime, title = probe_public_item(job.target.item_id, sess)
        root_name = sanitize_filename(title or job.target.item_id)
        job.title = root_name

        if mime != FOLDER_MIME:
            job.output_path = str(Path(job.dest_root) / root_name)
            return [
                FileTask(
                    file_id=job.target.item_id,
                    name=root_name,
                    mime_type=mime,
                    size=0,
                    local_dir=Path(job.dest_root),
                    relative_path=root_name,
                )
            ]

        root_dir = Path(job.dest_root) / root_name
        job.output_path = str(root_dir)
        if emit:
            self._emit_jobs()

        tasks: list[FileTask] = []
        self._walk_public_folder(job, job.target.item_id, root_dir, "", tasks, sess, run_token=run_token)
        return tasks

    def _walk_public_folder(
        self,
        job: DownloadJob,
        folder_id: str,
        local_dir: Path,
        rel_prefix: str,
        tasks: list[FileTask],
        sess: requests.Session,
        run_token: Optional[_RunToken] = None,
        visited: Optional[set[str]] = None,
    ) -> None:
        if self._is_run_stopped(job, run_token):
            return
        seen_folders = visited if visited is not None else set()
        if folder_id in seen_folders:
            return
        seen_folders.add(folder_id)
        entries = list_public_folder(folder_id, sess)
        if len(entries) >= 50:
            self._log(
                "warn",
                f"Thư mục '{local_dir.name}' có >= 50 mục ở chế độ công khai. "
                "Hãy kết nối Google Drive (OAuth) hoặc nhập API Key để đảm bảo không sót file.",
            )
        for entry in entries:
            if self._is_run_stopped(job, run_token):
                return
            if entry.mime_type == FOLDER_MIME:
                sub_name = sanitize_filename(entry.name)
                sub_dir = local_dir / sub_name
                next_rel = f"{rel_prefix}/{sub_name}" if rel_prefix else sub_name
                self._walk_public_folder(
                    job, entry.item_id, sub_dir, next_rel, tasks, sess, run_token=run_token, visited=seen_folders
                )
            else:
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                tasks.append(
                    FileTask(
                        file_id=entry.item_id,
                        name=entry.name,
                        mime_type=entry.mime_type,
                        size=entry.size,
                        local_dir=local_dir,
                        relative_path=rel,
                    )
                )

    @staticmethod
    def _build_api_download_request(
        task: FileTask,
        token: Optional[str],
        api_key: str,
        acknowledge_abuse: bool = False,
    ) -> tuple[str, dict[str, str], dict[str, str]]:
        if not is_valid_drive_id(task.file_id):
            raise ValueError(f"Invalid Drive file ID: {task.file_id!r}")
        headers: dict[str, str] = {}
        params: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif api_key:
            params["key"] = api_key

        if task.export_mime:
            url = f"https://www.googleapis.com/drive/v3/files/{task.file_id}/export"
            params["mimeType"] = task.export_mime
        else:
            url = f"https://www.googleapis.com/drive/v3/files/{task.file_id}"
            params["alt"] = "media"
            params["supportsAllDrives"] = "true"
            # Intentionally kept opt-in/unchanged for passive user-initiated downloads to disk
            # (unlike #27 Local Editor Handoff, which immediately launches the downloaded file).
            if acknowledge_abuse:
                params["acknowledgeAbuse"] = "true"
        return url, headers, params

    def _download_multistream(
        self,
        job: DownloadJob,
        task: FileTask,
        api_key: str,
        on_chunk: Callable[..., None],
        num_streams: int,
        run_token: Optional[_RunToken] = None,
    ) -> Optional[tuple[bool, str]]:
        """
        Download a large file via parallel HTTP Range streams writing directly into `.part`.
        Returns (ok, err), or None to signal graceful fallback to single-stream download.
        """
        assert task.local_path is not None
        part_path = task.local_path.with_name(task.local_path.name + ".part")
        state_path = part_path.with_name(part_path.name + ".meta")
        tmp_state_path = state_path.with_name(state_path.name + ".tmp")

        # Preserve compatibility if a single-stream .part already exists without .meta
        if part_path.exists() and not state_path.exists():
            return None

        meta_lock = threading.Lock()
        task_lock = threading.Lock()
        segments: list[list[int]] = []
        loaded_resume = False

        if part_path.exists() and state_path.exists():
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                saved_segs = raw.get("segments")
                if (
                    self._part_meta_matches(raw, task)
                    and not isinstance(raw.get("segments"), list)
                    and 0 < part_path.stat().st_size < task.size
                ):
                    return None  # Keep single-stream partial file instead of truncating it
                if (
                    self._part_meta_matches(raw, task)
                    and part_path.stat().st_size == task.size
                    and isinstance(saved_segs, list)
                    and len(saved_segs) >= 2
                    and all(
                        isinstance(s, list)
                        and len(s) == 3
                        and 0 <= s[0] <= s[2] <= s[1] + 1 <= task.size
                        for s in saved_segs
                    )
                ):
                    segments = [[int(s[0]), int(s[1]), int(s[2])] for s in saved_segs]
                    loaded_resume = True
            except Exception:
                loaded_resume = False

        if not loaded_resume:
            self._safe_unlink(state_path)
            self._safe_unlink(tmp_state_path)
            base = task.size // num_streams
            segments = []
            for idx in range(num_streams):
                s_start = idx * base
                s_end = (task.size - 1) if idx == num_streams - 1 else ((idx + 1) * base - 1)
                segments.append([s_start, s_end, s_start])
            with open(part_path, "wb") as f:
                f.truncate(task.size)

        def save_state() -> None:
            self._write_part_meta(
                state_path,
                tmp_state_path,
                {
                    "file_id": task.file_id,
                    "size": task.size,
                    "md5_checksum": task.md5_checksum,
                    "segments": segments,
                },
            )

        with meta_lock:
            save_state()

        if loaded_resume:
            already_done = sum(s[2] - s[0] for s in segments)
            with task_lock:
                delta = already_done - task.reported_bytes
                if delta > 0:
                    on_chunk(delta, counted_for_speed=False)
                    task.reported_bytes += delta

        pending_segs = [s for s in segments if s[2] <= s[1]]
        range_unsupported = threading.Event()
        last_save = [time.monotonic()]
        stream_reported = [0]

        def run_segment(seg: list[int]) -> tuple[bool, str]:
            sess = self._get_http_session()
            ack_abuse = False
            consecutive_errors = 0

            def seg_stopped() -> bool:
                return self._is_run_stopped(job, run_token) or range_unsupported.is_set()

            while seg[2] <= seg[1] and consecutive_errors < 5:
                if seg_stopped():
                    return False, ""
                try:
                    token = self._token_for(job.account_email)
                    url, headers, params = self._build_api_download_request(
                        task, token, api_key, acknowledge_abuse=ack_abuse
                    )
                    headers["Range"] = f"bytes={seg[2]}-{seg[1]}"
                    resp = sess.get(url, headers=headers, params=params, stream=True, timeout=(12, 60))

                    if resp.status_code == 401 and token:
                        resp.close()
                        self._refresh_for(job.account_email)
                        raise RuntimeError("HTTP 401 (đang làm mới token)")

                    if resp.status_code == 403 and not ack_abuse:
                        body_preview = ""
                        try:
                            body_preview = resp.text[:400]
                        except Exception:
                            pass
                        resp.close()
                        if "cannotDownloadAbusiveFile" in body_preview:
                            ack_abuse = True
                            continue
                        raise RuntimeError("HTTP 403 (không có quyền tải file)")

                    if resp.status_code in (429, 500, 502, 503, 504):
                        resp.close()
                        raise RuntimeError(f"HTTP {resp.status_code}")

                    if resp.status_code == 200:
                        resp.close()
                        range_unsupported.set()
                        return False, "RANGE_UNSUPPORTED"

                    resp.raise_for_status()

                    if resp.status_code == 206:
                        cr_start = self._parse_content_range_start(resp.headers)
                        if cr_start is not None and cr_start != seg[2]:
                            resp.close()
                            raise RuntimeError(
                                f"Content-Range không khớp (nhận offset {cr_start}, cần {seg[2]})"
                            )

                    progressed = 0
                    with open(part_path, "r+b", buffering=512 * 1024) as f:
                        f.seek(seg[2])
                        for chunk in resp.iter_content(chunk_size=self.DOWNLOAD_CHUNK_SIZE):
                            if seg_stopped():
                                f.flush()
                                resp.close()
                                return False, ""
                            if not chunk:
                                continue
                            max_need = seg[1] - seg[2] + 1
                            if max_need <= 0:
                                break
                            if len(chunk) > max_need:
                                chunk = chunk[:max_need]
                            self.limiter.consume(len(chunk), lambda: self._is_run_stopped(job, run_token))
                            f.write(chunk)
                            seg[2] += len(chunk)
                            progressed += len(chunk)
                            with task_lock:
                                task.reported_bytes += len(chunk)
                                stream_reported[0] += len(chunk)
                            on_chunk(len(chunk))

                            now = time.monotonic()
                            if now - last_save[0] >= 2.0:
                                with meta_lock:
                                    if now - last_save[0] >= 2.0:
                                        f.flush()
                                        save_state()
                                        last_save[0] = now
                        f.flush()
                    resp.close()

                    if progressed > 0:
                        consecutive_errors = 0
                    if seg[2] <= seg[1]:
                        raise RuntimeError("Luồng tải bị ngắt sớm, đang nối tiếp...")
                except Exception as exc:
                    if seg_stopped():
                        return False, ""
                    if maybe_enable_ipv4_fallback(exc):
                        self._log(
                            "warn",
                            "Phát hiện kết nối IPv6 không phản hồi (WinError 10060) — tự động chuyển sang IPv4 ổn định.",
                        )
                    consecutive_errors += 1
                    if consecutive_errors < 5:
                        delay = min(15.0, (1.5 ** consecutive_errors) + random.uniform(0.1, 0.5))
                        if self._wait_stoppable(
                            delay,
                            stop_event=run_token.stop_event if run_token is not None else None,
                            stop_check=seg_stopped,
                        ):
                            return False, ""
                        continue
                    return False, f"Lỗi tải '{task.name}': {format_network_error_vi(exc)}"

            return seg[2] > seg[1], ""

        errors: list[str] = []
        if pending_segs:
            self._log(
                "info",
                f"Tải đa luồng '{task.name}': {len(pending_segs)} kết nối song song"
                + (" (tiếp tục)" if loaded_resume else "")
                + ".",
            )
            with ThreadPoolExecutor(max_workers=len(pending_segs)) as seg_pool:
                futs = [seg_pool.submit(run_segment, seg) for seg in pending_segs]
                for fut in as_completed(futs):
                    ok, err = fut.result()
                    if not ok and err:
                        errors.append(err)

        if range_unsupported.is_set():
            with task_lock:
                if stream_reported[0]:
                    on_chunk(-stream_reported[0], counted_for_speed=False)
                    task.reported_bytes = max(0, task.reported_bytes - stream_reported[0])
            self._cleanup_part_files(part_path)
            return None

        if self._is_run_cancelled(job, run_token):
            self._cleanup_part_files(part_path)
            return False, ""

        if self._is_run_stopped(job, run_token):
            with meta_lock:
                save_state()
            return False, ""

        if errors or not all(s[2] == s[1] + 1 for s in segments):
            with meta_lock:
                save_state()
            return False, (errors[0] if errors else f"Tải chưa đủ mảnh cho '{task.name}'")

        if part_path.stat().st_size != task.size:
            self._cleanup_part_files(part_path)
            return False, f"Kích thước không khớp cho {task.name}"

        if job.verify_md5 and task.md5_checksum:
            actual_md5 = compute_file_md5(part_path)
            if actual_md5 != task.md5_checksum:
                self._cleanup_part_files(part_path)
                return False, f"MD5 không khớp cho {task.name}"

        self._safe_unlink(state_path)
        self._safe_unlink(tmp_state_path)
        os.replace(part_path, task.local_path)
        return True, ""

    def _download_one(
        self,
        job: DownloadJob,
        task: FileTask,
        api_key: str,
        on_chunk: Callable[..., None],
        stream_count: int = 1,
        run_token: Optional[_RunToken] = None,
    ) -> tuple[bool, str]:
        assert task.local_path is not None
        if self._is_run_cancelled(job, run_token):
            if run_token is None or (run_token.reason != "paused" and job.run_gen == run_token.gen):
                task.status = "cancelled"
            return False, ""
        if self._is_run_stopped(job, run_token):
            if run_token is None or job.run_gen == run_token.gen:
                task.status = "paused"
            return False, ""
        task.status = "downloading"
        task.error_message = ""
        part_path = task.local_path.with_name(task.local_path.name + ".part")
        state_path = part_path.with_name(part_path.name + ".meta")
        tmp_state_path = state_path.with_name(state_path.name + ".tmp")
        sess = self._get_http_session()

        # Use IDM-style parallel HTTP Range streams for large API-backed files
        if stream_count >= 2 and task.size >= self.MULTISTREAM_MIN_SIZE and not task.export_mime:
            token = self._token_for(job.account_email)
            if token or api_key:
                ms_result = self._download_multistream(
                    job, task, api_key, on_chunk, stream_count, run_token=run_token
                )
                if ms_result is not None:
                    return ms_result

        consecutive_errors = 0
        ack_abuse = False
        header_renamed = False

        while consecutive_errors < 5:
            if self._is_run_cancelled(job, run_token):
                self._cleanup_part_files(part_path)
                return False, ""
            if self._is_run_stopped(job, run_token):
                return False, ""

            try:
                token = self._token_for(job.account_email)
                headers: dict[str, str] = {}
                params: dict[str, str] = {}

                # HTTP Range Resume check for existing .part file (must match .part.meta identity)
                existing_bytes = 0
                if part_path.exists() and task.size > 0 and not task.export_mime:
                    meta_ok = False
                    if state_path.exists():
                        try:
                            raw_meta = json.loads(state_path.read_text(encoding="utf-8"))
                            segs = raw_meta.get("segments")
                            is_incomplete_ms = isinstance(segs, list) and any(
                                not isinstance(s, list) or len(s) != 3 or int(s[2]) <= int(s[1]) for s in segs
                            )
                            meta_ok = self._part_meta_matches(raw_meta, task) and not is_incomplete_ms
                        except Exception:
                            meta_ok = False
                    if not meta_ok:
                        self._cleanup_part_files(part_path)
                    else:
                        existing_bytes = part_path.stat().st_size
                        if existing_bytes == task.size:
                            # Previously finished writing .part before rename; verify & finalize immediately
                            if not (job.verify_md5 and task.md5_checksum) or (
                                compute_file_md5(part_path) == task.md5_checksum
                            ):
                                delta = task.size - task.reported_bytes
                                if delta > 0:
                                    on_chunk(delta, counted_for_speed=False)
                                    task.reported_bytes += delta
                                self._safe_unlink(state_path)
                                self._safe_unlink(tmp_state_path)
                                os.replace(part_path, task.local_path)
                                return True, ""
                            self._cleanup_part_files(part_path)
                            existing_bytes = 0
                        elif 0 < existing_bytes < task.size:
                            headers["Range"] = f"bytes={existing_bytes}-"
                        else:
                            self._cleanup_part_files(part_path)
                            existing_bytes = 0

                if token or api_key:
                    url, api_headers, params = self._build_api_download_request(
                        task, token, api_key, acknowledge_abuse=ack_abuse
                    )
                    headers.update(api_headers)
                    resp = sess.get(url, headers=headers, params=params, stream=True, timeout=(12, 60))
                else:
                    resp = resolve_public_download_response(task.file_id, sess, timeout=30)
                    if not task.is_duplicate_renamed and not header_renamed and task.local_path.name.startswith("file_"):
                        header_renamed = True
                        real_name = extract_filename_from_headers(resp.headers, task.local_path.name)
                        sanitized_name = sanitize_filename(real_name)
                        if task.export_ext and not sanitized_name.lower().endswith(task.export_ext):
                            sanitized_name += task.export_ext
                        if sanitized_name != task.local_path.name:
                            with job.path_lock:
                                resolved, was_renamed = resolve_unique_path(
                                    task.local_path.parent,
                                    sanitized_name,
                                    job.used_names,
                                    duplicate_mode=job.duplicate_mode,
                                )
                                if resolved is None:
                                    resp.close()
                                    task.local_path = task.local_path.parent / sanitized_name
                                    task.status = "skipped"
                                    return True, ""
                                old_part = part_path
                                task.local_path = resolved
                                task.is_duplicate_renamed = was_renamed
                                if was_renamed:
                                    job.duplicate_files += 1
                                part_path = resolved.with_name(resolved.name + ".part")
                                state_path = part_path.with_name(part_path.name + ".meta")
                                tmp_state_path = state_path.with_name(state_path.name + ".tmp")
                                if old_part != part_path:
                                    self._cleanup_part_files(old_part)

                if resp.status_code == 401 and token:
                    resp.close()
                    self._refresh_for(job.account_email)
                    raise RuntimeError("HTTP 401 (đang làm mới token)")

                if resp.status_code == 403 and (token or api_key) and not ack_abuse:
                    body_preview = ""
                    try:
                        body_preview = resp.text[:400]
                    except Exception:
                        pass
                    resp.close()
                    if "cannotDownloadAbusiveFile" in body_preview:
                        ack_abuse = True
                        continue
                    raise RuntimeError("HTTP 403 (không có quyền tải file)")

                if resp.status_code in (429, 500, 502, 503, 504):
                    resp.close()
                    raise RuntimeError(f"HTTP {resp.status_code}")

                resp.raise_for_status()

                is_resumed = False
                if resp.status_code == 206 and existing_bytes > 0:
                    cr_start = self._parse_content_range_start(resp.headers)
                    if cr_start == existing_bytes:
                        is_resumed = True
                    else:
                        resp.close()
                        self._cleanup_part_files(part_path)
                        if task.reported_bytes > 0:
                            on_chunk(-task.reported_bytes, counted_for_speed=False)
                            task.reported_bytes = 0
                        raise RuntimeError(
                            f"Content-Range không khớp (nhận offset {cr_start}, cần {existing_bytes}) cho {task.name}"
                        )

                content_encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
                expected_content_length: Optional[int] = None
                if not is_resumed and (not content_encoding or content_encoding == "identity"):
                    raw_cl = resp.headers.get("Content-Length")
                    if raw_cl is not None:
                        try:
                            parsed_cl = int(str(raw_cl).strip())
                            if parsed_cl >= 0:
                                expected_content_length = parsed_cl
                        except ValueError:
                            expected_content_length = None

                file_mode = "ab" if is_resumed else "wb"
                bytes_written = existing_bytes if is_resumed else 0
                if is_resumed:
                    delta = existing_bytes - task.reported_bytes
                    if delta > 0:
                        on_chunk(delta, counted_for_speed=False)
                        task.reported_bytes += delta
                elif task.reported_bytes > 0:
                    on_chunk(-task.reported_bytes, counted_for_speed=False)
                    task.reported_bytes = 0

                if not is_resumed and not task.export_mime:
                    self._write_part_meta(
                        state_path,
                        tmp_state_path,
                        {
                            "file_id": task.file_id,
                            "size": task.size,
                            "md5_checksum": task.md5_checksum,
                        },
                    )

                # On-the-fly streaming MD5 for fresh single-stream downloads (zero post-download disk re-read)
                live_md5 = (
                    hashlib.md5()
                    if (not is_resumed and job.verify_md5 and task.md5_checksum)
                    else None
                )

                progressed = 0
                with open(part_path, file_mode, buffering=1024 * 1024) as f:
                    for chunk in resp.iter_content(chunk_size=self.DOWNLOAD_CHUNK_SIZE):
                        if self._is_run_cancelled(job, run_token):
                            resp.close()
                            f.close()
                            self._cleanup_part_files(part_path)
                            return False, ""
                        if self._is_run_stopped(job, run_token):
                            resp.close()
                            return False, ""
                        if chunk:
                            self.limiter.consume(len(chunk), lambda: self._is_run_stopped(job, run_token))
                            f.write(chunk)
                            if live_md5 is not None:
                                live_md5.update(chunk)
                            bytes_written += len(chunk)
                            progressed += len(chunk)
                            task.reported_bytes += len(chunk)
                            on_chunk(len(chunk))

                resp.close()

                if task.size > 0 and bytes_written != task.size:
                    if bytes_written > task.size:
                        self._cleanup_part_files(part_path)
                        raise RuntimeError(
                            f"Kích thước vượt mức ({bytes_written} > {task.size}) cho {task.name}"
                        )
                    # Keep incomplete .part + .part.meta so the next retry seamlessly HTTP Range-resumes!
                    if progressed > 0:
                        consecutive_errors = 0
                    raise RuntimeError(
                        f"Kết nối ngắt sớm ({bytes_written}/{task.size} byte) cho {task.name}, đang nối tiếp..."
                    )

                if (
                    task.size == 0
                    and expected_content_length is not None
                    and bytes_written != expected_content_length
                ):
                    self._cleanup_part_files(part_path)
                    raise RuntimeError(
                        f"Kích thước không khớp Content-Length ({bytes_written}/{expected_content_length} byte) cho {task.name}"
                    )

                if job.verify_md5 and task.md5_checksum:
                    actual_md5 = live_md5.hexdigest() if live_md5 is not None else compute_file_md5(part_path)
                    if actual_md5 != task.md5_checksum:
                        self._cleanup_part_files(part_path)
                        raise RuntimeError(f"MD5 không khớp cho {task.name}")

                self._safe_unlink(state_path)
                self._safe_unlink(tmp_state_path)
                os.replace(part_path, task.local_path)
                return True, ""

            except Exception as exc:
                if self._is_run_cancelled(job, run_token):
                    self._cleanup_part_files(part_path)
                    return False, ""
                if self._is_run_stopped(job, run_token):
                    return False, ""
                if maybe_enable_ipv4_fallback(exc):
                    self._log(
                        "warn",
                        "Phát hiện kết nối IPv6 không phản hồi (WinError 10060) — tự động chuyển sang IPv4 ổn định.",
                    )
                consecutive_errors += 1
                if consecutive_errors < 5:
                    delay = min(15.0, (1.5 ** consecutive_errors) + random.uniform(0.1, 0.6))
                    if self._wait_stoppable(
                        delay,
                        stop_event=run_token.stop_event if run_token is not None else None,
                        stop_check=lambda: self._is_run_stopped(job, run_token),
                    ):
                        if self._is_run_cancelled(job, run_token):
                            self._cleanup_part_files(part_path)
                        return False, ""
                    continue
                return False, f"Lỗi tải '{task.name}': {format_network_error_vi(exc)}"

        return False, f"Lỗi tải '{task.name}'"
