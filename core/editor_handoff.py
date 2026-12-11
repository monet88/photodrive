"""One-way Local Editor Handoff and separated Edit Cache (ADR-0002)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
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
from core.retry import RetryPolicy, execute_with_retry

logger = logging.getLogger(__name__)

_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*]')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_MAX_PATH_BUDGET = 240


def validate_edit_cache_dir(
    candidate: str | Path,
    download_dir: str | Path = "",
) -> tuple[bool, str]:
    """Ensure Edit Cache stays outside filesystem/home roots and strictly separate from download_dir."""
    raw = str(candidate or "").strip()
    if not raw:
        return False, "Thư mục Edit Cache không được để trống."
    cand = Path(raw).expanduser().resolve(strict=False)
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
_INDEX_FILENAME = ".edit_cache_index.json"
_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_WORKSPACE_MIME_PREFIX = "application/vnd.google-apps."
_TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}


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
    existing_owner_fn: Callable[[Path], str | None] | None = None,
    max_total_chars: int = _WINDOWS_MAX_PATH_BUDGET,
) -> Path:
    """Build a collision-safe, MAX_PATH-budgeted destination path inside Edit Cache."""
    fid_tag = _sanitize_id_tag(file_id, "file")
    dir_tag = _sanitize_id_tag(folder_id, "root")

    root_str = str(cache_root).rstrip("\\/")
    if root_str.startswith("\\\\?\\"):
        root_str = root_str[4:]
    clean_root = Path(root_str)

    # Budget: root + "/" + folder_seg + "/" + file_seg <= max_total_chars
    available = max(40, max_total_chars - len(root_str) - 2)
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

    folder_dir = clean_root / folder_seg
    candidate = folder_dir / file_seg

    if existing_owner_fn is not None:
        owner = existing_owner_fn(candidate)
        if owner is not None and owner != file_id:
            base, ext = os.path.splitext(file_seg)
            safe_ext = re.sub(r"[^A-Za-z0-9._-]+", "_", ext).rstrip(" .")
            suffix = f"_{fid_tag}"
            max_stem = max(4, file_budget - len(safe_ext) - len(suffix))
            disambig = sanitize_edit_segment(
                f"{base[:max_stem].rstrip(' .')}{suffix}{safe_ext}",
                fallback=f"file{suffix}{safe_ext}",
                max_bytes=file_budget,
            )
            candidate = folder_dir / disambig

    if not candidate.resolve().is_relative_to(clean_root.resolve()):
        raise ValueError("Edit Cache path escaped cache root.")

    return candidate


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
    """Open a validated local file in the configured editor with shell=False."""
    p = Path(local_path)
    if not p.is_file():
        return {"ok": False, "error": f"Không tìm thấy file cục bộ: {p}"}

    abs_path = _clean_abs_path(p)
    proc = runner or _DEFAULT_RUNNER
    system = getattr(proc, "system", platform.system())
    mode = (editor_mode or "default").strip().lower()
    ed = (editor_path or "").strip()

    try:
        if system == "Windows":
            if mode == "path" and ed and ed.lower().endswith(".exe") and Path(ed).is_file():
                proc.popen([_clean_abs_path(ed), abs_path], shell=False, close_fds=True)
            else:
                proc.startfile(abs_path)
            return {"ok": True, "path": abs_path}

        if system == "Darwin":
            if mode == "bundle_id" and ed:
                res = proc.run(["open", "-b", ed, abs_path], shell=False, check=False)
                if getattr(res, "returncode", 1) == 0:
                    return {"ok": True, "path": abs_path}
            elif mode == "path" and ed:
                res = proc.run(["open", "-a", ed, abs_path], shell=False, check=False)
                if getattr(res, "returncode", 1) == 0:
                    return {"ok": True, "path": abs_path}
            res = proc.run(["open", abs_path], shell=False, check=False)
            if getattr(res, "returncode", 1) != 0:
                return {"ok": False, "error": "Không thể mở file bằng ứng dụng mặc định trên macOS."}
            return {"ok": True, "path": abs_path}

        proc.popen(["xdg-open", abs_path], shell=False, close_fds=True)
        return {"ok": True, "path": abs_path}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def reveal_in_file_manager(local_path: Path | str, *, runner: Any = None) -> dict[str, Any]:
    """Reveal a local file in Windows Explorer or macOS Finder (shell=False)."""
    p = Path(local_path)
    if not p.exists():
        return {"ok": False, "error": f"Không tìm thấy đường dẫn cục bộ: {p}"}

    abs_path = _clean_abs_path(p)
    proc = runner or _DEFAULT_RUNNER
    system = getattr(proc, "system", platform.system())

    try:
        if system == "Windows":
            proc.popen(["explorer", "/select,", abs_path], shell=False, close_fds=True)
            return {"ok": True, "path": abs_path}
        if system == "Darwin":
            res = proc.run(["open", "-R", abs_path], shell=False, check=False)
            if getattr(res, "returncode", 1) != 0:
                return {"ok": False, "error": "Không thể mở Finder."}
            return {"ok": True, "path": abs_path}
        target = abs_path if p.is_dir() else str(Path(abs_path).parent)
        proc.popen(["xdg-open", target], shell=False, close_fds=True)
        return {"ok": True, "path": abs_path}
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
        if not p.is_file():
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
        atomic_write_json(self.index_path, {"version": 1, "entries": self._entries}, indent=2)

    def get(self, account_email: str, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(self._key(account_email, file_id))
            return dict(entry) if isinstance(entry, dict) else None

    def find_owner_for_path(self, candidate: Path) -> str | None:
        norm = _clean_abs_path(candidate)
        with self._lock:
            for entry in self._entries.values():
                if not isinstance(entry, dict):
                    continue
                lp = str(entry.get("local_path") or "")
                if lp and os.path.normcase(_clean_abs_path(lp)) == os.path.normcase(norm):
                    return str(entry.get("file_id") or "")
        return None

    def upsert(self, account_email: str, file_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._entries[self._key(account_email, file_id)] = dict(record)
            self._save_locked()

    def clear(self) -> None:
        with self._lock:
            self._entries = {}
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
        self._cancel_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._index_root: Path | None = None
        self._index: EditCacheIndex | None = None

    def resolve_cache_root(self) -> Path:
        custom = str(self._settings.get("edit_cache_dir") or "").strip()
        root = Path(custom).expanduser() if custom else get_default_edit_cache_dir()
        root.mkdir(parents=True, exist_ok=True)
        return root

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

    def stats(self) -> dict[str, Any]:
        root = self.resolve_cache_root()
        used_bytes = 0
        count = 0
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            if p.name == _INDEX_FILENAME or ".part." in p.name or ".tmp." in p.name:
                continue
            try:
                used_bytes += p.stat().st_size
                count += 1
            except OSError:
                pass
        return {"path": str(root), "used_bytes": used_bytes, "count": count}

    def clear(self) -> dict[str, Any]:
        root = self.resolve_cache_root()
        ok, err = validate_edit_cache_dir(root, str(self._settings.get("download_dir") or ""))
        if not ok:
            return {"ok": False, "error": err, **self.stats()}
        for child in list(root.iterdir()):
            if child.name == _INDEX_FILENAME:
                continue
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                pass
        self._get_index().clear()
        return {"ok": True, **self.stats()}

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
        if local_path:
            p = Path(local_path)
            if p.exists():
                return reveal_in_file_manager(p, runner=self._runner)
        if file_id:
            acct = (account_email or self._auth.get_active_email() or "").strip().lower()
            entry = self._get_index().get(acct, file_id)
            if entry and entry.get("local_path"):
                p = Path(entry["local_path"])
                if p.exists():
                    return reveal_in_file_manager(p, runner=self._runner)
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
            tok = (
                self._auth.force_refresh_token(acct_email)
                if use_refreshed
                else self._auth.get_access_token_for_account(acct_email)
            )
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        if resource_key and file_id:
            headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
        return headers

    def _resolve_target(
        self,
        item: dict[str, Any],
        acct_email: str,
        session: Any,
    ) -> dict[str, Any]:
        """Validate non-Workspace type and resolve 1-hop Drive shortcuts."""
        file_id = str(item.get("id") or item.get("file_id") or "").strip()
        name = str(item.get("name") or "untitled")
        mime = str(item.get("mimeType") or item.get("mime_type") or "")
        resource_key = str(item.get("resourceKey") or item.get("resource_key") or "")

        if not file_id:
            raise ValueError("Thiếu file_id.")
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
            if not target_id:
                raise ValueError(f"Shortcut '{name}' không có targetId hợp lệ.")
            if target_mime.startswith(_WORKSPACE_MIME_PREFIX) and target_mime != SHORTCUT_MIME:
                raise ValueError(f"Không thể mở file Google Workspace '{name}' trong trình chỉnh sửa cục bộ.")
            target_meta = self._fetch_file_metadata(target_id, target_rk, acct_email, session)
            t_mime = str(target_meta.get("mimeType") or target_mime or "")
            if t_mime.startswith(_WORKSPACE_MIME_PREFIX):
                raise ValueError(f"Không thể mở file Google Workspace '{name}' trong trình chỉnh sửa cục bộ.")
            resolved["target_id"] = target_id
            resolved["target_resource_key"] = str(target_meta.get("resourceKey") or target_rk or "")
            resolved["name"] = str(target_meta.get("name") or name)
            resolved["mimeType"] = t_mime
            resolved["md5Checksum"] = str(target_meta.get("md5Checksum") or "")
            resolved["modifiedTimeRaw"] = str(target_meta.get("modifiedTime") or resolved.get("modifiedTimeRaw") or "")
            resolved["size"] = target_meta.get("size", resolved.get("size", 0))

        return resolved

    def _fetch_file_metadata(
        self,
        file_id: str,
        resource_key: str,
        acct_email: str,
        session: Any,
    ) -> dict[str, Any]:
        url = (
            f"{_DRIVE_FILES_URL}/{file_id}"
            "?fields=id,name,mimeType,md5Checksum,modifiedTime,size,resourceKey,"
            "shortcutDetails(targetId,targetMimeType,targetResourceKey)"
            "&supportsAllDrives=true"
        )
        retried_401 = False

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
                    if resp.status_code == 401 and not retried_401 and self._auth is not None:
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
        try:
            body = resp.json()
            errors = body.get("error", {}).get("errors", [])
            return any(
                e.get("reason") in ("cannotDownloadAbusiveFile", "abuse")
                for e in errors
                if isinstance(e, dict)
            )
        except Exception:
            return False

    def _stream_to_edit_cache(
        self,
        resolved: dict[str, Any],
        dest_path: Path,
        acct_email: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        target_id = str(resolved["target_id"])
        resource_key = str(resolved.get("target_resource_key") or "")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.parent / f".part.{uuid.uuid4().hex}"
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
                        if resp.status_code == 401 and not retried_401 and self._auth is not None:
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
        try:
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

        acct_email = (account_email or self._auth.get_active_email() or "").strip().lower()
        res_map = dict(resolutions or {})
        hid = handoff_id or uuid.uuid4().hex[:10]
        cancel_event = threading.Event()
        with self._cancel_lock:
            self._active_cancels[hid] = cancel_event

        cache_root = self.resolve_cache_root()
        index = self._get_index()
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

            # Phase 1: Check MD5 reuse & local-edit conflicts before downloading.
            conflicts: list[dict[str, Any]] = []
            to_launch_local: list[Path] = []
            to_reveal_local: list[Path] = []
            to_download: list[tuple[dict[str, Any], Path]] = []

            planned_owners: dict[str, str] = {}

            def _find_owner(candidate: Path) -> str | None:
                norm = os.path.normcase(_clean_abs_path(candidate))
                if norm in planned_owners:
                    return planned_owners[norm]
                return index.find_owner_for_path(candidate)

            for it in resolved_items:
                fid = it["id"]
                entry = index.get(acct_email, fid)
                if entry and entry.get("local_path"):
                    dest = Path(entry["local_path"])
                else:
                    dest = build_edit_cache_target(
                        cache_root=cache_root,
                        folder_id=str(it.get("parent_id") or "root"),
                        folder_name=str(it.get("parent_name") or "My Drive"),
                        file_id=fid,
                        filename=str(it.get("name") or "untitled"),
                        existing_owner_fn=_find_owner,
                    )
                    # Guard against two uncached items in the same batch sharing a 6-char id prefix.
                    dup_n = 2
                    while (_find_owner(dest) not in (None, fid)) and dup_n < 1000:
                        base, ext = os.path.splitext(dest.name)
                        dest = dest.with_name(f"{base}_{dup_n}{ext}")
                        dup_n += 1
                planned_owners[os.path.normcase(_clean_abs_path(dest))] = fid

                choice = res_map.get(fid)
                if choice == "open_local" and dest.is_file():
                    to_launch_local.append(dest)
                    continue
                if choice == "reveal" and dest.is_file():
                    to_reveal_local.append(dest)
                    continue

                if choice != "redownload" and dest.is_file():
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

                to_download.append((it, dest))

            if conflicts:
                return {
                    "ok": False,
                    "status": "conflict",
                    "handoff_id": hid,
                    "conflicts": conflicts,
                }

            # Phase 2: Download missing / redownload items with max 3 concurrent workers.
            downloaded_paths: list[Path] = []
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
                        ): (it, dest)
                        for it, dest in to_download
                    }
                    for fut in as_completed(future_map):
                        it, dest = future_map[fut]
                        try:
                            res = fut.result()
                            if res.get("ok"):
                                downloaded_paths.append(dest)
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

            if errors:
                self._emit(
                    "editor_handoff_status",
                    {"handoff_id": hid, "state": "error", "total": total_dl, "completed": completed_dl, "error": errors[0]},
                )
                return {"ok": False, "handoff_id": hid, "error": errors[0], "errors": errors}

            # Phase 3: Launch / reveal resolved files.
            launched: list[str] = []
            revealed: list[str] = []
            for p in to_launch_local + downloaded_paths:
                lres = launch_in_editor(p, editor_mode=editor_mode, editor_path=editor_path, runner=self._runner)
                if not lres.get("ok"):
                    return {"ok": False, "handoff_id": hid, "error": lres.get("error") or "Không thể mở Editor."}
                launched.append(str(lres["path"]))

            for p in to_reveal_local:
                rres = reveal_in_file_manager(p, runner=self._runner)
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


