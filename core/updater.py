"""Disabled upstream DriveFlow auto-updater safety stub for PhotoDrive."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from core.config import APP_VERSION


def record_download_hit(url_or_filename: str, timeout: float = 2.0) -> bool:
    """Disabled in PhotoDrive: never send external telemetry."""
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


def check_for_updates(
    current_version: str = APP_VERSION,
    timeout: int = 8,
    prefer_r2_only: bool = False,
) -> dict[str, Any]:
    """Disabled in PhotoDrive so upstream DriveFlow releases never overwrite PhotoDrive."""
    ver = current_version or APP_VERSION
    return {
        "ok": True,
        "has_update": False,
        "disabled": True,
        "current_version": ver,
        "latest_version": ver,
    }


def get_update_dir() -> Path:
    return Path(tempfile.gettempdir()) / "DriveFlow-Update"


def cleanup_old_installers(
    keep_path: Optional[Path] = None,
    update_dir: Optional[Path] = None,
) -> int:
    """Remove leftover DriveFlow installer files (.exe/.dmg/.part/.tmp) except optional keep_path."""
    target_dir = update_dir or get_update_dir()
    if target_dir.is_symlink() or target_dir.is_junction() or not target_dir.exists() or not target_dir.is_dir():
        return 0
    keep_resolved: Optional[Path] = None
    if keep_path is not None:
        try:
            keep_resolved = keep_path.resolve()
        except Exception:
            keep_resolved = keep_path

    removed = 0
    for entry in target_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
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
    """Disabled in PhotoDrive: never download upstream DriveFlow installers."""
    raise RuntimeError("Auto-updater is disabled in PhotoDrive.")


def launch_windows_installer(installer_path: Path, autostart_enabled: bool = True) -> None:
    """Disabled in PhotoDrive: never spawn upstream DriveFlow installers."""
    raise RuntimeError("Auto-updater is disabled in PhotoDrive.")
