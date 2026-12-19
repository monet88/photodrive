"""Google Drive Storage Analyzer & MD5 Duplicate Cleaner."""

from __future__ import annotations

import gzip
import json
import os
import random
import threading
import time
import unicodedata
import uuid
from collections import defaultdict, deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from requests.adapters import HTTPAdapter

from core.config import FOLDER_MIME, format_network_error_vi, get_config_dir, maybe_enable_ipv4_fallback
from core.drive_auth import DriveAuthManager
from core.drive_parser import is_valid_drive_id
from core.retry import ErrorClass, classify_error, parse_http_error

_SearchIndexRow = tuple[
    str, str, str, str, bool, int, str, str, str, str, str, str, str, str, dict[str, Any]
]

_IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff",
    ".nef", ".cr2", ".cr3", ".arw", ".dng", ".raf", ".orf", ".rw2", ".srw", ".pef", ".psd", ".psb",
}
_VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".m4v", ".mts", ".m2ts", ".r3d", ".braw",
}
_ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".dmg",
}

_CACHE_PATH_LOCKS: dict[Path, threading.Lock] = {}
_CACHE_PATH_LOCKS_GUARD = threading.Lock()


_RETRYABLE_403_EXTRA_REASONS = frozenset({"quotaExceeded", "dailyLimitExceeded"})


class _RetryableCleanerError(RuntimeError):
    """Internal marker for transient HTTP errors that should be retried."""


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _safe_email_slug(email: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._@-" else "_" for ch in _normalize_email(email))


def _collect_descendant_ids(raw_items: list[dict[str, Any]], root_ids: set[str]) -> set[str]:
    """BFS-collect root_ids and all descendant item IDs following parent links."""
    if not root_ids:
        return set()
    children_by_parent: dict[str, list[str]] = defaultdict(list)
    for it in raw_items:
        fid = it.get("id")
        if not fid:
            continue
        for pid in it.get("parents") or []:
            if pid:
                children_by_parent[pid].append(fid)

    to_remove = set(root_ids)
    queue = deque(root_ids)
    while queue:
        cur = queue.popleft()
        for child_id in children_by_parent.get(cur, ()):
            if child_id not in to_remove:
                to_remove.add(child_id)
                queue.append(child_id)
    return to_remove


def _atomic_write_gzip_json(target_path: Path, payload: dict[str, Any]) -> None:
    tmp_path = target_path.with_name(f"{target_path.name}.tmp.{uuid.uuid4().hex}")
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=4) as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_retryable_status(resp: requests.Response) -> bool:
    code = resp.status_code
    if code == 429 or 500 <= code < 600:
        return True
    if code == 403:
        http_err = requests.HTTPError(f"HTTP {code}", response=resp)
        _, reason, _, _ = parse_http_error(http_err)
        return classify_error(http_err) == ErrorClass.TRANSIENT or reason in _RETRYABLE_403_EXTRA_REASONS
    return False


def _get_cache_path_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _CACHE_PATH_LOCKS_GUARD:
        lock = _CACHE_PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _CACHE_PATH_LOCKS[resolved] = lock
        return lock


def _fold_search_text(text: str) -> str:
    """Lowercase and strip Vietnamese/Unicode diacritics for forgiving search matching."""
    if not text:
        return ""
    s = text.replace("đ", "d").replace("Đ", "d").lower()
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def classify_file_category(name: str, mime_type: str = "") -> tuple[str, str]:
    """Return (category_key, Vietnamese label) based on file extension / MIME type."""
    ext = os.path.splitext((name or "").lower())[1]
    mime = (mime_type or "").lower()
    if ext in _IMAGE_EXTS or mime.startswith("image/"):
        return "images", "Ảnh & RAW"
    if ext in _VIDEO_EXTS or mime.startswith("video/"):
        return "videos", "Video"
    if ext in _ARCHIVE_EXTS:
        return "archives", "File nén"
    return "others", "Tài liệu & Khác"


def analyze_drive_items(
    raw_items: list[dict[str, Any]],
    quota_info: Optional[dict[str, Any]] = None,
    root_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Analyze raw Google Drive file & folder metadata into storage insights and MD5 duplicate groups.
    Pure in-memory transformation — makes zero network calls.
    """
    quota = quota_info or {}
    limit = int(quota.get("limit") or 0)
    used_total = int(quota.get("usage") or 0)
    used_drive = int(quota.get("usageInDrive") or 0)
    trash_bytes = int(quota.get("usageInDriveTrash") or 0)

    folders: dict[str, dict[str, Any]] = {}
    files: list[dict[str, Any]] = []

    for it in raw_items:
        if it.get("trashed"):
            continue
        fid = it.get("id")
        if not fid:
            continue
        mime = it.get("mimeType") or ""
        if mime == FOLDER_MIME:
            folders[fid] = {
                "id": fid,
                "name": it.get("name") or fid,
                "parents": list(it.get("parents") or []),
                "modified_time": (it.get("modifiedTime") or "")[:10],
            }
        else:
            files.append(it)

    path_cache: dict[str, str] = {}

    def resolve_folder_path(folder_id: str) -> str:
        if not folder_id or folder_id == root_id:
            return "My Drive"
        if folder_id in path_cache:
            return path_cache[folder_id]
        parts: list[str] = []
        seen: set[str] = set()
        cur: Optional[str] = folder_id
        reached_known_root = False
        while cur and cur not in seen:
            seen.add(cur)
            if cur == root_id:
                reached_known_root = True
                break
            node = folders.get(cur)
            if not node:
                break
            parts.append(node["name"])
            parents = node.get("parents") or []
            cur = parents[0] if parents else None
            if not cur:
                reached_known_root = True
                break
        parts.reverse()
        prefix = "My Drive" if (reached_known_root or not root_id) else "Thư mục"
        resolved = f"{prefix} / " + " / ".join(parts) if parts else "My Drive"
        path_cache[folder_id] = resolved
        return resolved

    cat_totals: dict[str, dict[str, Any]] = {
        "images": {"key": "images", "label": "Ảnh & RAW", "count": 0, "bytes": 0},
        "videos": {"key": "videos", "label": "Video", "count": 0, "bytes": 0},
        "archives": {"key": "archives", "label": "File nén", "count": 0, "bytes": 0},
        "others": {"key": "others", "label": "Tài liệu & Khác", "count": 0, "bytes": 0},
    }

    folder_bytes: dict[str, int] = defaultdict(int)
    folder_file_counts: dict[str, int] = defaultdict(int)
    dup_buckets: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    normalized_files: list[dict[str, Any]] = []

    for f in files:
        fid = f["id"]
        name = f.get("name") or fid
        size = int(f.get("size") or f.get("quotaBytesUsed") or 0)
        mime = f.get("mimeType") or ""
        md5 = (f.get("md5Checksum") or "").lower().strip()
        parents = list(f.get("parents") or [])
        parent_id = parents[0] if parents else ""
        folder_path = resolve_folder_path(parent_id)
        mod_full = f.get("modifiedTime") or ""
        cat_key, cat_label = classify_file_category(name, mime)

        cat_totals[cat_key]["count"] += 1
        cat_totals[cat_key]["bytes"] += size

        entry = {
            "id": fid,
            "name": name,
            "size": size,
            "mime_type": mime,
            "md5": md5,
            "parent_id": parent_id,
            "folder_path": folder_path,
            "modified_time": mod_full[:10],
            "modified_full": mod_full,
            "category": cat_label,
            "web_link": f.get("webViewLink") or f"https://drive.google.com/open?id={fid}",
            "thumbnail": f.get("thumbnailLink") or "",
        }
        normalized_files.append(entry)

        if md5 and size > 0:
            dup_buckets[(md5, size)].append(entry)

        # Aggregate recursive folder sizes upward along primary parent chain
        if size > 0 and parent_id:
            visited: set[str] = set()
            anc: Optional[str] = parent_id
            while anc and anc in folders and anc not in visited:
                visited.add(anc)
                folder_bytes[anc] += size
                folder_file_counts[anc] += 1
                p_list = folders[anc].get("parents") or []
                anc = p_list[0] if p_list else None

    # Build MD5 duplicate groups (sorted by most reclaimable GB first)
    duplicate_groups: list[dict[str, Any]] = []
    duplicate_extra_files = 0
    reclaimable_bytes = 0

    for (md5, size), grp in dup_buckets.items():
        if len(grp) < 2:
            continue
        # Keep the oldest / shortest-path item by default
        sorted_grp = sorted(
            grp,
            key=lambda x: (x.get("modified_full") or "9999", len(x.get("folder_path") or ""), x["id"]),
        )
        reclaim = size * (len(sorted_grp) - 1)
        reclaimable_bytes += reclaim
        duplicate_extra_files += len(sorted_grp) - 1
        duplicate_groups.append(
            {
                "group_id": f"{md5}_{size}",
                "md5": md5,
                "size": size,
                "count": len(sorted_grp),
                "reclaimable_bytes": reclaim,
                "keep_id": sorted_grp[0]["id"],
                "items": sorted_grp,
            }
        )

    duplicate_groups.sort(key=lambda g: g["reclaimable_bytes"], reverse=True)

    # Top heaviest files
    top_files = sorted(
        (x for x in normalized_files if x["size"] > 0),
        key=lambda x: x["size"],
        reverse=True,
    )[:120]

    # Top heaviest folders
    top_folders_raw = []
    for fid, total_b in folder_bytes.items():
        if total_b <= 0 or fid not in folders:
            continue
        fmeta = folders[fid]
        top_folders_raw.append(
            {
                "id": fid,
                "name": fmeta["name"],
                "path": resolve_folder_path(fid),
                "bytes": total_b,
                "file_count": folder_file_counts.get(fid, 0),
                "modified_time": fmeta.get("modified_time", ""),
            }
        )
    top_folders = sorted(
        top_folders_raw,
        key=lambda x: (-x["bytes"], x["path"].count("/"), x["name"].lower()),
    )[:80]

    if not used_drive:
        used_drive = sum(x["size"] for x in normalized_files)
    if not used_total:
        used_total = used_drive + trash_bytes
    free_bytes = max(0, limit - used_total) if limit > 0 else 0

    return {
        "scanned_at": time.strftime("%H:%M:%S %d/%m/%Y"),
        "summary": {
            "limit": limit,
            "used_total": used_total,
            "used_drive": used_drive,
            "trash_bytes": trash_bytes,
            "free_bytes": free_bytes,
            "total_files": len(normalized_files),
            "total_folders": len(folders),
            "duplicate_groups_count": len(duplicate_groups),
            "duplicate_extra_files": duplicate_extra_files,
            "reclaimable_bytes": reclaimable_bytes,
        },
        "categories": list(cat_totals.values()),
        "duplicate_groups": duplicate_groups[:2000],
        "top_files": top_files,
        "top_folders": top_folders,
    }


_SCAN_FILE_FIELDS = (
    "nextPageToken, files(id, name, mimeType, size, md5Checksum, parents, modifiedTime, "
    "thumbnailVersion, imageMediaMetadata(width,height,rotation,time), resourceKey)"
)


def _parse_rfc3339(ts: str) -> Optional[datetime]:
    """Parse an RFC3339 timestamp from Drive API into UTC datetime."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _fmt_rfc3339(dt: datetime) -> str:
    """Format a UTC datetime as RFC3339 for Drive API query filtering."""
    utc_dt = dt.astimezone(timezone.utc)
    ms = utc_dt.microsecond // 1000
    return f"{utc_dt:%Y-%m-%dT%H:%M:%S}.{ms:03d}Z"


class DriveCleaner:
    """Scans Google Drive storage, detects exact MD5 duplicates, and safely trashes unwanted files."""

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        cache_path: Optional[Path] = None,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self._lock = threading.Lock()
        self._thread_local = threading.local()
        self._scanning = False
        self._scan_seq = 0
        self._active_scan_id = 0
        self._cancel_event = threading.Event()
        self._gen_cancel_event = threading.Event()
        self._raw_items: list[dict[str, Any]] = []
        self._quota_info: dict[str, Any] = {}
        self._root_id: Optional[str] = None
        self._change_token: str = ""
        self._last_result: Optional[dict[str, Any]] = None
        self._search_dirty: bool = True
        self._search_index: list[_SearchIndexRow] = []
        self._search_folders: dict[str, dict[str, Any]] = {}
        cfg_dir = getattr(auth, "config_dir", None) or get_config_dir()
        self._explicit_cache_path = cache_path is not None
        self._default_cache_path = Path(cache_path) if cache_path is not None else (cfg_dir / "cleaner_cache.json.gz")
        self._account_email = _normalize_email(getattr(auth, "get_active_email", lambda: "")() or "")
        self._cache_path = self._resolve_account_cache_path(self._account_email)
        self._cache_loaded = False
        self._account_gen = 0

    @contextmanager
    def _op_context(
        self,
        op_email: str,
        op_gen: int,
        cancel_event: threading.Event,
        emit_fn: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> Iterator[None]:
        prev = getattr(self._thread_local, "op_ctx", None)
        self._thread_local.op_ctx = (_normalize_email(op_email), op_gen, cancel_event, emit_fn)
        try:
            yield
        finally:
            self._thread_local.op_ctx = prev

    def _current_op_ctx(self) -> tuple[str, int, threading.Event, Optional[Callable[[dict[str, Any]], None]]]:
        ctx = getattr(self._thread_local, "op_ctx", None)
        if ctx is not None:
            return ctx
        with self._lock:
            email = self._account_email or _normalize_email(getattr(self.auth, "get_active_email", lambda: "")() or "")
            return email, self._account_gen, self._gen_cancel_event, None

    def _is_stale_gen(self, op_gen: Optional[int]) -> bool:
        if op_gen is None:
            return False
        with self._lock:
            return self._account_gen != op_gen

    def _get_token_for_email(self, email: str) -> Optional[str]:
        norm = _normalize_email(email)
        getter = getattr(self.auth, "get_access_token_for_account", None)
        if callable(getter):
            tok = getter(norm)
            return tok if isinstance(tok, str) and tok else None
        if norm:
            active = _normalize_email(getattr(self.auth, "get_active_email", lambda: "")() or "")
            if active and active != norm:
                return None
        get_active_tok = getattr(self.auth, "get_access_token", None)
        tok = get_active_tok() if callable(get_active_tok) else None
        return tok if isinstance(tok, str) and tok else None

    def _refresh_token_for_email(self, email: str) -> Optional[str]:
        norm = _normalize_email(email)
        refresher = getattr(self.auth, "force_refresh_token", None)
        if not callable(refresher):
            return None
        try:
            tok = refresher(norm)
        except TypeError:
            if norm:
                active = _normalize_email(getattr(self.auth, "get_active_email", lambda: "")() or "")
                if active and active != norm:
                    return None
            tok = refresher()
        return tok if isinstance(tok, str) and tok else None

    def _is_disallowed_unscoped_path(self, target_path: Path) -> bool:
        if self._explicit_cache_path:
            return False
        return target_path.resolve() == self._default_cache_path.resolve()

    def _read_cache_owner_unlocked(self, path: Path) -> Optional[str]:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            return _normalize_email(data.get("account_email") or "")
        except Exception:
            return None

    def _resolve_account_cache_path(self, email: str, *, allow_migrate: bool = True) -> Path:
        if self._explicit_cache_path:
            return self._default_cache_path
        norm_email = _normalize_email(email)
        clean_email = _safe_email_slug(norm_email)
        if not clean_email:
            return self._default_cache_path
        cfg_dir = getattr(self.auth, "config_dir", None) or get_config_dir()
        acc_cache = cfg_dir / f"cleaner_cache_{clean_email}.json.gz"
        if allow_migrate and not acc_cache.exists() and self._default_cache_path.exists():
            with _get_cache_path_lock(self._default_cache_path):
                if not acc_cache.exists() and self._default_cache_path.exists():
                    legacy_owner = self._read_cache_owner_unlocked(self._default_cache_path)
                    # Migrate legacy unscoped cache only when stored ownership matches target account.
                    if legacy_owner == norm_email:
                        try:
                            os.replace(self._default_cache_path, acc_cache)
                        except OSError:
                            try:
                                import shutil
                                shutil.move(str(self._default_cache_path), str(acc_cache))
                            except Exception:
                                pass
        return acc_cache

    def _update_account_cache_file(
        self,
        cache_path: Path,
        expected_email: str,
        mutate_fn: Callable[[dict[str, Any]], tuple[bool, Any]],
    ) -> Any:
        if self._is_disallowed_unscoped_path(cache_path) or not cache_path.exists():
            return None
        norm_expected = _normalize_email(expected_email)
        with _get_cache_path_lock(cache_path):
            try:
                with gzip.open(cache_path, "rt", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    return None
                payload_email = _normalize_email(data.get("account_email") or "")
                if norm_expected:
                    if payload_email != norm_expected:
                        return None
                elif payload_email:
                    return None
                changed, result_val = mutate_fn(data)
                if changed:
                    data["account_email"] = norm_expected
                    _atomic_write_gzip_json(cache_path, data)
                return result_val
            except Exception:
                return None

    def switch_account(self, email: str) -> None:
        """Switch in-memory & on-disk cleaner index to the specified Google account."""
        norm_email = _normalize_email(email)
        new_path = self._resolve_account_cache_path(norm_email)
        with self._lock:
            self._account_gen += 1
            self._gen_cancel_event.set()
            self._gen_cancel_event = threading.Event()
            self._cancel_event.set()
            self._cancel_event = threading.Event()
            self._scanning = False
            self._active_scan_id = 0
            self._raw_items = []
            self._quota_info = {}
            self._root_id = None
            self._change_token = ""
            self._last_result = None
            self._search_dirty = True
            self._search_index = []
            self._search_folders = {}
            self._account_email = norm_email
            self._cache_path = new_path
            self._cache_loaded = False
        self._ensure_cache_loaded()

    def _save_cache(
        self,
        raw_items: list[dict[str, Any]],
        quota_info: dict[str, Any],
        root_id: Optional[str],
        result: Optional[dict[str, Any]],
        change_token: str = "",
        cache_path: Optional[Path] = None,
        account_email: Optional[str] = None,
    ) -> None:
        if not result:
            return
        with self._lock:
            eff_email = _normalize_email(account_email) if account_email is not None else self._account_email
            target_path = cache_path if cache_path is not None else self._cache_path
        if cache_path is None and not self._explicit_cache_path:
            target_path = self._resolve_account_cache_path(eff_email, allow_migrate=False)
        if self._is_disallowed_unscoped_path(target_path):
            return
        payload = {
            "version": 2,
            "account_email": eff_email,
            "root_id": root_id,
            "change_token": change_token,
            "quota_info": quota_info,
            "raw_items": raw_items,
            "result": result,
        }
        try:
            with _get_cache_path_lock(target_path):
                _atomic_write_gzip_json(target_path, payload)
        except Exception:
            pass

    def _ensure_cache_loaded(self) -> None:
        with self._lock:
            if self._cache_loaded or self._last_result is not None:
                self._cache_loaded = True
                return
            self._cache_loaded = True
            cache_file = self._cache_path
            expected_email = self._account_email
            load_gen = self._account_gen
        if not cache_file.exists():
            return
        try:
            with _get_cache_path_lock(cache_file):
                with gzip.open(cache_file, "rt", encoding="utf-8") as f:
                    data = json.load(f)
            if not isinstance(data, dict):
                return
            payload_email = _normalize_email(data.get("account_email") or "")
            if expected_email:
                if payload_email != expected_email:
                    return
            elif payload_email:
                return
            result = data.get("result")
            if not isinstance(result, dict):
                return
            with self._lock:
                if self._account_gen != load_gen or self._last_result is not None:
                    return
                self._raw_items = list(data.get("raw_items") or [])
                self._quota_info = dict(data.get("quota_info") or {})
                self._root_id = data.get("root_id")
                self._change_token = str(data.get("change_token") or "")
                self._last_result = result
                self._search_dirty = True
        except Exception:
            pass

    def clear_cache(self) -> None:
        with self._lock:
            self._raw_items = []
            self._quota_info = {}
            self._root_id = None
            self._change_token = ""
            self._last_result = None
            self._search_dirty = True
            self._search_index = []
            self._search_folders = {}
            self._cache_loaded = True
            cache_file = self._cache_path
        try:
            cache_file.unlink(missing_ok=True)
        except Exception:
            pass

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._thread_local.session = sess
        return sess

    def _api_request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        sess = self._get_session()
        url = f"https://www.googleapis.com/drive/v3/{path.lstrip('/')}"
        op_email, op_gen, cancel_event, _ = self._current_op_ctx()
        last_exc: Optional[Exception] = None
        refreshed_401 = False

        for attempt in range(4):
            if cancel_event.is_set() or self._is_stale_gen(op_gen):
                raise RuntimeError("Đã dừng thao tác do huỷ hoặc đổi tài khoản.")
            token = self._get_token_for_email(op_email)
            if not token:
                raise RuntimeError("Vui lòng kết nối Google Drive trước khi quét dung lượng.")
            if cancel_event.is_set() or self._is_stale_gen(op_gen):
                raise RuntimeError("Đã dừng thao tác do huỷ hoặc đổi tài khoản.")

            headers = {"Authorization": f"Bearer {token}"}
            resp: Optional[requests.Response] = None
            try:
                resp = sess.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=(10, 35),
                )
                status_code = resp.status_code
                if status_code == 401:
                    if not refreshed_401 and attempt < 3:
                        refreshed_401 = True
                        self._refresh_token_for_email(op_email)
                        if cancel_event.is_set() or self._is_stale_gen(op_gen):
                            raise RuntimeError("Đã dừng thao tác do huỷ hoặc đổi tài khoản.")
                        continue
                    raise RuntimeError("Phiên đăng nhập Google Drive đã hết hạn (HTTP 401).")
                if _is_retryable_status(resp):
                    raise _RetryableCleanerError(f"HTTP {status_code}")
                resp.raise_for_status()
                return resp.json() if resp.content else {}
            except Exception as exc:
                last_exc = exc
                is_retryable = isinstance(exc, _RetryableCleanerError) or (
                    isinstance(exc, requests.exceptions.RequestException)
                    and not isinstance(exc, requests.HTTPError)
                    and classify_error(exc) == ErrorClass.TRANSIENT
                )
                if not is_retryable:
                    if isinstance(exc, RuntimeError):
                        raise
                    raise RuntimeError(format_network_error_vi(exc)) from exc
                maybe_enable_ipv4_fallback(exc)
                if attempt < 3:
                    wait_sec = (1.2 ** attempt) + random.uniform(0.1, 0.4)
                    if cancel_event.wait(timeout=wait_sec) or self._is_stale_gen(op_gen):
                        raise RuntimeError("Đã dừng thao tác do huỷ hoặc đổi tài khoản.") from exc
                    continue
                raise RuntimeError(format_network_error_vi(exc)) from exc
            finally:
                if resp is not None:
                    resp.close()

        assert last_exc is not None
        raise last_exc

    def get_last_result(self) -> Optional[dict[str, Any]]:
        self._ensure_cache_loaded()
        with self._lock:
            return self._last_result

    def is_scanning(self) -> bool:
        with self._lock:
            return self._scanning

    def cancel_scan(self) -> None:
        with self._lock:
            self._cancel_event.set()

    def has_delta_token(self) -> bool:
        self._ensure_cache_loaded()
        with self._lock:
            return bool(self._change_token and self._raw_items)

    def _fetch_change_start_token(self) -> str:
        try:
            resp = self._api_request(
                "GET",
                "changes/startPageToken",
                params={"supportsAllDrives": "true"},
            )
            return str(resp.get("startPageToken") or "")
        except Exception:
            return ""

    def _emit_ctx_event(self, payload: dict[str, Any]) -> None:
        _, _, cancel_event, emit_fn = self._current_op_ctx()
        if cancel_event.is_set():
            return
        if emit_fn is not None:
            emit_fn(payload)
        else:
            self.on_event("cleaner_state", payload)

    def _scan_all_items_parallel(self) -> Optional[list[dict[str, Any]]]:
        """Fast parallel scan using adaptive modifiedTime sharding; falls back gracefully."""
        scan_email, scan_gen, cancel_event, emit_fn = self._current_op_ctx()
        base_q = "trashed = false and 'me' in owners"
        first_resp = self._api_request(
            "GET",
            "files",
            params={
                "q": base_q,
                "fields": _SCAN_FILE_FIELDS,
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        first_batch = first_resp.get("files") or []
        first_next = first_resp.get("nextPageToken")
        if not first_next:
            self._emit_ctx_event({"stage": "scanning", "mode": "full", "scanned": len(first_batch)})
            return first_batch

        # >1000 items: probe min/max modifiedTime to shard across 8 parallel workers
        t_min: Optional[datetime] = None
        t_max: Optional[datetime] = None
        try:
            old_r = self._api_request(
                "GET",
                "files",
                params={
                    "q": base_q,
                    "fields": "files(id, modifiedTime)",
                    "orderBy": "modifiedTime asc",
                    "pageSize": 1,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                },
            )
            new_r = self._api_request(
                "GET",
                "files",
                params={
                    "q": base_q,
                    "fields": "files(id, modifiedTime)",
                    "orderBy": "modifiedTime desc",
                    "pageSize": 1,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                },
            )
            old_f = old_r.get("files") or []
            new_f = new_r.get("files") or []
            t_min = _parse_rfc3339((old_f[0] if old_f else {}).get("modifiedTime") or "")
            t_max = _parse_rfc3339((new_f[0] if new_f else {}).get("modifiedTime") or "")
        except Exception:
            t_min = None
            t_max = None

        items_by_id: dict[str, dict[str, Any]] = {}
        merge_lock = threading.Lock()

        def _merge_batch(batch: list[dict[str, Any]]) -> int:
            with merge_lock:
                for it in batch:
                    fid = it.get("id")
                    if fid:
                        items_by_id[fid] = it
                return len(items_by_id)

        if not t_min or not t_max or (t_max - t_min).total_seconds() < 120:
            # Sequential fallback when all files share nearly identical timestamps
            total_now = _merge_batch(first_batch)
            self._emit_ctx_event({"stage": "scanning", "mode": "full", "scanned": total_now})
            page_token: Optional[str] = first_next
            while page_token:
                if cancel_event.is_set() or self._is_stale_gen(scan_gen):
                    return None
                resp = self._api_request(
                    "GET",
                    "files",
                    params={
                        "q": base_q,
                        "fields": _SCAN_FILE_FIELDS,
                        "pageSize": 1000,
                        "pageToken": page_token,
                        "supportsAllDrives": "true",
                        "includeItemsFromAllDrives": "true",
                    },
                )
                total_now = _merge_batch(resp.get("files") or [])
                self._emit_ctx_event({"stage": "scanning", "mode": "full", "scanned": total_now})
                page_token = resp.get("nextPageToken")
            return list(items_by_id.values())

        # Parallel adaptive time-sharding across 8 workers
        start_dt = t_min - timedelta(seconds=1)
        end_bound = t_max + timedelta(seconds=2)
        num_shards = 12
        step = (end_bound - start_dt) / num_shards
        initial_shards: list[tuple[datetime, Optional[datetime]]] = []
        for idx in range(num_shards):
            s_i = start_dt + step * idx
            e_i: Optional[datetime] = None if idx == num_shards - 1 else (start_dt + step * (idx + 1))
            initial_shards.append((s_i, e_i))

        task_q: deque[tuple[datetime, Optional[datetime]]] = deque(initial_shards)
        active_cnt = 0
        cond = threading.Condition()
        errors: list[Exception] = []
        last_emit = [0.0]

        def _maybe_emit(count_val: int, force: bool = False) -> None:
            now = time.monotonic()
            if force or (now - last_emit[0] >= 0.35):
                last_emit[0] = now
                self._emit_ctx_event({"stage": "scanning", "mode": "full", "scanned": count_val})

        def _pop_task() -> Optional[tuple[datetime, Optional[datetime]]]:
            nonlocal active_cnt
            with cond:
                while not task_q and active_cnt > 0 and not cancel_event.is_set() and not self._is_stale_gen(scan_gen) and not errors:
                    cond.wait(timeout=0.4)
                if cancel_event.is_set() or self._is_stale_gen(scan_gen) or errors or not task_q:
                    return None
                active_cnt += 1
                return task_q.popleft()

        def _finish_task(spawn: list[tuple[datetime, Optional[datetime]]]) -> None:
            nonlocal active_cnt
            with cond:
                for t in spawn:
                    task_q.append(t)
                active_cnt -= 1
                cond.notify_all()

        def _shard_worker() -> None:
            with self._op_context(scan_email, scan_gen, cancel_event, emit_fn):
                while True:
                    task = _pop_task()
                    if task is None:
                        return
                    s_dt, e_dt = task
                    spawn: list[tuple[datetime, Optional[datetime]]] = []
                    try:
                        q_parts = [base_q, f"modifiedTime >= '{_fmt_rfc3339(s_dt)}'"]
                        if e_dt is not None:
                            q_parts.append(f"modifiedTime < '{_fmt_rfc3339(e_dt)}'")
                        shard_q = " and ".join(q_parts)

                        resp = self._api_request(
                            "GET",
                            "files",
                            params={
                                "q": shard_q,
                                "fields": _SCAN_FILE_FIELDS,
                                "orderBy": "modifiedTime asc",
                                "pageSize": 1000,
                                "supportsAllDrives": "true",
                                "includeItemsFromAllDrives": "true",
                            },
                        )
                        batch = resp.get("files") or []
                        nxt = resp.get("nextPageToken")
                        total_now = _merge_batch(batch)
                        _maybe_emit(total_now)

                        if nxt and batch:
                            last_dt = _parse_rfc3339(batch[-1].get("modifiedTime") or "")
                            eff_end = e_dt if e_dt is not None else max(end_bound, (last_dt or end_bound) + timedelta(seconds=2))
                            if last_dt is not None and last_dt > s_dt and (eff_end - last_dt).total_seconds() >= 120:
                                mid = last_dt + (eff_end - last_dt) / 2
                                spawn.append((last_dt, mid))
                                spawn.append((mid, e_dt))
                                nxt = None

                        while nxt:
                            if cancel_event.is_set() or self._is_stale_gen(scan_gen):
                                break
                            resp = self._api_request(
                                "GET",
                                "files",
                                params={
                                    "q": shard_q,
                                    "fields": _SCAN_FILE_FIELDS,
                                    "orderBy": "modifiedTime asc",
                                    "pageSize": 1000,
                                    "pageToken": nxt,
                                    "supportsAllDrives": "true",
                                    "includeItemsFromAllDrives": "true",
                                },
                            )
                            total_now = _merge_batch(resp.get("files") or [])
                            _maybe_emit(total_now)
                            nxt = resp.get("nextPageToken")
                    except Exception as exc:
                        with cond:
                            errors.append(exc)
                            cond.notify_all()
                    finally:
                        _finish_task(spawn)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_shard_worker) for _ in range(8)]
            for fut in futs:
                fut.result()

        if cancel_event.is_set() or self._is_stale_gen(scan_gen):
            return None
        if errors:
            raise errors[0]

        _maybe_emit(len(items_by_id), force=True)
        return list(items_by_id.values())

    def _sync_changes_delta(
        self,
        existing_items: list[dict[str, Any]],
        change_token: str,
    ) -> Optional[tuple[list[dict[str, Any]], str, int]]:
        """Apply incremental Drive changes since change_token. Returns None if fallback to full scan is needed."""
        _, scan_gen, cancel_event, _ = self._current_op_ctx()
        items_by_id: dict[str, dict[str, Any]] = {}
        for it in existing_items:
            fid = it.get("id")
            if fid and not it.get("trashed"):
                items_by_id[fid] = it

        token = change_token
        new_start_token = change_token
        changes_applied = 0
        self._emit_ctx_event(
            {"stage": "scanning", "mode": "delta", "scanned": len(items_by_id), "changes_count": 0}
        )

        while token:
            if cancel_event.is_set() or self._is_stale_gen(scan_gen):
                return None
            resp = self._api_request(
                "GET",
                "changes",
                params={
                    "pageToken": token,
                    "pageSize": 1000,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                    "fields": (
                        "nextPageToken, newStartPageToken, changes(fileId, removed, "
                        "file(id, name, mimeType, size, md5Checksum, parents, modifiedTime, "
                        "thumbnailVersion, imageMediaMetadata(width,height,rotation,time), resourceKey, trashed, ownedByMe))"
                    ),
                },
            )
            for chg in resp.get("changes") or []:
                fid = chg.get("fileId")
                if not fid:
                    continue
                f = chg.get("file")
                if chg.get("removed") or not f or f.get("trashed") or not f.get("ownedByMe", True):
                    items_by_id.pop(fid, None)
                else:
                    items_by_id[fid] = {
                        "id": f["id"],
                        "name": f.get("name") or f["id"],
                        "mimeType": f.get("mimeType") or "",
                        "size": f.get("size") or "0",
                        "md5Checksum": f.get("md5Checksum") or "",
                        "parents": list(f.get("parents") or []),
                        "modifiedTime": f.get("modifiedTime") or "",
                        "modifiedTimeRaw": f.get("modifiedTime") or "",
                        "thumbnailVersion": f.get("thumbnailVersion") or "",
                        "imageMediaMetadata": f.get("imageMediaMetadata") or {},
                        "resourceKey": f.get("resourceKey") or "",
                    }
                changes_applied += 1

            self._emit_ctx_event(
                {"stage": "scanning", "mode": "delta", "scanned": len(items_by_id), "changes_count": changes_applied}
            )
            nxt = resp.get("nextPageToken")
            if resp.get("newStartPageToken"):
                new_start_token = str(resp["newStartPageToken"])
            if not nxt:
                break
            token = nxt

        return list(items_by_id.values()), new_start_token, changes_applied

    def start_scan(self, force_full: bool = False) -> dict[str, Any]:
        with self._lock:
            op_email = self._account_email or _normalize_email(
                getattr(self.auth, "get_active_email", lambda: "")() or ""
            )
            op_gen = self._account_gen
        if not self._get_token_for_email(op_email):
            return {"ok": False, "error": "Chưa kết nối tài khoản Google Drive."}
        self._ensure_cache_loaded()
        with self._lock:
            if self._account_gen != op_gen:
                return {"ok": False, "error": "Tài khoản đã thay đổi."}
            if self._scanning:
                return {"ok": False, "error": "Đang quét dung lượng, vui lòng chờ..."}
            self._scanning = True
            self._scan_seq += 1
            scan_id = self._scan_seq
            self._active_scan_id = scan_id
            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            scan_gen = self._account_gen
            scan_email = self._account_email or op_email
            scan_cache_path = self._cache_path
            snap_items = list(self._raw_items)
            snap_token = self._change_token
            snap_root = self._root_id

        def _is_current() -> bool:
            with self._lock:
                return (
                    self._account_gen == scan_gen
                    and self._active_scan_id == scan_id
                    and not cancel_event.is_set()
                )

        def _emit_if_current(payload: dict[str, Any]) -> None:
            if not _is_current():
                return
            self.on_event("cleaner_state", {**payload, "account_email": scan_email})

        def _emit_cancelled_if_same_account() -> None:
            with self._lock:
                if self._account_gen != scan_gen or self._active_scan_id != scan_id:
                    return
            self.on_event("cleaner_state", {"stage": "cancelled", "account_email": scan_email})

        def _worker() -> None:
            try:
                with self._op_context(scan_email, scan_gen, cancel_event, _emit_if_current):
                    _emit_if_current({"stage": "scanning", "mode": "full", "scanned": 0})
                    if not _is_current():
                        _emit_cancelled_if_same_account()
                        return
                    about = self._api_request("GET", "about", params={"fields": "storageQuota"})
                    quota = about.get("storageQuota") or {}
                    root_id = snap_root
                    if not root_id:
                        if not _is_current():
                            _emit_cancelled_if_same_account()
                            return
                        root_meta = self._api_request("GET", "files/root", params={"fields": "id"})
                        root_id = root_meta.get("id")

                    items: Optional[list[dict[str, Any]]] = None
                    new_token = snap_token
                    used_delta = False

                    if not force_full and snap_token and snap_items:
                        try:
                            delta_res = self._sync_changes_delta(snap_items, snap_token)
                            if cancel_event.is_set() or self._is_stale_gen(scan_gen):
                                _emit_cancelled_if_same_account()
                                return
                            if delta_res is not None:
                                items, new_token, _ = delta_res
                                used_delta = True
                        except Exception:
                            items = None

                    if items is None:
                        if not _is_current():
                            _emit_cancelled_if_same_account()
                            return
                        new_token = self._fetch_change_start_token()
                        items = self._scan_all_items_parallel()
                        if items is None or cancel_event.is_set() or self._is_stale_gen(scan_gen):
                            _emit_cancelled_if_same_account()
                            return

                    result = analyze_drive_items(items, quota_info=quota, root_id=root_id)
                    result["scan_mode"] = "delta" if used_delta else "full"
                    with self._lock:
                        if self._account_gen != scan_gen or self._active_scan_id != scan_id or cancel_event.is_set():
                            should_emit_cancel = self._account_gen == scan_gen and self._active_scan_id == scan_id
                            if not should_emit_cancel:
                                return
                        else:
                            should_emit_cancel = False
                            self._raw_items = items
                            self._quota_info = quota
                            self._root_id = root_id
                            self._change_token = new_token
                            self._last_result = result
                            self._search_dirty = True
                            self._cache_loaded = True
                    if should_emit_cancel:
                        _emit_cancelled_if_same_account()
                        return
                    self._save_cache(
                        items,
                        quota,
                        root_id,
                        result,
                        change_token=new_token,
                        cache_path=scan_cache_path,
                        account_email=scan_email,
                    )
                    _emit_if_current({"stage": "done", "result": result, "mode": result["scan_mode"]})
            except Exception as exc:
                _emit_if_current({"stage": "error", "error": str(exc)})
            finally:
                with self._lock:
                    if self._active_scan_id == scan_id and self._account_gen == scan_gen:
                        self._scanning = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def _persist_trash_to_cache_file(
        self,
        cache_path: Path,
        trashed_ids: set[str],
        account_email: str,
    ) -> None:
        def _mutate(data: dict[str, Any]) -> tuple[bool, None]:
            raw_items = list(data.get("raw_items") or [])
            if not raw_items:
                return False, None
            to_remove = _collect_descendant_ids(raw_items, trashed_ids)
            remaining: list[dict[str, Any]] = []
            removed_bytes = 0
            for it in raw_items:
                if it.get("id") in to_remove:
                    if it.get("mimeType") != FOLDER_MIME:
                        removed_bytes += int(it.get("size") or it.get("quotaBytesUsed") or 0)
                else:
                    remaining.append(it)
            if len(remaining) == len(raw_items):
                return False, None
            data["raw_items"] = remaining
            quota = dict(data.get("quota_info") or {})
            if quota:
                old_trash = int(quota.get("usageInDriveTrash") or 0)
                old_drive = int(quota.get("usageInDrive") or 0)
                quota["usageInDriveTrash"] = old_trash + removed_bytes
                quota["usageInDrive"] = max(0, old_drive - removed_bytes)
                data["quota_info"] = quota
            if data.get("result") is not None:
                data["result"] = analyze_drive_items(
                    remaining, quota_info=quota, root_id=data.get("root_id")
                )
            return True, None

        self._update_account_cache_file(cache_path, account_email, _mutate)

    def trash_files(self, file_ids: list[str], account_email: str = "") -> dict[str, Any]:
        raw_ids = [fid for fid in (file_ids or []) if fid]
        if not raw_ids:
            return {"ok": False, "error": "Chưa chọn mục nào."}
        if any(not is_valid_drive_id(fid) for fid in raw_ids):
            return {"ok": False, "error": "ID tệp Google Drive không hợp lệ."}
        ids = raw_ids

        with self._lock:
            active_email = self._account_email or _normalize_email(
                getattr(self.auth, "get_active_email", lambda: "")() or ""
            )
            op_email = _normalize_email(account_email) or active_email
            op_gen = self._account_gen
            gen_cancel = self._gen_cancel_event
            is_active_target = (op_email == active_email)
            op_cache_path = (
                self._cache_path
                if is_active_target
                else self._resolve_account_cache_path(op_email, allow_migrate=False)
            )

        def _worker() -> None:
            if is_active_target and not self._is_stale_gen(op_gen):
                self._ensure_cache_loaded()
            with self._lock:
                if self._account_gen != op_gen:
                    return
                size_map = (
                    {it.get("id"): int(it.get("size") or it.get("quotaBytesUsed") or 0) for it in self._raw_items}
                    if is_active_target
                    else {}
                )
            if is_active_target and not self._is_stale_gen(op_gen):
                self.on_event(
                    "cleaner_state",
                    {"stage": "trashing", "done": 0, "total": len(ids), "account_email": op_email},
                )
            trashed_ids: set[str] = set()
            trashed_bytes = 0
            err_msg = ""

            def _trash_one(fid: str) -> tuple[str, bool, str]:
                if gen_cancel.is_set() or self._is_stale_gen(op_gen):
                    return fid, False, ""
                try:
                    with self._op_context(op_email, op_gen, gen_cancel):
                        self._api_request(
                            "PATCH",
                            f"files/{fid}",
                            params={"supportsAllDrives": "true"},
                            json_body={"trashed": True},
                        )
                    return fid, True, ""
                except Exception as exc:
                    return fid, False, str(exc)

            done = 0
            switched = False
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_trash_one, fid) for fid in ids]
                for fut in as_completed(futs):
                    if fut.cancelled():
                        continue
                    fid, ok, err = fut.result()
                    done += 1
                    if ok:
                        trashed_ids.add(fid)
                        trashed_bytes += size_map.get(fid, 0)
                    elif err:
                        err_msg = err
                    if self._is_stale_gen(op_gen) or gen_cancel.is_set():
                        switched = True
                        for pending in futs:
                            pending.cancel()
                        continue
                    if is_active_target and not switched:
                        self.on_event(
                            "cleaner_state",
                            {"stage": "trashing", "done": done, "total": len(ids), "account_email": op_email},
                        )

            with self._lock:
                still_active = self._account_gen == op_gen and is_active_target
                if still_active:
                    if trashed_ids and self._raw_items:
                        to_remove = _collect_descendant_ids(self._raw_items, trashed_ids)
                        removed_bytes = sum(
                            int(it.get("size") or it.get("quotaBytesUsed") or 0)
                            for it in self._raw_items
                            if it.get("id") in to_remove and it.get("mimeType") != FOLDER_MIME
                        )
                        trashed_bytes = max(trashed_bytes, removed_bytes)
                        self._raw_items = [it for it in self._raw_items if it.get("id") not in to_remove]
                        self._search_dirty = True
                        if self._quota_info:
                            old_trash = int(self._quota_info.get("usageInDriveTrash") or 0)
                            old_drive = int(self._quota_info.get("usageInDrive") or 0)
                            self._quota_info["usageInDriveTrash"] = old_trash + trashed_bytes
                            self._quota_info["usageInDrive"] = max(0, old_drive - trashed_bytes)
                        self._last_result = analyze_drive_items(
                            self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                        )
                    updated_res = self._last_result
                    snap_items = list(self._raw_items)
                    snap_quota = dict(self._quota_info)
                    snap_root = self._root_id
                    snap_token = self._change_token
                else:
                    updated_res = None
                    snap_items = []
                    snap_quota = {}
                    snap_root = None
                    snap_token = ""

            if not still_active:
                if trashed_ids:
                    self._persist_trash_to_cache_file(op_cache_path, trashed_ids, op_email)
                return

            if trashed_ids and updated_res:
                self._save_cache(
                    snap_items,
                    snap_quota,
                    snap_root,
                    updated_res,
                    change_token=snap_token,
                    cache_path=op_cache_path,
                    account_email=op_email,
                )

            if not self._is_stale_gen(op_gen):
                self.on_event(
                    "cleaner_state",
                    {
                        "stage": "trash_done",
                        "trashed_count": len(trashed_ids),
                        "trashed_bytes": trashed_bytes,
                        "error": err_msg,
                        "result": updated_res,
                        "account_email": op_email,
                    },
                )

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def empty_trash(self, account_email: str = "") -> dict[str, Any]:
        with self._lock:
            active_email = self._account_email or _normalize_email(
                getattr(self.auth, "get_active_email", lambda: "")() or ""
            )
            op_email = _normalize_email(account_email) or active_email
            op_gen = self._account_gen
            gen_cancel = self._gen_cancel_event
            is_active_target = (op_email == active_email)
            op_cache_path = (
                self._cache_path
                if is_active_target
                else self._resolve_account_cache_path(op_email, allow_migrate=False)
            )
        if is_active_target:
            self._ensure_cache_loaded()
        try:
            with self._op_context(op_email, op_gen, gen_cancel):
                self._api_request("DELETE", "files/trash")
            with self._lock:
                still_active = self._account_gen == op_gen and is_active_target
                if still_active:
                    if self._quota_info:
                        tr = int(self._quota_info.get("usageInDriveTrash") or 0)
                        ut = int(self._quota_info.get("usage") or 0)
                        self._quota_info["usageInDriveTrash"] = 0
                        self._quota_info["usage"] = max(0, ut - tr)
                    if self._raw_items:
                        self._last_result = analyze_drive_items(
                            self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                        )
                    updated_res = self._last_result
                    snap_items = list(self._raw_items)
                    snap_quota = dict(self._quota_info)
                    snap_root = self._root_id
                    snap_token = self._change_token
                else:
                    updated_res = None
                    snap_items = []
                    snap_quota = {}
                    snap_root = None
                    snap_token = ""

            if still_active and updated_res:
                self._save_cache(
                    snap_items,
                    snap_quota,
                    snap_root,
                    updated_res,
                    change_token=snap_token,
                    cache_path=op_cache_path,
                    account_email=op_email,
                )
            elif not still_active:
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

                self._update_account_cache_file(op_cache_path, op_email, _clear_trash_quota)
            return {"ok": True, "result": updated_res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _ensure_search_index(self) -> tuple[
        list[_SearchIndexRow],
        dict[str, dict[str, Any]],
        Optional[str],
        str,
    ]:
        with self._lock:
            if not self._search_dirty and self._raw_items:
                return (
                    self._search_index,
                    self._search_folders,
                    self._root_id,
                    (self._last_result or {}).get("scanned_at") or "",
                )
            raw_items = list(self._raw_items)
            root_id = self._root_id
            scanned_at = (self._last_result or {}).get("scanned_at") or ""

            folders: dict[str, dict[str, Any]] = {}
            index: list[_SearchIndexRow] = []
            for it in raw_items:
                if it.get("trashed"):
                    continue
                fid = it.get("id")
                if not fid:
                    continue
                name = it.get("name") or fid
                mime = it.get("mimeType") or ""
                is_folder = mime == FOLDER_MIME
                if is_folder:
                    folders[fid] = it
                parents = it.get("parents") or []
                parent_id = parents[0] if parents else ""
                if parent_id == root_id:
                    parent_id = "root"
                size = int(it.get("size") or it.get("quotaBytesUsed") or 0)
                mod_raw = it.get("modifiedTimeRaw") or it.get("modifiedTime") or ""
                mod_str = mod_raw[:16].replace("T", " ")
                thumb = it.get("thumbnailLink") or ""
                web_link = it.get("webViewLink") or f"https://drive.google.com/open?id={fid}"
                md5 = it.get("md5Checksum") or ""
                thumb_ver = it.get("thumbnailVersion") or ""
                img_meta = it.get("imageMediaMetadata") or {}
                index.append((
                    fid,
                    name,
                    name.lower(),
                    _fold_search_text(name),
                    is_folder,
                    size,
                    mod_str,
                    mime,
                    parent_id or "root",
                    thumb,
                    web_link,
                    mod_raw,
                    md5,
                    thumb_ver,
                    img_meta,
                ))

            self._search_index = index
            self._search_folders = folders
            self._search_dirty = False
            return index, folders, root_id, scanned_at

    def _matches_active_account(self, account_email: str) -> tuple[bool, str]:
        target_email = _normalize_email(account_email)
        with self._lock:
            active_email = self._account_email or _normalize_email(
                getattr(self.auth, "get_active_email", lambda: "")() or ""
            )
        return (not target_email or target_email == active_email), (target_email or active_email)

    def search_cached_items(self, query: str, limit: int = 300, account_email: str = "") -> dict[str, Any]:
        """Instant offline search across pre-indexed Google Drive scan metadata."""
        matches_active, _ = self._matches_active_account(account_email)
        if not matches_active:
            return {
                "has_cache": False,
                "scanned_at": "",
                "total_indexed": 0,
                "total_matches": 0,
                "items": [],
            }
        self._ensure_cache_loaded()
        index, folders, root_id, scanned_at = self._ensure_search_index()

        if not index:
            return {
                "has_cache": False,
                "scanned_at": "",
                "total_indexed": 0,
                "total_matches": 0,
                "items": [],
            }

        trail_cache: dict[str, tuple[str, list[dict[str, str]]]] = {}

        def resolve_location(parent_id: str) -> tuple[str, list[dict[str, str]]]:
            if not parent_id or parent_id == "root" or parent_id == root_id:
                return "My Drive", [{"id": "root", "name": "My Drive"}]
            cached = trail_cache.get(parent_id)
            if cached is not None:
                return cached

            chain: list[dict[str, str]] = []
            seen: set[str] = set()
            cur: Optional[str] = parent_id
            reached_root = False
            while cur and cur not in seen:
                seen.add(cur)
                if cur == root_id:
                    reached_root = True
                    break
                node = folders.get(cur)
                if not node:
                    break
                chain.append({"id": cur, "name": node.get("name") or cur})
                parents = node.get("parents") or []
                cur = parents[0] if parents else None
                if not cur:
                    reached_root = True
                    break
            chain.reverse()
            if reached_root or not root_id:
                crumbs = [{"id": "root", "name": "My Drive"}] + chain
                path_str = "My Drive" + ((" / " + " / ".join(c["name"] for c in chain)) if chain else "")
            else:
                crumbs = chain or [{"id": "root", "name": "My Drive"}]
                path_str = " / ".join(c["name"] for c in chain) if chain else "My Drive"
            trail_cache[parent_id] = (path_str, crumbs)
            return path_str, crumbs

        q_raw = (query or "").strip().lower()
        q_folded = _fold_search_text(q_raw)
        tokens_folded = [t for t in q_folded.split() if t]
        tokens_raw = [t for t in q_raw.split() if t]

        scored: list[tuple[int, int, str, int]] = []
        for idx, row in enumerate(index):
            name_low = row[2]
            name_folded = row[3]
            if tokens_folded:
                ok = True
                for tok in tokens_folded:
                    if tok not in name_folded:
                        ok = False
                        break
                if not ok:
                    continue
                if name_low == q_raw or name_folded == q_folded:
                    rank = 0
                elif name_low.startswith(q_raw) or name_folded.startswith(q_folded):
                    rank = 1
                elif all(tok in name_low for tok in tokens_raw):
                    rank = 2
                else:
                    rank = 3
            else:
                rank = 2
            scored.append((rank, 0 if row[4] else 1, name_low, idx))

        scored.sort()
        total_matches = len(scored)
        cap = max(1, limit)
        results: list[dict[str, Any]] = []
        for _, _, _, idx in scored[:cap]:
            (
                fid,
                name,
                _,
                _,
                is_folder,
                size,
                mod_str,
                mime,
                parent_id,
                thumb,
                web_link,
                mod_raw,
                md5,
                thumb_ver,
                img_meta,
            ) = index[idx]
            folder_path, breadcrumbs = resolve_location(parent_id)
            results.append(
                {
                    "id": fid,
                    "name": name,
                    "mimeType": mime,
                    "is_folder": is_folder,
                    "size": size,
                    "modifiedTime": mod_str,
                    "modifiedTimeRaw": mod_raw,
                    "md5Checksum": md5,
                    "thumbnailVersion": thumb_ver,
                    "imageMediaMetadata": img_meta,
                    "webViewLink": web_link,
                    "shared": False,
                    "thumbnailLink": thumb,
                    "hasThumbnail": bool(thumb),
                    "parent_id": parent_id,
                    "folder_path": folder_path,
                    "breadcrumbs": breadcrumbs,
                    "from_cache": True,
                }
            )

        return {
            "has_cache": True,
            "scanned_at": scanned_at,
            "total_indexed": len(index),
            "total_matches": total_matches,
            "items": results,
        }

    def sync_cache_rename(self, file_id: str, new_name: str, account_email: str = "") -> None:
        """Keep cached scan in sync when an item is renamed in Explorer."""
        matches_active, eff_email = self._matches_active_account(account_email)
        if not matches_active:
            if self._explicit_cache_path:
                return
            target_path = self._resolve_account_cache_path(eff_email, allow_migrate=False)

            def _rename_off_active(data: dict[str, Any]) -> tuple[bool, None]:
                raw_items = list(data.get("raw_items") or [])
                changed = False
                for it in raw_items:
                    if it.get("id") == file_id:
                        it["name"] = new_name
                        changed = True
                        break
                if not changed:
                    return False, None
                data["raw_items"] = raw_items
                if data.get("result") is not None:
                    data["result"] = analyze_drive_items(
                        raw_items, quota_info=dict(data.get("quota_info") or {}), root_id=data.get("root_id")
                    )
                return True, None

            self._update_account_cache_file(target_path, eff_email, _rename_off_active)
            return

        self._ensure_cache_loaded()
        changed = False
        with self._lock:
            if not self._raw_items:
                return
            for it in self._raw_items:
                if it.get("id") == file_id:
                    it["name"] = new_name
                    changed = True
                    break
            if changed:
                self._search_dirty = True
                self._last_result = analyze_drive_items(
                    self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_token = self._change_token
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(
                snap_items, snap_quota, snap_root, snap_res, change_token=snap_token, account_email=eff_email
            )

    def sync_cache_trash(self, file_ids: list[str], account_email: str = "") -> list[dict[str, Any]]:
        """Keep cached scan in sync when items are trashed in Explorer, returning removed raw items."""
        ids = {x for x in (file_ids or []) if x}
        if not ids:
            return []
        matches_active, eff_email = self._matches_active_account(account_email)
        if not matches_active:
            if self._explicit_cache_path:
                return []
            target_path = self._resolve_account_cache_path(eff_email, allow_migrate=False)

            def _trash_off_active(data: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
                raw_items = list(data.get("raw_items") or [])
                to_remove = _collect_descendant_ids(raw_items, ids)
                removed: list[dict[str, Any]] = []
                remaining: list[dict[str, Any]] = []
                for it in raw_items:
                    if it.get("id") in to_remove:
                        removed.append(dict(it))
                    else:
                        remaining.append(it)
                if not removed:
                    return False, []
                data["raw_items"] = remaining
                if data.get("result") is not None:
                    data["result"] = analyze_drive_items(
                        remaining, quota_info=dict(data.get("quota_info") or {}), root_id=data.get("root_id")
                    )
                return True, removed

            res = self._update_account_cache_file(target_path, eff_email, _trash_off_active)
            return list(res) if res else []

        self._ensure_cache_loaded()
        removed_items: list[dict[str, Any]] = []
        changed = False
        with self._lock:
            if not self._raw_items:
                return []
            to_remove = _collect_descendant_ids(self._raw_items, ids)

            remaining: list[dict[str, Any]] = []
            for it in self._raw_items:
                if it.get("id") in to_remove:
                    removed_items.append(dict(it))
                else:
                    remaining.append(it)
            changed = len(remaining) != len(self._raw_items)
            self._raw_items = remaining
            if changed:
                self._search_dirty = True
                if self._last_result is not None:
                    self._last_result = analyze_drive_items(
                        self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                    )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_token = self._change_token
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(
                snap_items, snap_quota, snap_root, snap_res, change_token=snap_token, account_email=eff_email
            )
        return removed_items

    def sync_cache_restore(self, items: list[dict[str, Any]], account_email: str = "") -> None:
        """Restore trashed raw items into the strictly matching account's cleaner cache."""
        valid_items = [dict(it) for it in (items or []) if isinstance(it, dict) and it.get("id")]
        if not valid_items:
            return
        matches_active, target_email = self._matches_active_account(account_email)

        if matches_active:
            self._ensure_cache_loaded()
            added = False
            with self._lock:
                existing_ids = {it.get("id") for it in self._raw_items if it.get("id")}
                for it in valid_items:
                    if it["id"] not in existing_ids:
                        self._raw_items.append(it)
                        existing_ids.add(it["id"])
                        added = True
                if added:
                    self._search_dirty = True
                    if self._last_result is not None:
                        self._last_result = analyze_drive_items(
                            self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                        )
                snap_items = list(self._raw_items)
                snap_quota = dict(self._quota_info)
                snap_root = self._root_id
                snap_token = self._change_token
                snap_res = self._last_result
            if added and snap_res:
                self._save_cache(
                    snap_items, snap_quota, snap_root, snap_res, change_token=snap_token, account_email=target_email
                )
            return

        if self._explicit_cache_path:
            return
        target_path = self._resolve_account_cache_path(target_email, allow_migrate=False)

        def _restore_off_active(data: dict[str, Any]) -> tuple[bool, None]:
            raw_items = list(data.get("raw_items") or [])
            existing_ids = {it.get("id") for it in raw_items if isinstance(it, dict) and it.get("id")}
            added = False
            for it in valid_items:
                if it["id"] not in existing_ids:
                    raw_items.append(it)
                    existing_ids.add(it["id"])
                    added = True
            if not added:
                return False, None
            data["raw_items"] = raw_items
            if data.get("result") is not None:
                data["result"] = analyze_drive_items(
                    raw_items,
                    quota_info=dict(data.get("quota_info") or {}),
                    root_id=data.get("root_id"),
                )
            return True, None

        self._update_account_cache_file(target_path, target_email, _restore_off_active)

    def sync_cache_add_folder(self, folder: dict[str, Any], parent_id: str, account_email: str = "") -> None:
        """Keep cached scan in sync when a new folder is created in Explorer."""
        if not folder or not folder.get("id"):
            return
        matches_active, eff_email = self._matches_active_account(account_email)
        if not matches_active:
            if self._explicit_cache_path:
                return
            target_path = self._resolve_account_cache_path(eff_email, allow_migrate=False)

            def _add_off_active(data: dict[str, Any]) -> tuple[bool, None]:
                raw_items = list(data.get("raw_items") or [])
                if not raw_items:
                    return False, None
                root_id = data.get("root_id")
                resolved_parent = root_id if parent_id == "root" and root_id else parent_id
                raw_items.append(
                    {
                        "id": folder["id"],
                        "name": folder.get("name") or folder["id"],
                        "mimeType": FOLDER_MIME,
                        "size": 0,
                        "parents": [resolved_parent] if resolved_parent else [],
                        "modifiedTime": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                        "webViewLink": folder.get("webViewLink") or f"https://drive.google.com/open?id={folder['id']}",
                    }
                )
                data["raw_items"] = raw_items
                if data.get("result") is not None:
                    data["result"] = analyze_drive_items(
                        raw_items, quota_info=dict(data.get("quota_info") or {}), root_id=root_id
                    )
                return True, None

            self._update_account_cache_file(target_path, eff_email, _add_off_active)
            return

        self._ensure_cache_loaded()
        with self._lock:
            if not self._raw_items:
                return
            resolved_parent = self._root_id if parent_id == "root" and self._root_id else parent_id
            self._raw_items.append(
                {
                    "id": folder["id"],
                    "name": folder.get("name") or folder["id"],
                    "mimeType": FOLDER_MIME,
                    "size": 0,
                    "parents": [resolved_parent] if resolved_parent else [],
                    "modifiedTime": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                    "webViewLink": folder.get("webViewLink") or f"https://drive.google.com/open?id={folder['id']}",
                }
            )
            self._search_dirty = True
            self._last_result = analyze_drive_items(
                self._raw_items, quota_info=self._quota_info, root_id=self._root_id
            )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_token = self._change_token
            snap_res = self._last_result
        if snap_res:
            self._save_cache(
                snap_items, snap_quota, snap_root, snap_res, change_token=snap_token, account_email=eff_email
            )

    def sync_cache_move(self, file_ids: list[str], target_folder_id: str, account_email: str = "") -> None:
        """Keep cached scan in sync when items are moved in Explorer."""
        ids = {x for x in (file_ids or []) if x}
        if not ids:
            return
        matches_active, eff_email = self._matches_active_account(account_email)
        if not matches_active:
            if self._explicit_cache_path:
                return
            target_path = self._resolve_account_cache_path(eff_email, allow_migrate=False)

            def _move_off_active(data: dict[str, Any]) -> tuple[bool, None]:
                raw_items = list(data.get("raw_items") or [])
                root_id = data.get("root_id")
                resolved_parent = root_id if target_folder_id == "root" and root_id else target_folder_id
                changed = False
                for it in raw_items:
                    if it.get("id") in ids:
                        it["parents"] = [resolved_parent] if resolved_parent else []
                        changed = True
                if not changed:
                    return False, None
                data["raw_items"] = raw_items
                if data.get("result") is not None:
                    data["result"] = analyze_drive_items(
                        raw_items, quota_info=dict(data.get("quota_info") or {}), root_id=root_id
                    )
                return True, None

            self._update_account_cache_file(target_path, eff_email, _move_off_active)
            return

        self._ensure_cache_loaded()
        changed = False
        with self._lock:
            if not self._raw_items:
                return
            resolved_parent = self._root_id if target_folder_id == "root" and self._root_id else target_folder_id
            for it in self._raw_items:
                if it.get("id") in ids:
                    it["parents"] = [resolved_parent] if resolved_parent else []
                    changed = True
            if changed:
                self._search_dirty = True
                self._last_result = analyze_drive_items(
                    self._raw_items, quota_info=self._quota_info, root_id=self._root_id
                )
            snap_items = list(self._raw_items)
            snap_quota = dict(self._quota_info)
            snap_root = self._root_id
            snap_token = self._change_token
            snap_res = self._last_result
        if changed and snap_res:
            self._save_cache(
                snap_items, snap_quota, snap_root, snap_res, change_token=snap_token, account_email=eff_email
            )
