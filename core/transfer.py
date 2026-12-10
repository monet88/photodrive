"""Cross-account Google Drive Server-Side Transfer (Copy / Move) with automatic stream fallback."""

from __future__ import annotations

import json
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core.config import FOLDER_MIME, estimate_eta_seconds, format_duration_vi, get_config_dir
from core.drive_auth import DriveAuthManager
from core.notifier import notify_desktop


@dataclass
class TransferFileTask:
    src_id: str
    name: str
    mime_type: str
    size: int
    src_parent_id: str
    dst_parent_id: str
    relative_path: str
    completed: bool = False
    status: str = "pending"  # pending | transferring | done | skipped | error | paused | cancelled
    error_message: str = ""
    copied_id: str = ""
    method: str = ""  # server_copy | stream_bridge

    def to_dict(self) -> dict[str, Any]:
        return {
            "src_id": self.src_id,
            "name": self.name,
            "mime_type": self.mime_type,
            "size": self.size,
            "src_parent_id": self.src_parent_id,
            "dst_parent_id": self.dst_parent_id,
            "relative_path": self.relative_path,
            "completed": self.completed,
            "status": self.status,
            "error_message": self.error_message,
            "copied_id": self.copied_id,
            "method": self.method,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TransferFileTask":
        completed = bool(raw.get("completed", False))
        return cls(
            src_id=raw.get("src_id") or "",
            name=raw.get("name") or "",
            mime_type=raw.get("mime_type") or "application/octet-stream",
            size=int(raw.get("size") or 0),
            src_parent_id=raw.get("src_parent_id") or "root",
            dst_parent_id=raw.get("dst_parent_id") or "root",
            relative_path=raw.get("relative_path") or raw.get("name") or "",
            completed=completed,
            status="done" if completed else "pending",
            error_message=raw.get("error_message") or "",
            copied_id=raw.get("copied_id") or "",
            method=raw.get("method") or "",
        )


@dataclass
class TransferJob:
    job_id: str
    src_email: str
    dst_email: str
    items: list[dict[str, Any]]
    dst_folder_id: str
    dst_folder_name: str
    mode: str = "copy"  # copy | move
    conflict_mode: str = "skip"  # skip | rename | overwrite
    notify_on_done: bool = True
    title: str = ""
    status: str = "queued"  # queued | preparing | running | paused | done | error | cancelled
    total_files: int = 0
    completed_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    total_bytes: int = 0
    transferred_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: float = 0.0
    elapsed_sec: float = 0.0
    error_message: str = ""
    src_folder_ids: list[str] = field(default_factory=list)
    tasks: list[TransferFileTask] = field(default_factory=list)
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        done_units = self.completed_files + self.skipped_files
        if self.total_bytes > 0:
            pct = min(100.0, (self.transferred_bytes / self.total_bytes) * 100.0)
        elif self.total_files > 0:
            pct = min(100.0, (done_units / self.total_files) * 100.0)
        else:
            pct = 0.0
        if self.status == "done":
            pct = 100.0
        server_cnt = sum(1 for t in self.tasks if t.method == "server_copy")
        stream_cnt = sum(1 for t in self.tasks if t.method == "stream_bridge")
        return {
            "job_id": self.job_id,
            "src_email": self.src_email,
            "dst_email": self.dst_email,
            "dst_folder_id": self.dst_folder_id,
            "dst_folder_name": self.dst_folder_name,
            "mode": self.mode,
            "conflict_mode": self.conflict_mode,
            "title": self.title,
            "status": self.status,
            "total_files": self.total_files,
            "completed_files": self.completed_files,
            "skipped_files": self.skipped_files,
            "failed_files": self.failed_files,
            "total_bytes": self.total_bytes,
            "transferred_bytes": self.transferred_bytes,
            "percent": round(pct, 1),
            "speed_bps": self.speed_bps,
            "eta_sec": round(self.eta_sec, 1),
            "elapsed_sec": round(self.elapsed_sec, 1),
            "error_message": self.error_message,
            "can_retry_failed": self.failed_files > 0 or self.status == "error",
            "server_copy_count": server_cnt,
            "stream_bridge_count": stream_cnt,
        }

    def to_history_dict(self) -> dict[str, Any]:
        d = self.to_dict()
        d["items"] = self.items
        d["src_folder_ids"] = self.src_folder_ids
        if self.status in ("queued", "preparing", "running", "paused", "error") and self.tasks:
            d["tasks"] = [t.to_dict() for t in self.tasks]
        return d


class CrossAccountTransferManager:
    """Transfers files & nested folders directly between two Google Drive accounts."""

    WORKERS = 24

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        history_path: Optional[Path] = None,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self._history_path = history_path or (get_config_dir() / "transfer_history.json")
        self._history_lock = threading.Lock()
        self._last_history_save = 0.0
        self._jobs: dict[str, TransferJob] = {}
        self._job_order: list[str] = []
        self._lock = threading.Lock()
        self._queue_cond = threading.Condition(self._lock)
        self._pending_queue: list[str] = []
        self._active_job_id: Optional[str] = None
        self._thread_local = threading.local()
        self._load_history()
        self._worker = threading.Thread(target=self._run_loop, daemon=True)
        self._worker.start()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=48, pool_maxsize=48)
            sess.mount("https://", adapter)
            self._thread_local.session = sess
        return sess

    def _log(self, level: str, message: str) -> None:
        self.on_event("log", {"ts": time.strftime("%H:%M:%S"), "level": level, "message": message})

    def _emit_jobs(self, force_save: bool = True) -> None:
        with self._lock:
            payload = [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]
        self.on_event("transfer_jobs", payload)
        self._save_history(force=force_save)

    def _save_history(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and (now - self._last_history_save) < 2.5:
            return
        with self._history_lock:
            try:
                with self._lock:
                    data = [
                        self._jobs[jid].to_history_dict()
                        for jid in self._job_order[:60]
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
        self._save_history(force=True)

    def _load_history(self) -> None:
        if not self._history_path.exists():
            return
        try:
            items = json.loads(self._history_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            for raw in items:
                if not isinstance(raw, dict) or not raw.get("job_id"):
                    continue
                st = raw.get("status") or "done"
                if st in ("queued", "preparing", "running"):
                    st = "paused"
                tasks = [TransferFileTask.from_dict(t) for t in raw.get("tasks") or [] if isinstance(t, dict)]
                job = TransferJob(
                    job_id=raw["job_id"],
                    src_email=raw.get("src_email") or "",
                    dst_email=raw.get("dst_email") or "",
                    items=list(raw.get("items") or []),
                    dst_folder_id=raw.get("dst_folder_id") or "root",
                    dst_folder_name=raw.get("dst_folder_name") or "My Drive",
                    mode=raw.get("mode") or "copy",
                    conflict_mode=raw.get("conflict_mode") or "skip",
                    title=raw.get("title") or "Chuyển Drive",
                    status=st,
                    total_files=int(raw.get("total_files") or 0),
                    completed_files=int(raw.get("completed_files") or 0),
                    skipped_files=int(raw.get("skipped_files") or 0),
                    failed_files=int(raw.get("failed_files") or 0),
                    total_bytes=int(raw.get("total_bytes") or 0),
                    transferred_bytes=int(raw.get("transferred_bytes") or 0),
                    elapsed_sec=float(raw.get("elapsed_sec") or 0.0),
                    error_message=raw.get("error_message") or "",
                    src_folder_ids=list(raw.get("src_folder_ids") or []),
                    tasks=tasks,
                )
                if job.status == "paused":
                    job.pause_event.set()
                self._jobs[job.job_id] = job
                self._job_order.append(job.job_id)
        except Exception:
            pass

    def get_all_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]

    def get_job_files(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"ok": False, "error": "Không tìm thấy tác vụ."}
            tasks_snap = list(job.tasks)
            job_status = job.status
            dst_name = job.dst_folder_name
            src_email = job.src_email
            dst_email = job.dst_email

        files_out: list[dict[str, Any]] = []
        counts = {"all": 0, "transferring": 0, "done": 0, "pending": 0, "skipped": 0, "error": 0}
        for idx, t in enumerate(tasks_snap):
            st = t.status
            counts["all"] += 1
            if st == "transferring":
                counts["transferring"] += 1
            elif st == "done":
                counts["done"] += 1
            elif st == "skipped":
                counts["skipped"] += 1
            elif st == "error":
                counts["error"] += 1
            else:
                counts["pending"] += 1
            done_b = t.size if st in ("done", "skipped") else 0
            files_out.append(
                {
                    "id": t.src_id or f"tr_{idx}",
                    "name": t.name,
                    "rel": t.relative_path or t.name,
                    "size": t.size,
                    "transferred": done_b,
                    "status": st,
                    "method": t.method or "",
                    "error": t.error_message,
                }
            )
        return {
            "ok": True,
            "job_id": job_id,
            "status": job_status,
            "dst_folder_name": dst_name,
            "src_email": src_email,
            "dst_email": dst_email,
            "counts": counts,
            "files": files_out,
        }

    def enqueue(
        self,
        src_email: str,
        dst_email: str,
        items: list[dict[str, Any]],
        dst_folder_id: str,
        dst_folder_name: str,
        mode: str = "copy",
        conflict_mode: str = "skip",
        notify_on_done: bool = True,
    ) -> dict[str, Any]:
        jid = uuid.uuid4().hex[:10]
        first_name = (items[0].get("name") if items else "") or "Drive"
        title = first_name if len(items) <= 1 else f"{first_name} (+{len(items) - 1} mục)"
        act_label = "Di chuyển" if mode == "move" else "Sao chép"
        job = TransferJob(
            job_id=jid,
            src_email=src_email,
            dst_email=dst_email,
            items=list(items),
            dst_folder_id=dst_folder_id or "root",
            dst_folder_name=dst_folder_name or "My Drive",
            mode=mode if mode in ("copy", "move") else "copy",
            conflict_mode=conflict_mode if conflict_mode in ("skip", "rename", "overwrite") else "skip",
            notify_on_done=notify_on_done,
            title=f"{act_label}: {title}",
        )
        with self._queue_cond:
            self._jobs[jid] = job
            self._job_order.insert(0, jid)
            self._pending_queue.append(jid)
            self._queue_cond.notify_all()
        self._log("info", f"{act_label} '{title}': {src_email} → {dst_email} ({dst_folder_name})")
        self._emit_jobs()
        return job.to_dict()

    def pause_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "preparing", "running"):
                return False
            job.pause_event.set()
            job.status = "paused"
            job.speed_bps = 0.0
            job.eta_sec = 0.0
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            for t in job.tasks:
                if t.status in ("pending", "transferring"):
                    t.status = "paused"
            self._log("warn", f"Tạm dừng chuyển Drive: {job.title}")
        self._emit_jobs()
        return True

    def resume_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or (job.status not in ("paused", "error") and job.failed_files <= 0):
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job.error_message = ""
            job.failed_files = 0
            job.status = "queued"
            for t in job.tasks:
                if not t.completed and t.status in ("paused", "error", "cancelled"):
                    t.status = "pending"
                    t.error_message = ""
            if job_id not in self._pending_queue:
                self._pending_queue.append(job_id)
            self._queue_cond.notify_all()
            self._log("info", f"Tiếp tục chuyển Drive: {job.title}")
        self._emit_jobs()
        return True

    def retry_failed(self, job_id: str) -> bool:
        """Retry failed or incomplete files in an errored cross-account transfer job."""
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or (job.failed_files <= 0 and job.status != "error"):
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job.error_message = ""
            job.failed_files = 0
            job.status = "queued"
            for t in job.tasks:
                if not t.completed and t.status in ("error", "paused", "cancelled"):
                    t.status = "pending"
                    t.error_message = ""
            if job_id not in self._pending_queue:
                self._pending_queue.append(job_id)
            self._queue_cond.notify_all()
            self._log("info", f"Thử lại chuyển Drive: {job.title}")
        self._emit_jobs()
        return True

    def prioritize_job(self, job_id: str, preempt: bool = False) -> bool:
        preempt_active_id: Optional[str] = None
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status in ("done", "cancelled", "preparing", "running"):
                return False
            if job.status in ("paused", "error"):
                job.pause_event.clear()
                job.cancel_event.clear()
                job.error_message = ""
                job.failed_files = 0
                job.status = "queued"
                for t in job.tasks:
                    if not t.completed and t.status in ("paused", "error", "cancelled"):
                        t.status = "pending"
                        t.error_message = ""
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            self._pending_queue.insert(0, job_id)
            if preempt and self._active_job_id and self._active_job_id != job_id:
                preempt_active_id = self._active_job_id
            self._queue_cond.notify_all()
        if preempt_active_id:
            self.pause_job(preempt_active_id)
        self._log("info", f"Ưu tiên chạy trước: {job.title}")
        self._emit_jobs()
        return True

    def cancel_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job:
                return False
            job.cancel_event.set()
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            if job.status in ("queued", "preparing", "running", "paused"):
                job.status = "cancelled"
                job.speed_bps = 0.0
                job.eta_sec = 0.0
                for t in job.tasks:
                    if not t.completed and t.status in ("pending", "transferring", "paused"):
                        t.status = "cancelled"
                self._log("warn", f"Huỷ chuyển Drive: {job.title}")
        self._emit_jobs()
        return True

    def clear_completed(self) -> None:
        with self._lock:
            to_rm = [jid for jid, j in self._jobs.items() if j.status in ("done", "cancelled", "error")]
            for jid in to_rm:
                self._jobs.pop(jid, None)
                if jid in self._job_order:
                    self._job_order.remove(jid)
        self._emit_jobs()

    def _run_loop(self) -> None:
        while True:
            with self._queue_cond:
                while not self._pending_queue:
                    self._queue_cond.wait()
                job_id = self._pending_queue.pop(0)
                job = self._jobs.get(job_id)
                if not job or job.cancel_event.is_set() or job.pause_event.is_set():
                    continue
                self._active_job_id = job_id
            try:
                self._process_job(job)
            except Exception as exc:
                if job:
                    job.status = "error"
                    job.error_message = str(exc)
                    self._log("error", f"Lỗi chuyển Drive '{job.title}': {exc}")
                    self._emit_jobs()
            finally:
                with self._queue_cond:
                    if self._active_job_id == job_id:
                        self._active_job_id = None

    def _is_stopped(self, job: TransferJob) -> bool:
        return job.cancel_event.is_set() or job.pause_event.is_set()

    def _list_folder_all(self, svc: Any, folder_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            resp = (
                svc.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id,name,mimeType,size)",
                    pageSize=500,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            out.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return out

    def _ensure_dst_folder(
        self,
        dst_svc: Any,
        dst_email: str,
        parent_id: str,
        name: str,
        cache: dict[tuple[str, str], str],
    ) -> str:
        key = (parent_id, name)
        if key in cache:
            return cache[key]
        escaped = name.replace("'", "\\'")
        resp = (
            dst_svc.files()
            .list(
                q=f"'{parent_id}' in parents and name = '{escaped}' and mimeType = '{FOLDER_MIME}' and trashed = false",
                fields="files(id)",
                pageSize=1,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files = resp.get("files", [])
        if files:
            fid = files[0]["id"]
        else:
            created = (
                dst_svc.files()
                .create(
                    body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                    fields="id,name,mimeType,modifiedTime,webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
            fid = created["id"]
            self.on_event(
                "explorer_item_added",
                {
                    "account_email": dst_email,
                    "parent_id": parent_id,
                    "item": {
                        "id": fid,
                        "name": created.get("name") or name,
                        "mimeType": FOLDER_MIME,
                        "is_folder": True,
                        "size": 0,
                        "modifiedTime": (created.get("modifiedTime") or time.strftime("%Y-%m-%d %H:%M"))[:16].replace("T", " "),
                        "webViewLink": created.get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}",
                        "shared": False,
                        "thumbnailLink": "",
                        "hasThumbnail": False,
                    },
                },
            )
        cache[key] = fid
        return fid

    def _list_existing_dst_files(self, dst_svc: Any, folder_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        page_token: Optional[str] = None
        while True:
            resp = (
                dst_svc.files()
                .list(
                    q=f"'{folder_id}' in parents and mimeType != '{FOLDER_MIME}' and trashed = false",
                    fields="nextPageToken, files(id,name,size)",
                    pageSize=500,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            for f in resp.get("files", []):
                out[f.get("name", "")] = f
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return out

    @staticmethod
    def _pick_unique_name(name: str, existing: dict[str, Any]) -> str:
        if name not in existing:
            return name
        stem, ext = os.path.splitext(name)
        idx = 1
        while f"{stem} ({idx}){ext}" in existing:
            idx += 1
        return f"{stem} ({idx}){ext}"

    def _process_job(self, job: TransferJob) -> None:
        start_time = time.time()
        prev_elapsed = job.elapsed_sec
        src_svc = self.auth.get_service_for_account(job.src_email)
        dst_svc = self.auth.get_service_for_account(job.dst_email)
        if src_svc is None:
            raise RuntimeError(f"Không tìm thấy phiên đăng nhập nguồn '{job.src_email}'.")
        if dst_svc is None:
            raise RuntimeError(f"Không tìm thấy phiên đăng nhập đích '{job.dst_email}'.")

        if not job.tasks:
            job.status = "preparing"
            self._emit_jobs()
            folder_cache: dict[tuple[str, str], str] = {}
            tasks: list[TransferFileTask] = []
            src_folders: list[str] = []

            def walk_src_folder(src_fid: str, dst_pid: str, rel_base: str) -> None:
                if self._is_stopped(job):
                    return
                for child in self._list_folder_all(src_svc, src_fid):
                    if self._is_stopped(job):
                        return
                    cname = child.get("name") or child["id"]
                    cmime = child.get("mimeType") or "application/octet-stream"
                    rel = f"{rel_base}/{cname}" if rel_base else cname
                    if cmime == FOLDER_MIME:
                        sub_dst = self._ensure_dst_folder(dst_svc, job.dst_email, dst_pid, cname, folder_cache)
                        walk_src_folder(child["id"], sub_dst, rel)
                    else:
                        tasks.append(
                            TransferFileTask(
                                src_id=child["id"],
                                name=cname,
                                mime_type=cmime,
                                size=int(child.get("size") or 0),
                                src_parent_id=src_fid,
                                dst_parent_id=dst_pid,
                                relative_path=rel,
                            )
                        )

            for raw_item in job.items:
                if self._is_stopped(job):
                    break
                item_id = raw_item.get("id") or ""
                name = raw_item.get("name") or item_id
                is_folder = bool(raw_item.get("is_folder"))
                if not item_id:
                    continue
                if is_folder:
                    src_folders.append(item_id)
                    dst_sub = self._ensure_dst_folder(
                        dst_svc, job.dst_email, job.dst_folder_id, name, folder_cache
                    )
                    walk_src_folder(item_id, dst_sub, name)
                else:
                    tasks.append(
                        TransferFileTask(
                            src_id=item_id,
                            name=name,
                            mime_type=raw_item.get("mimeType") or "application/octet-stream",
                            size=int(raw_item.get("size") or 0),
                            src_parent_id=raw_item.get("parent_id") or "root",
                            dst_parent_id=job.dst_folder_id,
                            relative_path=name,
                        )
                    )

            if self._is_stopped(job):
                job.status = "paused" if job.pause_event.is_set() else "cancelled"
                self._emit_jobs()
                return

            job.src_folder_ids = src_folders
            job.tasks = tasks
            job.total_files = len(tasks)
            job.total_bytes = sum(t.size for t in tasks)
            job.completed_files = 0
            job.skipped_files = 0
            job.failed_files = 0
            job.transferred_bytes = 0

        if not job.tasks:
            # Empty folders moved cleanly if mode == move
            if job.mode == "move" and job.src_folder_ids:
                for fid in job.src_folder_ids:
                    try:
                        src_svc.files().update(fileId=fid, body={"trashed": True}, supportsAllDrives=True).execute()
                    except Exception:
                        pass
            job.status = "done"
            self._emit_jobs()
            return

        pending = [t for t in job.tasks if not t.completed]
        for t in pending:
            t.status = "pending"
            t.error_message = ""
        job.total_files = len(job.tasks)
        job.completed_files = sum(1 for t in job.tasks if t.completed and t.status != "skipped")
        job.skipped_files = sum(1 for t in job.tasks if t.status == "skipped")
        job.failed_files = 0
        job.transferred_bytes = sum(t.size for t in job.tasks if t.completed)

        if not pending:
            job.status = "done"
            self._emit_jobs()
            return

        # Pre-check destination account storage quota before transferring remaining files
        rem_bytes = sum(max(0, int(t.size or 0)) for t in pending)
        if rem_bytes > 0:
            try:
                about = dst_svc.about().get(fields="storageQuota").execute()
                sq = (about or {}).get("storageQuota") or {}
                limit = int(sq.get("limit") or 0)
                usage = int(sq.get("usage") or 0)
                if limit > 0:
                    free_bytes = max(0, limit - usage)
                    if rem_bytes > free_bytes:
                        need_gb = rem_bytes / (1024 ** 3)
                        free_gb = free_bytes / (1024 ** 3)
                        err_msg = (
                            f"Tài khoản đích '{job.dst_email}' không đủ dung lượng trống "
                            f"(cần {need_gb:.2f} GB, chỉ còn {free_gb:.2f} GB)."
                        )
                        job.status = "error"
                        job.error_message = err_msg
                        self._log("error", err_msg)
                        self._emit_jobs()
                        return
            except Exception:
                pass

        existing_by_dst: dict[str, dict[str, dict[str, Any]]] = {}
        dst_lock = threading.Lock()
        for t in pending:
            if t.dst_parent_id not in existing_by_dst:
                existing_by_dst[t.dst_parent_id] = self._list_existing_dst_files(dst_svc, t.dst_parent_id)

        same_account = (job.src_email or "").strip().lower() == (job.dst_email or "").strip().lower()
        folder_perms_to_cleanup: list[tuple[str, str]] = []
        folder_shared_all_ok = False
        if not same_account and job.dst_email and job.src_folder_ids:
            ok_cnt = 0
            for root_fid in job.src_folder_ids:
                try:
                    perm = (
                        src_svc.permissions()
                        .create(
                            fileId=root_fid,
                            body={"type": "user", "role": "reader", "emailAddress": job.dst_email},
                            sendNotificationEmail=False,
                            supportsAllDrives=True,
                            fields="id",
                        )
                        .execute()
                    )
                    if perm and perm.get("id"):
                        folder_perms_to_cleanup.append((root_fid, perm["id"]))
                    ok_cnt += 1
                except Exception:
                    pass
            folder_shared_all_ok = ok_cnt == len(job.src_folder_ids)
            if folder_perms_to_cleanup:
                # Let Google Drive propagate inherited folder ACL before bursting copy threads
                time.sleep(0.4)

        loose_file_ids = {
            raw.get("id")
            for raw in (job.items or [])
            if isinstance(raw, dict) and raw.get("id") and not raw.get("is_folder")
        }

        job.status = "running"
        self._emit_jobs()

        progress_lock = threading.Lock()
        rate_lock = threading.Lock()
        rate_until = [0.0]
        batch_lock = threading.Lock()
        pending_ui_items: list[dict[str, Any]] = []
        last_item_flush = [time.time()]
        use_batch_items = len(pending) > 25
        transfer_start = time.time()
        last_emit = [transfer_start]
        session_bytes = [0]
        fallback_logged = [False]

        def flush_ui_items(force: bool = False) -> None:
            batch: list[dict[str, Any]] = []
            with batch_lock:
                if not pending_ui_items:
                    return
                now = time.time()
                if force or len(pending_ui_items) >= 30 or (now - last_item_flush[0] >= 0.4):
                    batch = pending_ui_items[:]
                    pending_ui_items.clear()
                    last_item_flush[0] = now
            if batch:
                self.on_event("explorer_items_batch", batch)

        def emit_item_added(payload: dict[str, Any]) -> None:
            if not use_batch_items:
                self.on_event("explorer_item_added", payload)
                return
            with batch_lock:
                pending_ui_items.append(payload)
            flush_ui_items(force=False)

        def report_progress(nbytes: int, force_emit: bool = False) -> None:
            with progress_lock:
                job.transferred_bytes = max(0, job.transferred_bytes + nbytes)
                if nbytes > 0:
                    session_bytes[0] += nbytes
                now = time.time()
                elapsed = max(0.2, now - transfer_start)
                job.speed_bps = session_bytes[0] / elapsed
                rem = max(0, job.total_bytes - job.transferred_bytes)
                job.eta_sec = estimate_eta_seconds(rem, job.speed_bps, session_bytes[0], elapsed)
                job.elapsed_sec = prev_elapsed + (now - start_time)
                if force_emit or (now - last_emit[0] >= 0.25):
                    last_emit[0] = now
                    self._emit_jobs(force_save=False)

        worker_count = min(self.WORKERS, max(1, len(pending)))
        try:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futs = {
                    pool.submit(
                        self._transfer_one,
                        job,
                        t,
                        existing_by_dst,
                        dst_lock,
                        report_progress,
                        skip_per_file_perm=bool(folder_shared_all_ok and t.src_id not in loose_file_ids),
                        fallback_logged=fallback_logged,
                        rate_lock=rate_lock,
                        rate_until=rate_until,
                        emit_item_cb=emit_item_added,
                    ): t
                    for t in pending
                }
                for fut in as_completed(futs):
                    task = futs[fut]
                    if self._is_stopped(job):
                        break
                    try:
                        status, err = fut.result()
                    except Exception as exc:
                        status, err = "error", str(exc)
                    should_emit = False
                    with progress_lock:
                        if status == "ok":
                            job.completed_files += 1
                            task.status = "done"
                            task.error_message = ""
                        elif status == "skipped":
                            job.skipped_files += 1
                            task.status = "skipped"
                        elif status == "stopped":
                            task.status = "cancelled" if job.cancel_event.is_set() else "paused"
                        else:
                            job.failed_files += 1
                            task.status = "error"
                            task.error_message = err or f"Lỗi chuyển '{task.name}'"
                            if err:
                                self._log("error", err)
                        now = time.time()
                        job.elapsed_sec = prev_elapsed + (now - start_time)
                        if now - last_emit[0] >= 0.25:
                            last_emit[0] = now
                            should_emit = True
                    if should_emit:
                        self._emit_jobs(force_save=False)
        finally:
            flush_ui_items(force=True)
            for root_fid, perm_id in folder_perms_to_cleanup:
                try:
                    src_svc.permissions().delete(
                        fileId=root_fid,
                        permissionId=perm_id,
                        supportsAllDrives=True,
                    ).execute()
                except Exception:
                    pass

        job.speed_bps = 0.0
        job.eta_sec = 0.0
        job.elapsed_sec = prev_elapsed + (time.time() - start_time)

        if job.cancel_event.is_set():
            job.status = "cancelled"
            self._emit_jobs()
            return
        if job.pause_event.is_set():
            job.status = "paused"
            self._emit_jobs()
            return

        # Clean up empty moved root folders ONLY when all tasks succeeded without skip/error
        if job.mode == "move" and job.failed_files == 0 and job.skipped_files == 0 and job.src_folder_ids:
            for fid in job.src_folder_ids:
                try:
                    src_svc.files().update(fileId=fid, body={"trashed": True}, supportsAllDrives=True).execute()
                except Exception:
                    pass

        if job.failed_files > 0 and job.completed_files == 0:
            job.status = "error"
            job.error_message = f"Thất bại {job.failed_files}/{job.total_files} file"
        else:
            job.status = "done"
            done_total = job.completed_files + job.skipped_files
            msg = f"Đã chuyển {done_total}/{job.total_files} mục sang {job.dst_email} trong {format_duration_vi(job.elapsed_sec)}"
            self._log("success", msg)
            if job.notify_on_done:
                notify_desktop("DriveFlow — Chuyển Drive xong", msg)
        self._emit_jobs()
        if job.mode == "move" and (job.completed_files > 0 or job.src_folder_ids):
            self.on_event("explorer_op", {"busy": False, "done": True, "refresh": True, "error": ""})

    def _stream_bridge_copy(
        self,
        job: TransferJob,
        task: TransferFileTask,
        target_name: str,
        report_progress: Callable[[int, bool], None],
    ) -> dict[str, Any]:
        """Fallback stream download from src_email directly into resumable upload on dst_email."""
        sess = self._get_session()
        src_tok = self.auth.get_access_token_for_account(job.src_email)
        dst_tok = self.auth.get_access_token_for_account(job.dst_email)
        if not src_tok or not dst_tok:
            raise RuntimeError("Thiếu token OAuth để truyền luồng giữa 2 tài khoản.")

        init_url = (
            "https://www.googleapis.com/upload/drive/v3/files"
            "?uploadType=resumable&supportsAllDrives=true"
            "&fields=id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,hasThumbnail"
        )
        init_headers = {
            "Authorization": f"Bearer {dst_tok}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": task.mime_type or "application/octet-stream",
            "X-Upload-Content-Length": str(task.size),
        }
        init_resp = sess.post(
            init_url,
            headers=init_headers,
            data=json.dumps({"name": target_name, "parents": [task.dst_parent_id]}),
            timeout=30,
        )
        init_resp.raise_for_status()
        upload_uri = init_resp.headers["Location"]

        dl_url = f"https://www.googleapis.com/drive/v3/files/{task.src_id}?alt=media&supportsAllDrives=true"
        with sess.get(dl_url, headers={"Authorization": f"Bearer {src_tok}"}, stream=True, timeout=(15, 120)) as dl_resp:
            dl_resp.raise_for_status()
            if task.size == 0:
                put_resp = sess.put(upload_uri, headers={"Content-Length": "0"}, data=b"", timeout=30)
                put_resp.raise_for_status()
                return put_resp.json()

            def _gen():
                for chunk in dl_resp.iter_content(chunk_size=2 * 1024 * 1024):
                    if self._is_stopped(job):
                        raise RuntimeError("__TRANSFER_STOPPED__")
                    if chunk:
                        report_progress(len(chunk), False)
                        yield chunk

            put_resp = sess.put(
                upload_uri,
                headers={
                    "Content-Length": str(task.size),
                    "Content-Range": f"bytes 0-{task.size - 1}/{task.size}",
                },
                data=_gen(),
                timeout=(15, 300),
            )
            put_resp.raise_for_status()
            return put_resp.json()

    def _fast_server_copy(
        self,
        job: TransferJob,
        task: TransferFileTask,
        target_name: str,
        dst_svc: Any,
    ) -> dict[str, Any]:
        """Execute server-side files.copy via keep-alive requests.Session when token is available,
        or fall back to googleapiclient service for mock/compat auth backends."""
        tok_fn = getattr(self.auth, "get_access_token_for_account", None)
        tok = tok_fn(job.dst_email) if callable(tok_fn) else None
        if not tok:
            return (
                dst_svc.files()
                .copy(
                    fileId=task.src_id,
                    body={"name": target_name, "parents": [task.dst_parent_id]},
                    supportsAllDrives=True,
                    fields="id,name,mimeType,size,modifiedTime",
                )
                .execute()
            )

        sess = self._get_session()
        url = (
            f"https://www.googleapis.com/drive/v3/files/{task.src_id}/copy"
            "?supportsAllDrives=true&fields=id,name,mimeType,size,modifiedTime"
        )
        body_bytes = json.dumps({"name": target_name, "parents": [task.dst_parent_id]}).encode("utf-8")
        resp = sess.post(
            url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            data=body_bytes,
            timeout=45,
        )
        if resp.status_code == 401:
            ref_fn = getattr(self.auth, "force_refresh_token", None)
            new_tok = ref_fn(job.dst_email) if callable(ref_fn) else None
            if new_tok:
                resp = sess.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {new_tok}",
                        "Content-Type": "application/json; charset=UTF-8",
                    },
                    data=body_bytes,
                    timeout=45,
                )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:320]}")
        return resp.json()

    def _transfer_one(
        self,
        job: TransferJob,
        task: TransferFileTask,
        existing_by_dst: dict[str, dict[str, dict[str, Any]]],
        dst_lock: threading.Lock,
        report_progress: Callable[[int, bool], None],
        skip_per_file_perm: bool = False,
        fallback_logged: Optional[list[bool]] = None,
        rate_lock: Optional[threading.Lock] = None,
        rate_until: Optional[list[float]] = None,
        emit_item_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> tuple[str, str]:
        if self._is_stopped(job):
            return "stopped", ""
        task.status = "transferring"
        src_svc = self.auth.get_service_for_account(job.src_email)
        dst_svc = self.auth.get_service_for_account(job.dst_email)
        if src_svc is None or dst_svc is None:
            return "error", "Mất kết nối tài khoản Google Drive."

        target_name = task.name
        old_dst_id: Optional[str] = None
        with dst_lock:
            existing_map = existing_by_dst.setdefault(task.dst_parent_id, {})
            existing = existing_map.get(task.name)
            if existing:
                if job.conflict_mode == "skip":
                    task.completed = True
                    task.status = "skipped"
                    report_progress(task.size, False)
                    return "skipped", ""
                if job.conflict_mode == "overwrite":
                    old_dst_id = existing.get("id")
                else:
                    target_name = self._pick_unique_name(task.name, existing_map)
            existing_map[target_name] = {"id": "pending", "name": target_name}

        same_account = (job.src_email or "").strip().lower() == (job.dst_email or "").strip().lower()
        temp_perm_id: Optional[str] = None
        copied_meta: Optional[dict[str, Any]] = None
        stream_reported = False

        def _grant_per_file_perm() -> Optional[str]:
            try:
                perm = (
                    src_svc.permissions()
                    .create(
                        fileId=task.src_id,
                        body={"type": "user", "role": "reader", "emailAddress": job.dst_email},
                        sendNotificationEmail=False,
                        supportsAllDrives=True,
                        fields="id",
                    )
                    .execute()
                )
                return perm.get("id") if perm else None
            except Exception:
                return None

        def _wait_rate_window() -> None:
            if rate_lock is None or rate_until is None:
                return
            with rate_lock:
                wait_sec = rate_until[0] - time.time()
            if wait_sec > 0.02:
                time.sleep(min(wait_sec, 4.0))

        try:
            if not same_account and job.dst_email and not skip_per_file_perm:
                temp_perm_id = _grant_per_file_perm()

            last_copy_exc: Optional[Exception] = None
            for attempt in range(5):
                if self._is_stopped(job):
                    return "stopped", ""
                _wait_rate_window()
                try:
                    copied_meta = self._fast_server_copy(job, task, target_name, dst_svc)
                    task.method = "server_copy"
                    last_copy_exc = None
                    break
                except Exception as copy_exc:
                    last_copy_exc = copy_exc
                    low_err = str(copy_exc).lower()
                    if any(k in low_err for k in ("cannotcopyfile", "copyrequireswriterpermission", "cannotdownload")):
                        break
                    is_rate = any(k in low_err for k in ("429", "userratelimitexceeded", "ratelimitexceeded", "500", "502", "503", "504", "timed out"))
                    is_not_found_or_acl = ("404" in low_err or "notfound" in low_err or "file not found" in low_err)
                    if is_rate and attempt < 4:
                        delay = min(5.0, (0.4 * (2 ** attempt)) + random.uniform(0.05, 0.35))
                        if rate_lock is not None and rate_until is not None:
                            with rate_lock:
                                rate_until[0] = max(rate_until[0], time.time() + min(1.8, delay * 0.55))
                        time.sleep(delay)
                        continue
                    if is_not_found_or_acl and attempt < 4:
                        if not same_account and job.dst_email and temp_perm_id is None:
                            temp_perm_id = _grant_per_file_perm()
                        time.sleep(0.3 * (attempt + 1))
                        continue
                    break

            if last_copy_exc is not None:
                if fallback_logged is not None and not fallback_logged[0]:
                    fallback_logged[0] = True
                    self._log(
                        "warn",
                        f"Copy trực tiếp server không khả dụng ({last_copy_exc}), đang truyền luồng qua máy.",
                    )
                # Fallback to stream bridge for binary files blocked from server-side copy
                if not str(task.mime_type or "").startswith("application/vnd.google-apps."):
                    try:
                        copied_meta = self._stream_bridge_copy(job, task, target_name, report_progress)
                        stream_reported = True
                        task.method = "stream_bridge"
                    except Exception as stream_exc:
                        if "__TRANSFER_STOPPED__" in str(stream_exc) or self._is_stopped(job):
                            return "stopped", ""
                        return "error", f"{task.name}: {stream_exc}"
                else:
                    return "error", f"{task.name}: {last_copy_exc}"

            if old_dst_id:
                try:
                    dst_svc.files().update(fileId=old_dst_id, body={"trashed": True}, supportsAllDrives=True).execute()
                except Exception:
                    pass

            if job.mode == "move":
                try:
                    src_svc.files().update(fileId=task.src_id, body={"trashed": True}, supportsAllDrives=True).execute()
                except Exception:
                    pass

            if copied_meta and copied_meta.get("id"):
                task.copied_id = copied_meta["id"]
                with dst_lock:
                    existing_by_dst.setdefault(task.dst_parent_id, {})[target_name] = copied_meta
                added_payload = {
                    "account_email": job.dst_email,
                    "parent_id": task.dst_parent_id,
                    "item": {
                        "id": copied_meta["id"],
                        "name": copied_meta.get("name") or target_name,
                        "mimeType": copied_meta.get("mimeType") or task.mime_type,
                        "is_folder": False,
                        "size": int(copied_meta.get("size") or task.size or 0),
                        "modifiedTime": (copied_meta.get("modifiedTime") or time.strftime("%Y-%m-%d %H:%M"))[:16].replace("T", " "),
                        "webViewLink": copied_meta.get("webViewLink") or f"https://drive.google.com/file/d/{copied_meta['id']}/view",
                        "shared": False,
                        "thumbnailLink": copied_meta.get("thumbnailLink") or "",
                        "hasThumbnail": bool(copied_meta.get("hasThumbnail", False)),
                    },
                }
                if emit_item_cb is not None:
                    emit_item_cb(added_payload)
                else:
                    self.on_event("explorer_item_added", added_payload)

            task.completed = True
            task.status = "done"
            if not stream_reported:
                report_progress(task.size, False)
            return "ok", ""
        finally:
            if temp_perm_id:
                try:
                    src_svc.permissions().delete(
                        fileId=task.src_id,
                        permissionId=temp_perm_id,
                        supportsAllDrives=True,
                    ).execute()
                except Exception:
                    pass
