"""pywebview 5.x/6.x compatibility helpers and AppBridge gallery mixin."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import webview

from core.config import save_settings
from core.drive_parser import is_valid_drive_id
from core.editor_handoff import (
    _SUBPROCESS_TIMEOUT_SEC,
    _is_link_or_reparse,
    _reap_process,
    detect_windows_editors,
)

if TYPE_CHECKING:
    from core.editor_handoff import EditorHandoffManager
    from core.pixel_cache import PixelCacheServer

_DIALOG_ATTRS: dict[str, tuple[str, str]] = {
    "open": ("OPEN", "OPEN_DIALOG"),
    "folder": ("FOLDER", "FOLDER_DIALOG"),
    "save": ("SAVE", "SAVE_DIALOG"),
}


def resolve_file_dialog_type(kind: str) -> Any:
    """Resolve pywebview FileDialog enum (6.x+) with 5.x constant fallback."""
    key = (kind or "").strip().lower()
    if key not in _DIALOG_ATTRS:
        raise ValueError(f"Unsupported file dialog kind: {kind!r}")
    enum_attr, legacy_attr = _DIALOG_ATTRS[key]
    file_dialog_enum = getattr(webview, "FileDialog", None)
    if file_dialog_enum is not None and hasattr(file_dialog_enum, enum_attr):
        return getattr(file_dialog_enum, enum_attr)
    return getattr(webview, legacy_attr)


def normalize_dialog_result(result: Any) -> list[str]:
    """Normalize pywebview dialog returns (str | tuple | list | None) into list[str]."""
    if not result:
        return []
    if isinstance(result, str):
        return [result]
    if isinstance(result, (list, tuple)):
        return [str(p) for p in result if p]
    return [str(result)]


def open_file_dialog(window: Any, kind: str, **kwargs: Any) -> list[str]:
    """Open a pywebview native file/folder/save dialog across 5.x and 6.x APIs."""
    if not window:
        return []
    dialog_type = resolve_file_dialog_type(kind)
    result = window.create_file_dialog(dialog_type, **kwargs)
    return normalize_dialog_result(result)


def open_single_file_dialog(window: Any, kind: str, **kwargs: Any) -> str:
    """Open a pywebview dialog and return the first selected path or empty string."""
    paths = open_file_dialog(window, kind, **kwargs)
    return paths[0] if paths else ""


def _parse_exe_command_path(raw: str) -> str:
    """Extract an executable path from a quoted or unquoted Windows command string."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 1 else text.strip('"')
    match = re.match(r"^(.+?\.exe)(?:\s+.*)?$", text, re.IGNORECASE)
    return match.group(1) if match else text


def _read_drivelink_registry_cmd() -> str:
    """Read DriveLink.QuangHuy startup command from HKCU Run registry key."""
    try:
        import winreg as _winreg
    except ImportError:
        return ""
    reg: Any = _winreg
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            val, _ = reg.QueryValueEx(key, "DriveLink.QuangHuy")
            return str(val or "")
    except OSError:
        return ""


def detect_drivelink_exe(
    *,
    env: dict[str, str] | None = None,
    registry_reader: Callable[[], str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    is_file_fn: Callable[[str], bool] | None = None,
    saved_path: str = "",
    system_fn: Callable[[], str] | None = None,
) -> str:
    """Detect DriveLink.exe on Windows in exact precedence order without probing user-data dir."""
    if (system_fn or platform.system)() != "Windows":
        return ""
    is_file = is_file_fn or os.path.isfile
    env_map = env if env is not None else os.environ

    # 1. Velopack install path (%LOCALAPPDATA%\QuangHuy.DriveLink\current\DriveLink.exe)
    local_app_data = (env_map.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        velopack_exe = os.path.join(local_app_data, "QuangHuy.DriveLink", "current", "DriveLink.exe")
        if is_file(velopack_exe):
            return velopack_exe

    # 2. Startup Registry HKCU\...\Run -> DriveLink.QuangHuy
    reg_raw = (registry_reader or _read_drivelink_registry_cmd)()
    reg_exe = _parse_exe_command_path(reg_raw)
    if reg_exe and is_file(reg_exe):
        return reg_exe

    # 3. PATH lookup
    which_exe = (which_fn or shutil.which)("DriveLink.exe")
    if which_exe and is_file(which_exe):
        return which_exe

    # 4. Saved user setting
    saved = (saved_path or "").strip()
    if saved and is_file(saved):
        return saved

    return ""


def launch_drivelink_exe(
    exe_path: str,
    *,
    popen_fn: Callable[..., Any] | None = None,
    system_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Launch DriveLink.exe detached on Windows with shell=False and no hidden-window flag."""
    if (system_fn or platform.system)() != "Windows":
        return {"ok": False, "error": "DriveLink-Desktop chỉ hỗ trợ trên Windows."}
    if not exe_path:
        return {"ok": False, "error": "Không tìm thấy DriveLink.exe."}
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
    )
    try:
        (popen_fn or subprocess.Popen)(
            [exe_path],
            cwd=str(Path(exe_path).parent),
            shell=False,
            close_fds=True,
            creationflags=flags,
        )
        return {"ok": True, "path": exe_path}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class GalleryBridgeMixin:
    """Mixin composing PhotoDrive gallery_* bridge methods into AppBridge."""

    _pixel_cache: PixelCacheServer
    _editor_handoff: EditorHandoffManager

    def gallery_proxy_info(self) -> dict[str, Any]:
        """Return loopback Pixel Cache base URL, port, and session token."""
        return self._pixel_cache.proxy_info()

    def gallery_thumb_status(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        """Return cached/last-observed thumbnail status for a Drive file."""
        if not is_valid_drive_id(file_id):
            return {"ok": False, "file_id": file_id, "status": "no_thumb", "error": "Invalid Drive file ID."}
        return {
            "ok": True,
            "file_id": file_id,
            "status": self._pixel_cache.get_thumb_status(file_id, account_email=account_email),
        }

    def gallery_pixel_cache_stats(self) -> dict[str, Any]:
        """Return partitioned Pixel Cache disk usage and limit."""
        return {"ok": True, **self._pixel_cache.store.stats()}

    def gallery_clear_pixel_cache(self) -> dict[str, Any]:
        """Cancel pending fetches, reset status/negative caches, and clear Pixel Cache from disk."""
        return {"ok": True, **self._pixel_cache.clear_cache()}

    def gallery_choose_drivelink_exe(self) -> dict[str, Any]:
        """Prompt user to pick DriveLink.exe on Windows and persist drivelink_exe_path."""
        if platform.system() != "Windows":
            return {"ok": False, "error": "DriveLink-Desktop chỉ hỗ trợ trên Windows."}
        picked = open_single_file_dialog(
            getattr(self, "_window", None),
            "open",
            allow_multiple=False,
            file_types=("Executable (*.exe)",),
        )
        if not picked:
            return {"ok": False, "cancelled": True}
        settings = getattr(self, "_settings", None)
        if isinstance(settings, dict):
            lock = getattr(self, "_save_lock", None) or nullcontext()
            with lock:
                settings["drivelink_exe_path"] = picked
                save_settings(dict(settings))
        return {"ok": True, "path": picked}

    def gallery_open_drivelink(self) -> dict[str, Any]:
        """Auto-detect or pick DriveLink.exe on Windows and launch it detached."""
        if platform.system() != "Windows":
            return {"ok": False, "error": "DriveLink-Desktop chỉ hỗ trợ trên Windows."}
        settings = getattr(self, "_settings", None)
        saved_path = str(settings.get("drivelink_exe_path", "") or "") if isinstance(settings, dict) else ""
        exe_path = detect_drivelink_exe(saved_path=saved_path)
        if not exe_path:
            pick_res = self.gallery_choose_drivelink_exe()
            if not pick_res.get("ok"):
                return {
                    "ok": False,
                    "cancelled": bool(pick_res.get("cancelled")),
                    "error": pick_res.get("error") or "Không tìm thấy DriveLink.exe.",
                }
            exe_path = str(pick_res["path"])
        return launch_drivelink_exe(exe_path)

    def gallery_cancel_pending(self) -> dict[str, Any]:
        """Cancel queued/waiting Pixel Cache upstream fetches."""
        self._pixel_cache.cancel_pending()
        return {"ok": True}

    def gallery_open_in_editor(
        self,
        items: list[dict[str, Any]],
        account_email: str = "",
        resolutions: dict[str, str] | None = None,
        handoff_id: str = "",
    ) -> dict[str, Any]:
        """Download (if needed) and open Photo Assets via one-way Local Editor Handoff."""
        return self._editor_handoff.handoff_batch(
            list(items or []),
            account_email=account_email,
            resolutions=resolutions,
            handoff_id=handoff_id,
        )

    def gallery_cancel_editor_handoff(self, handoff_id: str = "") -> dict[str, Any]:
        """Cancel an in-flight Local Editor Handoff download batch."""
        return {"ok": True, "cancelled": self._editor_handoff.cancel(handoff_id)}

    def gallery_reveal_edit_file(
        self,
        file_id: str = "",
        local_path: str = "",
        folder_id: str = "",
        folder_name: str = "",
        account_email: str = "",
    ) -> dict[str, Any]:
        """Reveal a cached Edit Cache file in Windows Explorer or macOS Finder."""
        return self._editor_handoff.reveal_file(
            file_id=file_id,
            local_path=local_path,
            account_email=account_email,
        )

    def gallery_detect_editors(self) -> dict[str, Any]:
        """Auto-detect installed Adobe Photoshop / Lightroom executables on Windows."""
        return {"ok": True, "editors": detect_windows_editors()}

    def gallery_choose_editor(self) -> dict[str, Any]:
        """Pick a local photo editor executable/app and persist local_editor_path."""
        system = platform.system()
        if system == "Windows":
            file_types = ("Executable (*.exe)",)
        elif system == "Darwin":
            file_types = ("Application (*.app)",)
        else:
            file_types = ("AppImage (*.AppImage)", "All files (*.*)")
        picked = open_single_file_dialog(
            getattr(self, "_window", None),
            "open",
            allow_multiple=False,
            file_types=file_types,
        )
        if not picked:
            return {"ok": False, "cancelled": True}
        settings = getattr(self, "_settings", None)
        if isinstance(settings, dict):
            lock = getattr(self, "_save_lock", None) or nullcontext()
            with lock:
                settings["local_editor_path"] = picked
                settings["local_editor_mode"] = "path"
                save_settings(dict(settings))
        return {"ok": True, "path": picked, "mode": "path"}

    def gallery_choose_edit_cache_dir(self) -> dict[str, Any]:
        """Pick a custom Edit Cache directory and persist edit_cache_dir."""
        from core.editor_handoff import validate_edit_cache_dir

        picked = open_single_file_dialog(getattr(self, "_window", None), "folder")
        if not picked:
            return {"ok": False, "cancelled": True}
        settings = getattr(self, "_settings", None)
        dl_dir = str(settings.get("download_dir") or "") if isinstance(settings, dict) else ""
        ok, err = validate_edit_cache_dir(picked, dl_dir)
        if not ok:
            return {"ok": False, "error": err}
        if isinstance(settings, dict):
            lock = getattr(self, "_save_lock", None) or nullcontext()
            with lock:
                settings["edit_cache_dir"] = picked
                save_settings(dict(settings))
        stats = self._editor_handoff.stats()
        return {"ok": stats.get("ok", True), **stats}

    def gallery_open_edit_cache_dir(self) -> dict[str, Any]:
        """Open the Edit Cache root directory in the OS file manager."""
        try:
            root = self._editor_handoff.resolve_cache_root()
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if _is_link_or_reparse(root) or not root.is_dir():
            return {"ok": False, "error": "Thư mục Edit Cache không hợp lệ."}
        try:
            system = platform.system()
            if system == "Windows":
                os.startfile(str(root))  # type: ignore[attr-defined]
            elif system == "Darwin":
                res = subprocess.run(
                    ["open", "--", str(root)],
                    shell=False,
                    check=False,
                    timeout=_SUBPROCESS_TIMEOUT_SEC,
                )
                if getattr(res, "returncode", 1) != 0:
                    return {"ok": False, "error": "Không thể mở thư mục Edit Cache trên macOS."}
            else:
                proc = subprocess.Popen(
                    ["xdg-open", str(root)],
                    shell=False,
                    close_fds=True,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                _reap_process(proc)
            return {"ok": True, "path": str(root)}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Quá thời gian chờ mở thư mục Edit Cache."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def gallery_clear_edit_cache(self, account_email: str = "") -> dict[str, Any]:
        """Clear files and index entries inside Edit Cache (optionally scoped by account)."""
        return self._editor_handoff.clear(account_email=account_email)

    def gallery_edit_cache_stats(self, account_email: str = "") -> dict[str, Any]:
        """Return Edit Cache directory path, file count, and disk usage."""
        stats = self._editor_handoff.stats(account_email=account_email)
        return {"ok": stats.get("ok", True), **stats}
