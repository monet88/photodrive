"""Cross-platform configuration and filesystem helpers for Windows and macOS."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import socket
import threading
import uuid
from pathlib import Path
from typing import Any

APP_NAME = "DriveFlow"
APP_VERSION = "1.1.0"

SPEED_WORKERS = {
    "auto": 6,
    "standard": 3,
    "fast": 6,
    "max": 12,
    "custom": 6,
}

# Google Workspace MIME types -> (export MIME, file extension)
GOOGLE_EXPORT_FORMATS = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": (
        "image/png",
        ".png",
    ),
    "application/vnd.google-apps.script": (
        "application/vnd.google-apps.script+json",
        ".json",
    ),
}

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


_SETTINGS_LOCK = threading.Lock()


def get_config_dir() -> Path:
    """Return the platform-appropriate configuration directory."""
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        path = Path(base) / "DriveDownloader"
    elif system == "Darwin":
        path = Path.home() / "Library" / "Application Support" / "DriveDownloader"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        path = Path(base) / "DriveDownloader"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_pixel_cache_dir() -> Path:
    """Return the OS-native local cache directory for PhotoDrive Pixel Cache."""
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "DriveDownloader" / "pixel_cache"
    elif system == "Darwin":
        path = Path.home() / "Library" / "Caches" / "DriveDownloader" / "pixel_cache"
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        path = Path(base) / "DriveDownloader" / "pixel_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_default_edit_cache_dir() -> Path:
    """Return the dedicated OS-native Edit Cache directory (never Windows Pictures)."""
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "DriveDownloader" / "PhotoDrive Edit Cache"
    elif system == "Darwin":
        path = Path.home() / "Library" / "Application Support" / "DriveDownloader" / "PhotoDrive Edit Cache"
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        path = Path(base) / "DriveDownloader" / "PhotoDrive Edit Cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_default_download_dir() -> str:
    """Return the user's Downloads directory."""
    downloads = Path.home() / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    return str(downloads)


def _guard_windows_reserved(name: str) -> str:
    stem = name.partition(".")[0]
    if stem.rstrip(" ").upper() in _WINDOWS_RESERVED:
        return f"_{name}"
    return name


def sanitize_filename(name: str, fallback: str = "untitled") -> str:
    """Sanitize a file or folder name safely for both Windows and macOS."""
    if not name:
        return fallback
    # Replace control chars (including DEL) and Windows/macOS illegal characters
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name)
    # Windows does not allow trailing dots or spaces
    cleaned = cleaned.strip(" .")
    if not cleaned:
        cleaned = fallback
    cleaned = _guard_windows_reserved(cleaned)
    # Keep segment length reasonable (<= 200 chars)
    if len(cleaned) > 200:
        base, ext = os.path.splitext(cleaned)
        # Cap ext length so (200 - len(ext)) is never negative or leaves an empty stem.
        if ext and len(ext) < 64 and base:
            cleaned = base[: 200 - len(ext)] + ext
        else:
            cleaned = cleaned[:200]
        # Re-strip trailing dots/spaces exposed by truncation and re-check reserved names.
        cleaned = cleaned.strip(" .")
        if not cleaned:
            cleaned = fallback
        cleaned = _guard_windows_reserved(cleaned)
        if len(cleaned) > 200:
            cleaned = cleaned[:200].strip(" .") or fallback
    return cleaned


def _coerce_int_clamped(val: Any, lo: int, hi: int, default: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _coerce_float_nonneg(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, parsed)


_BOOL_USER_SETTINGS = (
    "auto_copy_share_link",
    "hide_legacy_cross_copy_controls",
    "auto_start_minimized",
    "clipboard_watch",
    "notify_on_done",
    "minimize_to_tray",
    "auto_resume_on_startup",
    "export_google_docs",
    "verify_md5",
    "gallery_mode",
)


def coerce_user_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and coerce known settings keys present in patch without touching unrelated keys."""
    cleaned = dict(patch or {})
    if "pixel_cache_max_mb" in cleaned:
        cleaned["pixel_cache_max_mb"] = _coerce_int_clamped(cleaned["pixel_cache_max_mb"], 100, 200, 150)
    if "gallery_thumb_size" in cleaned:
        cleaned["gallery_thumb_size"] = _coerce_int_clamped(cleaned["gallery_thumb_size"], 140, 320, 200)
    if "lb_slideshow_sec" in cleaned:
        sec = _coerce_int_clamped(cleaned["lb_slideshow_sec"], 2, 10, 3)
        cleaned["lb_slideshow_sec"] = sec if sec in (2, 3, 5, 10) else 3
    if "custom_workers" in cleaned:
        cleaned["custom_workers"] = _coerce_int_clamped(cleaned["custom_workers"], 1, 16, 6)
    if "upload_workers" in cleaned:
        cleaned["upload_workers"] = _coerce_int_clamped(cleaned["upload_workers"], 1, 12, 4)
    if "reserve_bandwidth_pct" in cleaned:
        cleaned["reserve_bandwidth_pct"] = _coerce_int_clamped(cleaned["reserve_bandwidth_pct"], 0, 60, 20)
    if "max_speed_mbps" in cleaned:
        cleaned["max_speed_mbps"] = _coerce_float_nonneg(cleaned["max_speed_mbps"], 0.0)
    if "local_editor_mode" in cleaned:
        mode = cleaned["local_editor_mode"]
        cleaned["local_editor_mode"] = mode if mode in ("default", "path", "bundle_id") else "default"
    for key in _BOOL_USER_SETTINGS:
        if key in cleaned:
            cleaned[key] = bool(cleaned[key])
    return cleaned


def load_settings() -> dict[str, Any]:
    """Load persisted settings from disk."""
    cfg_file = get_config_dir() / "settings.json"
    default_dir = get_default_download_dir()
    defaults: dict[str, Any] = {
        "download_dir": default_dir,
        "recent_dirs": [default_dir],
        "speed_mode": "auto",
        "custom_workers": 6,
        "upload_workers": 4,
        "upload_conflict_mode": "ask",  # "ask" | "skip_same" | "skip_all" | "overwrite" | "keep_both"
        "upload_conflict_ask_init": True,
        "api_key": "",
        "duplicate_mode": "rename",  # "rename" | "smart_sync" | "skip" | "overwrite"
        "export_google_docs": True,
        "verify_md5": True,
        "max_speed_mbps": 0,  # 0 = unlimited
        "reserve_bandwidth_pct": 20,  # % reserved for other apps in auto mode
        "clipboard_watch": True,
        "notify_on_done": True,
        "minimize_to_tray": True,
        "auto_start_minimized": False,
        "auto_resume_on_startup": True,
        "auto_shutdown_mode": "off",  # "off" | "sleep" | "shutdown"
        "window_width": 1160,
        "window_height": 800,
        "window_x": None,
        "window_y": None,
        "active_tab": "download",  # "download" | "explorer"
        "exp_view_mode": "md",
        "exp_sort_by": "name",
        "exp_sort_dir": "asc",
        "logs_expanded": False,
        "upload_panel_height": 210,
        "exp_last_stack": [{"id": "root", "name": "My Drive"}],
        "exp_last_account": "",
        # PhotoDrive UI state defaults
        "gallery_mode": False,
        "gallery_thumb_size": 200,
        "gallery_fit_mode": "contain",
        "gallery_media_filter": "all",
        "lb_slideshow_sec": 3,
        # PhotoDrive user settings defaults
        "pixel_cache_max_mb": 150,
        "edit_cache_dir": "",
        "local_editor_path": "",
        "local_editor_mode": "default",
        "auto_copy_share_link": True,
        "hide_legacy_cross_copy_controls": True,
        "drivelink_exe_path": "",
    }
    if cfg_file.exists():
        try:
            with cfg_file.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                had_ask_init = bool(data.get("upload_conflict_ask_init"))
                defaults.update(data)
                if not had_ask_init and defaults.get("upload_conflict_mode") == "skip_same":
                    defaults["upload_conflict_mode"] = "ask"
                defaults["upload_conflict_ask_init"] = True
        except Exception:
            pass
    numeric_defaults = {
        k: defaults[k]
        for k in (
            "pixel_cache_max_mb",
            "gallery_thumb_size",
            "lb_slideshow_sec",
            "custom_workers",
            "upload_workers",
            "reserve_bandwidth_pct",
            "max_speed_mbps",
        )
    }
    defaults.update(coerce_user_settings(numeric_defaults))
    if not defaults.get("download_dir"):
        defaults["download_dir"] = str(get_default_download_dir())
    if not isinstance(defaults.get("recent_dirs"), list) or not defaults["recent_dirs"]:
        defaults["recent_dirs"] = [defaults["download_dir"]]
    return defaults


def atomic_write_json(
    path: Path,
    data: Any,
    indent: int | None = 2,
    mode: int | None = None,
) -> None:
    """Write JSON data to path atomically via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
    kwargs: dict[str, Any] = {"ensure_ascii": False}
    if indent is None:
        kwargs["separators"] = (",", ":")
    else:
        kwargs["indent"] = indent
    try:
        if mode is not None and os.name == "posix":
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            try:
                fchmod = getattr(os, "fchmod", None)
                if fchmod is not None:
                    fchmod(fd, mode)
                f = os.fdopen(fd, "w", encoding="utf-8")
            except Exception:
                os.close(fd)
                raise
            with f:
                json.dump(data, f, **kwargs)
                f.flush()
        else:
            with tmp_file.open("w", encoding="utf-8") as f:
                json.dump(data, f, **kwargs)
                f.flush()
        os.replace(tmp_file, path)
    except Exception:
        tmp_file.unlink(missing_ok=True)
        raise


def save_settings(settings: dict[str, Any]) -> None:
    """Persist settings to disk atomically and thread-safely."""
    with _SETTINGS_LOCK:
        snapshot = dict(settings)
        atomic_write_json(get_config_dir() / "settings.json", snapshot, indent=2)


def estimate_eta_seconds(
    remaining_bytes: int,
    ema_speed_bps: float,
    session_bytes: int = 0,
    session_elapsed_sec: float = 0.0,
) -> float:
    """Estimate smooth remaining transfer time (seconds) blending EMA and session average speed."""
    if remaining_bytes <= 0:
        return 0.0
    session_avg = (
        session_bytes / session_elapsed_sec
        if session_elapsed_sec >= 3.0 and session_bytes > 0
        else 0.0
    )
    if ema_speed_bps > 0 and session_avg > 0:
        eff_speed = 0.65 * ema_speed_bps + 0.35 * session_avg
    else:
        eff_speed = ema_speed_bps or session_avg
    if eff_speed <= 0:
        return 0.0
    return remaining_bytes / eff_speed


def format_duration_vi(seconds: float) -> str:
    """Format duration in seconds into a concise Vietnamese string."""
    if seconds <= 0:
        return "0s"
    total = max(1, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days} ngày {hours}g" if hours > 0 else f"{days} ngày"
    if hours > 0:
        return f"{hours}g {mins:02d}p" if mins > 0 else f"{hours}g"
    return f"{mins}p {secs:02d}s" if secs > 0 else f"{mins}p"


_IPV4_LOCK = threading.Lock()
_IPV4_FORCED = False


def maybe_enable_ipv4_fallback(exc: BaseException) -> bool:
    """
    If a network error indicates a broken IPv6 route (e.g. Windows WinError 10060 / ConnectTimeout),
    switch urllib3/requests to IPv4-only once for the remainder of the process.
    Returns True on the first transition so callers can log a single notice.
    """
    global _IPV4_FORCED
    msg = str(exc).lower()
    is_connect_timeout = any(
        needle in msg
        for needle in (
            "10060",
            "10065",
            "connecttimeout",
            "timed out",
            "network is unreachable",
            "host is unreachable",
        )
    )
    if not is_connect_timeout:
        return False
    with _IPV4_LOCK:
        if _IPV4_FORCED:
            return False
        try:
            import urllib3.util.connection as urllib3_cn

            urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
            _IPV4_FORCED = True
            return True
        except Exception:
            return False


def format_network_error_vi(exc: BaseException) -> str:
    """Return a concise, human-friendly Vietnamese error message for common socket errors."""
    raw = str(exc)
    low = raw.lower()
    if "10060" in low or "connecttimeout" in low or "timed out" in low:
        return "Quá thời gian kết nối tới Google Drive (WinError 10060). Hãy bấm 'Thử lại' hoặc kiểm tra mạng/VPN."
    if "10054" in low or "connection aborted" in low or "remotedisconnected" in low:
        return "Kết nối tới Google Drive bị ngắt đột ngột. Hãy bấm 'Thử lại' để tiếp tục."
    if "11001" in low or "getaddrinfo failed" in low or "name resolution" in low:
        return "Không phân giải được tên miền Google Drive (kiểm tra kết nối Internet / DNS)."
    return raw
