"""DriveFlow — Cross-platform (Windows & macOS) Google Drive Downloader."""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, Optional

import pyperclip
try:
    import pystray
except Exception:
    pystray = None  # type: ignore[assignment]
import webview
from PIL import Image
from webview.dom import DOMEventHandler

from core.autostart import is_autostart_enabled, set_autostart
from core.cleaner import DriveCleaner, analyze_drive_items
from core.config import (
    APP_NAME,
    APP_VERSION,
    coerce_user_settings,
    get_config_dir,
    load_settings,
    save_settings,
)
from core.downloader import DownloadManager
from core.drive_auth import DriveAuthManager
from core.drive_parser import parse_links, parse_single_link
from core.editor_handoff import EditorHandoffManager
from core.gallery_bridge import GalleryBridgeMixin, open_file_dialog, open_single_file_dialog
from core.notifier import notify_desktop, trigger_power_action
from core.pixel_cache import PixelCacheServer
from core.transfer import CrossAccountTransferManager
from core.uploader import VIRTUAL_ROOTS, DriveExplorer, UploadManager


def get_resource_base() -> Path:
    """Resolve resource base path both in dev and inside PyInstaller bundle."""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


class AppBridge(GalleryBridgeMixin):
    """JavaScript <-> Python API bridge exposed to pywebview (internal attrs prefixed with _)."""

    def __init__(
        self,
        clipboard_copy: Optional[Callable[[str], None]] = None,
        clipboard_paste: Optional[Callable[[], str]] = None,
    ) -> None:
        self._project_root = get_resource_base()
        self._settings = load_settings()
        self._auth = DriveAuthManager(project_root=self._project_root)
        self._window: webview.Window | None = None
        self._tray: Any = None
        self._instance_sock: socket.socket | None = None
        self._force_quit = False
        self._save_timer: threading.Timer | None = None
        self._save_lock = threading.Lock()
        if getattr(sys, "frozen", False) and platform.system() == "Windows":
            self._settings["auto_start_minimized"] = is_autostart_enabled()
        self._manager = DownloadManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
            get_api_key=lambda: self._settings.get("api_key", ""),
            max_speed_mbps=float(self._settings.get("max_speed_mbps", 0) or 0),
            custom_workers=int(self._settings.get("custom_workers", 6) or 6),
            reserve_bandwidth_pct=int(self._settings.get("reserve_bandwidth_pct", 20) or 20),
        )
        self._explorer = DriveExplorer(auth=self._auth)
        self._cleaner = DriveCleaner(auth=self._auth, on_event=self._emit_to_ui)
        self._uploader = UploadManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
            max_speed_mbps=float(self._settings.get("max_speed_mbps", 0) or 0),
        )
        self._transfer = CrossAccountTransferManager(
            auth=self._auth,
            on_event=self._emit_to_ui,
        )
        self._current_exp_folder_id = "root"
        self._current_exp_folder_name = "My Drive"
        self._os_drop_target: dict[str, str] = {}
        self._clipboard_copy: Callable[[str], None] = clipboard_copy or pyperclip.copy
        self._clipboard_paste: Callable[[], str] = clipboard_paste or pyperclip.paste
        self._ignored_clipboard_text: Optional[str] = None
        self._clipboard_lock = threading.Lock()
        self._shutdown_done = False
        self._auto_copy_share_next: bool = bool(self._settings.get("auto_copy_share_link", True))
        self._undo_trash_stash: dict[tuple[str, str], dict[str, Any]] = {}
        self._undo_trash_descendants: dict[tuple[str, str], list[str]] = {}
        self._undo_trash_lock = threading.Lock()
        self._account_root_ids: dict[str, str] = {}
        self._pixel_cache = PixelCacheServer(
            max_mb=int(self._settings.get("pixel_cache_max_mb", 150) or 150),
            auth=self._auth,
        )
        self._single_pane_load_lock = threading.Lock()
        self._single_pane_load_seq = 0
        self._single_pane_cancel_event: Optional[threading.Event] = None
        self._editor_handoff = EditorHandoffManager(
            auth=self._auth,
            settings=self._settings,
            on_event=self._emit_to_ui,
        )

    def _set_window(self, window: webview.Window) -> None:
        self._window = window

    def _set_tray(self, tray: Any) -> None:
        self._tray = tray

    def _set_instance_socket(self, sock: socket.socket) -> None:
        self._instance_sock = sock

    def _close_instance_socket(self) -> None:
        sock = self._instance_sock
        if sock is not None:
            owned_port: Optional[int] = None
            try:
                owned_port = int(sock.getsockname()[1])
            except Exception:
                owned_port = None
            try:
                sock.close()
            except Exception:
                pass
            self._instance_sock = None
            if owned_port is not None:
                port_file = get_config_dir() / _SINGLE_INSTANCE_FILE
                try:
                    if int(port_file.read_text(encoding="utf-8").strip()) == owned_port:
                        port_file.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass

    def shutdown(self) -> None:
        """Stop active workers/loads/handoffs, flush timers/histories, and release socket."""
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        try:
            self._cancel_single_pane_load()
        except Exception:
            pass
        try:
            self._cleaner.cancel_scan()
        except Exception:
            pass
        try:
            self._editor_handoff.cancel()
        except Exception:
            pass
        for mgr, active_statuses in (
            (self._manager, ("queued", "scanning", "downloading")),
            (self._uploader, ("queued", "preparing", "uploading")),
            (self._transfer, ("queued", "preparing", "running")),
        ):
            try:
                for job in mgr.get_all_jobs():
                    if isinstance(job, dict) and job.get("status") in active_statuses and job.get("job_id"):
                        mgr.pause_job(str(job["job_id"]))
            except Exception:
                pass
        try:
            with self._save_lock:
                pending_timer = self._save_timer
                self._save_timer = None
                snapshot = dict(self._settings)
            if pending_timer is not None:
                pending_timer.cancel()
                save_settings(snapshot)
        except Exception:
            pass
        try:
            self._pixel_cache.shutdown()
        except Exception:
            pass
        for mgr in (self._manager, self._uploader, self._transfer):
            try:
                mgr.flush_history()
            except Exception:
                pass
        self._close_instance_socket()

    def _copy_clipboard_ignored(self, text: str) -> None:
        # Store ignored text before writing so the 1.5s watcher never self-captures it.
        with self._clipboard_lock:
            prev = self._ignored_clipboard_text
            self._ignored_clipboard_text = text
            try:
                self._clipboard_copy(text)
            except Exception:
                self._ignored_clipboard_text = prev
                raise

    def _emit_to_ui(self, event_type: str, payload: Any) -> None:
        if event_type == "queue_idle" and payload.get("status") == "done":
            power_mode = self._settings.get("auto_shutdown_mode", "off")
            if power_mode in ("sleep", "shutdown"):
                trigger_power_action(power_mode)
                # Reset to off after triggering once
                with self._save_lock:
                    self._settings["auto_shutdown_mode"] = "off"
                    snapshot = dict(self._settings)
                save_settings(snapshot)

        if event_type == "upload_auto_shared" and isinstance(payload, dict) and payload.get("ok") and payload.get("text"):
            try:
                self._copy_clipboard_ignored(str(payload["text"]))
            except Exception:
                pass
            if self._settings.get("notify_on_done", True):
                count = int(payload.get("count") or 1)
                msg = (
                    f"Đã copy link chia sẻ ({count} mục) vào Clipboard."
                    if count > 1
                    else f"Đã copy link chia sẻ '{payload.get('title') or ''}' vào Clipboard."
                )
                notify_desktop("PhotoDrive — Đã copy Client Share Link", msg)

        if not self._window:
            return
        try:
            js_payload = json.dumps(payload, ensure_ascii=False)
            self._window.evaluate_js(f"window.onBackendEvent({json.dumps(event_type)}, {js_payload})")
        except Exception:
            pass

    def _auth_payload(self) -> dict[str, Any]:
        info: dict[str, Any] = dict(self._auth.get_account_info())
        info["has_credentials"] = self._auth.has_client_secret()
        info["accounts"] = self._auth.list_accounts()
        return info

    def resume_interrupted_jobs(self) -> dict[str, int]:
        """Auto-resume download and upload jobs interrupted by unexpected shutdown or power loss."""
        if not self._settings.get("auto_resume_on_startup", True):
            return {"resumed_downloads": 0, "resumed_uploads": 0}
        resumed_dl = 0
        for jid in self._manager.get_interrupted_job_ids():
            if self._manager.resume_job(jid):
                resumed_dl += 1
        resumed_up = 0
        if self._auth.is_connected():
            for jid in self._uploader.get_interrupted_job_ids():
                if self._uploader.resume_job(jid):
                    resumed_up += 1
        return {"resumed_downloads": resumed_dl, "resumed_uploads": resumed_up}

    def get_initial_state(self) -> dict[str, Any]:
        guide_file = self._project_root / "assets" / "huong_dan_dang_nhap.png"
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "settings": self._settings,
            "auth": self._auth_payload(),
            "jobs": self._manager.get_all_jobs(),
            "upload_jobs": self._uploader.get_all_jobs(),
            "transfer_jobs": self._transfer.get_all_jobs(),
            "logs": self._manager.get_recent_logs(),
            "login_guide_url": guide_file.as_uri() if guide_file.exists() else "",
            "gallery_proxy": self._pixel_cache.proxy_info(),
        }

    def read_clipboard(self, for_watcher: bool = False) -> str:
        try:
            text = self._clipboard_paste() or ""
        except Exception:
            return ""
        if for_watcher:
            with self._clipboard_lock:
                if self._ignored_clipboard_text is not None:
                    if text == self._ignored_clipboard_text:
                        return ""
                    self._ignored_clipboard_text = None
        return text

    def gallery_set_auto_share_opt_out(self, enabled: bool) -> dict[str, Any]:
        self._auto_copy_share_next = bool(enabled)
        return {"ok": True, "auto_copy_share_link": self._auto_copy_share_next}

    def _push_recent_dir(self, path: str) -> list[str]:
        recents = [p for p in (self._settings.get("recent_dirs") or []) if p != path]
        recents.insert(0, path)
        self._settings["recent_dirs"] = recents[:6]
        return self._settings["recent_dirs"]

    def choose_download_dir(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        chosen = open_single_file_dialog(
            self._window, "folder", directory=self._settings.get("download_dir", "")
        )
        if chosen:
            with self._save_lock:
                self._settings["download_dir"] = chosen
                recents = list(self._push_recent_dir(chosen))
                snapshot = dict(self._settings)
            save_settings(snapshot)
            return {"ok": True, "path": chosen, "recent_dirs": recents}
        return {"ok": False}

    def select_recent_dir(self, path: str) -> dict[str, Any]:
        if not path:
            return {"ok": False}
        with self._save_lock:
            self._settings["download_dir"] = path
            recents = list(self._push_recent_dir(path))
            snapshot = dict(self._settings)
        save_settings(snapshot)
        return {"ok": True, "path": path, "recent_dirs": recents}

    def set_speed_mode(self, mode: str) -> None:
        if mode in ("auto", "standard", "fast", "max", "custom"):
            with self._save_lock:
                self._settings["speed_mode"] = mode
                custom_w = int(self._settings.get("custom_workers", 6) or 6)
                reserve_pct = int(
                    self._settings.get("reserve_bandwidth_pct", 20)
                    if self._settings.get("reserve_bandwidth_pct") is not None
                    else 20
                )
                snapshot = dict(self._settings)
            save_settings(snapshot)
            self._manager.set_tuning(custom_w, reserve_pct, speed_mode=mode)

    def set_auto_shutdown(self, mode: str) -> None:
        if mode in ("off", "sleep", "shutdown"):
            with self._save_lock:
                self._settings["auto_shutdown_mode"] = mode
                snapshot = dict(self._settings)
            save_settings(snapshot)

    def hide_to_tray(self) -> None:
        self._save_window_geometry()
        if self._window:
            if platform.system() == "Darwin":
                self._window.minimize()
            else:
                self._window.hide()

    def _flush_scheduled_save(self) -> None:
        with self._save_lock:
            self._save_timer = None
            snapshot = dict(self._settings)
        save_settings(snapshot)

    def _schedule_save_settings(self) -> None:
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(0.4, self._flush_scheduled_save)
            self._save_timer.daemon = True
            self._save_timer.start()

    def _save_window_geometry(self) -> None:
        if not self._window:
            return
        try:
            w = int(self._window.width)
            h = int(self._window.height)
            x = int(self._window.x)
            y = int(self._window.y)
            if w >= 600 and h >= 450:
                with self._save_lock:
                    self._settings["window_width"] = w
                    self._settings["window_height"] = h
                    if x > -2000 and y > -2000:
                        self._settings["window_x"] = x
                        self._settings["window_y"] = y
                    snapshot = dict(self._settings)
                save_settings(snapshot)
        except Exception:
            pass

    def save_ui_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "active_tab",
            "exp_view_mode",
            "exp_sort_by",
            "exp_sort_dir",
            "logs_expanded",
            "upload_panel_height",
            "exp_last_stack",
            "exp_last_account",
            "exp_view_layout",
            "exp_dual_left_account",
            "exp_dual_right_account",
            "exp_dual_view_mode",
            "gallery_mode",
            "gallery_thumb_size",
            "gallery_fit_mode",
            "gallery_media_filter",
            "lb_slideshow_sec",
        }
        snapshot: Optional[dict[str, Any]] = None
        with self._save_lock:
            changed = False
            for k, v in (patch or {}).items():
                if k not in allowed:
                    continue
                if k == "gallery_mode":
                    v = bool(v)
                elif k == "gallery_thumb_size":
                    try:
                        v = max(140, min(320, int(v)))
                    except (TypeError, ValueError):
                        v = 200
                elif k == "gallery_fit_mode":
                    v = v if v in ("contain", "cover") else "contain"
                elif k == "gallery_media_filter":
                    v = v if v in ("all", "photos", "raw", "video") else "all"
                elif k == "lb_slideshow_sec":
                    try:
                        sec = int(v)
                    except (TypeError, ValueError):
                        sec = 3
                    v = sec if sec in (2, 3, 5, 10) else 3
                self._settings[k] = v
                changed = True
            if changed:
                snapshot = dict(self._settings)
        if snapshot is not None:
            save_settings(snapshot)
        return {"ok": True}

    def save_user_settings(self, new_settings: dict[str, Any]) -> dict[str, Any]:
        cleaned = coerce_user_settings(new_settings or {})
        lock = getattr(self, "_save_lock", None) or nullcontext()
        if "edit_cache_dir" in cleaned or "download_dir" in cleaned:
            with lock:
                eff_edit = str(cleaned.get("edit_cache_dir", self._settings.get("edit_cache_dir", "")) or "").strip()
                eff_dl = str(cleaned.get("download_dir", self._settings.get("download_dir", "")) or "").strip()
            if eff_edit:
                from core.editor_handoff import validate_edit_cache_dir

                ok, err = validate_edit_cache_dir(eff_edit, eff_dl)
                if not ok:
                    return {"ok": False, "error": err}
        with lock:
            prev = dict(self._settings)
            auto_share_changed = (
                "auto_copy_share_link" in cleaned
                and bool(prev.get("auto_copy_share_link", True)) != cleaned["auto_copy_share_link"]
            )
            autostart_changed = (
                "auto_start_minimized" in cleaned
                and bool(prev.get("auto_start_minimized", False)) != cleaned["auto_start_minimized"]
            )
            speed_changed = "max_speed_mbps" in cleaned and prev.get("max_speed_mbps") != cleaned["max_speed_mbps"]
            upload_workers_changed = (
                "upload_workers" in cleaned and prev.get("upload_workers") != cleaned["upload_workers"]
            )
            tuning_changed = any(
                k in cleaned and prev.get(k) != cleaned[k]
                for k in ("custom_workers", "reserve_bandwidth_pct", "speed_mode")
            )
            pixel_cache_changed = (
                "pixel_cache_max_mb" in cleaned and prev.get("pixel_cache_max_mb") != cleaned["pixel_cache_max_mb"]
            )
            self._settings.update(cleaned)
            if auto_share_changed:
                self._auto_copy_share_next = cleaned["auto_copy_share_link"]
            snapshot = dict(self._settings)
        save_settings(snapshot)
        if speed_changed:
            max_mbps = float(snapshot.get("max_speed_mbps", 0) or 0)
            self._manager.set_speed_limit_mbps(max_mbps)
            self._uploader.set_speed_limit_mbps(max_mbps)
        if upload_workers_changed:
            self._uploader.set_upload_workers(int(snapshot.get("upload_workers", 4) or 4))
        if tuning_changed:
            reserve_raw = snapshot.get("reserve_bandwidth_pct", 20)
            self._manager.set_tuning(
                int(snapshot.get("custom_workers", 6) or 6),
                int(reserve_raw if reserve_raw is not None else 20),
                speed_mode=snapshot.get("speed_mode", "auto"),
            )
        if autostart_changed:
            set_autostart(bool(snapshot.get("auto_start_minimized", False)))
        if pixel_cache_changed:
            self._pixel_cache.store.set_max_mb(snapshot["pixel_cache_max_mb"])
        return {"ok": True}

    def export_logs(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        dest = open_single_file_dialog(
            self._window,
            "save",
            save_filename="driveflow_log.txt",
            file_types=("Text files (*.txt)",),
        )
        if dest:
            self._manager.export_logs(dest)
            return {"ok": True, "path": dest}
        return {"ok": False}

    def clear_logs(self) -> dict[str, Any]:
        self._manager.clear_logs()
        return {"ok": True}

    def set_os_drop_target(
        self, account_email: str = "", folder_id: str = "", folder_name: str = "", layout: str = "single"
    ) -> dict[str, Any]:
        self._os_drop_target = {
            "account_email": account_email or "",
            "folder_id": folder_id or "",
            "folder_name": folder_name or "",
            "layout": layout or "single",
        }
        return {"ok": True}

    def add_links(self, raw_text: str, account_email: str = "") -> dict[str, Any]:
        targets = parse_links(raw_text)
        if not targets:
            return {"ok": False, "error": "Không tìm thấy link Google Drive hợp lệ."}
        dest = self._settings.get("download_dir") or ""
        if not dest:
            return {"ok": False, "error": "Vui lòng chọn thư mục lưu trước khi tải."}
        self._manager.enqueue(
            targets=targets,
            dest_root=dest,
            speed_mode=self._settings.get("speed_mode", "auto"),
            duplicate_mode=self._settings.get("duplicate_mode", "rename"),
            export_google_docs=bool(self._settings.get("export_google_docs", True)),
            verify_md5=bool(self._settings.get("verify_md5", True)),
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
            account_email=account_email or "",
        )
        return {"ok": True, "count": len(targets)}

    def preview_link(self, raw_text: str, account_email: str = "") -> dict[str, Any]:
        targets = parse_links(raw_text)
        if not targets:
            return {"ok": False, "error": "Không tìm thấy link Google Drive hợp lệ."}
        resolved_email = self._resolve_account_email(account_email)
        dest = self._settings.get("download_dir") or ""
        export_docs = bool(self._settings.get("export_google_docs", True))
        try:
            scans = [
                self._manager.scan_preview(
                    t,
                    dest_root=dest,
                    export_google_docs=export_docs,
                    account_email=resolved_email,
                )
                for t in targets
            ]
            if len(scans) == 1:
                p = scans[0]
                p["raw_text"] = raw_text
                p["dest_root"] = dest
                p["sources"] = [
                    {
                        "title": p.get("title", ""),
                        "url": p.get("url", ""),
                        "total_files": p.get("total_files", 0),
                        "total_folders": p.get("total_folders", 0),
                        "total_bytes": p.get("total_bytes", 0),
                    }
                ]
                return {"ok": True, "preview": p}

            merged_ext: dict[str, int] = {}
            merged_ext_bytes: dict[str, int] = {}
            merged_files: list[dict[str, Any]] = []
            sources = []
            total_files = 0
            total_folders = 0
            total_bytes = 0
            for s in scans:
                srcs_title = s.get("title", "")
                sources.append(
                    {
                        "title": srcs_title,
                        "url": s.get("url", ""),
                        "total_files": s.get("total_files", 0),
                        "total_folders": s.get("total_folders", 0),
                        "total_bytes": s.get("total_bytes", 0),
                    }
                )
                total_files += int(s.get("total_files", 0))
                total_folders += int(s.get("total_folders", 0))
                total_bytes += int(s.get("total_bytes", 0))
                for ext, cnt in (s.get("extensions") or {}).items():
                    merged_ext[ext] = merged_ext.get(ext, 0) + cnt
                for ext, b in (s.get("ext_bytes") or {}).items():
                    merged_ext_bytes[ext] = merged_ext_bytes.get(ext, 0) + b
                for f in s.get("files") or []:
                    merged_files.append(
                        {**f, "rel": f"{srcs_title}/{f.get('rel', f.get('name', ''))}"}
                    )

            return {
                "ok": True,
                "preview": {
                    "title": f"{len(scans)} link Google Drive",
                    "url": raw_text,
                    "raw_text": raw_text,
                    "dest_root": dest,
                    "sources": sources,
                    "total_files": total_files,
                    "total_folders": total_folders,
                    "total_bytes": total_bytes,
                    "extensions": merged_ext,
                    "ext_bytes": merged_ext_bytes,
                    "files": merged_files,
                },
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def enqueue_filtered(
        self, url: str, selected_ids: list[str] | None = None, account_email: str = ""
    ) -> dict[str, Any]:
        targets = parse_links(url)
        if not targets:
            single = parse_single_link(url)
            targets = [single] if single else []
        if not targets:
            return {"ok": False, "error": "Link không hợp lệ."}
        dest = self._settings.get("download_dir") or ""
        if not dest:
            return {"ok": False, "error": "Vui lòng chọn thư mục lưu trước khi tải."}
        resolved_email = self._resolve_account_email(account_email)
        self._manager.enqueue(
            targets=targets,
            dest_root=dest,
            speed_mode=self._settings.get("speed_mode", "auto"),
            duplicate_mode=self._settings.get("duplicate_mode", "rename"),
            export_google_docs=bool(self._settings.get("export_google_docs", True)),
            verify_md5=bool(self._settings.get("verify_md5", True)),
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
            selected_ids=set(selected_ids) if selected_ids is not None else None,
            account_email=resolved_email,
        )
        return {"ok": True, "count": len(targets)}

    def get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._manager.get_job_files(job_id)

    def pause_job(self, job_id: str) -> bool:
        return self._manager.pause_job(job_id)

    def resume_job(self, job_id: str) -> bool:
        return self._manager.resume_job(job_id)

    def prioritize_job(self, job_id: str, preempt: bool = False) -> bool:
        return self._manager.prioritize_job(job_id, preempt=bool(preempt))

    def retry_failed(self, job_id: str) -> bool:
        return self._manager.retry_failed(job_id)

    def cancel_job(self, job_id: str) -> bool:
        return self._manager.cancel_job(job_id)

    def remove_job(self, job_id: str) -> None:
        self._manager.remove_job(job_id)

    def clear_completed(self) -> None:
        self._manager.clear_completed()

    def open_folder(self, path: str = "") -> None:
        raw = (path or "").strip() or (self._settings.get("download_dir") or "")
        if not raw:
            return
        target = Path(raw)
        if target.is_file():
            target = target.parent
        while not target.exists() and target.parent != target:
            target = target.parent
        if not target.exists():
            return
        system = platform.system()
        if system == "Windows":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif system == "Darwin":
            try:
                subprocess.run(
                    ["open", "--", str(target)],
                    shell=False,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
        else:
            try:
                subprocess.run(
                    ["xdg-open", str(target)],
                    shell=False,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass

    def import_credentials(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        chosen = open_single_file_dialog(
            self._window, "open", file_types=("JSON files (*.json)",)
        )
        if chosen:
            self._auth.import_credentials_file(chosen)
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        return {"ok": False}

    def _reset_account_context(self) -> None:
        """Cancel account-scoped loads/handoffs and reset current folder and OS drop target."""
        self._cancel_single_pane_load()
        try:
            self._cleaner.cancel_scan()
        except Exception:
            pass
        try:
            self._editor_handoff.cancel()
        except Exception:
            pass
        self._current_exp_folder_id = "root"
        self._current_exp_folder_name = "My Drive"
        self._os_drop_target = {}

    def connect_oauth(self) -> dict[str, Any]:
        try:
            self._auth.connect_oauth()
            self._reset_account_context()
            self._cleaner.switch_account(self._auth.get_active_email())
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            self._cleaner.clear_cache()
            self._cleaner.start_scan()
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def disconnect_oauth(self) -> dict[str, Any]:
        return self.remove_google_account("")

    def list_google_accounts(self) -> dict[str, Any]:
        return {"ok": True, "accounts": self._auth.list_accounts(), "active_email": self._auth.get_active_email()}

    def add_google_account(self) -> dict[str, Any]:
        return self.connect_oauth()

    def _cancel_single_pane_load(self) -> None:
        with self._single_pane_load_lock:
            self._single_pane_load_seq += 1
            if self._single_pane_cancel_event is not None:
                self._single_pane_cancel_event.set()
        self._pixel_cache.cancel_pending()

    def switch_google_account(self, email: str) -> dict[str, Any]:
        try:
            self._auth.switch_account(email)
            self._reset_account_context()
            self._cleaner.switch_account(self._auth.get_active_email())
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def remove_google_account(self, email: str = "") -> dict[str, Any]:
        try:
            raw_email = (email or "").strip()
            active_before = self._active_email_norm()
            target_email = raw_email.lower() or active_before
            was_active = not raw_email or target_email == active_before
            self._auth.remove_account(email)
            if was_active:
                self._reset_account_context()
            self._clear_undo_stash_for_account(target_email)
            new_active = self._auth.get_active_email()
            if was_active:
                self._cleaner.switch_account(new_active)
            if target_email:
                self._account_root_ids.pop(target_email, None)
                self._pixel_cache.purge_account(target_email)
                try:
                    from core.cleaner import _get_cache_path_lock

                    cache_file = self._cleaner._resolve_account_cache_path(target_email, allow_migrate=False)
                    with _get_cache_path_lock(cache_file):
                        if (
                            cache_file.exists()
                            and not cache_file.is_symlink()
                            and self._cleaner._read_cache_owner_unlocked(cache_file) == target_email
                        ):
                            cache_file.unlink(missing_ok=True)
                except Exception:
                    pass
            payload = self._auth_payload()
            self._emit_to_ui("auth", payload)
            return {"ok": True, "auth": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # --- Drive Explorer & Upload API ---
    def explorer_quota(self, account_email: str = "") -> dict[str, Any]:
        try:
            return {"ok": True, "info": self._explorer.get_storage_info(account_email=account_email)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_tree_children(self, folder_id: str = "root", account_email: str = "") -> dict[str, Any]:
        try:
            return {
                "ok": True,
                "folders": self._explorer.list_subfolders(folder_id or "root", account_email=account_email),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_list(
        self,
        folder_id: str = "root",
        search_query: str = "",
        account_email: str = "",
        load_seq: int = 0,
        stream_pages: bool = False,
    ) -> dict[str, Any]:
        try:
            target = parse_single_link(folder_id) if "drive.google.com" in folder_id else None
            fid = target.item_id if target else (folder_id or "root")
            raw_acct = (account_email or "").strip()
            resolved_email = self._resolve_account_email(raw_acct)
            is_active_account = not resolved_email or resolved_email == self._active_email_norm()

            if stream_pages and int(load_seq or 0) > 0:
                seq = int(load_seq)
                with self._single_pane_load_lock:
                    if seq < self._single_pane_load_seq:
                        return {"ok": False, "cancelled": True, "load_seq": seq, "error": "superseded"}
                    self._single_pane_load_seq = seq
                    if self._single_pane_cancel_event is not None:
                        self._single_pane_cancel_event.set()
                    cancel_ev = threading.Event()
                    self._single_pane_cancel_event = cancel_ev
                self._pixel_cache.cancel_pending()

                def _on_page(page_items: list[dict[str, Any]], page_index: int, done: bool) -> None:
                    if cancel_ev.is_set() or seq != self._single_pane_load_seq:
                        return
                    self._pixel_cache.register_items(page_items, account_email=resolved_email)
                    self._emit_to_ui(
                        "explorer_list_page",
                        {
                            "load_seq": seq,
                            "folder_id": fid,
                            "account_email": resolved_email,
                            "page_index": page_index,
                            "items": page_items,
                            "done": done,
                        },
                    )

                data = self._explorer.list_folder(
                    fid,
                    search_query,
                    account_email=resolved_email,
                    on_page=_on_page,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set() or data.get("cancelled") or seq != self._single_pane_load_seq:
                    return {"ok": False, "cancelled": True, "load_seq": seq}
                if is_active_account:
                    self._current_exp_folder_id = data["folder_id"]
                    self._current_exp_folder_name = data["folder_name"]
                return {"ok": True, "data": data, "load_seq": seq, "streamed": True}

            if not raw_acct:
                self._pixel_cache.cancel_pending()
            data = self._explorer.list_folder(fid, search_query, account_email=resolved_email)
            self._pixel_cache.register_items(data.get("items", []), account_email=resolved_email)
            if is_active_account:
                self._current_exp_folder_id = data["folder_id"]
                self._current_exp_folder_name = data["folder_name"]
            return {"ok": True, "data": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_fetch_thumbnails(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        try:
            clean_ids = [str(fid).strip() for fid in (file_ids or []) if str(fid or "").strip()]
            if not clean_ids:
                return {"ok": True, "items": []}
            svc = self._explorer._require_service(account_email)
            refreshed: list[dict[str, Any]] = []
            seen: set[str] = set()
            for fid in clean_ids:
                if fid in seen:
                    continue
                seen.add(fid)
                try:
                    meta = (
                        svc.files()
                        .get(
                            fileId=fid,
                            fields="id,thumbnailLink,hasThumbnail,thumbnailVersion,modifiedTime",
                            supportsAllDrives=True,
                        )
                        .execute()
                    )
                except Exception:
                    continue
                mod_raw = meta.get("modifiedTime") or ""
                refreshed.append(
                    {
                        "id": meta.get("id") or fid,
                        "thumbnailLink": meta.get("thumbnailLink") or "",
                        "hasThumbnail": bool(meta.get("hasThumbnail", False)),
                        "thumbnailVersion": meta.get("thumbnailVersion") or "",
                        "modifiedTime": mod_raw[:16].replace("T", " "),
                        "modifiedTimeRaw": mod_raw,
                    }
                )
            if refreshed:
                self._pixel_cache.register_items(refreshed, account_email=account_email)
            return {"ok": True, "items": refreshed}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_search_cached(self, query: str = "", account_email: str = "") -> dict[str, Any]:
        try:
            resolved_email = self._resolve_account_email(account_email)
            self._cancel_single_pane_load()
            res = self._cleaner.search_cached_items(query, account_email=resolved_email)
            self._pixel_cache.register_items(res.get("items", []), account_email=resolved_email)
            return {"ok": True, "data": res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_upload_paths(
        self,
        paths: list[str],
        folder_id: str = "",
        folder_name: str = "",
        account_email: str = "",
        auto_copy_share_link: Optional[bool] = None,
    ) -> dict[str, Any]:
        target_id = folder_id or self._current_exp_folder_id or "root"
        if target_id in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng mở một thư mục cụ thể (Drive của tôi / Shared Drive) trước khi tải lên."}
        valid = [p for p in (paths or []) if p and Path(p).exists()]
        if not valid:
            return {"ok": False, "error": "Không tìm thấy file hoặc thư mục hợp lệ để tải lên."}

        target_name = folder_name or self._current_exp_folder_name or "My Drive"
        mode = str(self._settings.get("upload_conflict_mode", "ask") or "ask")
        workers = int(self._settings.get("upload_workers", 4) or 4)
        notify = bool(self._settings.get("notify_on_done", True))
        effective_account = account_email or self._auth.get_active_email() or ""
        effective_auto_share = (
            self._auto_copy_share_next if auto_copy_share_link is None else bool(auto_copy_share_link)
        )

        if mode != "ask":
            self._uploader.enqueue(
                local_paths=valid,
                target_folder_id=target_id,
                target_folder_name=target_name,
                upload_workers=workers,
                conflict_mode=mode,
                notify_on_done=notify,
                account_email=effective_account,
                auto_copy_share_link=effective_auto_share,
            )
            return {"ok": True, "count": len(valid)}

        def _check_and_prompt() -> None:
            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": "🔍 Đang kiểm tra trùng tên trên Google Drive..."},
            )
            try:
                res = self._uploader.check_conflicts(valid, target_id, account_email=effective_account)
            finally:
                self._emit_to_ui("explorer_op", {"busy": False})

            if res.get("ok") and int(res.get("conflict_count") or 0) > 0:
                self._emit_to_ui(
                    "upload_conflict_prompt",
                    {
                        "paths": valid,
                        "target_folder_id": target_id,
                        "target_folder_name": target_name,
                        "account_email": effective_account,
                        "auto_copy_share_link": effective_auto_share,
                        **res,
                    },
                )
            else:
                self._uploader.enqueue(
                    local_paths=valid,
                    target_folder_id=target_id,
                    target_folder_name=target_name,
                    upload_workers=workers,
                    conflict_mode="skip_same",
                    notify_on_done=notify,
                    account_email=effective_account,
                    auto_copy_share_link=effective_auto_share,
                )

        threading.Thread(target=_check_and_prompt, daemon=True).start()
        return {"ok": True, "count": len(valid), "checking": True}

    def upload_confirm_conflict(
        self,
        paths: list[str],
        target_folder_id: str,
        target_folder_name: str,
        choice: str,
        remember: bool = False,
        account_email: str = "",
        auto_copy_share_link: Optional[bool] = None,
    ) -> dict[str, Any]:
        valid_choices = ("overwrite", "skip_all", "skip_same", "keep_both")
        chosen = choice if choice in valid_choices else "skip_all"
        valid = [p for p in (paths or []) if p and Path(p).exists()]
        if not valid:
            return {"ok": False, "error": "Không tìm thấy file hoặc thư mục hợp lệ để tải lên."}
        if remember:
            with self._save_lock:
                self._settings["upload_conflict_mode"] = chosen
                snapshot = dict(self._settings)
            save_settings(snapshot)
        effective_account = account_email or self._auth.get_active_email() or ""
        effective_auto_share = (
            self._auto_copy_share_next if auto_copy_share_link is None else bool(auto_copy_share_link)
        )
        self._uploader.enqueue(
            local_paths=valid,
            target_folder_id=target_folder_id or "root",
            target_folder_name=target_folder_name or "My Drive",
            upload_workers=int(self._settings.get("upload_workers", 4) or 4),
            conflict_mode=chosen,
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
            account_email=effective_account,
            auto_copy_share_link=effective_auto_share,
        )
        return {"ok": True, "choice": chosen, "remembered": bool(remember)}

    def explorer_mkdir(self, parent_id: str, name: str, account_email: str = "") -> dict[str, Any]:
        try:
            if not name.strip():
                return {"ok": False, "error": "Tên thư mục không được trống."}
            pid = parent_id or "root"
            resolved_email = self._resolve_account_email(account_email)
            created = self._explorer.create_folder(pid, name.strip(), account_email=resolved_email)
            if resolved_email:
                self._cleaner.sync_cache_add_folder(created, pid, account_email=resolved_email)
            elif not self._active_email_norm():
                self._cleaner.sync_cache_add_folder(created, pid)
            folder_item = {
                "id": created["id"],
                "name": created.get("name", name.strip()),
                "mimeType": created.get("mimeType", "application/vnd.google-apps.folder"),
                "is_folder": True,
                "size": 0,
                "modifiedTime": (created.get("modifiedTime") or "")[:16].replace("T", " "),
                "webViewLink": created.get("webViewLink") or f"https://drive.google.com/drive/folders/{created['id']}",
                "shared": False,
                "thumbnailLink": "",
                "hasThumbnail": False,
            }
            return {"ok": True, "folder": folder_item}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_share(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        try:
            detail = self._explorer.get_or_create_share_link_detail(file_id, account_email=account_email)
            link = detail["link"]
            self._copy_clipboard_ignored(link)
            return {
                "ok": True,
                "link": link,
                "permission_warning": bool(detail.get("permission_warning", False)),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_rename(self, file_id: str, new_name: str, account_email: str = "") -> dict[str, Any]:
        try:
            resolved_email = self._resolve_account_email(account_email)
            self._explorer.rename_item(file_id, new_name, account_email=resolved_email)
            if resolved_email:
                self._cleaner.sync_cache_rename(file_id, new_name.strip(), account_email=resolved_email)
            elif not self._active_email_norm():
                self._cleaner.sync_cache_rename(file_id, new_name.strip())
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _active_email_norm(self) -> str:
        auth = getattr(self, "_auth", None)
        if auth is None:
            return ""
        return (auth.get_active_email() or "").strip().lower()

    def _resolve_account_email(self, account_email: str = "") -> str:
        email = (account_email or "").strip().lower()
        if not email:
            email = self._active_email_norm()
        return email

    def _get_account_root_id(self, account_email: str) -> str:
        key = (account_email or "").strip().lower()
        if key and key in self._account_root_ids:
            return self._account_root_ids[key]
        root_id = ""
        try:
            getter = getattr(self._explorer, "get_root_id", None)
            if callable(getter):
                root_id = str(getter(account_email=account_email) or "")
        except Exception:
            root_id = ""
        if not root_id:
            active = (self._auth.get_active_email() or "").strip().lower()
            if not key or key == active:
                root_id = str(getattr(self._cleaner, "_root_id", "") or "")
        if key and root_id:
            self._account_root_ids[key] = root_id
        return root_id

    @staticmethod
    def _normalize_parent_id(parents: list[str] | None, root_id: str) -> str:
        pid = (parents[0] if parents else "") or ""
        if pid == "root" or (root_id and pid == root_id):
            return "root"
        return pid

    def _fetch_trash_item_meta(self, file_id: str, account_email: str, root_id: str) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        try:
            getter = getattr(self._explorer, "get_item_meta", None)
            if callable(getter):
                raw_meta = getter(file_id, account_email=account_email)
                meta = raw_meta if isinstance(raw_meta, dict) else {}
        except Exception:
            meta = {}
        if not meta:
            active = (self._auth.get_active_email() or "").strip().lower()
            if not account_email or account_email.strip().lower() == active:
                for it in getattr(self._cleaner, "_raw_items", []) or []:
                    if it.get("id") == file_id:
                        meta = it
                        break
        return {
            "id": file_id,
            "name": meta.get("name") or file_id,
            "parent_id": self._normalize_parent_id(meta.get("parents"), root_id),
        }

    def _prune_undo_stash_locked(self, now_ts: float | None = None) -> None:
        now = time.monotonic() if now_ts is None else now_ts
        expired = [
            k for k, v in self._undo_trash_stash.items()
            if (now - float(v.get("_stash_ts") or 0.0)) > 300.0
        ]
        for k in expired:
            self._undo_trash_stash.pop(k, None)
            self._undo_trash_descendants.pop(k, None)
        if len(self._undo_trash_stash) > 5000:
            excess = len(self._undo_trash_stash) - 4000
            for k in list(self._undo_trash_stash.keys())[:excess]:
                self._undo_trash_stash.pop(k, None)
                self._undo_trash_descendants.pop(k, None)

    def _clear_undo_stash_for_account(self, account_email: str = "", file_ids: list[str] | None = None) -> None:
        email_key = (account_email or "").strip().lower()
        with self._undo_trash_lock:
            if file_ids is not None:
                for fid in file_ids:
                    self._undo_trash_stash.pop((email_key, fid), None)
                    for did in self._undo_trash_descendants.pop((email_key, fid), []):
                        self._undo_trash_stash.pop((email_key, did), None)
            else:
                for k in [k for k in self._undo_trash_stash if not email_key or k[0] == email_key]:
                    self._undo_trash_stash.pop(k, None)
                for k in [k for k in self._undo_trash_descendants if not email_key or k[0] == email_key]:
                    self._undo_trash_descendants.pop(k, None)

    def _stash_removed_cleaner_items(
        self,
        resolved_email: str,
        trashed_ids: list[str],
        removed_items: list[dict[str, Any]],
    ) -> None:
        if not removed_items:
            return
        email_key = (resolved_email or "").strip().lower()
        children_by_parent: dict[str, list[str]] = {}
        for it in removed_items:
            cid = it.get("id")
            if not cid:
                continue
            for pid in it.get("parents") or []:
                if pid:
                    children_by_parent.setdefault(pid, []).append(cid)
        now_ts = time.monotonic()
        with self._undo_trash_lock:
            self._prune_undo_stash_locked(now_ts)
            for it in removed_items:
                fid = it.get("id")
                if fid:
                    entry = dict(it)
                    entry["_stash_ts"] = now_ts
                    self._undo_trash_stash[(email_key, fid)] = entry
            for root_fid in trashed_ids:
                desc_ids: list[str] = []
                seen = {root_fid}
                queue = [root_fid]
                while queue:
                    cur = queue.pop(0)
                    for cid in children_by_parent.get(cur, ()):
                        if cid not in seen:
                            seen.add(cid)
                            desc_ids.append(cid)
                            queue.append(cid)
                if desc_ids:
                    self._undo_trash_descendants[(email_key, root_fid)] = desc_ids
            self._prune_undo_stash_locked(now_ts)

    def explorer_trash(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        resolved_email = self._resolve_account_email(account_email)
        try:
            root_id = self._get_account_root_id(resolved_email)
            meta = self._fetch_trash_item_meta(file_id, resolved_email, root_id)
            self._explorer.trash_item(file_id, account_email=resolved_email)
            removed = self._cleaner.sync_cache_trash([file_id], account_email=resolved_email) or []
            self._stash_removed_cleaner_items(resolved_email, [file_id], removed)
            self._emit_to_ui("explorer_trashed", {"items": [meta], "account_email": resolved_email})
            return {"ok": True, "account_email": resolved_email, "items": [meta]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_trash_many(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        if not ids:
            return {"ok": False}
        resolved_email = self._resolve_account_email(account_email)

        def _run() -> None:
            root_id = self._get_account_root_id(resolved_email)
            self._emit_to_ui(
                "explorer_op",
                {
                    "busy": True,
                    "op": "trash",
                    "message": f"Đang xoá {len(ids)} mục...",
                    "done_count": 0,
                    "total": len(ids),
                    "account_email": resolved_email,
                },
            )
            err_msg = ""
            trashed_ok: list[str] = []
            trashed_items: list[dict[str, Any]] = []
            for idx, fid in enumerate(ids, 1):
                try:
                    meta = self._fetch_trash_item_meta(fid, resolved_email, root_id)
                    self._explorer.trash_item(fid, account_email=resolved_email)
                    trashed_ok.append(fid)
                    trashed_items.append(meta)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {
                                "busy": True,
                                "op": "trash",
                                "message": f"Đang xoá {idx}/{len(ids)} mục...",
                                "done_count": idx,
                                "total": len(ids),
                                "account_email": resolved_email,
                            },
                        )
                except Exception as exc:
                    err_msg = str(exc)
            if trashed_ok:
                removed = self._cleaner.sync_cache_trash(trashed_ok, account_email=resolved_email) or []
                self._stash_removed_cleaner_items(resolved_email, trashed_ok, removed)
                self._emit_to_ui(
                    "explorer_trashed",
                    {"items": trashed_items, "account_email": resolved_email},
                )
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "op": "trash", "error": err_msg, "account_email": resolved_email},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_paste_drive_items(
        self, mode: str, item_ids: list[str], target_folder_id: str, account_email: str = ""
    ) -> dict[str, Any]:
        ids = [x for x in (item_ids or []) if x]
        if not ids:
            return {"ok": False}
        resolved_email = self._resolve_account_email(account_email)

        def _run() -> None:
            verb = "Đang di chuyển" if mode == "cut" else "Đang sao chép"
            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": f"{verb} {len(ids)} mục...", "account_email": resolved_email},
            )
            err_msg = ""
            moved_ok: list[str] = []
            for idx, fid in enumerate(ids, 1):
                try:
                    if mode == "cut":
                        self._explorer.move_item(fid, target_folder_id or "root", account_email=resolved_email)
                        moved_ok.append(fid)
                    else:
                        self._explorer.copy_item(fid, target_folder_id or "root", account_email=resolved_email)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {"busy": True, "message": f"{verb} {idx}/{len(ids)} mục...", "account_email": resolved_email},
                        )
                except Exception as exc:
                    err_msg = str(exc)
            if mode == "cut" and moved_ok:
                self._cleaner.sync_cache_move(moved_ok, target_folder_id or "root", account_email=resolved_email)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg, "account_email": resolved_email},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_paste_os_files(
        self,
        folder_id: str = "",
        folder_name: str = "",
        auto_copy_share_link: Optional[bool] = None,
        account_email: str = "",
    ) -> dict[str, Any]:
        """Read copied files/folders from Windows Explorer (CF_HDROP) or macOS Finder (NSPasteboard) and upload them."""
        resolved_email = self._resolve_account_email(account_email)
        system = platform.system()
        if system == "Darwin":
            try:
                from AppKit import NSFilenamesPboardType, NSPasteboard  # pyright: ignore[reportMissingImports]

                pb = NSPasteboard.generalPasteboard()
                paths = pb.propertyListForType_(NSFilenamesPboardType)
                if paths:
                    return self.explorer_upload_paths(
                        list(paths),
                        folder_id,
                        folder_name,
                        account_email=resolved_email,
                        auto_copy_share_link=auto_copy_share_link,
                    )
                return {"ok": False, "error": "Clipboard không có file/thư mục."}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if system != "Windows":
            return {"ok": False, "error": "Chưa có mục nào để dán."}
        try:
            import win32clipboard  # pyright: ignore[reportMissingImports, reportMissingModuleSource]
            import win32con  # pyright: ignore[reportMissingImports, reportMissingModuleSource]

            win32clipboard.OpenClipboard()
            try:
                if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP):
                    return {"ok": False, "error": "Clipboard không có file/thư mục."}
                paths = list(win32clipboard.GetClipboardData(win32con.CF_HDROP))
            finally:
                win32clipboard.CloseClipboard()
            if paths:
                return self.explorer_upload_paths(
                    paths,
                    folder_id,
                    folder_name,
                    account_email=resolved_email,
                    auto_copy_share_link=auto_copy_share_link,
                )
            return {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def explorer_download_item(self, item_id: str, account_email: str = "") -> dict[str, Any]:
        return self.add_links(item_id, account_email=account_email)

    def explorer_download_items(self, item_ids: list[str], account_email: str = "") -> dict[str, Any]:
        cleaned = [str(i).strip() for i in (item_ids or []) if str(i).strip()]
        if not cleaned:
            return {"ok": False, "error": "Chưa chọn mục nào để tải xuống."}
        return self.add_links("\n".join(cleaned), account_email=account_email)

    def perform_update_check(
        self, prefer_r2_only: bool = False, notify_toast: bool = True
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "has_update": False,
            "disabled": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
        }

    def check_updates(self) -> dict[str, Any]:
        return {
            "ok": True,
            "has_update": False,
            "disabled": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
        }

    def check_updates_quiet(self) -> dict[str, Any]:
        return {
            "ok": True,
            "has_update": False,
            "disabled": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
        }

    def get_active_transfers_count(self) -> int:
        dl_active = sum(
            1
            for j in self._manager.get_all_jobs()
            if j.get("status") in ("queued", "scanning", "downloading")
        )
        up_active = sum(
            1
            for j in self._uploader.get_all_jobs()
            if j.get("status") in ("queued", "preparing", "uploading")
        )
        return dl_active + up_active

    def start_auto_update(
        self, download_url: str = "", version: str = "", fallback_url: str = ""
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "disabled": True,
            "error": "Auto-updater is disabled in PhotoDrive.",
        }

    def open_external_url(self, url: str) -> None:
        if url and url.startswith(("https://", "http://")):
            webbrowser.open(url)

    def explorer_restore_many(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        resolved_email = self._resolve_account_email(account_email)
        if not ids:
            return {"ok": False, "restored": [], "failed": [], "account_email": resolved_email}

        self._emit_to_ui(
            "explorer_op",
            {"busy": True, "op": "restore", "message": f"Đang khôi phục {len(ids)} mục...", "account_email": resolved_email},
        )
        err_msg = ""
        restored: list[str] = []
        failed: list[dict[str, str]] = []
        for idx, fid in enumerate(ids, 1):
            try:
                self._explorer.restore_item(fid, account_email=resolved_email)
                restored.append(fid)
                if len(ids) > 1:
                    self._emit_to_ui(
                        "explorer_op",
                        {
                            "busy": True,
                            "op": "restore",
                            "message": f"Đang khôi phục {idx}/{len(ids)} mục...",
                            "account_email": resolved_email,
                        },
                    )
            except Exception as exc:
                err_msg = str(exc)
                failed.append({"id": fid, "error": err_msg})

        if restored:
            email_key = resolved_email.lower()
            restored_raw_items: list[dict[str, Any]] = []
            with self._undo_trash_lock:
                for fid in restored:
                    raw = self._undo_trash_stash.pop((email_key, fid), None)
                    if raw:
                        raw.pop("_stash_ts", None)
                        restored_raw_items.append(raw)
                    for did in self._undo_trash_descendants.pop((email_key, fid), []):
                        desc = self._undo_trash_stash.pop((email_key, did), None)
                        if desc:
                            desc.pop("_stash_ts", None)
                            restored_raw_items.append(desc)
            if restored_raw_items:
                self._cleaner.sync_cache_restore(restored_raw_items, account_email=resolved_email)

        self._emit_to_ui(
            "explorer_op",
            {"busy": False, "done": True, "op": "restore", "error": err_msg, "account_email": resolved_email},
        )
        return {
            "ok": len(restored) > 0 and not failed,
            "restored": restored,
            "failed": failed,
            "account_email": resolved_email,
            **({"error": err_msg} if err_msg else {}),
        }

    def _sync_cleaner_empty_trash(self, resolved_email: str) -> None:
        """Clear trashed quota in the matching account's Cleaner cache without calling Drive API again."""
        try:
            cleaner = self._cleaner
            matches_active, target_email = cleaner._matches_active_account(resolved_email)
            if matches_active:
                cleaner._ensure_cache_loaded()
                with cleaner._lock:
                    if cleaner._quota_info:
                        tr = int(cleaner._quota_info.get("usageInDriveTrash") or 0)
                        ut = int(cleaner._quota_info.get("usage") or 0)
                        cleaner._quota_info["usageInDriveTrash"] = 0
                        cleaner._quota_info["usage"] = max(0, ut - tr)
                    if cleaner._raw_items:
                        cleaner._last_result = analyze_drive_items(
                            cleaner._raw_items, quota_info=cleaner._quota_info, root_id=cleaner._root_id
                        )
                    updated_res = cleaner._last_result
                    snap_items = list(cleaner._raw_items)
                    snap_quota = dict(cleaner._quota_info)
                    snap_root = cleaner._root_id
                    snap_token = cleaner._change_token
                if updated_res:
                    cleaner._save_cache(
                        snap_items,
                        snap_quota,
                        snap_root,
                        updated_res,
                        change_token=snap_token,
                        account_email=target_email,
                    )
                return
            if cleaner._explicit_cache_path:
                return
            target_path = cleaner._resolve_account_cache_path(target_email, allow_migrate=False)

            def _clear_trash_quota(data: dict[str, Any]) -> tuple[bool, None]:
                quota = dict(data.get("quota_info") or {})
                if not quota:
                    return False, None
                tr = int(quota.get("usageInDriveTrash") or 0)
                ut = int(quota.get("usage") or 0)
                quota["usageInDriveTrash"] = 0
                quota["usage"] = max(0, ut - tr)
                data["quota_info"] = quota
                raw = list(data.get("raw_items") or [])
                if raw:
                    data["result"] = analyze_drive_items(raw, quota_info=quota, root_id=data.get("root_id"))
                return True, None

            cleaner._update_account_cache_file(target_path, target_email, _clear_trash_quota)
        except Exception:
            pass

    def explorer_delete_permanent_many(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        ids = [x for x in (file_ids or []) if x]
        if not ids:
            return {"ok": False}
        resolved_email = self._resolve_account_email(account_email)
        self._clear_undo_stash_for_account(resolved_email, ids)
        self._emit_to_ui(
            "explorer_permanent_delete",
            {"action": "delete_permanent_many", "account_email": resolved_email, "file_ids": ids},
        )

        def _run() -> None:
            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": f"Đang xoá vĩnh viễn {len(ids)} mục...", "account_email": resolved_email},
            )
            err_msg = ""
            deleted_ok: list[str] = []
            for idx, fid in enumerate(ids, 1):
                try:
                    self._explorer.delete_permanently(fid, account_email=resolved_email)
                    deleted_ok.append(fid)
                    if len(ids) > 1:
                        self._emit_to_ui(
                            "explorer_op",
                            {
                                "busy": True,
                                "message": f"Đang xoá vĩnh viễn {idx}/{len(ids)} mục...",
                                "account_email": resolved_email,
                            },
                        )
                except Exception as exc:
                    err_msg = str(exc)
            if deleted_ok:
                self._cleaner.sync_cache_trash(deleted_ok, account_email=resolved_email)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg, "account_email": resolved_email},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def explorer_empty_trash(self, account_email: str = "") -> dict[str, Any]:
        resolved_email = self._resolve_account_email(account_email)
        self._clear_undo_stash_for_account(resolved_email)
        self._emit_to_ui(
            "explorer_permanent_delete",
            {"action": "explorer_empty_trash", "account_email": resolved_email, "file_ids": []},
        )

        def _run() -> None:
            self._emit_to_ui(
                "explorer_op",
                {"busy": True, "message": "Đang dọn sạch thùng rác...", "account_email": resolved_email},
            )
            err_msg = ""
            try:
                self._explorer.empty_trash(account_email=resolved_email)
            except Exception as exc:
                err_msg = str(exc)
            if not err_msg:
                self._sync_cleaner_empty_trash(resolved_email)
            self._emit_to_ui(
                "explorer_op",
                {"busy": False, "done": True, "refresh": True, "error": err_msg, "account_email": resolved_email},
            )

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "async": True}

    def upload_pick_files(
        self,
        folder_id: str,
        folder_name: str,
        account_email: str = "",
        auto_copy_share_link: Optional[bool] = None,
    ) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        if (folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng mở một thư mục cụ thể (ví dụ trong Drive của tôi hoặc Shared Drive) trước khi tải lên."}
        paths = open_file_dialog(self._window, "open", allow_multiple=True)
        if not paths:
            return {"ok": False}
        return self.explorer_upload_paths(
            paths,
            folder_id,
            folder_name,
            account_email=account_email,
            auto_copy_share_link=auto_copy_share_link,
        )

    def upload_pick_folder(
        self,
        folder_id: str,
        folder_name: str,
        account_email: str = "",
        auto_copy_share_link: Optional[bool] = None,
    ) -> dict[str, Any]:
        if not self._window:
            return {"ok": False}
        if (folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng mở một thư mục cụ thể (ví dụ trong Drive của tôi hoặc Shared Drive) trước khi tải lên."}
        paths = open_file_dialog(self._window, "folder")
        if not paths:
            return {"ok": False}
        return self.explorer_upload_paths(
            paths,
            folder_id,
            folder_name,
            account_email=account_email,
            auto_copy_share_link=auto_copy_share_link,
        )

    def _handle_os_drop(self, paths: list[str]) -> dict[str, Any]:
        if not paths:
            return {"ok": False}
        if self._settings.get("active_tab", "download") != "explorer":
            self._os_drop_target = {}
            return {"ok": False, "ignored": "not_explorer_tab"}
        dt = getattr(self, "_os_drop_target", None) or {}
        self._os_drop_target = {}
        if dt.get("layout") == "dual" and dt.get("folder_id"):
            res = self.explorer_upload_paths(
                paths,
                folder_id=dt.get("folder_id", "root"),
                folder_name=dt.get("folder_name", "My Drive"),
                account_email=dt.get("account_email", ""),
                auto_copy_share_link=self._auto_copy_share_next,
            )
        else:
            res = self.explorer_upload_paths(
                paths,
                auto_copy_share_link=self._auto_copy_share_next,
            )
        if res.get("ok"):
            self._emit_to_ui("explorer_dropped", {"count": len(paths)})
        return res

    def upload_pause(self, job_id: str) -> bool:
        return self._uploader.pause_job(job_id)

    def upload_resume(self, job_id: str) -> bool:
        return self._uploader.resume_job(job_id)

    def upload_prioritize(self, job_id: str, preempt: bool = False) -> bool:
        return self._uploader.prioritize_job(job_id, preempt=bool(preempt))

    def upload_cancel(self, job_id: str) -> bool:
        return self._uploader.cancel_job(job_id)

    def upload_remove(self, job_id: str) -> None:
        self._uploader.remove_job(job_id)

    def upload_clear_completed(self) -> None:
        self._uploader.clear_completed()

    def upload_get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._uploader.get_job_files(job_id)

    # --- Cross-Account Drive Transfer API ---
    def transfer_start(
        self,
        src_email: str,
        dst_email: str,
        items: list[dict[str, Any]],
        dst_folder_id: str = "root",
        dst_folder_name: str = "My Drive",
        mode: str = "copy",
        conflict_mode: str = "skip",
    ) -> dict[str, Any]:
        if not src_email or not dst_email:
            return {"ok": False, "error": "Vui lòng chọn đầy đủ tài khoản nguồn và tài khoản đích."}
        if not items:
            return {"ok": False, "error": "Chưa chọn file hoặc thư mục nào để chuyển."}
        if (dst_folder_id or "root") in VIRTUAL_ROOTS:
            return {"ok": False, "error": "Vui lòng chọn thư mục đích hợp lệ (Drive của tôi hoặc Shared Drive)."}
        job = self._transfer.enqueue(
            src_email=src_email,
            dst_email=dst_email,
            items=items,
            dst_folder_id=dst_folder_id or "root",
            dst_folder_name=dst_folder_name or "My Drive",
            mode=mode,
            conflict_mode=conflict_mode,
            notify_on_done=bool(self._settings.get("notify_on_done", True)),
        )
        return {"ok": True, "job": job}

    def transfer_pause(self, job_id: str) -> bool:
        return self._transfer.pause_job(job_id)

    def transfer_resume(self, job_id: str) -> bool:
        return self._transfer.resume_job(job_id)

    def transfer_prioritize(self, job_id: str, preempt: bool = False) -> bool:
        return self._transfer.prioritize_job(job_id, preempt=bool(preempt))

    def transfer_retry_failed(self, job_id: str) -> bool:
        return self._transfer.retry_failed(job_id)

    def transfer_get_job_files(self, job_id: str) -> dict[str, Any]:
        return self._transfer.get_job_files(job_id)

    def transfer_cancel(self, job_id: str) -> bool:
        return self._transfer.cancel_job(job_id)

    def transfer_clear_completed(self) -> None:
        self._transfer.clear_completed()

    # --- Storage Cleaner API ---
    def cleaner_get_cached(self) -> dict[str, Any]:
        return {
            "ok": True,
            "result": self._cleaner.get_last_result(),
            "scanning": self._cleaner.is_scanning(),
            "has_delta": self._cleaner.has_delta_token(),
        }

    def cleaner_ensure_initial_scan(self) -> dict[str, Any]:
        if not self._auth.get_access_token():
            return {"ok": False, "started": False}
        if self._cleaner.get_last_result() is not None:
            return {"ok": True, "started": False, "cached": True}
        if self._cleaner.is_scanning():
            return {"ok": True, "started": False, "scanning": True}
        res = self._cleaner.start_scan()
        return {"ok": bool(res.get("ok")), "started": bool(res.get("ok"))}

    def cleaner_start_scan(self, force_full: bool = False) -> dict[str, Any]:
        return self._cleaner.start_scan(force_full=bool(force_full))

    def cleaner_cancel_scan(self) -> dict[str, Any]:
        self._cleaner.cancel_scan()
        return {"ok": True}

    def cleaner_trash_files(self, file_ids: list[str]) -> dict[str, Any]:
        return self._cleaner.trash_files(file_ids)

    def cleaner_empty_trash(self) -> dict[str, Any]:
        active = (self._auth.get_active_email() or "").strip().lower()
        self._clear_undo_stash_for_account(active)
        self._emit_to_ui("explorer_permanent_delete", {"action": "cleaner_empty_trash", "account_email": active})
        return self._cleaner.empty_trash(account_email=active)


def _setup_tray(bridge: AppBridge, window: webview.Window) -> Any:
    # On macOS, AppKit forbids running pystray on a background thread alongside Cocoa WKWebView.
    if platform.system() == "Darwin" or pystray is None:
        return None
    try:
        icon_path = get_resource_base() / "assets" / "icon.png"
        image = Image.open(icon_path) if icon_path.exists() else Image.new("RGB", (64, 64), (99, 102, 241))

        def on_show(icon, item) -> None:
            try:
                window.show()
                window.restore()
            except Exception:
                pass

        def on_quit(icon, item) -> None:
            bridge._force_quit = True
            bridge._save_window_geometry()
            bridge.shutdown()
            icon.stop()
            window.destroy()

        menu = pystray.Menu(
            pystray.MenuItem("Mở DriveFlow", on_show, default=True),
            pystray.MenuItem("Thoát hoàn toàn", on_quit),
        )
        tray = pystray.Icon("DriveFlow", image, f"{APP_NAME} {APP_VERSION}", menu)
        bridge._set_tray(tray)
        threading.Thread(target=tray.run, daemon=True).start()
        return tray
    except Exception:
        return None


_SINGLE_INSTANCE_FILE = "photodrive_instance.port"


def _acquire_single_instance(on_wake: Any) -> socket.socket | None:
    """Enforce single-instance via an ephemeral loopback port + handshake, avoiding Windows reserved-port failures."""
    port_file = get_config_dir() / _SINGLE_INSTANCE_FILE
    try:
        existing_port = int(port_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        existing_port = 0

    if 1 <= existing_port <= 65535:
        try:
            with socket.create_connection(("127.0.0.1", existing_port), timeout=1.0) as cli:
                cli.settimeout(1.0)
                cli.sendall(b"DRIVEFLOW_SHOW")
                if cli.recv(32).strip() == b"PHOTODRIVE_OK":
                    return None
        except OSError:
            pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
    except OSError:
        srv.close()
        raise
    actual_port = srv.getsockname()[1]

    try:
        port_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = port_file.with_name(f"{_SINGLE_INSTANCE_FILE}.{os.getpid()}.tmp")
        tmp.write_text(str(actual_port), encoding="utf-8")
        os.replace(tmp, port_file)
    except OSError:
        pass

    def _accept_loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.settimeout(1.0)
                    data = conn.recv(64)
                    if b"DRIVEFLOW_SHOW" in data:
                        try:
                            conn.sendall(b"PHOTODRIVE_OK")
                        except OSError:
                            pass
                        on_wake()
            except OSError:
                break
            except Exception:
                pass

    threading.Thread(target=_accept_loop, daemon=True).start()
    return srv


def _parse_start_minimized(argv: list[str] | None = None, system: str | None = None) -> tuple[bool, bool]:
    """Return (start_hidden, start_minimized_window) for login-launch CLI flags."""
    args = sys.argv if argv is None else argv
    sys_name = platform.system() if system is None else system
    requested = "--minimized" in args or "--autostart" in args
    if not requested:
        return False, False
    if sys_name == "Darwin":
        return False, True
    return True, False


def main() -> None:
    window_ref: list[webview.Window] = []

    def wake_existing() -> None:
        if window_ref:
            try:
                window_ref[0].show()
                window_ref[0].restore()
            except Exception:
                pass

    instance_sock = _acquire_single_instance(wake_existing)
    if instance_sock is None:
        return

    start_hidden, start_minimized_window = _parse_start_minimized()

    bridge = AppBridge()
    bridge._set_instance_socket(instance_sock)
    try:
        ui_path = get_resource_base() / "ui" / "index.html"
        win_w = max(840, int(bridge._settings.get("window_width") or 1160))
        win_h = max(640, int(bridge._settings.get("window_height") or 800))
        win_x = bridge._settings.get("window_x")
        win_y = bridge._settings.get("window_y")

        create_kwargs: dict[str, Any] = {
            "title": f"{APP_NAME} {APP_VERSION}",
            "url": ui_path.as_uri(),
            "js_api": bridge,
            "width": win_w,
            "height": win_h,
            "min_size": (840, 640),
            "background_color": "#0b0d17",
            "hidden": start_hidden,
            "minimized": start_minimized_window,
        }
        if isinstance(win_x, int) and isinstance(win_y, int) and win_x >= -100 and win_y >= -100:
            create_kwargs["x"] = win_x
            create_kwargs["y"] = win_y

        window = webview.create_window(**create_kwargs)
        if window is None:
            raise RuntimeError("Failed to create application window.")
        window_ref.append(window)
        bridge._set_window(window)

        def on_closing() -> bool:
            bridge._manager.flush_history()
            bridge._uploader.flush_history()
            bridge._transfer.flush_history()
            bridge._save_window_geometry()
            if (
                platform.system() != "Darwin"
                and not bridge._force_quit
                and bridge._settings.get("minimize_to_tray", True)
            ):
                window.hide()
                return False
            if bridge._tray:
                try:
                    bridge._tray.stop()
                except Exception:
                    pass
            bridge.shutdown()
            return True

        def on_resized(width: int, height: int) -> None:
            if width >= 600 and height >= 450:
                with bridge._save_lock:
                    bridge._settings["window_width"] = int(width)
                    bridge._settings["window_height"] = int(height)
                bridge._schedule_save_settings()

        def on_moved(x: int, y: int) -> None:
            if x > -2000 and y > -2000:
                with bridge._save_lock:
                    bridge._settings["window_x"] = int(x)
                    bridge._settings["window_y"] = int(y)
                bridge._schedule_save_settings()

        def on_loaded() -> None:
            def on_dragover(e) -> None:
                pass

            def on_drop(e) -> None:
                files = (e.get("dataTransfer") or {}).get("files") or []
                paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
                if paths:
                    bridge._handle_os_drop(paths)

            try:
                window.dom.document.events.dragover += DOMEventHandler(on_dragover, True, True)  # pyright: ignore[reportOperatorIssue]
                window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)  # pyright: ignore[reportOperatorIssue]
            except Exception:
                pass

            def _auto_resume_once() -> None:
                time.sleep(1.5)
                if not bridge._force_quit:
                    try:
                        bridge.resume_interrupted_jobs()
                    except Exception:
                        pass

            threading.Thread(target=_auto_resume_once, daemon=True).start()

        window.events.loaded += on_loaded
        window.events.resized += on_resized
        window.events.moved += on_moved
        window.events.closing += on_closing
        _setup_tray(bridge, window)
        webview.start(debug=False)
    finally:
        bridge.shutdown()


if __name__ == "__main__":
    main()
