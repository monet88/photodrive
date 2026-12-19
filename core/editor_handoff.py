"""One-way Local Editor Handoff and separated Edit Cache (ADR-0002)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import stat
import subprocess
import threading
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import requests

from core.config import (
    _WINDOWS_RESERVED,
    FOLDER_MIME,
    SHORTCUT_MIME,
    atomic_write_json,
    get_default_edit_cache_dir,
)
from core.drive_parser import is_valid_drive_id, is_valid_resource_key
from core.retry import RetryPolicy, execute_with_retry

logger = logging.getLogger(__name__)

_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*]')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_MAX_PATH_BUDGET = 240
_SUBPROCESS_TIMEOUT_SEC = 15
_INDEX_FILENAME = ".edit_cache_index.json"
_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_WORKSPACE_MIME_PREFIX = "application/vnd.google-apps."
_TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
_ABUSE_REASONS = frozenset({"cannotDownloadAbusiveFile", "abuse"})

# Explicit allowlist matching core/pixel_cache.py and ui/gallery.js (raster + RAW Assets).
ALLOWED_EDIT_CACHE_EXTENSIONS: frozenset[str] = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
    ".tif", ".tiff", ".heic", ".heif", ".avif",
    ".cr3", ".cr2", ".arw", ".nef", ".nrw", ".dng", ".psd",
    ".psb", ".raf", ".orf", ".rw2", ".pef", ".srw", ".3fr", ".iiq",
})


def is_allowed_edit_extension(name: str | Path) -> bool:
    """Return True only when name ends with an allowlisted raster or RAW Asset extension."""
    cleaned = str(name or "").strip().rstrip(" .")
    if not cleaned:
        return False
    _, ext = os.path.splitext(cleaned)
    return ext.lower() in ALLOWED_EDIT_CACHE_EXTENSIONS


def _normalize_account(account_email: str = "") -> str:
    return (account_email or "").strip().lower()


def _account_partition_segment(account_email: str = "") -> str:
    """Derive a short, collision-free directory segment for a normalized account email."""
    norm = _normalize_account(account_email)
    digest = hashlib.sha256((norm or "__anonymous__").encode("utf-8")).hexdigest()[:12]
    if not norm:
        return f"acct_default_{digest}"
    local = norm.split("@", 1)[0]
    safe = sanitize_edit_segment(local, fallback="acct", max_bytes=16)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", safe).strip("._-") or "acct"
    return f"acct_{safe[:12]}_{digest}"


_IO_REPARSE_TAG_SYMLINK = 0xA000000C
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def _is_link_or_reparse(path: Path) -> bool:
    """Return True if path is a symlink or a Windows directory junction/symlink reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction) and is_junction(path):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0)
    if not (reparse_flag and (file_attrs & reparse_flag)):
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    # Cloud placeholders (OneDrive/iCloud IO_REPARSE_TAG_CLOUD*) are regular synced files, not links.
    return tag in (0, _IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT)


def _assert_contained_cache_path(path: Path, cache_root: Path, *, allow_root: bool = False) -> Path:
    """Reject symlinks/reparse points under cache_root and enforce strict containment."""
    if _is_link_or_reparse(cache_root):
        raise ValueError("Thư mục Edit Cache không được là symlink.")
    root_abs = os.path.abspath(str(cache_root))
    path_abs = os.path.abspath(str(path))
    try:
        rel = os.path.relpath(path_abs, root_abs)
    except ValueError as exc:
        raise ValueError("Đường dẫn nằm ngoài Edit Cache.") from exc
    if rel == "..":
        raise ValueError("Đường dẫn nằm ngoài Edit Cache.")
    if rel == ".":
        if not allow_root:
            raise ValueError("Đường dẫn không hợp lệ trong Edit Cache.")
        return Path(path_abs)
    rel_path = Path(rel)
    if rel_path.parts and rel_path.parts[0] == "..":
        raise ValueError("Đường dẫn nằm ngoài Edit Cache.")

    cur = Path(root_abs)
    for part in rel_path.parts:
        cur = cur / part
        if _is_link_or_reparse(cur):
            raise ValueError("Từ chối truy cập symlink trong Edit Cache.")

    root_str = str(cache_root.resolve(strict=False))
    cand_str = str(Path(path_abs).resolve(strict=False))
    if root_str.startswith("\\\\?\\"):
        root_str = root_str[4:]
    if cand_str.startswith("\\\\?\\"):
        cand_str = cand_str[4:]
    root_norm = Path(os.path.normcase(root_str))
    cand_norm = Path(os.path.normcase(cand_str))
    if cand_norm == root_norm and not allow_root:
        raise ValueError("Đường dẫn không hợp lệ trong Edit Cache.")
    if not cand_norm.is_relative_to(root_norm):
        raise ValueError("Đường dẫn vượt khỏi phạm vi Edit Cache.")
    return Path(path_abs)


def _reap_process(handle: Any) -> None:
    """Reap a spawned child process on a daemon thread so POSIX exits do not leave zombies."""
    wait_fn = getattr(handle, "wait", None)
    if not callable(wait_fn):
        return

    def _waiter() -> None:
        try:
            wait_fn()
        except Exception:
            pass

    threading.Thread(target=_waiter, name="pd-proc-reaper", daemon=True).start()


def _spawn_detached(proc: Any, argv: list[str], *, system: str) -> Any:
    """Spawn an OS process with shell=False, detached on POSIX, without CREATE_NO_WINDOW on Windows."""
    kwargs: dict[str, Any] = {
        "shell": False,
        "close_fds": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if system != "Windows":
        kwargs["start_new_session"] = True
    handle = proc.popen(argv, **kwargs)
    _reap_process(handle)
    return handle


def _safe_unlink_entry(path: Path) -> None:
    """Remove a file, symlink, Windows junction, or empty directory without following symlinks."""
    if _is_link_or_reparse(path):
        try:
            path.unlink()
        except (IsADirectoryError, PermissionError):
            os.rmdir(path)
        return
    if path.is_dir():
        path.rmdir()
    else:
        path.unlink()


def validate_edit_cache_dir(
    candidate: str | Path,
    download_dir: str | Path = "",
) -> tuple[bool, str]:
    """Ensure Edit Cache stays outside filesystem/home roots, non-symlink, and separate from download_dir."""
    raw = str(candidate or "").strip()
    if not raw:
        return False, "Thư mục Edit Cache không được để trống."
    cand_raw = Path(raw).expanduser()
    if _is_link_or_reparse(cand_raw):
        return False, "Thư mục Edit Cache không được là symlink."
    cand = cand_raw.resolve(strict=False)
    if cand == cand.parent:
        return False, "Không thể đặt Edit Cache làm thư mục gốc ổ đĩa."
    if cand == Path.home().resolve(strict=False):
        return False, "Không thể đặt Edit Cache trùng thư mục người dùng."
    dl_raw = str(download_dir or "").strip()
    if dl_raw:
        dl = Path(dl_raw).expanduser().resolve(strict=False)
        cand_norm = Path(os.path.normcase(str(cand)))
        dl_norm = Path(os.path.normcase(str(dl)))
        if cand_norm == dl_norm or cand_norm.is_relative_to(dl_norm) or dl_norm.is_relative_to(cand_norm):
            return False, "Thư mục Edit Cache phải tách biệt hoàn toàn với thư mục tải xuống (download_dir)."
    return True, ""


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text so its UTF-8 encoding does not exceed max_bytes."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = encoded[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _guard_reserved_stem(name: str) -> str:
    """Prefix Windows reserved device names (including space-padded stems)."""
    stem, dot, ext = name.partition(".")
    if stem.strip(" .").upper() in _WINDOWS_RESERVED:
        return f"_{stem}{dot}{ext}"
    return name


def sanitize_edit_segment(name: str, fallback: str = "untitled", max_bytes: int = 180) -> str:
    """Sanitize a single folder or file segment for Windows and macOS Edit Cache paths."""
    raw = unicodedata.normalize("NFC", str(name or ""))
    cleaned = _CONTROL_RE.sub("", raw)
    cleaned = _ILLEGAL_RE.sub("_", cleaned)
    cleaned = cleaned.rstrip(" .")
    if not cleaned:
        return fallback

    cleaned = _guard_reserved_stem(cleaned)

    if len(cleaned.encode("utf-8")) > max_bytes:
        if "." in cleaned:
            base, ext = os.path.splitext(cleaned)
            ext_bytes = len(ext.encode("utf-8"))
            if ext_bytes < max_bytes:
                base = _truncate_utf8(base, max_bytes - ext_bytes).rstrip(" .")
                cleaned = f"{base}{ext}" if base else f"{fallback}{ext}"
            else:
                cleaned = _truncate_utf8(cleaned, max_bytes)
        else:
            cleaned = _truncate_utf8(cleaned, max_bytes)

    cleaned = cleaned.rstrip(" .")
    if not cleaned or cleaned.startswith(".") and len(cleaned) == 1:
        return fallback
    cleaned = _guard_reserved_stem(cleaned)
    return cleaned or fallback


def _sanitize_id_tag(raw_id: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw_id or "")).strip("._-")
    return cleaned[:6] or fallback


def build_edit_cache_target(
    *,
    cache_root: Path,
    folder_id: str,
    folder_name: str,
    file_id: str,
    filename: str,
    account_email: str = "",
    existing_owner_fn: Callable[[Path], str | None] | None = None,
    max_total_chars: int = _WINDOWS_MAX_PATH_BUDGET,
) -> Path:
    """Build a collision-safe, account-partitioned, MAX_PATH-budgeted destination path inside Edit Cache."""
    fid_tag = _sanitize_id_tag(file_id, "file")
    dir_tag = _sanitize_id_tag(folder_id, "root")

    root_str = str(cache_root).rstrip("\\/")
    if root_str.startswith("\\\\?\\"):
        root_str = root_str[4:]
    clean_root = Path(root_str)
    effective_root = clean_root / _account_partition_segment(account_email)
    eff_root_str = str(effective_root).rstrip("\\/")

    # Budget: effective_root + "/" + folder_seg + "/" + file_seg <= max_total_chars
    available = max(40, max_total_chars - len(eff_root_str) - 2)
    folder_budget = min(64, max(20, available // 3))
    folder_base_budget = max(8, folder_budget - len(dir_tag) - 1)
    folder_base = sanitize_edit_segment(folder_name or "My Drive", fallback="My Drive", max_bytes=folder_base_budget)
    if len(folder_base) > folder_base_budget:
        folder_base = folder_base[:folder_base_budget].rstrip(" .") or "folder"
    folder_seg = f"{folder_base}_{dir_tag}"

    file_budget = max(20, available - len(folder_seg))
    file_seg = sanitize_edit_segment(filename or "untitled", fallback="untitled", max_bytes=file_budget)
    if len(file_seg) > file_budget:
        base, ext = os.path.splitext(file_seg)
        keep = max(4, file_budget - len(ext))
        file_seg = sanitize_edit_segment(f"{base[:keep]}{ext}", fallback="untitled", max_bytes=file_budget)

    if not is_allowed_edit_extension(file_seg):
        raise ValueError(f"Định dạng file '{filename}' không được hỗ trợ trong Edit Cache.")

    folder_dir = effective_root / folder_seg
    candidate = folder_dir / file_seg

    if existing_owner_fn is not None:
        owner = existing_owner_fn(candidate)
        if owner is not None and owner != file_id:
            base, ext = os.path.splitext(file_seg)
            safe_ext = re.sub(r"[^A-Za-z0-9._-]+", "_", ext).rstrip(" .")
            suffix = f"_{fid_tag}"
            max_stem = max(4, file_budget - len(safe_ext.encode("utf-8")) - len(suffix.encode("utf-8")))
            stem_trunc = _truncate_utf8(base, max_stem).rstrip(" .") or "file"
            disambig = sanitize_edit_segment(
                f"{stem_trunc}{suffix}{safe_ext}",
                fallback=f"file{suffix}{safe_ext}",
                max_bytes=file_budget,
            )
            candidate = folder_dir / disambig

    _assert_contained_cache_path(candidate, effective_root)
    return candidate


def _disambiguate_from_base(
    orig_dest: Path,
    file_id: str,
    find_owner: Callable[[Path], str | None],
    *,
    max_total_chars: int = _WINDOWS_MAX_PATH_BUDGET,
) -> Path:
    """Resolve same-prefix collisions from the original truncated base stem within OS path budgets."""
    orig_base, orig_ext = os.path.splitext(orig_dest.name)
    parent_str = str(orig_dest.parent).rstrip("\\/")
    file_budget = max(16, max_total_chars - len(parent_str) - 1)
    for dup_n in range(2, 1000):
        suffix = f"_{dup_n}"
        ext_bytes = len(orig_ext.encode("utf-8"))
        suf_bytes = len(suffix.encode("utf-8"))
        max_stem = max(1, file_budget - ext_bytes - suf_bytes)
        stem_trunc = _truncate_utf8(orig_base, max_stem).rstrip(" .") or "file"
        candidate_name = sanitize_edit_segment(
            f"{stem_trunc}{suffix}{orig_ext}",
            fallback=f"file{suffix}{orig_ext}",
            max_bytes=file_budget,
        )
        candidate = orig_dest.with_name(candidate_name)
        if find_owner(candidate) in (None, file_id):
            return candidate
    raise ValueError(f"Không thể tạo tên file không trùng lặp cho '{orig_dest.name}'.")


class _DefaultProcessRunner:
    """Default OS process launcher (injectable for Seam 2 unit tests)."""

    @property
    def system(self) -> str:
        return platform.system()

    def popen(self, argv: list[str], **kwargs: Any) -> Any:
        return subprocess.Popen(argv, **kwargs)

    def startfile(self, path: str) -> None:
        os.startfile(path)  # type: ignore[attr-defined]

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return subprocess.run(argv, **kwargs)


_DEFAULT_RUNNER = _DefaultProcessRunner()


def _clean_abs_path(local_path: Path | str) -> str:
    """Return resolved path string without Windows extended-length \\\\?\\ prefix."""
    resolved = str(Path(local_path).resolve())
    if resolved.startswith("\\\\?\\"):
        resolved = resolved[4:]
    return resolved


def launch_in_editor(
    local_path: Path | str,
    *,
    editor_mode: str = "default",
    editor_path: str = "",
    runner: Any = None,
) -> dict[str, Any]:
    """Open a validated local raster/RAW file in the configured editor with shell=False and no silent fallback."""
    p = Path(local_path)
    if not is_allowed_edit_extension(p.name):
        return {"ok": False, "error": f"Định dạng file '{p.name}' không được phép mở trong Editor."}
    if _is_link_or_reparse(p):
        return {"ok": False, "error": f"Từ chối mở symlink: {p.name}"}
    if not p.is_file():
        return {"ok": False, "error": f"Không tìm thấy file cục bộ: {p}"}

    abs_path = _clean_abs_path(p)
    proc = runner or _DEFAULT_RUNNER
    system = getattr(proc, "system", platform.system())
    mode = (editor_mode or "default").strip().lower()
    ed = (editor_path or "").strip()

    try:
        if system == "Windows":
            if mode == "path":
                if not ed or not ed.lower().endswith(".exe") or not Path(ed).is_file():
                    return {"ok": False, "error": f"Trình chỉnh sửa không hợp lệ hoặc không tồn tại: {ed}"}
                _spawn_detached(proc, [_clean_abs_path(ed), abs_path], system=system)
                return {"ok": True, "path": abs_path}
            if mode == "bundle_id":
                return {"ok": False, "error": "Chế độ Bundle ID chỉ hỗ trợ trên macOS."}
            if mode != "default":
                return {"ok": False, "error": f"Chế độ Editor không hợp lệ: {mode}"}
            proc.startfile(abs_path)
            return {"ok": True, "path": abs_path}

        if system == "Darwin":
            if mode == "bundle_id":
                if not ed:
                    return {"ok": False, "error": "Chưa cấu hình Bundle ID cho trình chỉnh sửa."}
                res = proc.run(
                    ["open", "-b", ed, "--", abs_path],
                    shell=False,
                    check=False,
                    timeout=_SUBPROCESS_TIMEOUT_SEC,
                )
                if getattr(res, "returncode", 1) != 0:
                    return {"ok": False, "error": f"Không thể mở ứng dụng theo Bundle ID '{ed}'."}
                return {"ok": True, "path": abs_path}
            if mode == "path":
                if not ed:
                    return {"ok": False, "error": "Chưa cấu hình đường dẫn ứng dụng trên macOS."}
                res = proc.run(
                    ["open", "-a", ed, "--", abs_path],
                    shell=False,
                    check=False,
                    timeout=_SUBPROCESS_TIMEOUT_SEC,
                )
                if getattr(res, "returncode", 1) != 0:
                    return {"ok": False, "error": f"Không thể mở ứng dụng '{ed}'."}
                return {"ok": True, "path": abs_path}
            if mode != "default":
                return {"ok": False, "error": f"Chế độ Editor không hợp lệ: {mode}"}
            res = proc.run(
                ["open", "--", abs_path],
                shell=False,
                check=False,
                timeout=_SUBPROCESS_TIMEOUT_SEC,
            )
            if getattr(res, "returncode", 1) != 0:
                return {"ok": False, "error": "Không thể mở file bằng ứng dụng mặc định trên macOS."}
            return {"ok": True, "path": abs_path}

        # Linux / other POSIX
        if mode == "bundle_id":
            return {"ok": False, "error": "Chế độ Bundle ID chỉ hỗ trợ trên macOS."}
        if mode == "path":
            if not ed or not Path(ed).is_file() or (os.name == "posix" and not os.access(ed, os.X_OK)):
                return {"ok": False, "error": f"Trình chỉnh sửa không hợp lệ hoặc không thể thực thi: {ed}"}
            _spawn_detached(proc, [_clean_abs_path(ed), "--", abs_path], system=system)
            return {"ok": True, "path": abs_path}
        if mode != "default":
            return {"ok": False, "error": f"Chế độ Editor không hợp lệ: {mode}"}
        _spawn_detached(proc, ["xdg-open", abs_path], system=system)
        return {"ok": True, "path": abs_path}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Quá thời gian chờ mở trình chỉnh sửa."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def reveal_in_file_manager(local_path: Path | str, *, runner: Any = None) -> dict[str, Any]:
    """Reveal a local file in Windows Explorer, macOS Finder, or Linux file manager (shell=False)."""
    p = Path(local_path)
    if not p.exists():
        return {"ok": False, "error": f"Không tìm thấy đường dẫn cục bộ: {p}"}

    abs_path = _clean_abs_path(p)
    proc = runner or _DEFAULT_RUNNER
    system = getattr(proc, "system", platform.system())

    try:
        if system == "Windows":
            _spawn_detached(proc, ["explorer", "/select,", abs_path], system=system)
            return {"ok": True, "path": abs_path}
        if system == "Darwin":
            res = proc.run(
                ["open", "-R", "--", abs_path],
                shell=False,
                check=False,
                timeout=_SUBPROCESS_TIMEOUT_SEC,
            )
            if getattr(res, "returncode", 1) != 0:
                return {"ok": False, "error": "Không thể mở Finder."}
            return {"ok": True, "path": abs_path}
        target = abs_path if p.is_dir() else str(Path(abs_path).parent)
        _spawn_detached(proc, ["xdg-open", target], system=system)
        return {"ok": True, "path": abs_path}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Quá thời gian chờ mở trình quản lý file."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def detect_windows_editors(
    *,
    env: dict[str, str] | None = None,
    program_files_dirs: list[Path] | None = None,
    registry_reader: Callable[[], list[str]] | None = None,
    is_file_fn: Callable[[str], bool] | None = None,
    system_fn: Callable[[], str] | None = None,
) -> list[dict[str, str]]:
    """Auto-detect Adobe Photoshop and Lightroom executables on Windows."""
    if (system_fn or platform.system)() != "Windows":
        return []
    is_file = is_file_fn or os.path.isfile
    env_map = env if env is not None else os.environ
    roots = program_files_dirs
    if roots is None:
        roots = [
            Path(p)
            for p in (env_map.get("ProgramFiles"), env_map.get("ProgramFiles(x86)"))
            if p
        ]

    candidates: list[str] = []
    for root in roots:
        adobe_dir = root / "Adobe"
        try:
            if adobe_dir.is_dir():
                for sub in sorted(adobe_dir.iterdir()):
                    if not sub.is_dir():
                        continue
                    low = sub.name.lower()
                    if "photoshop" in low:
                        candidates.append(str(sub / "Photoshop.exe"))
                    elif "lightroom" in low:
                        candidates.append(str(sub / "Lightroom.exe"))
                        candidates.append(str(sub / "lightroom.exe"))
        except OSError:
            pass

    if registry_reader is not None:
        candidates.extend(registry_reader() or [])
    else:
        try:
            import winreg as _winreg

            reg: Any = _winreg
            for root_hive in (reg.HKEY_LOCAL_MACHINE, reg.HKEY_CURRENT_USER):
                for exe_name in ("Photoshop.exe", "Lightroom.exe"):
                    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
                    try:
                        with reg.OpenKey(root_hive, subkey) as k:
                            val, _ = reg.QueryValueEx(k, "")
                            if val:
                                candidates.append(str(val).strip('"'))
                    except OSError:
                        pass
        except ImportError:
            pass

    seen: set[str] = set()
    found: list[dict[str, str]] = []
    for raw in candidates:
        cleaned = str(raw or "").strip()
        if not cleaned or not is_file(cleaned):
            continue
        norm = os.path.normcase(cleaned)
        if norm in seen:
            continue
        seen.add(norm)
        low = Path(cleaned).name.lower()
        label = "Adobe Photoshop" if "photoshop" in low else "Adobe Lightroom"
        found.append({"label": label, "path": cleaned})
    return found


def _compute_file_md5(path: Path) -> str:
    """Compute hex MD5 digest of a local file in 64 KiB chunks."""
    h = hashlib.md5()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class EditCacheIndex:
    """Thread-safe, atomically persisted index at <edit_cache_root>/.edit_cache_index.json."""

    def __init__(self, cache_root: Path) -> None:
        self._root = cache_root
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def index_path(self) -> Path:
        return self._root / _INDEX_FILENAME

    @staticmethod
    def _key(account_email: str, file_id: str) -> str:
        acct = (account_email or "").strip().lower()
        return f"{acct}::{file_id}"

    def _load(self) -> None:
        p = self.index_path
        if _is_link_or_reparse(p) or not p.is_file():
            self._entries = {}
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self._entries = dict(data["entries"])
            elif isinstance(data, dict):
                self._entries = dict(data)
        except Exception:
            self._entries = {}

    def _save_locked(self) -> None:
        if _is_link_or_reparse(self.index_path):
            raise ValueError("File chỉ mục Edit Cache không được là symlink.")
        atomic_write_json(self.index_path, {"version": 1, "entries": self._entries}, indent=2, mode=0o600)

    def get(self, account_email: str, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(self._key(account_email, file_id))
            return dict(entry) if isinstance(entry, dict) else None

    def find_owner_for_path(self, candidate: Path, account_email: str | None = None) -> str | None:
        norm = os.path.normcase(_clean_abs_path(candidate))
        acct_filter = _normalize_account(account_email) if account_email is not None else None
        with self._lock:
            for key, entry in self._entries.items():
                if not isinstance(entry, dict):
                    continue
                if acct_filter is not None:
                    entry_acct = _normalize_account(str(entry.get("account_email") or ""))
                    if not entry_acct and "::" in key:
                        entry_acct = key.split("::", 1)[0]
                    if entry_acct != acct_filter:
                        continue
                lp = str(entry.get("local_path") or "")
                if lp and os.path.normcase(_clean_abs_path(lp)) == norm:
                    return str(entry.get("file_id") or "")
        return None

    def upsert(self, account_email: str, file_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._entries[self._key(account_email, file_id)] = dict(record)
            self._save_locked()

    def clear(self, account_email: str = "", *, keep_existing: bool = False) -> None:
        acct_filter = _normalize_account(account_email) if account_email else ""
        with self._lock:
            next_entries: dict[str, dict[str, Any]] = {}
            for key, entry in self._entries.items():
                if acct_filter:
                    entry_acct = _normalize_account(str(entry.get("account_email") or "")) if isinstance(entry, dict) else ""
                    if not entry_acct and "::" in key:
                        entry_acct = key.split("::", 1)[0]
                    if entry_acct != acct_filter:
                        next_entries[key] = entry
                        continue
                if keep_existing and isinstance(entry, dict):
                    lp = str(entry.get("local_path") or "")
                    if lp and os.path.lexists(lp):
                        next_entries[key] = entry
            self._entries = next_entries
            self._save_locked()


class EditorHandoffManager:
    """Manages one-way Local Editor Handoff downloads, MD5 reuse, conflicts, and OS launch."""

    def __init__(
        self,
        *,
        auth: Any,
        settings: dict[str, Any],
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        session_factory: Callable[[], Any] | None = None,
        runner: Any = None,
    ) -> None:
        self._auth = auth
        self._settings = settings
        self._on_event = on_event
        self._session_factory = session_factory or requests.Session
        self._runner = runner
        self._retry_policy = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=4.0)
        self._active_cancels: dict[str, threading.Event] = {}
        self._active_accounts: dict[str, str] = {}
        self._cancel_lock = threading.Lock()
        self._plan_lock = threading.Lock()
        self._path_locks_guard = threading.Lock()
        self._path_locks: dict[str, threading.Lock] = {}
        self._index_lock = threading.Lock()
        self._index_root: Path | None = None
        self._index: EditCacheIndex | None = None

    def _resolve_account_email(self, account_email: str = "") -> str:
        raw = str(account_email or "").strip()
        if not raw and self._auth is not None:
            getter = getattr(self._auth, "get_active_email", None)
            if callable(getter):
                raw = str(getter() or "").strip()
        return _normalize_account(raw)

    def _get_path_lock(self, path: Path) -> threading.Lock:
        key = os.path.normcase(os.path.abspath(str(path)))
        with self._path_locks_guard:
            lock = self._path_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._path_locks[key] = lock
            return lock

    def resolve_cache_root(self) -> Path:
        custom = str(self._settings.get("edit_cache_dir") or "").strip()
        root = Path(custom).expanduser() if custom else get_default_edit_cache_dir()
        ok, err = validate_edit_cache_dir(root, str(self._settings.get("download_dir") or ""))
        if not ok:
            raise ValueError(err)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _account_dir(self, cache_root: Path, account_email: str) -> Path:
        acct_dir = cache_root / _account_partition_segment(account_email)
        return _assert_contained_cache_path(acct_dir, cache_root)

    def _get_index(self) -> EditCacheIndex:
        root = self.resolve_cache_root()
        with self._index_lock:
            if self._index is None or self._index_root != root:
                self._index = EditCacheIndex(root)
                self._index_root = root
            return self._index

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event_type, payload)
            except Exception as exc:
                logger.debug("editor_handoff event emit failed: %s", exc)

    def stats(self, account_email: str = "") -> dict[str, Any]:
        try:
            root = self.resolve_cache_root()
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "path": "", "used_bytes": 0, "count": 0}
        acct_filter = _normalize_account(account_email) if account_email else ""
        try:
            scan_root = self._account_dir(root, acct_filter) if acct_filter else root
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "path": str(root), "used_bytes": 0, "count": 0}
        used_bytes = 0
        count = 0
        if scan_root.exists() and not _is_link_or_reparse(scan_root):
            for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
                dp = Path(dirpath)
                dirnames[:] = [d for d in dirnames if not _is_link_or_reparse(dp / d)]
                for fname in filenames:
                    if fname == _INDEX_FILENAME or ".part." in fname or ".tmp." in fname:
                        continue
                    fp = dp / fname
                    if _is_link_or_reparse(fp):
                        continue
                    try:
                        st = fp.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode):
                            used_bytes += st.st_size
                            count += 1
                    except OSError:
                        pass
        result: dict[str, Any] = {"path": str(root), "used_bytes": used_bytes, "count": count}
        if acct_filter:
            result["account_email"] = acct_filter
        return result

    def clear(self, account_email: str = "") -> dict[str, Any]:
        acct_filter = _normalize_account(account_email) if account_email else ""
        try:
            root = self.resolve_cache_root()
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "path": "", "used_bytes": 0, "count": 0}

        # Cancel matching active handoffs under the mutex before deleting files.
        with self._cancel_lock:
            for hid, ev in self._active_cancels.items():
                if not acct_filter or self._active_accounts.get(hid, "") == acct_filter:
                    ev.set()

        try:
            target_root = self._account_dir(root, acct_filter) if acct_filter else root
        except ValueError as exc:
            return {"ok": False, "error": str(exc), **self.stats(account_email=acct_filter)}

        failed_paths: list[str] = []
        failed_errors: list[str] = []

        def _remove_tree(node: Path) -> None:
            for child in list(node.iterdir()):
                if node == root and child.name == _INDEX_FILENAME:
                    continue
                if _is_link_or_reparse(child):
                    try:
                        _safe_unlink_entry(child)
                    except OSError as exc:
                        failed_paths.append(str(child))
                        failed_errors.append(f"{child.name}: {exc}")
                    continue
                if child.is_dir():
                    _remove_tree(child)
                    try:
                        child.rmdir()
                    except OSError as exc:
                        failed_paths.append(str(child))
                        failed_errors.append(f"{child.name}: {exc}")
                else:
                    try:
                        _safe_unlink_entry(child)
                    except OSError as exc:
                        failed_paths.append(str(child))
                        failed_errors.append(f"{child.name}: {exc}")

        if _is_link_or_reparse(target_root):
            try:
                _safe_unlink_entry(target_root)
            except OSError as exc:
                failed_paths.append(str(target_root))
                failed_errors.append(f"{target_root.name}: {exc}")
        elif target_root.exists():
            _remove_tree(target_root)
            if acct_filter and target_root != root:
                try:
                    target_root.rmdir()
                except OSError:
                    pass

        self._get_index().clear(account_email=acct_filter, keep_existing=True)
        stats = self.stats(account_email=acct_filter)
        if failed_errors:
            return {
                "ok": False,
                "error": f"Không thể xoá {len(failed_errors)} mục đang bị khoá: {failed_errors[0]}",
                "failed": failed_paths,
                **stats,
            }
        return {"ok": True, **stats}

    def cancel(self, handoff_id: str = "") -> bool:
        with self._cancel_lock:
            if handoff_id:
                ev = self._active_cancels.get(handoff_id)
                if ev is not None:
                    ev.set()
                    return True
                return False
            for ev in self._active_cancels.values():
                ev.set()
            return bool(self._active_cancels)

    def reveal_file(
        self,
        *,
        file_id: str = "",
        local_path: str = "",
        account_email: str = "",
    ) -> dict[str, Any]:
        try:
            root = self.resolve_cache_root()
            acct = self._resolve_account_email(account_email)
            account_root = self._account_dir(root, acct)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if local_path:
            try:
                safe_p = _assert_contained_cache_path(Path(local_path), account_root)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if safe_p.exists():
                return reveal_in_file_manager(safe_p, runner=self._runner)
            return {"ok": False, "error": "File chưa có trong Edit Cache."}

        if file_id:
            if not is_valid_drive_id(file_id):
                return {"ok": False, "error": "file_id không hợp lệ."}
            try:
                entry = self._get_index().get(acct, file_id)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if entry and entry.get("local_path"):
                try:
                    safe_p = _assert_contained_cache_path(Path(entry["local_path"]), account_root)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                if safe_p.exists():
                    return reveal_in_file_manager(safe_p, runner=self._runner)
        return {"ok": False, "error": "File chưa có trong Edit Cache."}

    def _headers(
        self,
        acct_email: str,
        *,
        file_id: str = "",
        resource_key: str = "",
        use_refreshed: bool = False,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth is not None:
            fn = getattr(
                self._auth,
                "force_refresh_token" if use_refreshed else "get_access_token_for_account",
                None,
            )
            if callable(fn):
                tok = fn(acct_email)
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
        if resource_key and file_id and is_valid_drive_id(file_id) and is_valid_resource_key(resource_key):
            headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
        return headers

    def _resolve_target(
        self,
        item: dict[str, Any],
        acct_email: str,
        session: Any,
    ) -> dict[str, Any]:
        """Validate Drive IDs, extension allowlist, non-Workspace type, and 1-hop shortcuts."""
        file_id = str(item.get("id") or item.get("file_id") or "").strip()
        name = str(item.get("name") or "untitled")
        mime = str(item.get("mimeType") or item.get("mime_type") or "")
        resource_key = str(item.get("resourceKey") or item.get("resource_key") or "").strip()

        if not file_id or not is_valid_drive_id(file_id):
            raise ValueError(f"file_id không hợp lệ: '{file_id}'.")
        if resource_key and not is_valid_resource_key(resource_key):
            raise ValueError("resourceKey không hợp lệ.")
        if mime == FOLDER_MIME:
            raise ValueError(f"Không thể mở thư mục '{name}' trong trình chỉnh sửa ảnh.")
        if mime.startswith(_WORKSPACE_MIME_PREFIX) and mime != SHORTCUT_MIME:
            raise ValueError(f"Không thể mở file Google Workspace '{name}' trong trình chỉnh sửa cục bộ.")

        resolved = dict(item)
        resolved["id"] = file_id
        resolved["target_id"] = file_id
        resolved["target_resource_key"] = resource_key

        if mime == SHORTCUT_MIME:
            raw_sc = item.get("shortcutDetails")
            sc: dict[str, Any] = raw_sc if isinstance(raw_sc, dict) else {}
            target_id = str(sc.get("targetId") or "").strip()
            target_rk = str(sc.get("targetResourceKey") or "").strip()
            target_mime = str(sc.get("targetMimeType") or "").strip()
            if not target_id:
                meta = self._fetch_file_metadata(file_id, resource_key, acct_email, session)
                raw_meta_sc = meta.get("shortcutDetails")
                sc = raw_meta_sc if isinstance(raw_meta_sc, dict) else {}
                target_id = str(sc.get("targetId") or "").strip()
                target_rk = str(sc.get("targetResourceKey") or target_rk).strip()
                target_mime = str(sc.get("targetMimeType") or target_mime).strip()
            if not target_id or not is_valid_drive_id(target_id):
                raise ValueError(f"Shortcut '{name}' không có targetId hợp lệ.")
            if target_rk and not is_valid_resource_key(target_rk):
                raise ValueError("targetResourceKey không hợp lệ.")
            if target_mime.startswith(_WORKSPACE_MIME_PREFIX) and target_mime != SHORTCUT_MIME:
                raise ValueError(f"Không thể mở file Google Workspace '{name}' trong trình chỉnh sửa cục bộ.")
            target_meta = self._fetch_file_metadata(target_id, target_rk, acct_email, session)
            t_mime = str(target_meta.get("mimeType") or target_mime or "")
            if t_mime.startswith(_WORKSPACE_MIME_PREFIX):
                raise ValueError(f"Không thể mở file Google Workspace '{name}' trong trình chỉnh sửa cục bộ.")
            resolved_rk = str(target_meta.get("resourceKey") or target_rk or "").strip()
            if resolved_rk and not is_valid_resource_key(resolved_rk):
                raise ValueError("resourceKey của shortcut đích không hợp lệ.")
            resolved["target_id"] = target_id
            resolved["target_resource_key"] = resolved_rk
            resolved["name"] = str(target_meta.get("name") or name)
            resolved["mimeType"] = t_mime
            resolved["md5Checksum"] = str(target_meta.get("md5Checksum") or "")
            resolved["modifiedTimeRaw"] = str(target_meta.get("modifiedTime") or resolved.get("modifiedTimeRaw") or "")
            resolved["size"] = target_meta.get("size", resolved.get("size", 0))

        if not is_allowed_edit_extension(resolved["name"]):
            raise ValueError(
                f"Định dạng file '{resolved['name']}' không được hỗ trợ mở trong trình chỉnh sửa cục bộ."
            )

        return resolved

    def _fetch_file_metadata(
        self,
        file_id: str,
        resource_key: str,
        acct_email: str,
        session: Any,
    ) -> dict[str, Any]:
        if not is_valid_drive_id(file_id):
            raise ValueError(f"file_id không hợp lệ: '{file_id}'.")
        if resource_key and not is_valid_resource_key(resource_key):
            raise ValueError("resourceKey không hợp lệ.")
        url = (
            f"{_DRIVE_FILES_URL}/{file_id}"
            "?fields=id,name,mimeType,md5Checksum,modifiedTime,size,resourceKey,"
            "shortcutDetails(targetId,targetMimeType,targetResourceKey)"
            "&supportsAllDrives=true"
        )
        retried_401 = False
        can_refresh = callable(getattr(self._auth, "force_refresh_token", None))

        def _get_meta() -> dict[str, Any]:
            nonlocal retried_401
            while True:
                resp = session.get(
                    url,
                    headers=self._headers(
                        acct_email,
                        file_id=file_id,
                        resource_key=resource_key,
                        use_refreshed=retried_401,
                    ),
                    timeout=20,
                )
                try:
                    if resp.status_code == 401 and not retried_401 and can_refresh:
                        retried_401 = True
                        continue
                    if resp.status_code != 200:
                        try:
                            _ = resp.content
                        except Exception:
                            pass
                        raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                    return dict(resp.json() or {})
                finally:
                    resp.close()

        return execute_with_retry(_get_meta, policy=self._retry_policy)

    def _is_abuse_403(self, resp: Any) -> bool:
        if getattr(resp, "status_code", None) != 403:
            return False
        body: Any = None
        try:
            body = resp.json()
        except Exception:
            body = None
        if not isinstance(body, dict) or not body:
            raw = getattr(resp, "content", b"") or b""
            try:
                body = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                return False
        errors = body.get("error", {}).get("errors", []) if isinstance(body, dict) else []
        return any(
            e.get("reason") in _ABUSE_REASONS
            for e in errors
            if isinstance(e, dict)
        )

    def _stream_to_edit_cache(
        self,
        resolved: dict[str, Any],
        dest_path: Path,
        acct_email: str,
        cancel_event: threading.Event,
        *,
        allow_abuse: bool = False,
        cache_root: Path | None = None,
    ) -> dict[str, Any]:
        target_id = str(resolved["target_id"])
        resource_key = str(resolved.get("target_resource_key") or "").strip()
        if not is_valid_drive_id(target_id):
            raise ValueError(f"target_id không hợp lệ: '{target_id}'.")
        if resource_key and not is_valid_resource_key(resource_key):
            raise ValueError("resourceKey không hợp lệ.")
        if not is_allowed_edit_extension(dest_path.name):
            raise ValueError(f"Định dạng file '{dest_path.name}' không được hỗ trợ trong Edit Cache.")

        effective_root = cache_root or self.resolve_cache_root()
        dest_path = _assert_contained_cache_path(dest_path, effective_root)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        _assert_contained_cache_path(dest_path, effective_root)

        part_path = dest_path.parent / f".part.{uuid.uuid4().hex}"
        can_refresh = callable(getattr(self._auth, "force_refresh_token", None))
        session = self._session_factory()
        try:
            def _download_attempt(ack_abuse: bool = False) -> str:
                retried_401 = False
                while True:
                    if cancel_event.is_set():
                        raise InterruptedError("Đã huỷ tải xuống.")
                    url = f"{_DRIVE_FILES_URL}/{target_id}?alt=media&supportsAllDrives=true"
                    if ack_abuse:
                        url += "&acknowledgeAbuse=true"
                    resp = session.get(
                        url,
                        headers=self._headers(
                            acct_email,
                            file_id=target_id,
                            resource_key=resource_key,
                            use_refreshed=retried_401,
                        ),
                        stream=True,
                        timeout=(15, 60),
                    )
                    try:
                        if resp.status_code == 401 and not retried_401 and can_refresh:
                            retried_401 = True
                            continue
                        if not ack_abuse and self._is_abuse_403(resp):
                            return "__ABUSE__"
                        if resp.status_code in _TRANSIENT_STATUSES or resp.status_code == 403:
                            try:
                                _ = resp.content
                            except Exception:
                                pass
                            raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                        if resp.status_code != 200:
                            raise ValueError(f"Drive trả về HTTP {resp.status_code} khi tải '{resolved.get('name')}'.")

                        hasher = hashlib.md5()
                        with part_path.open("wb") as fh:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if cancel_event.is_set():
                                    raise InterruptedError("Đã huỷ tải xuống.")
                                if chunk:
                                    fh.write(chunk)
                                    hasher.update(chunk)
                        digest = hasher.hexdigest()
                        expected_md5 = str(resolved.get("md5Checksum") or "").strip().lower()
                        if expected_md5 and digest != expected_md5:
                            part_path.unlink(missing_ok=True)
                            raise ConnectionError(f"Sai MD5 khi tải '{resolved.get('name')}' ({digest} != {expected_md5}).")
                        return digest
                    finally:
                        resp.close()

            local_md5 = execute_with_retry(
                lambda: _download_attempt(ack_abuse=False),
                policy=self._retry_policy,
                stop_event=cancel_event,
            )
            if local_md5 == "__ABUSE__":
                if not allow_abuse:
                    part_path.unlink(missing_ok=True)
                    return {
                        "ok": False,
                        "status": "abuse_warning",
                        "abuse_warning": True,
                        "file_id": resolved["id"],
                        "name": resolved.get("name") or dest_path.name,
                        "error": (
                            f"Google Drive cảnh báo bảo mật cho '{resolved.get('name') or dest_path.name}'. "
                            "Cần xác nhận rõ ràng trước khi tải."
                        ),
                    }
                local_md5 = execute_with_retry(
                    lambda: _download_attempt(ack_abuse=True),
                    policy=self._retry_policy,
                    stop_event=cancel_event,
                )
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
        finally:
            try:
                session.close()
            except Exception:
                pass

        # Keep os.replace OUTSIDE the HTTP retry loop so Windows PermissionError fails fast.
        with self._get_path_lock(dest_path):
            if cancel_event.is_set():
                part_path.unlink(missing_ok=True)
                raise InterruptedError("Đã huỷ tải xuống.")
            try:
                dest_path = _assert_contained_cache_path(dest_path, effective_root)
                os.replace(part_path, dest_path)
            except PermissionError:
                part_path.unlink(missing_ok=True)
                return {
                    "ok": False,
                    "error": (
                        f"Không thể ghi đè '{dest_path.name}' vì file đang được mở trong trình chỉnh sửa. "
                        "Hãy đóng file rồi thử lại hoặc chọn Hiện trong Explorer/Finder."
                    ),
                    "local_path": str(dest_path),
                }
            except Exception:
                part_path.unlink(missing_ok=True)
                raise

            self._get_index().upsert(
                acct_email,
                resolved["id"],
                {
                    "file_id": resolved["id"],
                    "target_id": target_id,
                    "account_email": acct_email,
                    "local_path": _clean_abs_path(dest_path),
                    "drive_md5": str(resolved.get("md5Checksum") or ""),
                    "local_md5": local_md5,
                    "modified_time_raw": str(resolved.get("modifiedTimeRaw") or resolved.get("modifiedTime") or ""),
                    "size": int(resolved.get("size") or dest_path.stat().st_size),
                },
            )
        return {"ok": True, "local_path": str(dest_path), "local_md5": local_md5}

    def handoff_batch(
        self,
        items: list[dict[str, Any]],
        *,
        account_email: str = "",
        resolutions: dict[str, str] | None = None,
        handoff_id: str = "",
    ) -> dict[str, Any]:
        """Download (if needed) and open one or more Photo Assets in the local editor."""
        if not items:
            return {"ok": False, "error": "Chưa chọn ảnh nào để mở trong Editor."}

        try:
            cache_root = self.resolve_cache_root()
            acct_email = self._resolve_account_email(account_email)
            account_root = self._account_dir(cache_root, acct_email)
            index = self._get_index()
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        res_map = dict(resolutions or {})
        hid = handoff_id or uuid.uuid4().hex[:10]
        cancel_event = threading.Event()
        with self._cancel_lock:
            self._active_cancels[hid] = cancel_event
            self._active_accounts[hid] = acct_email

        editor_mode = str(self._settings.get("local_editor_mode") or "default")
        editor_path = str(self._settings.get("local_editor_path") or "")

        try:
            resolved_items: list[dict[str, Any]] = []
            session = self._session_factory()
            try:
                for raw in items:
                    resolved_items.append(self._resolve_target(raw, acct_email, session))
            except Exception as exc:
                return {"ok": False, "error": str(exc), "handoff_id": hid}
            finally:
                try:
                    session.close()
                except Exception:
                    pass

            # Phase 1: Check containment, MD5 reuse & local-edit conflicts under plan lock.
            conflicts: list[dict[str, Any]] = []
            to_launch_local: list[Path] = []
            to_reveal_local: list[Path] = []
            to_download: list[tuple[dict[str, Any], Path, bool]] = []
            planned_owners: dict[str, str] = {}

            def _find_owner(candidate: Path) -> str | None:
                norm = os.path.normcase(_clean_abs_path(candidate))
                if norm in planned_owners:
                    return planned_owners[norm]
                return index.find_owner_for_path(candidate, account_email=acct_email)

            try:
                with self._plan_lock:
                    for it in resolved_items:
                        fid = it["id"]
                        entry = index.get(acct_email, fid)
                        if entry and entry.get("local_path"):
                            dest = _assert_contained_cache_path(Path(entry["local_path"]), cache_root)
                            dest = _assert_contained_cache_path(dest, account_root)
                            if not is_allowed_edit_extension(dest.name):
                                raise ValueError(f"Định dạng file '{dest.name}' không được phép trong Edit Cache.")
                        else:
                            dest = build_edit_cache_target(
                                cache_root=cache_root,
                                folder_id=str(it.get("parent_id") or "root"),
                                folder_name=str(it.get("parent_name") or "My Drive"),
                                file_id=fid,
                                filename=str(it.get("name") or "untitled"),
                                account_email=acct_email,
                                existing_owner_fn=_find_owner,
                            )
                            if _find_owner(dest) not in (None, fid):
                                dest = _disambiguate_from_base(dest, fid, _find_owner)
                            dest = _assert_contained_cache_path(dest, cache_root)
                            dest = _assert_contained_cache_path(dest, account_root)
                        planned_owners[os.path.normcase(_clean_abs_path(dest))] = fid

                        choice = res_map.get(fid)
                        if choice == "open_local" and dest.is_file():
                            to_launch_local.append(dest)
                            continue
                        if choice == "reveal" and dest.is_file():
                            to_reveal_local.append(dest)
                            continue

                        allow_abuse = choice == "acknowledge_abuse"
                        force_dl = choice in ("redownload", "acknowledge_abuse")
                        if not force_dl and dest.is_file():
                            local_md5 = _compute_file_md5(dest)
                            drive_md5 = str(it.get("md5Checksum") or "")
                            if drive_md5:
                                if local_md5 == drive_md5:
                                    to_launch_local.append(dest)
                                    continue
                                conflicts.append({
                                    "file_id": fid,
                                    "name": it.get("name") or dest.name,
                                    "local_path": str(dest),
                                    "drive_md5": drive_md5,
                                    "local_md5": local_md5,
                                })
                                continue
                            # Drive omitted md5Checksum: fall back to index local_md5 + size + modifiedTimeRaw/modifiedTime
                            raw_size = it.get("size")
                            cmp_size = str(raw_size) if raw_size not in (None, "", 0, "0") else str(dest.stat().st_size)
                            cmp_mtime = str(it.get("modifiedTimeRaw") or it.get("modifiedTime") or "")
                            if (
                                entry
                                and local_md5 == entry.get("local_md5")
                                and cmp_size == str(entry.get("size") or "")
                                and cmp_mtime == str(entry.get("modified_time_raw") or "")
                            ):
                                to_launch_local.append(dest)
                                continue
                            conflicts.append({
                                "file_id": fid,
                                "name": it.get("name") or dest.name,
                                "local_path": str(dest),
                                "drive_md5": "",
                                "local_md5": local_md5,
                            })
                            continue

                        to_download.append((it, dest, allow_abuse))
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "handoff_id": hid}

            if conflicts:
                return {
                    "ok": False,
                    "status": "conflict",
                    "handoff_id": hid,
                    "conflicts": conflicts,
                }

            # Phase 2: Download missing / redownload items with max 3 concurrent workers.
            downloaded_paths: list[Path] = []
            abuse_warnings: list[dict[str, Any]] = []
            errors: list[str] = []
            total_dl = len(to_download)
            completed_dl = 0

            if total_dl > 0:
                self._emit(
                    "editor_handoff_status",
                    {
                        "handoff_id": hid,
                        "state": "downloading",
                        "total": total_dl,
                        "completed": 0,
                        "current_name": to_download[0][0].get("name", ""),
                    },
                )
                with ThreadPoolExecutor(max_workers=min(3, total_dl)) as pool:
                    future_map = {
                        pool.submit(
                            self._stream_to_edit_cache,
                            it,
                            dest,
                            acct_email,
                            cancel_event,
                            allow_abuse=allow_abuse,
                            cache_root=cache_root,
                        ): (it, dest)
                        for it, dest, allow_abuse in to_download
                    }
                    for fut in as_completed(future_map):
                        it, dest = future_map[fut]
                        try:
                            res = fut.result()
                            if res.get("ok"):
                                downloaded_paths.append(dest)
                            elif res.get("status") == "abuse_warning":
                                abuse_warnings.append({
                                    "file_id": res.get("file_id") or it["id"],
                                    "name": res.get("name") or it.get("name") or dest.name,
                                    "error": str(res.get("error") or ""),
                                })
                            else:
                                errors.append(str(res.get("error") or "Lỗi tải file."))
                        except InterruptedError:
                            errors.append("Đã huỷ mở trong Editor.")
                        except Exception as exc:
                            errors.append(str(exc))
                        completed_dl += 1
                        self._emit(
                            "editor_handoff_status",
                            {
                                "handoff_id": hid,
                                "state": "cancelled" if cancel_event.is_set() else "downloading",
                                "total": total_dl,
                                "completed": completed_dl,
                                "current_name": it.get("name", ""),
                            },
                        )

            if cancel_event.is_set():
                self._emit(
                    "editor_handoff_status",
                    {"handoff_id": hid, "state": "cancelled", "total": total_dl, "completed": completed_dl},
                )
                return {"ok": False, "cancelled": True, "handoff_id": hid, "error": "Đã huỷ mở trong Editor."}

            if abuse_warnings and not errors:
                msg = (
                    abuse_warnings[0]["error"]
                    or "Google Drive cảnh báo bảo mật cho file này. Vui lòng xác nhận trước khi tải."
                )
                self._emit(
                    "editor_handoff_status",
                    {"handoff_id": hid, "state": "abuse_warning", "total": total_dl, "completed": completed_dl, "error": msg},
                )
                return {
                    "ok": False,
                    "status": "abuse_warning",
                    "handoff_id": hid,
                    "abuse_warnings": abuse_warnings,
                    "error": msg,
                }

            if errors:
                self._emit(
                    "editor_handoff_status",
                    {"handoff_id": hid, "state": "error", "total": total_dl, "completed": completed_dl, "error": errors[0]},
                )
                return {"ok": False, "handoff_id": hid, "error": errors[0], "errors": errors}

            # Phase 3: Re-validate containment and launch / reveal resolved files.
            launched: list[str] = []
            revealed: list[str] = []
            for p in to_launch_local + downloaded_paths:
                try:
                    safe_p = _assert_contained_cache_path(p, cache_root)
                    safe_p = _assert_contained_cache_path(safe_p, account_root)
                except ValueError as exc:
                    return {"ok": False, "handoff_id": hid, "error": str(exc)}
                lres = launch_in_editor(safe_p, editor_mode=editor_mode, editor_path=editor_path, runner=self._runner)
                if not lres.get("ok"):
                    return {"ok": False, "handoff_id": hid, "error": lres.get("error") or "Không thể mở Editor."}
                launched.append(str(lres["path"]))

            for p in to_reveal_local:
                try:
                    safe_p = _assert_contained_cache_path(p, cache_root)
                    safe_p = _assert_contained_cache_path(safe_p, account_root)
                except ValueError as exc:
                    return {"ok": False, "handoff_id": hid, "error": str(exc)}
                rres = reveal_in_file_manager(safe_p, runner=self._runner)
                if not rres.get("ok"):
                    return {"ok": False, "handoff_id": hid, "error": rres.get("error") or "Không thể mở Explorer/Finder."}
                revealed.append(str(rres["path"]))

            self._emit(
                "editor_handoff_status",
                {"handoff_id": hid, "state": "done", "total": total_dl, "completed": completed_dl},
            )
            return {"ok": True, "handoff_id": hid, "launched": launched, "revealed": revealed}
        finally:
            with self._cancel_lock:
                self._active_cancels.pop(hid, None)
                self._active_accounts.pop(hid, None)


