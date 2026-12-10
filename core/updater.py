"""GitHub Releases auto-update checker & 1-click Windows silent installer launcher."""

from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from core.config import APP_VERSION, format_network_error_vi, maybe_enable_ipv4_fallback

GITHUB_REPO = "hoangdiep99/DriveFlow"
LANDING_PAGE_URL = "https://hoangdiep99.github.io/DriveFlow/"
R2_MIRROR_BASE = "https://pub-aee4bd130ff54b7b98e4ea7eb853fea5.r2.dev"
COUNTER_BASE = "https://driveflow-counter.diephoang1295-801.workers.dev"


def record_download_hit(url_or_filename: str, timeout: float = 2.0) -> bool:
    """Increment the central Cloudflare download counter for an in-app update download."""
    if not COUNTER_BASE or not url_or_filename:
        return False
    raw = str(url_or_filename).strip().split("?", 1)[0].rstrip("/")
    filename = raw.rsplit("/", 1)[-1]
    if not filename.lower().endswith((".exe", ".dmg")):
        return False
    try:
        resp = requests.post(
            f"{COUNTER_BASE.rstrip('/')}/hit/{filename}",
            headers={"User-Agent": f"DriveFlow/{APP_VERSION}"},
            timeout=timeout,
        )
        return 200 <= resp.status_code < 300
    except Exception:
        return False


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a semver tag like 'v2.5.0' into a comparable integer tuple."""
    nums = re.findall(r"\d+", tag or "")
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer_version(latest_tag: str, current_version: str = APP_VERSION) -> bool:
    """Return True if latest_tag is strictly newer than current_version."""
    latest = parse_version(latest_tag)
    current = parse_version(current_version)
    max_len = max(len(latest), len(current))
    latest_padded = latest + (0,) * (max_len - len(latest))
    current_padded = current + (0,) * (max_len - len(current))
    return latest_padded > current_padded


def pick_download_url(assets: list[dict[str, Any]], fallback_url: str = LANDING_PAGE_URL) -> str:
    """Pick the best release asset URL for the current OS and CPU architecture."""
    system = platform.system()
    machine = (platform.machine() or "").lower()
    asset_map = {a.get("name", ""): a.get("browser_download_url", "") for a in assets}

    if system == "Windows":
        if asset_map.get("DriveFlow-Setup.exe"):
            return asset_map["DriveFlow-Setup.exe"]
        if asset_map.get("DriveFlow.exe"):
            return asset_map["DriveFlow.exe"]
    if system == "Darwin":
        if "arm" in machine or "aarch64" in machine:
            if asset_map.get("DriveFlow-macOS-arm64.dmg"):
                return asset_map["DriveFlow-macOS-arm64.dmg"]
        elif asset_map.get("DriveFlow-macOS-x86_64.dmg"):
            return asset_map["DriveFlow-macOS-x86_64.dmg"]
    return fallback_url


def pick_mirror_url(
    assets: list[dict[str, Any]], tag: str, mirror_base: str = R2_MIRROR_BASE
) -> str:
    """Return Cloudflare R2 mirror URL matching the best asset for this OS/arch, or empty string."""
    if not mirror_base or not tag:
        return ""
    gh_url = pick_download_url(assets, fallback_url="")
    if not gh_url:
        return ""
    filename = gh_url.rsplit("/", 1)[-1]
    return f"{mirror_base.rstrip('/')}/{tag}/{filename}"


def _build_update_info(
    latest_tag: str,
    current_version: str,
    assets: list[dict[str, Any]],
    html_url: str = LANDING_PAGE_URL,
    notes: str = "",
) -> dict[str, Any]:
    """Assemble standardized update payload choosing R2 mirror primary and GitHub fallback."""
    has_os_asset = bool(pick_download_url(assets, fallback_url=""))
    has_update = bool(latest_tag) and is_newer_version(latest_tag, current_version) and has_os_asset
    github_url = pick_download_url(assets, html_url or LANDING_PAGE_URL)
    r2_url = pick_mirror_url(assets, latest_tag)
    download_url = r2_url or github_url
    can_auto_install = (
        platform.system() == "Windows" and download_url.lower().endswith("-setup.exe")
    )
    return {
        "ok": True,
        "has_update": has_update,
        "current_version": current_version,
        "latest_version": latest_tag.lstrip("v"),
        "tag": latest_tag,
        "download_url": download_url,
        "fallback_url": github_url,
        "can_auto_install": can_auto_install,
        "page_url": LANDING_PAGE_URL,
        "notes": notes[:300],
    }


def _check_r2_manifest(current_version: str, timeout: int = 5) -> dict[str, Any]:
    """Check lightweight R2 latest/version.json manifest (no API rate limit, APAC edge latency)."""
    if not R2_MIRROR_BASE:
        return {"ok": False, "has_update": False, "current_version": current_version}
    manifest_url = f"{R2_MIRROR_BASE.rstrip('/')}/latest/version.json"
    try:
        resp = requests.get(
            manifest_url,
            headers={
                "User-Agent": f"DriveFlow/{current_version}",
                "Cache-Control": "no-cache",
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {"ok": False, "has_update": False, "current_version": current_version}
        data = resp.json()
        latest_tag = str(data.get("tag") or "").strip()
        if not latest_tag and data.get("version"):
            latest_tag = f"v{str(data['version']).lstrip('v')}"
        if not latest_tag:
            return {"ok": False, "has_update": False, "current_version": current_version}
        raw_assets = data.get("assets") or []
        assets = [
            {
                "name": a.get("name", ""),
                "browser_download_url": (
                    f"https://github.com/{GITHUB_REPO}/releases/download/{latest_tag}/{a.get('name', '')}"
                ),
            }
            for a in raw_assets
            if a.get("name")
        ]
        return _build_update_info(latest_tag, current_version, assets)
    except Exception as exc:
        maybe_enable_ipv4_fallback(exc)
        return {
            "ok": False,
            "has_update": False,
            "current_version": current_version,
            "error": str(exc),
        }


def _check_github_latest(current_version: str, timeout: int = 8) -> dict[str, Any]:
    """Query GitHub latest release API."""
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    try:
        resp = requests.get(
            api_url,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"DriveFlow/{current_version}"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {"ok": False, "has_update": False, "current_version": current_version}
        data = resp.json()
        latest_tag = data.get("tag_name") or ""
        assets = data.get("assets") or []
        return _build_update_info(
            latest_tag,
            current_version,
            assets,
            html_url=data.get("html_url") or LANDING_PAGE_URL,
            notes=data.get("body") or "",
        )
    except Exception as exc:
        maybe_enable_ipv4_fallback(exc)
        return {
            "ok": False,
            "has_update": False,
            "current_version": current_version,
            "error": str(exc),
        }


def check_for_updates(
    current_version: str = APP_VERSION,
    timeout: int = 8,
    prefer_r2_only: bool = False,
) -> dict[str, Any]:
    """Query R2 manifest first (fast & rate-limit free), falling back to GitHub Releases API."""
    r2_info = _check_r2_manifest(current_version, timeout=min(timeout, 5))
    if r2_info.get("ok") and (r2_info.get("has_update") or prefer_r2_only):
        return r2_info

    gh_info = _check_github_latest(current_version, timeout=timeout)
    if gh_info.get("ok") and (gh_info.get("has_update") or not r2_info.get("ok")):
        return gh_info

    return r2_info if r2_info.get("ok") else gh_info


class StallError(RuntimeError):
    """Raised when active update download stalls or drops below minimum acceptable speed."""


def _source_label(url: str) -> str:
    low = (url or "").lower()
    if "r2.dev" in low or "cloudflare" in low:
        return "Cloudflare R2"
    if "github" in low or "githubusercontent" in low:
        return "GitHub Releases"
    host = urlparse(url).netloc
    return host or "Máy chủ tải"


def _force_close_resp(resp: Any) -> None:
    """Close underlying socket of an active streaming Response so blocked reads wake up immediately."""
    try:
        raw = getattr(resp, "raw", None)
        if raw is not None:
            conn = getattr(raw, "_connection", None)
            sock = getattr(conn, "sock", None) if conn else None
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            raw_fp = getattr(raw, "_fp", None)
            fp_sock = getattr(getattr(getattr(raw_fp, "fp", None), "raw", None), "_sock", None)
            if fp_sock is not None:
                try:
                    fp_sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    fp_sock.close()
                except Exception:
                    pass
        resp.close()
    except Exception:
        pass


def _probe_candidate_sources(candidate_urls: list[str], timeout: float = 4.0) -> list[dict[str, Any]]:
    """Concurrently probe candidate mirrors with HEAD and rank healthy, low-latency sources first."""
    deduped: list[str] = []
    for u in candidate_urls:
        if u and u not in deduped:
            deduped.append(u)
    if not deduped:
        return []

    def _probe_one(idx: int, cand_url: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            resp = requests.head(
                cand_url,
                headers={"User-Agent": f"DriveFlow/{APP_VERSION}"},
                allow_redirects=True,
                timeout=timeout,
            )
            latency = time.monotonic() - started
            head_len = int(resp.headers.get("Content-Length") or 0)
            accepts_range = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
            return {
                "idx": idx,
                "url": cand_url,
                "final_url": resp.url or cand_url,
                "head_len": head_len,
                "accepts_range": accepts_range,
                "ok": bool(resp.ok),
                "status_code": resp.status_code,
                "latency": latency,
                "missing": resp.status_code == 404,
            }
        except Exception as exc:
            maybe_enable_ipv4_fallback(exc)
            return {
                "idx": idx,
                "url": cand_url,
                "final_url": cand_url,
                "head_len": 0,
                "accepts_range": False,
                "ok": False,
                "status_code": 0,
                "latency": 999.0,
                "missing": False,
            }

    results: list[dict[str, Any]] = []
    if len(deduped) == 1:
        results.append(_probe_one(0, deduped[0]))
    else:
        with ThreadPoolExecutor(max_workers=len(deduped)) as pool:
            futs = [pool.submit(_probe_one, idx, u) for idx, u in enumerate(deduped)]
            results = [f.result() for f in futs]

    non_missing = [r for r in results if not r["missing"]]
    ranked_pool = non_missing if non_missing else results

    def _rank_key(item: dict[str, Any]) -> tuple[int, int, float, int]:
        bias = -0.12 if _source_label(item["url"]) == "Cloudflare R2" else 0.0
        return (
            0 if item["ok"] else 1,
            0 if item["accepts_range"] else 1,
            max(0.0, item["latency"] + bias),
            item["idx"],
        )

    ranked_pool.sort(key=_rank_key)
    return ranked_pool


def _start_stall_watchdog(
    abort_event: threading.Event,
    done_event: threading.Event,
    state_lock: threading.Lock,
    state: dict[str, Any],
    resp_lock: threading.Lock,
    active_resps: set[Any],
    stall_reason: list[str],
    on_progress: Optional[Callable[[int, int], None]],
    stall_timeout: float,
    min_speed_bps: float,
    low_speed_grace: float,
) -> threading.Thread:
    """Monitor byte throughput and abort stalled connections immediately."""
    poll_interval = min(0.25, max(0.05, stall_timeout / 8.0))

    def _watch() -> None:
        while not done_event.wait(poll_interval):
            now = time.monotonic()
            with state_lock:
                total = state["total"]
                downloaded = state["downloaded"]
                idle = now - state["last_progress_at"]
                win_dt = now - state["window_start"]
                win_bytes = state["window_bytes"]

                if total > 0 and downloaded >= total:
                    return

                if idle >= stall_timeout:
                    stall_reason[0] = f"Kết nối bị đứng ({idle:.1f}s không nhận thêm dữ liệu)"
                    abort_event.set()
                    break

                if win_dt >= low_speed_grace:
                    avg_bps = win_bytes / win_dt
                    if min_speed_bps > 0 and avg_bps < min_speed_bps:
                        stall_reason[0] = f"Tốc độ tải quá chậm ({avg_bps / 1024:.0f} KB/s)"
                        abort_event.set()
                        break
                    state["window_start"] = now
                    state["window_bytes"] = 0

                if on_progress and idle >= 1.5 and now - state["last_cb"] >= 1.0:
                    state["last_cb"] = now
                    on_progress(downloaded, total)

        if abort_event.is_set():
            with resp_lock:
                targets = list(active_resps)
            for r in targets:
                _force_close_resp(r)

    t = threading.Thread(target=_watch, daemon=True)
    t.start()
    return t


def _download_installer_multistream(
    final_url: str,
    total: int,
    part: Path,
    streams: int = 8,
    on_progress: Optional[Callable[[int, int], None]] = None,
    stall_timeout: float = 8.0,
    min_speed_bps: float = 35 * 1024,
    low_speed_grace: float = 10.0,
) -> bool:
    """Download installer using parallel HTTP Range streams with stall detection. Returns False if Range unsupported."""
    with open(part, "wb") as f:
        f.truncate(total)

    base = total // streams
    ranges = [
        (i * base, (total - 1) if i == streams - 1 else ((i + 1) * base - 1))
        for i in range(streams)
    ]
    prog_lock = threading.Lock()
    resp_lock = threading.Lock()
    active_resps: set[Any] = set()
    now0 = time.monotonic()
    state: dict[str, Any] = {
        "downloaded": 0,
        "total": total,
        "last_cb": 0.0,
        "last_progress_at": now0,
        "window_start": now0,
        "window_bytes": 0,
    }
    range_unsupported = threading.Event()
    abort_event = threading.Event()
    done_event = threading.Event()
    stall_reason = [""]
    read_timeout = min(10.0, max(2.0, stall_timeout + 1.0))

    watchdog = _start_stall_watchdog(
        abort_event=abort_event,
        done_event=done_event,
        state_lock=prog_lock,
        state=state,
        resp_lock=resp_lock,
        active_resps=active_resps,
        stall_reason=stall_reason,
        on_progress=on_progress,
        stall_timeout=stall_timeout,
        min_speed_bps=min_speed_bps,
        low_speed_grace=low_speed_grace,
    )

    def _fetch_segment(seg_start: int, seg_end: int) -> None:
        cur = seg_start
        sess = requests.Session()
        for seg_attempt in range(3):
            if range_unsupported.is_set() or abort_event.is_set():
                return
            resp_obj = None
            try:
                with sess.get(
                    final_url,
                    headers={
                        "User-Agent": f"DriveFlow/{APP_VERSION}",
                        "Range": f"bytes={cur}-{seg_end}",
                    },
                    stream=True,
                    timeout=(7, read_timeout),
                ) as resp:
                    resp_obj = resp
                    with resp_lock:
                        active_resps.add(resp)
                    if resp.status_code == 200:
                        range_unsupported.set()
                        return
                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    resp.raise_for_status()

                    with open(part, "r+b", buffering=256 * 1024) as f:
                        f.seek(cur)
                        for chunk in resp.iter_content(chunk_size=65536):
                            if range_unsupported.is_set() or abort_event.is_set():
                                return
                            if not chunk:
                                continue
                            need = seg_end - cur + 1
                            if need <= 0:
                                break
                            if len(chunk) > need:
                                chunk = chunk[:need]
                            f.write(chunk)
                            cur += len(chunk)
                            with prog_lock:
                                state["downloaded"] += len(chunk)
                                now = time.monotonic()
                                state["last_progress_at"] = now
                                state["window_bytes"] += len(chunk)
                                if on_progress and (
                                    now - state["last_cb"] >= 0.15 or state["downloaded"] >= total
                                ):
                                    state["last_cb"] = now
                                    on_progress(state["downloaded"], total)
                if cur > seg_end or abort_event.is_set() or range_unsupported.is_set():
                    return
                raise RuntimeError("Luồng tải bộ cài bị ngắt sớm.")
            except Exception as exc:
                if range_unsupported.is_set() or abort_event.is_set():
                    return
                maybe_enable_ipv4_fallback(exc)
                if seg_attempt < 2:
                    time.sleep(0.5 * (seg_attempt + 1))
                    continue
                raise
            finally:
                if resp_obj is not None:
                    with resp_lock:
                        active_resps.discard(resp_obj)

    try:
        with ThreadPoolExecutor(max_workers=streams) as pool:
            futs = [pool.submit(_fetch_segment, s, e) for s, e in ranges]
            try:
                for fut in as_completed(futs):
                    fut.result()
            except Exception:
                abort_event.set()
                with resp_lock:
                    targets = list(active_resps)
                for r in targets:
                    _force_close_resp(r)
                raise
    finally:
        done_event.set()
        watchdog.join(timeout=1.5)

    if range_unsupported.is_set():
        return False
    if abort_event.is_set():
        raise StallError(stall_reason[0] or "Nguồn tải bị đứng.")

    if state["downloaded"] != total or part.stat().st_size != total:
        raise RuntimeError(f"Tải bộ cài chưa đầy đủ ({state['downloaded']}/{total} byte).")

    with open(part, "rb") as f:
        if f.read(2) != b"MZ":
            raise RuntimeError("File tải về không phải bộ cài Windows hợp lệ.")
    return True


def _download_installer_singlestream(
    final_url: str,
    head_len: int,
    part: Path,
    on_progress: Optional[Callable[[int, int], None]] = None,
    stall_timeout: float = 8.0,
    min_speed_bps: float = 35 * 1024,
    low_speed_grace: float = 10.0,
) -> tuple[int, int]:
    """Download installer on a single HTTP stream with active stall watchdog."""
    prog_lock = threading.Lock()
    resp_lock = threading.Lock()
    active_resps: set[Any] = set()
    now0 = time.monotonic()
    state: dict[str, Any] = {
        "downloaded": 0,
        "total": head_len,
        "last_cb": 0.0,
        "last_progress_at": now0,
        "window_start": now0,
        "window_bytes": 0,
    }
    abort_event = threading.Event()
    done_event = threading.Event()
    stall_reason = [""]
    read_timeout = min(10.0, max(2.0, stall_timeout + 1.0))

    watchdog = _start_stall_watchdog(
        abort_event=abort_event,
        done_event=done_event,
        state_lock=prog_lock,
        state=state,
        resp_lock=resp_lock,
        active_resps=active_resps,
        stall_reason=stall_reason,
        on_progress=on_progress,
        stall_timeout=stall_timeout,
        min_speed_bps=min_speed_bps,
        low_speed_grace=low_speed_grace,
    )

    first_two = b""
    try:
        with requests.get(
            final_url,
            headers={"User-Agent": f"DriveFlow/{APP_VERSION}"},
            stream=True,
            allow_redirects=True,
            timeout=(7, read_timeout),
        ) as resp:
            with resp_lock:
                active_resps.add(resp)
            try:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or head_len or 0)
                with prog_lock:
                    state["total"] = total

                with open(part, "wb", buffering=512 * 1024) as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if abort_event.is_set():
                            break
                        if not chunk:
                            continue
                        if len(first_two) < 2:
                            first_two += chunk[: 2 - len(first_two)]
                        f.write(chunk)
                        with prog_lock:
                            state["downloaded"] += len(chunk)
                            now = time.monotonic()
                            state["last_progress_at"] = now
                            state["window_bytes"] += len(chunk)
                            if on_progress and (
                                now - state["last_cb"] >= 0.15
                                or (total and state["downloaded"] >= total)
                            ):
                                state["last_cb"] = now
                                on_progress(state["downloaded"], total)
            finally:
                with resp_lock:
                    active_resps.discard(resp)
    except Exception:
        if abort_event.is_set():
            raise StallError(stall_reason[0] or "Nguồn tải bị đứng.")
        raise
    finally:
        done_event.set()
        watchdog.join(timeout=1.5)

    if abort_event.is_set():
        raise StallError(stall_reason[0] or "Nguồn tải bị đứng.")

    downloaded = state["downloaded"]
    total = state["total"]
    if first_two != b"MZ":
        raise RuntimeError("File tải về không phải bộ cài Windows hợp lệ.")
    if total > 0 and downloaded != total:
        raise RuntimeError(f"Tải bộ cài chưa đầy đủ ({downloaded}/{total} byte).")
    return downloaded, total or downloaded


def get_update_dir() -> Path:
    return Path(tempfile.gettempdir()) / "DriveFlow-Update"


def cleanup_old_installers(
    keep_path: Optional[Path] = None,
    update_dir: Optional[Path] = None,
) -> int:
    """Remove leftover DriveFlow installer files (.exe/.dmg/.part/.tmp) except optional keep_path."""
    target_dir = update_dir or get_update_dir()
    if not target_dir.exists() or not target_dir.is_dir():
        return 0
    keep_resolved: Optional[Path] = None
    if keep_path is not None:
        try:
            keep_resolved = keep_path.resolve()
        except Exception:
            keep_resolved = keep_path

    removed = 0
    for entry in target_dir.iterdir():
        if not entry.is_file():
            continue
        low = entry.name.lower()
        if not (low.endswith((".exe", ".dmg", ".part", ".tmp")) or low.startswith("driveflow-setup")):
            continue
        if keep_resolved is not None:
            try:
                if entry.resolve() == keep_resolved:
                    continue
            except Exception:
                if entry == keep_path:
                    continue
        try:
            entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed


def download_installer(
    url: str,
    version: str = "",
    on_progress: Optional[Callable[[int, int], None]] = None,
    streams: int = 8,
    fallback_url: str = "",
    on_status: Optional[Callable[[str], None]] = None,
    stall_timeout: float = 8.0,
    min_speed_bps: float = 35 * 1024,
    low_speed_grace: float = 10.0,
) -> Path:
    """Download the Windows Inno Setup installer, ranking fastest mirror and auto-switching on stall."""
    update_dir = get_update_dir()
    update_dir.mkdir(parents=True, exist_ok=True)
    safe_ver = re.sub(r"[^0-9A-Za-z._-]", "", version or "latest") or "latest"
    dest = update_dir / f"DriveFlow-Setup-{safe_ver}.exe"
    part = dest.with_suffix(".exe.part")
    cleanup_old_installers(keep_path=dest, update_dir=update_dir)

    candidate_urls = [u for u in (url, fallback_url) if u]
    if on_status and len(candidate_urls) > 1:
        on_status("Đang kiểm tra nguồn tải nhanh nhất...")
    ranked_sources = _probe_candidate_sources(candidate_urls)
    last_exc: Optional[Exception] = None

    rounds = 2 if len(ranked_sources) > 1 else 1
    for round_idx in range(rounds):
        for idx, probe in enumerate(ranked_sources):
            cand_url = probe["url"]
            final_url = probe["final_url"] or cand_url
            head_len = probe["head_len"]
            accepts_range = probe["accepts_range"]
            src_name = _source_label(cand_url)
            has_next = (idx < len(ranked_sources) - 1) or (round_idx < rounds - 1)

            max_attempts = 1 if len(ranked_sources) > 1 else 3
            for attempt in range(max_attempts):
                if on_status:
                    on_status(f"Đang tải từ {src_name}...")
                try:
                    if streams >= 2 and accepts_range and head_len >= 2 * 1024 * 1024:
                        if _download_installer_multistream(
                            final_url,
                            head_len,
                            part,
                            streams=streams,
                            on_progress=on_progress,
                            stall_timeout=stall_timeout,
                            min_speed_bps=min_speed_bps,
                            low_speed_grace=low_speed_grace,
                        ):
                            os.replace(part, dest)
                            cleanup_old_installers(keep_path=dest, update_dir=update_dir)
                            if on_progress:
                                on_progress(head_len, head_len)
                            return dest
                        part.unlink(missing_ok=True)

                    downloaded, final_total = _download_installer_singlestream(
                        final_url,
                        head_len,
                        part,
                        on_progress=on_progress,
                        stall_timeout=stall_timeout,
                        min_speed_bps=min_speed_bps,
                        low_speed_grace=low_speed_grace,
                    )
                    os.replace(part, dest)
                    cleanup_old_installers(keep_path=dest, update_dir=update_dir)
                    if on_progress:
                        on_progress(downloaded, final_total)
                    return dest
                except Exception as exc:
                    last_exc = exc
                    part.unlink(missing_ok=True)
                    maybe_enable_ipv4_fallback(exc)
                    if isinstance(exc, StallError) and len(ranked_sources) > 1 and has_next:
                        next_probe = (
                            ranked_sources[idx + 1]
                            if idx < len(ranked_sources) - 1
                            else ranked_sources[0]
                        )
                        if on_status:
                            on_status(
                                f"{src_name} bị chững — đang chuyển sang {_source_label(next_probe['url'])}..."
                            )
                        break
                    if "404" in str(exc) and has_next:
                        break
                    if attempt < max_attempts - 1:
                        time.sleep(0.8 * (attempt + 1))
                        continue

    assert last_exc is not None
    raise RuntimeError(format_network_error_vi(last_exc)) from last_exc


def build_installer_command(installer_path: Path, autostart_enabled: bool = True) -> list[str]:
    """Build Inno Setup silent-upgrade command line preserving desktop shortcut and autostart choice."""
    tasks_arg = (
        "/MERGETASKS=desktopicon,autostart"
        if autostart_enabled
        else "/MERGETASKS=desktopicon,!autostart"
    )
    return [
        str(installer_path),
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        tasks_arg,
    ]


def launch_windows_installer(installer_path: Path, autostart_enabled: bool = True) -> None:
    """Spawn the downloaded Inno Setup installer detached so it survives DriveFlow exiting."""
    cmd = build_installer_command(installer_path, autostart_enabled=autostart_enabled)
    flags = 0
    if platform.system() == "Windows":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    subprocess.Popen(cmd, creationflags=flags, close_fds=True)
