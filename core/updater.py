"""GitHub Releases auto-update checker & 1-click Windows silent installer launcher."""

from __future__ import annotations

import platform
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from core.config import APP_VERSION, maybe_enable_ipv4_fallback

GITHUB_REPO = "hoangdiep99/DriveFlow"
LANDING_PAGE_URL = "https://hoangdiep99.github.io/DriveFlow/"
R2_MIRROR_BASE = "https://pub-aee4bd130ff54b7b98e4ea7eb853fea5.r2.dev"
COUNTER_BASE = "https://driveflow-counter.diephoang1295-801.workers.dev"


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


def _source_label(url: str) -> str:
    low = (url or "").lower()
    if "r2.dev" in low or "cloudflare" in low:
        return "Cloudflare R2"
    if "github" in low or "githubusercontent" in low:
        return "GitHub Releases"
    host = urlparse(url).netloc
    return host or "Máy chủ tải"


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
    """Disabled in PhotoDrive: never download upstream DriveFlow installers."""
    raise RuntimeError("Auto-updater is disabled in PhotoDrive.")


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
    """Disabled in PhotoDrive: never spawn upstream DriveFlow installers."""
    raise RuntimeError("Auto-updater is disabled in PhotoDrive.")
