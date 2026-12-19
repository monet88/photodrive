"""Authenticated loopback Pixel Cache HTTP proxy and partitioned disk LRU."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import CancelledError, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests

from core.config import atomic_write_json, get_pixel_cache_dir
from core.drive_parser import is_valid_drive_id, is_valid_resource_key
from core.editor_handoff import _is_link_or_reparse
from core.pacer import AdaptivePacer
from core.retry import RetryEvent, RetryPolicy, execute_with_retry

_FIFE_SIZE_RE = re.compile(r"=s\d+(?:-[a-z0-9-]+)?$")
_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9._@-]+")
_ROUTE_RE = re.compile(r"^/v1/([^/]+)/img/([^/]+)/([^/?]+)$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_BLOB_NAME_RE = re.compile(r"^(grid|lightbox)_[0-9a-f]{64}\.bin$")
_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_FALLBACK_STATUSES = {400, 403, 404, 410}
_EXPIRED_THUMB_STATUSES = {403, 404, 410}
_QUOTA_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
_MAX_REDIRECTS = 3
_MAX_METADATA_BYTES = 256 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_STREAM_CHUNK_SIZE = 65536
_ALLOWED_UPSTREAM_HOSTS = {"www.googleapis.com", "docs.google.com", "drive-thirdparty.googleusercontent.com"}
_ALLOWED_UPSTREAM_HOST_RE = re.compile(r"^lh\d+\.(googleusercontent\.com|ggpht\.com)$")
_ALLOWED_IMAGE_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/bmp",
    "image/avif",
}
_IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".avif", ".cr2", ".cr3", ".arw", ".nef", ".nrw",
    ".dng", ".raf", ".orf", ".rw2", ".psd", ".psb", ".pef", ".srw",
    ".3fr", ".iiq",
}


def _is_image_item(item: dict[str, Any]) -> bool:
    mime = str(item.get("mimeType") or "").lower()
    if mime.startswith("image/"):
        return True
    name = str(item.get("name") or "").lower()
    return any(name.endswith(ext) for ext in _IMAGE_EXTENSIONS)


def _is_allowed_upstream_url(url: str) -> bool:
    """Allow only HTTPS Google thumbnail/API hosts without userinfo or custom ports."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return bool(host) and (host in _ALLOWED_UPSTREAM_HOSTS or bool(_ALLOWED_UPSTREAM_HOST_RE.fullmatch(host)))


_HASHED_ACCT_KEY_RE = re.compile(r"^ak_[0-9a-f]{12}_")


def _hash_account_key(raw: str) -> str:
    if _HASHED_ACCT_KEY_RE.match(raw) and _SAFE_KEY_RE.search(raw) is None:
        return raw
    cleaned = _SAFE_KEY_RE.sub("_", raw)
    if cleaned == raw:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"ak_{digest}_{cleaned}"


def _normalize_purge_account_key(account_email: str) -> str:
    """Normalize a non-empty account email for purging without falling back to active account."""
    raw = (account_email or "").strip().lower()
    return _hash_account_key(raw) if raw else ""


def _strip_win_extended_prefix(path_str: str) -> str:
    return path_str[4:] if path_str.startswith("\\\\?\\") else path_str


def _close_response_quietly(resp: Any) -> None:
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _read_stream_bounded(resp: Any, max_bytes: int) -> bytes | None:
    """Read an HTTP response body via streaming while enforcing Content-Length and byte caps."""
    if max_bytes <= 0:
        return None
    headers = getattr(resp, "headers", None) or {}
    raw_cl = headers.get("Content-Length") or headers.get("content-length")
    if raw_cl is not None:
        try:
            cl = int(str(raw_cl).strip())
        except (TypeError, ValueError):
            return None
        if cl < 0 or cl > max_bytes:
            return None
    iter_fn: Any = getattr(resp, "iter_content", None)
    if callable(iter_fn):
        buf = bytearray()
        chunks: Any = iter_fn(chunk_size=_STREAM_CHUNK_SIZE)
        for chunk in chunks:
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None
        return bytes(buf)
    raw = getattr(resp, "content", b"") or b""
    if len(raw) > max_bytes:
        return None
    return bytes(raw)


def _detached_error_response(status_code: int, headers: Any, body: bytes) -> requests.Response:
    """Build a closed-safe Response copy so retry classification never holds a live socket."""
    copy = requests.Response()
    copy.status_code = int(status_code)
    if headers:
        for k, v in headers.items():
            copy.headers[str(k)] = str(v)
    copy._content = body
    return copy


def _is_quota_403(resp: Any, raw_body: bytes | None = None) -> bool:
    if getattr(resp, "status_code", None) != 403:
        return False
    raw = raw_body if raw_body is not None else (_read_stream_bounded(resp, _MAX_ERROR_BODY_BYTES) or b"")
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    err = payload.get("error")
    if isinstance(err, dict):
        if str(err.get("reason") or "") in _QUOTA_REASONS:
            return True
        for sub in err.get("errors") or []:
            if isinstance(sub, dict) and str(sub.get("reason") or "") in _QUOTA_REASONS:
                return True
    return False


def clamp_pixel_cache_mb(value: Any, default: int = 150) -> int:
    """Clamp Pixel Cache size limit to the supported 100..200 MB range."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(100, min(200, parsed))


def normalize_account_key(account_email: str = "", auth: Any = None) -> str:
    """Normalize account identity, resolving empty legacy emails via active account."""
    raw = (account_email or "").strip().lower()
    if not raw and auth is not None:
        try:
            raw = (auth.get_active_email() or "").strip().lower()
        except Exception:
            raw = ""
    return _hash_account_key(raw) if raw else "default"


def rewrite_thumbnail_url(url: str, size: int) -> str:
    """Safely rewrite a Google Drive thumbnailLink to the requested longest-edge size."""
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.endswith(".googleusercontent.com") or host == "googleusercontent.com" or host.endswith(".ggpht.com") or host == "ggpht.com":
        path = parts.path or ""
        if _FIFE_SIZE_RE.search(path):
            new_path = _FIFE_SIZE_RE.sub(f"=s{size}", path)
        else:
            new_path = f"{path}=s{size}"
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))

    query_params = parse_qs(parts.query, keep_blank_values=True)
    if "sz" in query_params:
        query_params["sz"] = [f"s{size}"]
        new_query = urlencode(query_params, doseq=True)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))

    return url


def build_thumbnail_fallback_urls(url: str, size: int) -> list[str]:
    """Build ordered candidate upstream URLs with =s2048 -> =s1600 -> unmodified fallback."""
    if not url:
        return []
    candidates = (
        [rewrite_thumbnail_url(url, 2048), rewrite_thumbnail_url(url, 1600), url]
        if size == 2048
        else [rewrite_thumbnail_url(url, size), url]
    )
    seen: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.append(candidate)
    return seen


def _pool_for_size(size: int) -> str:
    return "grid" if size <= 400 else "lightbox"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{uuid.uuid4().hex}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


class PixelCacheStore:
    """Partitioned disk LRU cache (1/3 grid =s400, 2/3 lightbox =s2048) with atomic persistence."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        max_mb: int = 150,
        auth: Any = None,
        pool_caps_bytes: tuple[int, int] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else get_pixel_cache_dir()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._auth = auth
        self._max_mb = clamp_pixel_cache_mb(max_mb)
        self._pool_caps_override = pool_caps_bytes
        self._index_path = self.cache_dir / "index.json"
        self._lock = threading.Lock()
        self._pools: dict[str, OrderedDict[str, dict[str, Any]]] = {
            "grid": OrderedDict(),
            "lightbox": OrderedDict(),
        }
        self._pool_bytes: dict[str, int] = {"grid": 0, "lightbox": 0}
        self._clear_gen = 0
        self._account_gen: dict[str, int] = {}
        self._sweep_orphan_temps()
        self._load_index()

    def _pool_caps(self) -> tuple[int, int]:
        if self._pool_caps_override is not None:
            return self._pool_caps_override
        total = self._max_mb * 1024 * 1024
        grid_cap = total // 3
        lightbox_cap = total - grid_cap
        return grid_cap, lightbox_cap

    def _cap_for_pool(self, pool: str) -> int:
        grid_cap, lightbox_cap = self._pool_caps()
        return grid_cap if pool == "grid" else lightbox_cap

    def cap_for_size(self, size: int) -> int:
        return self._cap_for_pool(_pool_for_size(size))

    def _safe_blob_path(self, pool: str, rel: str, key: str = "") -> Path | None:
        """Accept only bare expected .bin filenames strictly contained inside cache_dir."""
        if _is_link_or_reparse(self.cache_dir):
            return None
        if pool not in ("grid", "lightbox") or not isinstance(rel, str) or not rel:
            return None
        if "/" in rel or "\\" in rel or ".." in rel or Path(rel).name != rel:
            return None
        if _BLOB_NAME_RE.fullmatch(rel) is None or not rel.startswith(f"{pool}_"):
            return None
        if key:
            if _SHA256_HEX_RE.fullmatch(key) is None or rel != f"{pool}_{key}.bin":
                return None
        blob_path = self.cache_dir / rel
        if _is_link_or_reparse(blob_path):
            return None
        root_norm = Path(os.path.normcase(_strip_win_extended_prefix(str(self.cache_dir.resolve(strict=False)))))
        cand_norm = Path(os.path.normcase(_strip_win_extended_prefix(str(blob_path.resolve(strict=False)))))
        if cand_norm == root_norm or not cand_norm.is_relative_to(root_norm):
            return None
        return blob_path

    def _sweep_orphan_temps(self) -> None:
        if _is_link_or_reparse(self.cache_dir):
            return
        try:
            for item in self.cache_dir.iterdir():
                if ".tmp." in item.name and not _is_link_or_reparse(item) and item.is_file():
                    try:
                        item.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

    @staticmethod
    def make_key(account_key: str, file_id: str, version: str, size: int) -> str:
        raw = f"{account_key}\n{file_id}\n{version}\n{size}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def normalize_account(self, account_email: str = "") -> str:
        return normalize_account_key(account_email, auth=self._auth)

    def _sweep_orphan_blobs_locked(self) -> None:
        if _is_link_or_reparse(self.cache_dir):
            return
        referenced = {
            str(rec.get("rel") or "")
            for pool in ("grid", "lightbox")
            for rec in self._pools[pool].values()
            if rec.get("rel")
        }
        try:
            for item in self.cache_dir.iterdir():
                if (
                    item.suffix == ".bin"
                    and not _is_link_or_reparse(item)
                    and item.is_file()
                    and item.name not in referenced
                ):
                    try:
                        item.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

    def _load_index(self) -> None:
        with self._lock:
            self._pools = {"grid": OrderedDict(), "lightbox": OrderedDict()}
            self._pool_bytes = {"grid": 0, "lightbox": 0}
            if _is_link_or_reparse(self.cache_dir) or _is_link_or_reparse(self._index_path):
                self._sweep_orphan_blobs_locked()
                return
            if not self._index_path.exists():
                self._sweep_orphan_blobs_locked()
                return
            try:
                data = json.loads(self._index_path.read_text(encoding="utf-8"))
            except Exception:
                self._sweep_orphan_blobs_locked()
                return
            if not isinstance(data, dict):
                self._sweep_orphan_blobs_locked()
                return
            entries = data.get("entries")
            if not isinstance(entries, list):
                self._sweep_orphan_blobs_locked()
                return
            dropped_invalid = False
            for entry in entries:
                if not isinstance(entry, dict):
                    dropped_invalid = True
                    continue
                key = str(entry.get("key") or "")
                pool = entry.get("pool")
                rel = str(entry.get("rel") or "")
                if not key or pool not in ("grid", "lightbox") or not rel:
                    dropped_invalid = True
                    continue
                blob_path = self._safe_blob_path(pool, rel, key=key)
                if blob_path is None or not blob_path.is_file():
                    dropped_invalid = True
                    continue
                try:
                    size_bytes = blob_path.stat().st_size
                except OSError:
                    dropped_invalid = True
                    continue
                raw_ctype = str(entry.get("content_type") or "image/jpeg").split(";")[0].strip().lower()
                safe_ctype = raw_ctype if raw_ctype in _ALLOWED_IMAGE_CONTENT_TYPES else "image/jpeg"
                rec = {
                    "key": key,
                    "pool": pool,
                    "rel": rel,
                    "account_key": str(entry.get("account_key") or ""),
                    "size_bytes": size_bytes,
                    "content_type": safe_ctype,
                    "etag": str(entry.get("etag") or f'"{key[:16]}"'),
                }
                self._pools[pool][key] = rec
                self._pool_bytes[pool] += size_bytes
            evicted_grid = self._evict_pool_locked("grid")
            evicted_lb = self._evict_pool_locked("lightbox")
            if evicted_grid or evicted_lb or dropped_invalid:
                self._persist_index_locked()
            self._sweep_orphan_blobs_locked()

    def _persist_index_locked(self) -> None:
        if _is_link_or_reparse(self.cache_dir) or _is_link_or_reparse(self._index_path):
            return
        entries = list(self._pools["grid"].values()) + list(self._pools["lightbox"].values())
        atomic_write_json(self._index_path, {"version": 1, "entries": entries}, indent=None, mode=0o600)

    def _evict_pool_locked(self, pool: str) -> bool:
        cap = self._cap_for_pool(pool)
        changed = False
        od = self._pools[pool]
        while self._pool_bytes[pool] > cap and od:
            key, victim = od.popitem(last=False)
            self._pool_bytes[pool] = max(0, self._pool_bytes[pool] - int(victim.get("size_bytes") or 0))
            blob_path = self._safe_blob_path(pool, str(victim.get("rel") or ""), key=str(key))
            if blob_path is not None:
                try:
                    if blob_path.exists():
                        blob_path.unlink()
                except OSError:
                    pass
            changed = True
        return changed

    def set_max_mb(self, max_mb: int) -> dict[str, int]:
        with self._lock:
            self._max_mb = clamp_pixel_cache_mb(max_mb)
            self._pool_caps_override = None
            evicted_grid = self._evict_pool_locked("grid")
            evicted_lb = self._evict_pool_locked("lightbox")
            if evicted_grid or evicted_lb:
                self._persist_index_locked()
            return self._stats_locked()

    def get(
        self, account_key: str, file_id: str, version: str, size: int
    ) -> tuple[bytes, str, str] | None:
        account_key = self.normalize_account(account_key)
        key = self.make_key(account_key, file_id, version, size)
        pool = _pool_for_size(size)
        with self._lock:
            rec = self._pools[pool].get(key)
            if not rec:
                return None
            blob_path = self._safe_blob_path(pool, str(rec.get("rel") or ""), key=key)
            if blob_path is None:
                self._pools[pool].pop(key, None)
                self._pool_bytes[pool] = max(0, self._pool_bytes[pool] - int(rec.get("size_bytes") or 0))
                self._persist_index_locked()
                return None
            try:
                data = blob_path.read_bytes()
            except OSError:
                self._pools[pool].pop(key, None)
                self._pool_bytes[pool] = max(0, self._pool_bytes[pool] - int(rec.get("size_bytes") or 0))
                self._persist_index_locked()
                return None
            self._pools[pool].move_to_end(key)
            return data, rec["content_type"], rec["etag"]

    def put(
        self,
        account_key: str,
        file_id: str,
        version: str,
        size: int,
        data: bytes,
        content_type: str,
    ) -> str:
        account_key = self.normalize_account(account_key)
        key = self.make_key(account_key, file_id, version, size)
        pool = _pool_for_size(size)
        etag = f'"{hashlib.sha256(data).hexdigest()[:32]}"'
        rel = f"{pool}_{key}.bin"
        blob_path = self._safe_blob_path(pool, rel, key=key)
        if blob_path is None:
            return etag
        with self._lock:
            start_gen = self._clear_gen
            start_acct_gen = self._account_gen.get(account_key, 0)
            cap = self._cap_for_pool(pool)
        if len(data) > cap:
            return etag

        tmp_path = self.cache_dir / f"{rel}.tmp.{uuid.uuid4().hex}"
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if _is_link_or_reparse(self.cache_dir):
                return etag
            if os.name == "posix":
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    fh = os.fdopen(fd, "wb")
                except Exception:
                    os.close(fd)
                    raise
                with fh:
                    fh.write(data)
            else:
                with tmp_path.open("wb") as fh:
                    fh.write(data)
            with self._lock:
                if (
                    self._clear_gen != start_gen
                    or self._account_gen.get(account_key, 0) != start_acct_gen
                    or len(data) > self._cap_for_pool(pool)
                    or self._safe_blob_path(pool, rel, key=key) is None
                ):
                    tmp_path.unlink(missing_ok=True)
                    return etag
                os.replace(tmp_path, blob_path)
                existing = self._pools[pool].pop(key, None)
                if existing:
                    self._pool_bytes[pool] = max(0, self._pool_bytes[pool] - int(existing.get("size_bytes") or 0))
                rec = {
                    "key": key,
                    "pool": pool,
                    "rel": rel,
                    "account_key": account_key,
                    "size_bytes": len(data),
                    "content_type": content_type,
                    "etag": etag,
                }
                self._pools[pool][key] = rec
                self._pool_bytes[pool] += len(data)
                self._evict_pool_locked(pool)
                self._persist_index_locked()
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return etag

    def _stats_locked(self) -> dict[str, int]:
        grid_bytes = self._pool_bytes["grid"]
        lightbox_bytes = self._pool_bytes["lightbox"]
        return {
            "used_bytes": grid_bytes + lightbox_bytes,
            "grid_bytes": grid_bytes,
            "lightbox_bytes": lightbox_bytes,
            "max_mb": self._max_mb,
            "count": len(self._pools["grid"]) + len(self._pools["lightbox"]),
        }

    def stats(self) -> dict[str, int]:
        with self._lock:
            return self._stats_locked()

    def purge_account(self, account_email: str) -> dict[str, int]:
        """Remove all cached entries belonging to the given account without affecting others."""
        acct = _normalize_purge_account_key(account_email)
        with self._lock:
            if not acct:
                return self._stats_locked()
            self._account_gen[acct] = self._account_gen.get(acct, 0) + 1
            changed = False
            for pool in ("grid", "lightbox"):
                od = self._pools[pool]
                victims = [k for k, rec in od.items() if rec.get("account_key") == acct]
                for key in victims:
                    rec = od.pop(key)
                    self._pool_bytes[pool] = max(0, self._pool_bytes[pool] - int(rec.get("size_bytes") or 0))
                    blob_path = self._safe_blob_path(pool, str(rec.get("rel") or ""), key=str(key))
                    if blob_path is not None:
                        try:
                            if blob_path.exists():
                                blob_path.unlink()
                        except OSError:
                            pass
                    changed = True
            if changed:
                self._persist_index_locked()
            return self._stats_locked()

    def clear(self) -> dict[str, int]:
        with self._lock:
            self._clear_gen += 1
            for pool in ("grid", "lightbox"):
                for key, rec in self._pools[pool].items():
                    blob_path = self._safe_blob_path(pool, str(rec.get("rel") or ""), key=str(key))
                    if blob_path is not None:
                        try:
                            if blob_path.exists():
                                blob_path.unlink()
                        except OSError:
                            pass
                self._pools[pool].clear()
                self._pool_bytes[pool] = 0
            self._sweep_orphan_blobs_locked()
            self._persist_index_locked()
            return self._stats_locked()

    def flush_index(self) -> None:
        with self._lock:
            self._persist_index_locked()


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: Any,
        proxy: "PixelCacheServer",
        *,
        max_concurrent_requests: int = 24,
    ) -> None:
        self.proxy = proxy
        self._conn_sem = threading.BoundedSemaphore(max(1, int(max_concurrent_requests)))
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Length: 0\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Connection: close\r\n\r\n"
                )
                try:
                    request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                # Drain buffered request bytes so Winsock sends FIN instead of RST on close.
                try:
                    request.recv(4096)
                except OSError:
                    pass
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)):
            return
        if sys.stderr is not None:
            super().handle_error(request, client_address)


class _PixelCacheHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress stderr logging so PyInstaller --windowed (sys.stderr is None) never crashes.
        return

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._send_empty(code, {"Cache-Control": "no-store", "Connection": "close"})

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_image(self, data: bytes, content_type: str, etag: str) -> None:
        inm = (self.headers.get("If-None-Match") or "").strip()
        common_headers = {
            "ETag": etag,
            "Cache-Control": "private, max-age=86400, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        if inm and (inm == etag or inm == "*"):
            self._send_empty(304, common_headers)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for k, v in common_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:
        proxy: PixelCacheServer = self.server.proxy  # type: ignore[attr-defined]
        expected_host = f"127.0.0.1:{proxy.port}"
        host_header = (self.headers.get("Host") or "").strip()
        if host_header != expected_host:
            self._send_empty(403, {"Cache-Control": "no-store"})
            return

        origin_header = (self.headers.get("Origin") or "").strip()
        if origin_header:
            try:
                op = urlsplit(origin_header)
            except ValueError:
                self._send_empty(403, {"Cache-Control": "no-store"})
                return
            scheme = op.scheme.lower()
            if scheme in ("http", "https"):
                if (
                    scheme != "http"
                    or (op.hostname or "").lower() != "127.0.0.1"
                    or op.port != proxy.port
                    or op.path not in ("", "/")
                    or op.query
                    or op.fragment
                    or op.username is not None
                    or op.password is not None
                ):
                    self._send_empty(403, {"Cache-Control": "no-store"})
                    return

        parsed = urlsplit(self.path)
        match = _ROUTE_RE.match(parsed.path)
        if not match:
            self._send_empty(404, {"Cache-Control": "no-store"})
            return

        req_token, raw_account, raw_file_id = match.groups()
        if not hmac.compare_digest(unquote(req_token), proxy.token):
            self._send_empty(403, {"Cache-Control": "no-store"})
            return

        account_key = unquote(raw_account)
        file_id = unquote(raw_file_id)
        if not is_valid_drive_id(file_id):
            self._send_empty(400, {"Cache-Control": "no-store"})
            return
        qs = parse_qs(parsed.query)
        try:
            size = int((qs.get("s") or ["400"])[0])
        except ValueError:
            size = 400
        if size not in (400, 1600, 2048):
            size = 400 if size <= 400 else 2048
        version = (qs.get("v") or [""])[0]

        status, payload = proxy.resolve_image(
            account_key=account_key,
            file_id=file_id,
            version=version,
            size=size,
        )
        if status == 200 and payload is not None:
            data, content_type, etag = payload
            self._send_image(data, content_type, etag)
        elif status == 404:
            self._send_empty(
                404,
                {
                    "X-PhotoDrive-No-Thumb": "1",
                    "Cache-Control": "no-store",
                },
            )
        else:
            self._send_empty(status, {"Cache-Control": "no-store"})


class PixelCacheServer:
    """Thread-safe loopback HTTP server backed by PixelCacheStore and Drive OAuth credentials."""

    def __init__(
        self,
        store: PixelCacheStore | None = None,
        auth: Any = None,
        max_mb: int = 150,
        session_factory: Any = None,
        pacer: Any = None,
        retry_policy: RetryPolicy | None = None,
        negative_cache_ttl: float = 30.0,
        future_timeout: float = 25.0,
        max_concurrent_requests: int = 24,
    ) -> None:
        self._auth = auth
        self.store = store if store is not None else PixelCacheStore(max_mb=max_mb, auth=auth)
        self.token = secrets.token_urlsafe(32)
        self._session_factory = session_factory or requests.Session
        self._pacer = (
            pacer
            if pacer is not None
            else AdaptivePacer(
                max_rate=16.0,
                min_rate=2.0,
                backoff=0.5,
                recover_step=1.0,
                recover_after=25,
            )
        )
        self._retry_policy = retry_policy or RetryPolicy(
            max_attempts=4,
            base_delay=0.25,
            max_delay=15.0,
        )
        self._negative_cache_ttl = float(negative_cache_ttl)
        self._future_timeout = float(future_timeout)
        self._thread_local = threading.local()
        self._items_lock = threading.Lock()
        self._items: dict[tuple[str, str], dict[str, Any]] = {}
        self._thumb_status: dict[tuple[str, str], str] = {}
        self._negative_cache: dict[tuple[str, str], float] = {}
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._cancel_lock = threading.Lock()
        self._cancel_epoch = 0
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="pixel-cache")
        self._httpd = _LoopbackHTTPServer(
            ("127.0.0.1", 0),
            _PixelCacheHandler,
            self,
            max_concurrent_requests=max_concurrent_requests,
        )
        self.port: int = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _current_stop_state(self) -> tuple[threading.Event, int]:
        with self._cancel_lock:
            return self._stop_event, self._cancel_epoch

    def cancel_pending(self) -> None:
        """Abort queued/waiting upstream thumbnail fetches on folder switch."""
        with self._cancel_lock:
            self._stop_event.set()
            self._stop_event = threading.Event()
            self._cancel_epoch += 1

    def clear_cache(self) -> dict[str, int]:
        """Cancel pending fetches and reset status/negative caches before clearing disk."""
        self.cancel_pending()
        with self._items_lock:
            self._thumb_status.clear()
            self._negative_cache.clear()
        return self.store.clear()

    def purge_account(self, account_email: str) -> dict[str, int]:
        """Purge memory metadata and disk Pixel Cache entries for one removed account."""
        acct = _normalize_purge_account_key(account_email)
        if not acct:
            return self.store.stats()
        self.cancel_pending()
        with self._items_lock:
            for mapping in (self._items, self._thumb_status, self._negative_cache):
                for key in [k for k in mapping if k[0] == acct]:
                    mapping.pop(key, None)
        return self.store.purge_account(account_email)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def proxy_info(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "token": self.token,
            "port": self.port,
        }

    def image_url(
        self, file_id: str, size: int = 400, account_email: str = "", version: str = ""
    ) -> str:
        if not is_valid_drive_id(file_id):
            return ""
        acct = self.store.normalize_account(account_email)
        ver = version
        if not ver:
            with self._items_lock:
                meta = self._items.get((acct, file_id))
                if meta:
                    ver = meta.get("version") or ""
        qs = urlencode({"s": int(size) or 400, "v": ver})
        return f"{self.base_url}/v1/{quote(self.token, safe='')}/img/{quote(acct, safe='@._-')}/{quote(file_id, safe='')}?{qs}"

    def register_items(self, items: list[dict[str, Any]], account_email: str = "") -> None:
        acct = self.store.normalize_account(account_email)
        raw_email = (account_email or "").strip().lower()
        if not raw_email and self._auth is not None:
            try:
                raw_email = (self._auth.get_active_email() or "").strip().lower()
            except Exception:
                raw_email = ""
        with self._items_lock:
            for it in items or []:
                fid = str(it.get("id") or it.get("file_id") or "")
                if not is_valid_drive_id(fid) or it.get("is_folder"):
                    continue
                prev = self._items.get((acct, fid)) or {}
                raw_thumb = str(it.get("thumbnailLink") or prev.get("thumbnailLink") or "")
                thumb = raw_thumb if _is_allowed_upstream_url(raw_thumb) else ""
                ver = str(it.get("thumbnailVersion") or it.get("modifiedTimeRaw") or prev.get("version") or "")
                raw_rk = str(it.get("resourceKey") or prev.get("resourceKey") or "")
                rk = raw_rk if (raw_rk and is_valid_resource_key(raw_rk)) else ""
                needs_hydrate = bool(it.get("from_cache") and not thumb and _is_image_item(it))
                self._items[(acct, fid)] = {
                    "thumbnailLink": thumb,
                    "version": ver,
                    "resourceKey": rk,
                    "account_email": raw_email or str(prev.get("account_email") or ""),
                    "needs_hydrate": needs_hydrate,
                }
                if thumb or needs_hydrate:
                    self._negative_cache.pop((acct, fid), None)
                if not thumb and not needs_hydrate:
                    self._thumb_status[(acct, fid)] = "no_thumb"
            if len(self._items) > 25000:
                excess = len(self._items) - 20000
                for old_k in list(self._items.keys())[:excess]:
                    self._items.pop(old_k, None)
                    self._thumb_status.pop(old_k, None)
                    self._negative_cache.pop(old_k, None)

    def get_thumb_status(self, file_id: str, account_email: str = "") -> str:
        acct = self.store.normalize_account(account_email)
        with self._items_lock:
            return self._thumb_status.get((acct, file_id), "unknown")

    def _get_session(self) -> Any:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = self._session_factory()
            self._thread_local.session = sess
        return sess

    def _set_thumb_status(self, acct: str, file_id: str, status: str) -> None:
        with self._items_lock:
            self._thumb_status[(acct, file_id)] = status

    def _set_negative_cache(self, acct: str, file_id: str) -> None:
        if self._negative_cache_ttl <= 0:
            return
        with self._items_lock:
            self._negative_cache[(acct, file_id)] = time.monotonic() + self._negative_cache_ttl

    def _auth_headers(
        self,
        acct_email: str,
        resource_key: str,
        *,
        use_refreshed: bool = False,
        include_resource_key: bool = False,
        file_id: str = "",
        token_box: dict[str, str | None] | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth is not None:
            if use_refreshed:
                tok = self._auth.force_refresh_token(acct_email)
                if token_box is not None:
                    token_box["token"] = tok
            else:
                cached_tok = token_box.get("token") if token_box is not None else None
                tok = (
                    cached_tok
                    if cached_tok is not None
                    else self._auth.get_access_token_for_account(acct_email)
                )
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        # Scope X-Goog-Drive-Resource-Keys strictly to Drive API calls, never CDN thumbnail hosts.
        if (
            include_resource_key
            and resource_key
            and file_id
            and is_valid_drive_id(file_id)
            and is_valid_resource_key(resource_key)
        ):
            headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
        return headers

    def _refresh_item_metadata(
        self,
        account_key: str,
        file_id: str,
        acct_email: str,
        resource_key: str,
        session: Any,
        token_box: dict[str, str | None],
    ) -> tuple[str, str, str]:
        if not is_valid_drive_id(file_id):
            return "no_thumb", "", ""
        url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
        if not _is_allowed_upstream_url(url):
            return "no_thumb", "", ""
        params = {
            "fields": "thumbnailLink,hasThumbnail,thumbnailVersion,modifiedTime",
            "supportsAllDrives": "true",
        }
        for attempt in range(2):
            resp = None
            try:
                resp = session.get(
                    url,
                    params=params,
                    headers=self._auth_headers(
                        acct_email,
                        resource_key,
                        use_refreshed=(attempt == 1),
                        include_resource_key=True,
                        file_id=file_id,
                        token_box=token_box,
                    ),
                    timeout=15,
                    stream=True,
                    allow_redirects=False,
                )
                if resp.status_code == 401 and attempt == 0 and self._auth is not None:
                    continue
                if resp.status_code in _TRANSIENT_STATUSES:
                    return "transient_error", "", ""
                if resp.status_code == 403:
                    err_body = _read_stream_bounded(resp, _MAX_ERROR_BODY_BYTES)
                    if _is_quota_403(resp, err_body):
                        return "transient_error", "", ""
                    return "no_thumb", "", ""
                if resp.status_code in (404, 410):
                    return "no_thumb", "", ""
                if resp.status_code != 200:
                    return "transient_error", "", ""
                raw = _read_stream_bounded(resp, _MAX_METADATA_BYTES)
                if raw is None:
                    return "transient_error", "", ""
            except requests.RequestException:
                return "transient_error", "", ""
            finally:
                _close_response_quietly(resp)
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                return "transient_error", "", ""
            if not isinstance(payload, dict):
                return "transient_error", "", ""
            raw_new_thumb = str(payload.get("thumbnailLink") or "")
            new_thumb = raw_new_thumb if _is_allowed_upstream_url(raw_new_thumb) else ""
            new_ver = str(payload.get("thumbnailVersion") or payload.get("modifiedTime") or "")
            with self._items_lock:
                meta = self._items.get((account_key, file_id))
                if meta is not None:
                    meta["thumbnailLink"] = new_thumb
                    meta["needs_hydrate"] = False
                    if new_ver:
                        meta["version"] = new_ver
            return ("ok" if new_thumb else "no_thumb"), new_thumb, new_ver
        return "transient_error", "", ""

    def _fetch_upstream(
        self,
        account_key: str,
        file_id: str,
        version: str,
        size: int,
        stop_event: threading.Event,
    ) -> tuple[int, tuple[bytes, str, str] | None]:
        if not is_valid_drive_id(file_id):
            return 400, None
        with self._items_lock:
            meta = dict(self._items.get((account_key, file_id)) or {})
        if not meta or (not meta.get("thumbnailLink") and not meta.get("needs_hydrate")):
            self._set_thumb_status(account_key, file_id, "no_thumb")
            return 404, None

        raw_thumb_url = str(meta.get("thumbnailLink") or "")
        thumb_url = raw_thumb_url if _is_allowed_upstream_url(raw_thumb_url) else ""
        acct_email = str(meta.get("account_email") or "")
        resource_key = str(meta.get("resourceKey") or "")
        if resource_key and not is_valid_resource_key(resource_key):
            resource_key = ""
        effective_version = version or str(meta.get("version") or "")
        max_bytes = self.store.cap_for_size(size)
        session = self._get_session()
        token_box: dict[str, str | None] = {"token": None}

        if not thumb_url and meta.get("needs_hydrate"):
            if not self._pacer.acquire(stop_event=stop_event):
                return 503, None
            h_status, thumb_url, new_ver = self._refresh_item_metadata(
                account_key, file_id, acct_email, resource_key, session, token_box
            )
            if new_ver:
                effective_version = new_ver
            if h_status == "transient_error":
                self._set_thumb_status(account_key, file_id, "transient_error")
                return 503, None
            if not thumb_url:
                self._set_negative_cache(account_key, file_id)
                self._set_thumb_status(account_key, file_id, "no_thumb")
                return 404, None

        if not thumb_url:
            self._set_negative_cache(account_key, file_id)
            self._set_thumb_status(account_key, file_id, "no_thumb")
            return 404, None

        for meta_pass in range(2):
            candidates = [c for c in build_thumbnail_fallback_urls(thumb_url, size) if _is_allowed_upstream_url(c)]
            saw_expired_status = False

            for candidate in candidates:
                retried_401 = False

                def _attempt_get(url: str = candidate) -> tuple[str, Any]:
                    nonlocal retried_401
                    current_url = url
                    redirects = 0
                    use_refreshed = False
                    while True:
                        if not _is_allowed_upstream_url(current_url):
                            return "fallback", 403
                        if not self._pacer.acquire(stop_event=stop_event):
                            raise InterruptedError("Cancelled")
                        resp = None
                        try:
                            resp = session.get(
                                current_url,
                                headers=self._auth_headers(
                                    acct_email,
                                    resource_key,
                                    use_refreshed=use_refreshed,
                                    include_resource_key=False,
                                    file_id=file_id,
                                    token_box=token_box,
                                ),
                                timeout=15,
                                stream=True,
                                allow_redirects=False,
                            )
                            use_refreshed = False
                            status_code = resp.status_code
                            if status_code == 401 and not retried_401 and self._auth is not None:
                                retried_401 = True
                                use_refreshed = True
                                continue
                            if status_code in _REDIRECT_STATUSES:
                                location = (resp.headers.get("Location") or resp.headers.get("location") or "").strip()
                                next_url = urljoin(current_url, location) if location else ""
                                if redirects >= _MAX_REDIRECTS or not _is_allowed_upstream_url(next_url):
                                    return "fallback", 403
                                redirects += 1
                                current_url = next_url
                                continue
                            if status_code in _TRANSIENT_STATUSES:
                                err_resp = _detached_error_response(status_code, resp.headers, b"")
                                raise requests.HTTPError(f"HTTP {status_code}", response=err_resp)
                            if status_code == 403:
                                err_body = _read_stream_bounded(resp, _MAX_ERROR_BODY_BYTES) or b""
                                if _is_quota_403(resp, err_body):
                                    err_resp = _detached_error_response(status_code, resp.headers, err_body)
                                    raise requests.HTTPError("HTTP 403", response=err_resp)
                                return "fallback", status_code
                            if status_code in _FALLBACK_STATUSES:
                                return "fallback", status_code
                            if status_code == 200:
                                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                                if ctype not in _ALLOWED_IMAGE_CONTENT_TYPES:
                                    return "bad_ctype", None
                                data = _read_stream_bounded(resp, max_bytes)
                                if data is None:
                                    return "too_large", None
                                return "ok", (data, ctype)
                            return "other_error", None
                        finally:
                            _close_response_quietly(resp)

                def _on_retry(ev: RetryEvent) -> None:
                    self._pacer.record_throttle(retry_after=ev.retry_after)

                try:
                    outcome, payload = execute_with_retry(
                        _attempt_get,
                        policy=self._retry_policy,
                        on_event=_on_retry,
                        stop_event=stop_event,
                    )
                except InterruptedError:
                    return 503, None
                except Exception:
                    if stop_event.is_set():
                        return 503, None
                    self._set_thumb_status(account_key, file_id, "transient_error")
                    return 503, None

                if outcome == "ok":
                    if stop_event.is_set():
                        return 503, None
                    data, ctype = payload
                    self._pacer.record_success()
                    etag = self.store.put(
                        account_key, file_id, effective_version, size, data, ctype
                    )
                    self._set_thumb_status(account_key, file_id, "ok")
                    return 200, (data, ctype, etag)

                if outcome == "fallback":
                    if payload in _EXPIRED_THUMB_STATUSES:
                        saw_expired_status = True
                    continue

                self._set_thumb_status(account_key, file_id, "transient_error")
                return 503, None

            if saw_expired_status and meta_pass == 0:
                if not self._pacer.acquire(stop_event=stop_event):
                    return 503, None
                r_status, fresh_thumb, new_ver = self._refresh_item_metadata(
                    account_key, file_id, acct_email, resource_key, session, token_box
                )
                if new_ver:
                    effective_version = new_ver
                if r_status == "transient_error":
                    self._set_thumb_status(account_key, file_id, "transient_error")
                    return 503, None
                if fresh_thumb:
                    thumb_url = fresh_thumb
                    continue
            break

        self._set_negative_cache(account_key, file_id)
        self._set_thumb_status(account_key, file_id, "no_thumb")
        return 404, None

    def resolve_image(
        self,
        account_key: str,
        file_id: str,
        version: str,
        size: int,
    ) -> tuple[int, tuple[bytes, str, str] | None]:
        if not is_valid_drive_id(file_id):
            return 400, None
        account_key = self.store.normalize_account(account_key)
        now = time.monotonic()
        with self._items_lock:
            meta = self._items.get((account_key, file_id))
            neg_until = self._negative_cache.get((account_key, file_id))
            if neg_until is not None and now >= neg_until:
                self._negative_cache.pop((account_key, file_id), None)
                neg_until = None
        effective_version = version or (meta.get("version") if meta else "") or ""

        cached = self.store.get(account_key, file_id, effective_version, size)
        if cached is not None:
            self._set_thumb_status(account_key, file_id, "ok")
            return 200, cached

        if neg_until is not None and now < neg_until:
            self._set_thumb_status(account_key, file_id, "no_thumb")
            return 404, None

        if not meta or (not meta.get("thumbnailLink") and not meta.get("needs_hydrate")):
            self._set_thumb_status(account_key, file_id, "no_thumb")
            return 404, None

        if self._shutdown_event.is_set():
            return 503, None

        stop_event, epoch = self._current_stop_state()
        sf_key = f"{epoch}:{PixelCacheStore.make_key(account_key, file_id, effective_version, size)}"
        with self._inflight_lock:
            existing = self._inflight.get(sf_key)
            if existing is None:
                evt = threading.Event()
                box: dict[str, Any] = {}
                self._inflight[sf_key] = (evt, box)
                leader = True
            else:
                evt, box = existing
                leader = False

        if not leader:
            evt.wait(timeout=self._future_timeout)
            return box.get("status", 503), box.get("payload")

        status = 503
        payload: tuple[bytes, str, str] | None = None
        try:
            if self._shutdown_event.is_set():
                return 503, None
            try:
                future = self._executor.submit(
                    self._fetch_upstream, account_key, file_id, effective_version, size, stop_event
                )
            except RuntimeError:
                return 503, None
            try:
                status, payload = future.result(timeout=self._future_timeout)
            except (CancelledError, FuturesTimeoutError):
                future.cancel()
                status, payload = 503, None
            return status, payload
        finally:
            box["status"] = status
            box["payload"] = payload
            with self._inflight_lock:
                self._inflight.pop(sf_key, None)
            evt.set()

    def shutdown(self) -> None:
        self._shutdown_event.set()
        self.cancel_pending()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        try:
            self.store.flush_index()
        except Exception:
            pass
