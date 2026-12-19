"""Google Drive Explorer & multi-threaded Resumable Upload manager."""

from __future__ import annotations

import json
import mimetypes
import os
import random
import re
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from core.config import (
    FOLDER_MIME,
    estimate_eta_seconds,
    format_duration_vi,
    format_network_error_vi,
    get_config_dir,
    maybe_enable_ipv4_fallback,
)
from core.downloader import BandwidthLimiter, compute_file_md5
from core.drive_auth import DriveAuthManager
from core.drive_parser import is_valid_drive_id
from core.editor_handoff import _is_link_or_reparse
from core.notifier import notify_desktop
from core.retry import ErrorClass, RetryPolicy, classify_error, execute_with_retry


VIRTUAL_SHARED = "__shared__"
VIRTUAL_DRIVES = "__drives__"
VIRTUAL_TRASH = "__trash__"
VIRTUAL_ROOTS = {VIRTUAL_SHARED, VIRTUAL_DRIVES, VIRTUAL_TRASH}
_META_RETRY_POLICY = RetryPolicy(max_attempts=3, base_delay=0.3, max_delay=4.0)


def _exec_retry(fn: Callable[[], Any], *, stop_event: Optional[threading.Event] = None) -> Any:
    return execute_with_retry(fn, policy=_META_RETRY_POLICY, stop_event=stop_event)


def _require_drive_id(value: str, *, allow_root: bool = False, label: str = "folder_id") -> str:
    if not is_valid_drive_id(value, allow_root=allow_root):
        raise ValueError(f"ID Google Drive không hợp lệ ({label}): {value!r}")
    return value


def _norm_local_path(path: Path | str) -> Path:
    text = os.path.realpath(str(path))
    if os.name == "nt" and text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(os.path.normcase(text))


def _is_within_root(path: Path, root_norm: Path) -> bool:
    try:
        return _norm_local_path(path).is_relative_to(root_norm)
    except (OSError, ValueError):
        return False


def _entry_rank(entry: dict[str, Any]) -> tuple[str, str]:
    return (str(entry.get("modifiedTime") or ""), str(entry.get("id") or ""))


def _is_valid_session_uri(uri: Any) -> bool:
    """Allow resumable upload session URIs only on HTTPS www.googleapis.com/upload/."""
    if not isinstance(uri, str) or not uri:
        return False
    try:
        parts = urlsplit(uri)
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
    return (parts.hostname or "").lower() == "www.googleapis.com" and parts.path.startswith("/upload/")


def _pick_preferred_entry(current: Optional[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any]:
    if current is None or _entry_rank(candidate) > _entry_rank(current):
        return candidate
    return current


@dataclass
class _UploadRunToken:
    gen: int = 0
    stop_event: threading.Event = field(default_factory=threading.Event)
    reason: str = ""  # "" | "paused" | "cancelled" | "removed"


class DriveExplorer:
    """Explorer-like operations on Google Drive (list, mkdir, share link, rename, trash)."""

    def __init__(self, auth: DriveAuthManager) -> None:
        self.auth = auth

    def _require_service(self, account_email: str = ""):
        if account_email and hasattr(self.auth, "get_service_for_account"):
            svc = self.auth.get_service_for_account(account_email)
        else:
            svc = self.auth.get_service()
        if svc is None:
            raise RuntimeError("Vui lòng kết nối tài khoản Google Drive trước khi dùng Explorer / Tải lên.")
        return svc

    def get_storage_info(self, account_email: str = "") -> dict[str, Any]:
        svc = self._require_service(account_email)
        about = _exec_retry(lambda: svc.about().get(fields="storageQuota,user(displayName,emailAddress)").execute())
        q = about.get("storageQuota") or {}
        limit = int(q.get("limit") or 0)
        usage = int(q.get("usage") or 0)
        free_bytes = max(0, limit - usage) if limit > 0 else 0
        user = about.get("user") or {}
        return {
            "limit": limit,
            "usage": usage,
            "free_bytes": free_bytes,
            "user_name": user.get("displayName") or user.get("emailAddress") or "Drive của tôi",
            "email": user.get("emailAddress") or account_email or "",
        }

    def list_shared_drives(self, account_email: str = "") -> list[dict[str, Any]]:
        svc = self._require_service(account_email)
        drives: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            resp = _exec_retry(
                lambda tok=page_token: svc.drives().list(pageSize=100, pageToken=tok).execute()
            )
            for d in resp.get("drives", []):
                drives.append(
                    {
                        "id": d["id"],
                        "name": d.get("name", d["id"]),
                        "mimeType": FOLDER_MIME,
                        "is_folder": True,
                        "size": 0,
                        "modifiedTime": "",
                        "webViewLink": f"https://drive.google.com/drive/folders/{d['id']}",
                        "shared": True,
                        "thumbnailLink": "",
                        "hasThumbnail": False,
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return drives

    @staticmethod
    def _is_item_shared(meta: dict[str, Any]) -> bool:
        if bool(meta.get("shared", False)):
            return True
        perm_ids = meta.get("permissionIds") or []
        return ("anyoneWithLink" in perm_ids) or (len(perm_ids) > 1)

    def list_subfolders(self, folder_id: str = "root", account_email: str = "") -> list[dict[str, Any]]:
        svc = self._require_service(account_email)
        if folder_id == VIRTUAL_TRASH:
            return []
        if folder_id == VIRTUAL_DRIVES:
            return [{"id": d["id"], "name": d["name"], "shared": False} for d in self.list_shared_drives(account_email)]
        if folder_id == VIRTUAL_SHARED:
            q = f"sharedWithMe = true and mimeType = '{FOLDER_MIME}' and trashed = false"
        else:
            q = f"'{folder_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"

        folders: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            resp = _exec_retry(
                lambda tok=page_token: svc.files()
                .list(
                    q=q,
                    fields="nextPageToken, files(id,name,shared,permissionIds)",
                    orderBy="name_natural",
                    pageSize=500,
                    pageToken=tok,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            for f in resp.get("files", []):
                folders.append(
                    {
                        "id": f["id"],
                        "name": f.get("name", f["id"]),
                        "shared": self._is_item_shared(f),
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return folders

    def list_folder(
        self,
        folder_id: str = "root",
        search_query: str = "",
        account_email: str = "",
        on_page: Optional[Callable[[list[dict[str, Any]], int, bool], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[str, Any]:
        svc = self._require_service(account_email)
        folder_name = "My Drive"
        parents: list[str] = []
        is_trash = folder_id == VIRTUAL_TRASH

        if folder_id == VIRTUAL_DRIVES and not search_query.strip():
            drives = self.list_shared_drives(account_email)
            if on_page is not None and not (cancel_event is not None and cancel_event.is_set()):
                on_page(drives, 0, True)
            return {
                "folder_id": VIRTUAL_DRIVES,
                "folder_name": "Bộ nhớ dùng chung",
                "parents": [],
                "is_trash": False,
                "items": drives,
            }

        if folder_id == VIRTUAL_SHARED:
            folder_name = "Được chia sẻ với tôi"
        elif folder_id == VIRTUAL_TRASH:
            folder_name = "Thùng rác"
        elif folder_id == VIRTUAL_DRIVES:
            folder_name = "Bộ nhớ dùng chung"
        elif folder_id != "root":
            try:
                meta = _exec_retry(
                    lambda: svc.files()
                    .get(
                        fileId=folder_id,
                        fields="id,name,parents,mimeType",
                        supportsAllDrives=True,
                    )
                    .execute(),
                    stop_event=cancel_event,
                )
            except InterruptedError:
                return {
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "parents": parents,
                    "is_trash": is_trash,
                    "items": [],
                    "cancelled": True,
                }
            folder_name = meta.get("name") or folder_id
            parents = meta.get("parents") or []

        if search_query.strip():
            escaped = search_query.strip().replace("\\", "\\\\").replace("'", "\\'")
            q = f"name contains '{escaped}' and trashed = {'true' if is_trash else 'false'}"
        elif folder_id == VIRTUAL_SHARED:
            q = "sharedWithMe = true and trashed = false"
        elif folder_id == VIRTUAL_TRASH:
            q = "trashed = true"
        else:
            q = f"'{folder_id}' in parents and trashed = false"

        items: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        page_index = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "parents": parents,
                    "is_trash": is_trash,
                    "items": items,
                    "cancelled": True,
                }
            try:
                resp = _exec_retry(
                    lambda tok=page_token: svc.files()
                    .list(
                        q=q,
                        fields=(
                            "nextPageToken, files(id,name,mimeType,size,modifiedTime,webViewLink,"
                            "shared,permissionIds,thumbnailLink,hasThumbnail,thumbnailVersion,"
                            "md5Checksum,imageMediaMetadata(width,height,rotation,time),"
                            "shortcutDetails(targetId,targetMimeType,targetResourceKey),resourceKey)"
                        ),
                        orderBy="folder,name_natural",
                        pageSize=1000,
                        pageToken=tok,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute(),
                    stop_event=cancel_event,
                )
            except InterruptedError:
                return {
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "parents": parents,
                    "is_trash": is_trash,
                    "items": items,
                    "cancelled": True,
                }
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "parents": parents,
                    "is_trash": is_trash,
                    "items": items,
                    "cancelled": True,
                }
            page_items: list[dict[str, Any]] = []
            for f in resp.get("files", []):
                mime = f.get("mimeType", "")
                mod_raw = f.get("modifiedTime") or ""
                page_items.append(
                    {
                        "id": f["id"],
                        "name": f.get("name", f["id"]),
                        "mimeType": mime,
                        "is_folder": mime == FOLDER_MIME,
                        "size": int(f.get("size") or 0),
                        "modifiedTime": mod_raw[:16].replace("T", " "),
                        "modifiedTimeRaw": mod_raw,
                        "webViewLink": f.get("webViewLink") or "",
                        "shared": self._is_item_shared(f),
                        "thumbnailLink": f.get("thumbnailLink") or "",
                        "hasThumbnail": bool(f.get("hasThumbnail", False)),
                        "thumbnailVersion": f.get("thumbnailVersion") or "",
                        "md5Checksum": f.get("md5Checksum") or "",
                        "imageMediaMetadata": f.get("imageMediaMetadata") or {},
                        "shortcutDetails": f.get("shortcutDetails") or {},
                        "resourceKey": f.get("resourceKey") or "",
                    }
                )
            items.extend(page_items)
            page_token = resp.get("nextPageToken")
            done = not bool(page_token)
            if on_page is not None:
                on_page(page_items, page_index, done)
            page_index += 1
            if done:
                break

        return {
            "folder_id": folder_id,
            "folder_name": folder_name,
            "parents": parents,
            "is_trash": is_trash,
            "items": items,
        }

    def create_folder(self, parent_id: str, name: str, account_email: str = "") -> dict[str, Any]:
        if parent_id in VIRTUAL_ROOTS:
            raise RuntimeError("Vui lòng mở một thư mục cụ thể (ví dụ trong Drive của tôi) trước khi tạo thư mục mới.")
        svc = self._require_service(account_email)
        body = {
            "name": name.strip(),
            "mimeType": FOLDER_MIME,
            "parents": [parent_id or "root"],
        }
        created = _exec_retry(
            lambda: svc.files()
            .create(body=body, fields="id,name,mimeType,modifiedTime,webViewLink", supportsAllDrives=True)
            .execute()
        )
        return created

    @staticmethod
    def _is_http_403(exc: Exception) -> bool:
        resp = getattr(exc, "resp", None)
        if getattr(resp, "status", None) == 403:
            return True
        if getattr(exc, "status_code", None) == 403:
            return True
        return False

    def get_or_create_share_link_detail(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        svc = self._require_service(account_email)
        permission_warning = False

        def _ensure_public_perm() -> None:
            perms = (
                svc.permissions()
                .list(fileId=file_id, fields="permissions(id,type,role)", supportsAllDrives=True)
                .execute()
            )
            has_anyone = any(p.get("type") == "anyone" for p in perms.get("permissions", []))
            if not has_anyone:
                svc.permissions().create(
                    fileId=file_id,
                    body={"type": "anyone", "role": "reader"},
                    supportsAllDrives=True,
                ).execute()

        try:
            _exec_retry(_ensure_public_perm)
        except Exception as exc:
            if self._is_http_403(exc) and classify_error(exc) == ErrorClass.FATAL_PERMISSION:
                permission_warning = True
            else:
                raise
        meta = _exec_retry(
            lambda: svc.files()
            .get(fileId=file_id, fields="webViewLink", supportsAllDrives=True)
            .execute()
        )
        link = meta.get("webViewLink") or f"https://drive.google.com/open?id={file_id}"
        return {"link": link, "permission_warning": permission_warning}

    def get_or_create_share_link(self, file_id: str, account_email: str = "") -> str:
        return self.get_or_create_share_link_detail(file_id, account_email=account_email)["link"]

    def rename_item(self, file_id: str, new_name: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        _exec_retry(
            lambda: svc.files().update(
                fileId=file_id, body={"name": new_name.strip()}, supportsAllDrives=True
            ).execute()
        )

    def get_root_id(self, account_email: str = "") -> str:
        svc = self._require_service(account_email)
        meta = _exec_retry(lambda: svc.files().get(fileId="root", fields="id", supportsAllDrives=True).execute())
        return str(meta.get("id") or "")

    def get_item_meta(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        svc = self._require_service(account_email)
        return _exec_retry(
            lambda: svc.files()
            .get(fileId=file_id, fields="id,name,parents", supportsAllDrives=True)
            .execute()
        )

    def trash_item(self, file_id: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        _exec_retry(
            lambda: svc.files().update(
                fileId=file_id, body={"trashed": True}, supportsAllDrives=True
            ).execute()
        )

    def restore_item(self, file_id: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        _exec_retry(
            lambda: svc.files().update(
                fileId=file_id, body={"trashed": False}, supportsAllDrives=True
            ).execute()
        )

    def delete_permanently(self, file_id: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        _exec_retry(lambda: svc.files().delete(fileId=file_id, supportsAllDrives=True).execute())

    def empty_trash(self, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        _exec_retry(lambda: svc.files().emptyTrash().execute())

    def move_item(self, file_id: str, target_parent_id: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        meta = _exec_retry(
            lambda: svc.files()
            .get(fileId=file_id, fields="parents", supportsAllDrives=True)
            .execute()
        )
        prev_parents = ",".join(meta.get("parents") or [])
        _exec_retry(
            lambda: svc.files().update(
                fileId=file_id,
                addParents=target_parent_id or "root",
                removeParents=prev_parents,
                supportsAllDrives=True,
            ).execute()
        )

    def copy_item(self, file_id: str, target_parent_id: str, account_email: str = "") -> None:
        svc = self._require_service(account_email)
        meta = _exec_retry(
            lambda: svc.files()
            .get(fileId=file_id, fields="id,name,mimeType", supportsAllDrives=True)
            .execute()
        )
        if meta.get("mimeType") == FOLDER_MIME:
            new_folder = self.create_folder(target_parent_id, meta.get("name") or "Folder", account_email=account_email)
            children = self.list_folder(file_id, account_email=account_email)
            for child in children.get("items", []):
                self.copy_item(child["id"], new_folder["id"], account_email=account_email)
        else:
            _exec_retry(
                lambda: svc.files().copy(
                    fileId=file_id,
                    body={"name": meta.get("name"), "parents": [target_parent_id or "root"]},
                    supportsAllDrives=True,
                ).execute()
            )


@dataclass
class UploadFileTask:
    local_path: Path
    name: str
    size: int
    drive_parent_id: str
    relative_path: str
    session_uri: Optional[str] = None
    uploaded_offset: int = 0
    completed: bool = False
    status: str = "pending"  # pending | uploading | done | skipped | error | paused | cancelled
    error_message: str = ""
    overwritten: bool = False
    live_offset: int = field(default=0, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "local_path": str(self.local_path),
            "name": self.name,
            "size": self.size,
            "drive_parent_id": self.drive_parent_id,
            "relative_path": self.relative_path,
            "session_uri": self.session_uri,
            "uploaded_offset": self.uploaded_offset,
            "completed": self.completed,
            "status": self.status,
            "error_message": self.error_message,
            "overwritten": self.overwritten,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "UploadFileTask":
        completed = bool(raw.get("completed", False))
        offset = max(0, int(raw.get("uploaded_offset") or 0))
        default_st = "done" if completed else "pending"
        raw_sess_uri = raw.get("session_uri") or None
        if raw_sess_uri and not _is_valid_session_uri(raw_sess_uri):
            raw_sess_uri = None
        return cls(
            local_path=Path(raw.get("local_path") or ""),
            name=raw.get("name") or "",
            size=int(raw.get("size") or 0),
            drive_parent_id=raw.get("drive_parent_id") or "root",
            relative_path=raw.get("relative_path") or "",
            session_uri=raw_sess_uri,
            uploaded_offset=offset,
            completed=completed,
            status=str(raw.get("status") or default_st),
            error_message=str(raw.get("error_message") or ""),
            overwritten=bool(raw.get("overwritten", False)),
            live_offset=offset,
        )


class _UploadStoppedError(Exception):
    """Internal signal to abort an in-flight streaming PUT immediately on pause/cancel."""


class _ChunkUploadStream:
    """Streams a byte range in 256 KiB pieces with live progress, rate limit, and instant stop."""

    def __init__(
        self,
        file_obj: Any,
        start_offset: int,
        length: int,
        slice_size: int,
        limiter: BandwidthLimiter,
        is_stopped: Callable[[], bool],
        on_progress: Callable[[int], None],
    ) -> None:
        self._file = file_obj
        self._start = start_offset
        self._length = length
        self._slice_size = max(65536, slice_size)
        self._limiter = limiter
        self._is_stopped = is_stopped
        self._on_progress = on_progress
        self.bytes_reported = 0

    def __len__(self) -> int:
        return self._length

    def __iter__(self):
        self._file.seek(self._start)
        remaining = self._length
        while remaining > 0:
            if self._is_stopped():
                raise _UploadStoppedError()
            to_read = min(self._slice_size, remaining)
            piece = self._file.read(to_read)
            if not piece:
                raise EOFError(f"Unexpected EOF while reading upload chunk ({remaining} bytes remaining)")
            self._limiter.consume(len(piece), self._is_stopped)
            if self._is_stopped():
                raise _UploadStoppedError()
            remaining -= len(piece)
            yield piece
            self.bytes_reported += len(piece)
            self._on_progress(len(piece))


@dataclass
class UploadJob:
    job_id: str
    local_paths: list[str]
    target_folder_id: str
    target_folder_name: str
    upload_workers: int = 4
    conflict_mode: str = "skip_same"  # skip_same | overwrite | keep_both
    notify_on_done: bool = True
    status: str = "queued"  # queued | preparing | uploading | paused | done | cancelled | error
    title: str = ""
    total_files: int = 0
    completed_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    total_bytes: int = 0
    uploaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: float = 0.0
    elapsed_sec: float = 0.0
    error_message: str = ""
    interrupted_by_shutdown: bool = field(default=False, repr=False)
    account_email: str = ""
    top_level_ids: list[dict[str, str]] = field(default_factory=list)
    auto_copy_share_link: bool = True
    tasks: list[UploadFileTask] = field(default_factory=list, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    run_gen: int = field(default=0, repr=False)
    _run_token: _UploadRunToken = field(default_factory=_UploadRunToken, repr=False)

    def to_dict(self) -> dict[str, Any]:
        pct = 0.0
        if self.total_bytes > 0:
            pct = min(100.0, (self.uploaded_bytes / self.total_bytes) * 100.0)
        elif self.total_files > 0:
            pct = min(100.0, ((self.completed_files + self.skipped_files) / self.total_files) * 100.0)
        if self.status == "done":
            pct = 100.0

        return {
            "job_id": self.job_id,
            "title": self.title,
            "target_folder_id": self.target_folder_id,
            "target_folder_name": self.target_folder_name,
            "status": self.status,
            "total_files": self.total_files,
            "completed_files": self.completed_files,
            "skipped_files": self.skipped_files,
            "failed_files": self.failed_files,
            "total_bytes": self.total_bytes,
            "uploaded_bytes": self.uploaded_bytes,
            "percent": round(pct, 1),
            "speed_bps": self.speed_bps,
            "eta_sec": round(self.eta_sec, 1),
            "elapsed_sec": round(self.elapsed_sec, 1),
            "error_message": self.error_message,
            "can_retry_failed": self.failed_files > 0 or self.status == "error",
            "local_paths": self.local_paths,
            "upload_workers": self.upload_workers,
            "conflict_mode": self.conflict_mode,
            "account_email": self.account_email,
            "top_level_ids": list(self.top_level_ids),
            "auto_copy_share_link": bool(self.auto_copy_share_link),
        }

    def to_history_dict(self) -> dict[str, Any]:
        d = self.to_dict()
        # Persist resumable task state for unfinished jobs or partial failures
        if (self.status in ("queued", "preparing", "uploading", "paused", "error") or self.failed_files > 0) and self.tasks:
            d["tasks"] = [t.to_dict() for t in self.tasks]
        return d


class UploadManager:
    """Multi-threaded Google Drive Resumable Upload manager with adaptive streaming chunks."""

    # All chunk sizes MUST be multiples of 256 KiB per Google Drive Resumable Upload API spec.
    MIN_CHUNK_SIZE = 8 * 1024 * 1024        # 8 MiB for slower / mobile connections (< 1.5 MB/s)
    DEFAULT_CHUNK_SIZE = 32 * 1024 * 1024   # 32 MiB default (saturates broadband & uploads ~30MB RAW in 1 PUT)
    TURBO_CHUNK_SIZE = 64 * 1024 * 1024     # 64 MiB for high-speed fiber (>= 15 MB/s)
    STREAM_SLICE_SIZE = 256 * 1024          # 256 KiB socket stream slice (low RAM, smooth progress & instant cancel)

    @classmethod
    def choose_chunk_size(cls, speed_bps: float, remaining_bytes: int) -> int:
        """Choose an adaptive Google Drive chunk size (multiple of 256 KiB) for current throughput."""
        if remaining_bytes <= 0:
            return 0
        if speed_bps >= 15 * 1024 * 1024:
            target = cls.TURBO_CHUNK_SIZE
        elif 0 < speed_bps < 1.5 * 1024 * 1024:
            target = cls.MIN_CHUNK_SIZE
        else:
            target = cls.DEFAULT_CHUNK_SIZE
        return min(target, remaining_bytes)

    @staticmethod
    def _parse_range_next_offset(range_header: Optional[str]) -> Optional[int]:
        """Parse Google Drive 'Range: bytes=0-<last>' header into next byte offset."""
        if not range_header:
            return None
        match = re.search(r"bytes=\d+-(\d+)", range_header)
        if not match:
            return None
        return int(match.group(1)) + 1

    def _query_resume_offset(
        self, sess: requests.Session, task: UploadFileTask, token: Optional[str] = None
    ) -> tuple[str, int]:
        """Query Google Drive for exact committed byte offset on an active resumable session."""
        if not task.session_uri or not _is_valid_session_uri(task.session_uri):
            task.session_uri = None
            return "expired", 0
        headers = {
            "Content-Length": "0",
            "Content-Range": f"bytes */{task.size}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            resp = sess.put(task.session_uri, headers=headers, data=b"", timeout=30, allow_redirects=False)
        except Exception:
            return "unknown", task.uploaded_offset

        if resp.status_code in (200, 201):
            try:
                meta = resp.json()
                if isinstance(meta, dict) and meta.get("id"):
                    setattr(task, "_resumed_file_id", str(meta["id"]))  # noqa: B010
            except Exception:
                pass
            return "ok", task.size
        if resp.status_code == 308:
            next_off = self._parse_range_next_offset(resp.headers.get("Range"))
            return "resume", (next_off if next_off is not None else 0)
        if resp.status_code == 401:
            return "unauthorized", task.uploaded_offset
        if resp.status_code in (404, 410):
            return "expired", 0
        return "unknown", task.uploaded_offset

    def __init__(
        self,
        auth: DriveAuthManager,
        on_event: Callable[[str, Any], None],
        max_speed_mbps: float = 0.0,
        history_path: Optional[Path] = None,
    ) -> None:
        self.auth = auth
        self.on_event = on_event
        self.limiter = BandwidthLimiter(max_bytes_per_sec=max(0.0, float(max_speed_mbps or 0)) * 1024 * 1024)
        self._history_path = history_path or (get_config_dir() / "upload_history.json")
        self._history_lock = threading.Lock()
        self._last_history_save = 0.0
        self._jobs: dict[str, UploadJob] = {}
        self._job_order: list[str] = []
        self._lock = threading.Lock()
        self._queue_cond = threading.Condition(self._lock)
        self._pending_queue: list[str] = []
        self._active_job_id: Optional[str] = None
        self._workers_cond = threading.Condition()
        self._default_workers: int = 4
        self._thread_local = threading.local()
        self._target_locks_guard = threading.Lock()
        self._target_locks: dict[tuple[str, str], threading.Lock] = {}
        self._target_lock_refs: dict[tuple[str, str], int] = {}
        self._load_history()
        self._worker = threading.Thread(target=self._run_loop, daemon=True)
        self._worker.start()

    def _save_history(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and (now - self._last_history_save) < 2.5:
            return
        with self._history_lock:
            if not force and (now - self._last_history_save) < 2.5:
                return
            try:
                with self._lock:
                    data = [
                        self._jobs[jid].to_history_dict()
                        for jid in self._job_order[:100]
                        if jid in self._jobs
                    ]
                self._history_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._history_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self._history_path)
                self._last_history_save = time.monotonic()
            except Exception:
                pass

    def flush_history(self) -> None:
        """Persist current upload queue state immediately (called on exit/auto-update)."""
        self._save_history(force=True)

    def _load_history(self) -> None:
        if not self._history_path.exists():
            return
        try:
            items = json.loads(self._history_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                jid = item.get("job_id") or uuid.uuid4().hex[:10]
                raw_status = item.get("status", "done")
                interrupted = raw_status in ("queued", "preparing", "uploading")
                status = "paused" if interrupted else raw_status
                raw_tasks = item.get("tasks") or []
                tasks = [UploadFileTask.from_dict(t) for t in raw_tasks if isinstance(t, dict)]
                if interrupted:
                    for t in tasks:
                        if t.status in ("pending", "uploading"):
                            t.status = "paused"
                local_paths = list(item.get("local_paths") or [])
                if not local_paths and not tasks:
                    continue
                job = UploadJob(
                    job_id=jid,
                    local_paths=local_paths,
                    target_folder_id=item.get("target_folder_id") or "root",
                    target_folder_name=item.get("target_folder_name") or "My Drive",
                    upload_workers=max(1, min(12, int(item.get("upload_workers") or 4))),
                    conflict_mode=item.get("conflict_mode") or "skip_same",
                    status=status,
                    title=item.get("title") or "Upload",
                    total_files=int(item.get("total_files") or len(tasks)),
                    completed_files=int(item.get("completed_files") or 0),
                    skipped_files=int(item.get("skipped_files") or 0),
                    failed_files=int(item.get("failed_files") or 0),
                    total_bytes=int(item.get("total_bytes") or sum(t.size for t in tasks)),
                    uploaded_bytes=int(item.get("uploaded_bytes") or 0),
                    elapsed_sec=float(item.get("elapsed_sec") or 0.0),
                    error_message=item.get("error_message") or "",
                    interrupted_by_shutdown=interrupted,
                    account_email=item.get("account_email") or "",
                    top_level_ids=[
                        {"id": str(x["id"]), "name": str(x.get("name") or "")}
                        for x in (item.get("top_level_ids") or [])
                        if isinstance(x, dict) and x.get("id")
                    ],
                    auto_copy_share_link=bool(item.get("auto_copy_share_link", True)),
                    tasks=tasks,
                )
                if job.status == "paused":
                    job.pause_event.set()
                self._jobs[jid] = job
                self._job_order.append(jid)
        except Exception:
            pass

    def get_interrupted_job_ids(self) -> list[str]:
        """Return and consume IDs of upload jobs interrupted by unexpected shutdown/power loss."""
        with self._lock:
            out: list[str] = []
            for jid in reversed(self._job_order):
                job = self._jobs.get(jid)
                if job and job.interrupted_by_shutdown and job.status == "paused":
                    job.interrupted_by_shutdown = False
                    out.append(jid)
            return out

    def set_speed_limit_mbps(self, mbps: float) -> None:
        self.limiter.set_limit_mbps(max(0.0, float(mbps or 0)))

    def set_upload_workers(self, workers: int) -> None:
        """Dynamically update upload thread count for queued, paused, and currently uploading jobs."""
        target = max(1, min(12, int(workers or 4)))
        has_active = False
        changed_active = False
        with self._lock:
            self._default_workers = target
            for job in self._jobs.values():
                if job.status in ("queued", "preparing", "uploading", "paused"):
                    if job.status in ("queued", "preparing", "uploading"):
                        has_active = True
                    if job.upload_workers != target:
                        job.upload_workers = target
                        if job.status in ("queued", "preparing", "uploading"):
                            changed_active = True
        with self._workers_cond:
            self._workers_cond.notify_all()
        if has_active and changed_active:
            self._log("info", f"Đã cập nhật số luồng tải lên thành {target} luồng (áp dụng ngay).")
        if changed_active:
            self._emit_jobs(force_save=False)

    def _log(self, level: str, message: str) -> None:
        self.on_event("log", {"ts": time.strftime("%H:%M:%S"), "level": level, "message": message})

    def _emit_jobs(self, force_save: bool = True) -> None:
        with self._lock:
            payload = [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]
        self.on_event("upload_jobs", payload)
        self._save_history(force=force_save)

    def _get_http_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            self._thread_local.session = sess
        return sess

    def get_all_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in self._job_order if jid in self._jobs]

    def _svc_for(self, account_email: str = "") -> Any:
        if account_email and hasattr(self.auth, "get_service_for_account"):
            return self.auth.get_service_for_account(account_email)
        return self.auth.get_service()

    def _token_for(self, account_email: str = "") -> Optional[str]:
        if account_email and hasattr(self.auth, "get_access_token_for_account"):
            return self.auth.get_access_token_for_account(account_email)
        return self.auth.get_access_token()

    def _refresh_for(self, account_email: str = "") -> Optional[str]:
        if account_email:
            return self.auth.force_refresh_token(account_email)
        return self.auth.force_refresh_token()

    @contextmanager
    def _target_lock(self, parent_id: str, name: str) -> Iterator[None]:
        key = (parent_id, name)
        with self._target_locks_guard:
            lock = self._target_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._target_locks[key] = lock
            self._target_lock_refs[key] = self._target_lock_refs.get(key, 0) + 1
        try:
            with lock:
                yield
        finally:
            with self._target_locks_guard:
                refs = self._target_lock_refs.get(key, 1) - 1
                if refs <= 0:
                    self._target_lock_refs.pop(key, None)
                    self._target_locks.pop(key, None)
                else:
                    self._target_lock_refs[key] = refs

    def enqueue(
        self,
        local_paths: list[str],
        target_folder_id: str,
        target_folder_name: str,
        upload_workers: int = 4,
        conflict_mode: str = "skip_same",
        notify_on_done: bool = True,
        account_email: str = "",
        auto_copy_share_link: bool = True,
    ) -> dict[str, Any]:
        safe_target_id = _require_drive_id(target_folder_id or "root", allow_root=True, label="target_folder_id")
        jid = uuid.uuid4().hex[:10]
        first_name = Path(local_paths[0]).name if local_paths else "Upload"
        title = first_name if len(local_paths) == 1 else f"{first_name} (+{len(local_paths) - 1} mục)"
        pinned_email = account_email or (self.auth.get_active_email() if hasattr(self.auth, "get_active_email") else "") or ""
        job = UploadJob(
            job_id=jid,
            local_paths=local_paths,
            target_folder_id=safe_target_id,
            target_folder_name=target_folder_name or "My Drive",
            upload_workers=max(1, min(12, int(upload_workers or 4))),
            conflict_mode=conflict_mode,
            notify_on_done=notify_on_done,
            account_email=pinned_email,
            auto_copy_share_link=bool(auto_copy_share_link),
            title=title,
        )
        with self._queue_cond:
            self._jobs[jid] = job
            self._job_order.insert(0, jid)
            self._pending_queue.append(jid)
            self._queue_cond.notify_all()
        self._log("info", f"Đã thêm '{title}' vào hàng đợi tải lên → {target_folder_name}")
        self._emit_jobs()
        threading.Thread(target=self._prescan_local_stats, args=(job,), daemon=True).start()
        return job.to_dict()

    def _prescan_local_stats(self, job: UploadJob) -> None:
        """Quick local stat scan for queued uploads so total size & queue ETA appear immediately."""
        total_files = 0
        total_bytes = 0
        try:
            for raw_p in job.local_paths:
                if job.status != "queued" or self._is_stopped(job):
                    return
                p = Path(raw_p)
                if _is_link_or_reparse(p) or not p.exists():
                    continue
                if p.is_file():
                    total_files += 1
                    total_bytes += p.stat().st_size
                elif p.is_dir():
                    root_norm = _norm_local_path(p)
                    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                        if job.status != "queued" or self._is_stopped(job):
                            return
                        dp = Path(dirpath)
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if not _is_link_or_reparse(dp / d) and _is_within_root(dp / d, root_norm)
                        ]
                        for fname in filenames:
                            fpath = dp / fname
                            if _is_link_or_reparse(fpath) or not _is_within_root(fpath, root_norm):
                                continue
                            try:
                                if fpath.is_file():
                                    total_files += 1
                                    total_bytes += fpath.stat().st_size
                            except OSError:
                                pass
        except Exception:
            return
        updated = False
        with self._lock:
            if job.status == "queued" and not job.tasks:
                job.total_files = total_files
                job.total_bytes = total_bytes
                updated = True
        if updated:
            self._emit_jobs()

    def pause_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "preparing", "uploading"):
                return False
            job.pause_event.set()
            job.run_gen += 1
            job._run_token.reason = "paused"
            job._run_token.stop_event.set()
            job.status = "paused"
            job.speed_bps = 0.0
            job.eta_sec = 0.0
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            for t in job.tasks:
                if t.status in ("pending", "uploading"):
                    t.status = "paused"
            self._log("warn", f"Tạm dừng tải lên: {job.title}")
        with self._workers_cond:
            self._workers_cond.notify_all()
        self._emit_jobs()
        return True

    def resume_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or (job.status not in ("paused", "error") and job.failed_files <= 0):
                return False
            job.pause_event.clear()
            job.cancel_event.clear()
            job.run_gen += 1
            job._run_token = _UploadRunToken(gen=job.run_gen)
            job.error_message = ""
            job.failed_files = 0
            job.status = "queued"
            for t in job.tasks:
                if not t.completed and t.status in ("paused", "error", "cancelled"):
                    t.status = "pending"
                    t.error_message = ""
            if job_id not in self._pending_queue:
                self._pending_queue.append(job_id)
            self._queue_cond.notify_all()
            self._log("info", f"Tiếp tục tải lên: {job.title}")
        self._emit_jobs()
        return True

    def prioritize_job(self, job_id: str, preempt: bool = False) -> bool:
        """Move a queued/paused/error upload job to the front of the queue (optionally preempting active job)."""
        preempt_active_id: Optional[str] = None
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job or job.status in ("done", "cancelled", "preparing", "uploading"):
                return False
            if job.status in ("paused", "error"):
                job.pause_event.clear()
                job.cancel_event.clear()
                job.run_gen += 1
                job._run_token = _UploadRunToken(gen=job.run_gen)
                job.error_message = ""
                job.failed_files = 0
                job.status = "queued"
                for t in job.tasks:
                    if not t.completed and t.status in ("paused", "error", "cancelled"):
                        t.status = "pending"
                        t.error_message = ""
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            self._pending_queue.insert(0, job_id)
            if preempt and self._active_job_id and self._active_job_id != job_id:
                preempt_active_id = self._active_job_id
            self._queue_cond.notify_all()
        if preempt_active_id:
            self.pause_job(preempt_active_id)
        self._log("info", f"Ưu tiên tải lên trước: {job.title}")
        self._emit_jobs()
        return True

    def cancel_job(self, job_id: str) -> bool:
        with self._queue_cond:
            job = self._jobs.get(job_id)
            if not job:
                return False
            job.cancel_event.set()
            job.run_gen += 1
            job._run_token.reason = "cancelled"
            job._run_token.stop_event.set()
            if job_id in self._pending_queue:
                self._pending_queue.remove(job_id)
            if job.status in ("queued", "preparing", "uploading", "paused"):
                job.status = "cancelled"
                job.speed_bps = 0.0
                job.eta_sec = 0.0
                for t in job.tasks:
                    if not t.completed and t.status in ("pending", "uploading", "paused"):
                        t.status = "cancelled"
                self._log("warn", f"Huỷ tức thì tải lên: {job.title}")
        with self._workers_cond:
            self._workers_cond.notify_all()
        self._emit_jobs()
        return True

    def get_job_files(self, job_id: str) -> dict[str, Any]:
        """Return per-file upload status list for an active or historical upload job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"ok": False, "error": "Không tìm thấy mục tải lên."}
            job_status = job.status
            local_paths = list(job.local_paths)
            tasks_snap = list(job.tasks)
            target_folder_name = job.target_folder_name

        files_out: list[dict[str, Any]] = []
        counts = {"all": 0, "uploading": 0, "done": 0, "pending": 0, "skipped": 0, "error": 0}

        if tasks_snap:
            for idx, t in enumerate(tasks_snap):
                st = t.status
                if t.completed and st not in ("done", "skipped"):
                    st = "done"
                counts["all"] += 1
                if st == "uploading":
                    counts["uploading"] += 1
                elif st == "done":
                    counts["done"] += 1
                elif st == "skipped":
                    counts["skipped"] += 1
                elif st == "error":
                    counts["error"] += 1
                else:
                    counts["pending"] += 1

                up_b = max(t.uploaded_offset, t.live_offset)
                if st in ("done", "skipped") and t.size > 0:
                    up_b = t.size
                elif t.size > 0:
                    up_b = min(t.size, up_b)
                files_out.append(
                    {
                        "id": f"up_{idx}",
                        "name": t.name,
                        "rel": t.relative_path or t.name,
                        "size": t.size,
                        "uploaded": max(0, up_b),
                        "status": st,
                        "error": t.error_message,
                        "overwritten": bool(t.overwritten),
                        "local_path": str(t.local_path),
                    }
                )
        elif local_paths:
            fallback_status = (
                "done"
                if job_status == "done"
                else ("cancelled" if job_status == "cancelled" else ("paused" if job_status == "paused" else "pending"))
            )
            for raw_p in local_paths:
                p = Path(raw_p)
                if _is_link_or_reparse(p) or not p.exists():
                    continue
                if p.is_file():
                    sz = p.stat().st_size
                    counts["all"] += 1
                    counts["done" if fallback_status == "done" else "pending"] += 1
                    files_out.append(
                        {
                            "id": f"loc_{len(files_out)}",
                            "name": p.name,
                            "rel": p.name,
                            "size": sz,
                            "uploaded": sz if fallback_status == "done" else 0,
                            "status": fallback_status,
                            "error": "",
                            "local_path": str(p),
                        }
                    )
                elif p.is_dir():
                    root_norm = _norm_local_path(p)
                    for root, dirnames, fnames in os.walk(p, followlinks=False):
                        root_p = Path(root)
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if not _is_link_or_reparse(root_p / d) and _is_within_root(root_p / d, root_norm)
                        ]
                        for fn in fnames:
                            fp = root_p / fn
                            if _is_link_or_reparse(fp) or not _is_within_root(fp, root_norm):
                                continue
                            if not fp.is_file():
                                continue
                            sz = fp.stat().st_size
                            rel = str(fp.relative_to(p.parent)).replace("\\", "/")
                            counts["all"] += 1
                            counts["done" if fallback_status == "done" else "pending"] += 1
                            files_out.append(
                                {
                                    "id": f"loc_{len(files_out)}",
                                    "name": fn,
                                    "rel": rel,
                                    "size": sz,
                                    "uploaded": sz if fallback_status == "done" else 0,
                                    "status": fallback_status,
                                    "error": "",
                                    "local_path": str(fp),
                                }
                            )
                            if len(files_out) >= 3000:
                                break
                        if len(files_out) >= 3000:
                            break
                if len(files_out) >= 3000:
                    break

        return {
            "ok": True,
            "job_id": job_id,
            "status": job_status,
            "target_folder_name": target_folder_name,
            "local_path": local_paths[0] if local_paths else "",
            "counts": counts,
            "files": files_out,
        }

    def remove_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status in ("queued", "preparing", "uploading"):
                job.cancel_event.set()
                job._run_token.reason = "removed"
                job._run_token.stop_event.set()
            self._jobs.pop(job_id, None)
            if job_id in self._job_order:
                self._job_order.remove(job_id)
        self._emit_jobs()

    def clear_completed(self) -> None:
        with self._lock:
            to_remove = [
                jid for jid, j in self._jobs.items() if j.status in ("done", "cancelled", "error")
            ]
            for jid in to_remove:
                self._jobs.pop(jid, None)
                if jid in self._job_order:
                    self._job_order.remove(jid)
        self._emit_jobs()

    def _run_loop(self) -> None:
        while True:
            with self._queue_cond:
                while not self._pending_queue:
                    self._queue_cond.wait()
                job_id = self._pending_queue.pop(0)
                job = self._jobs.get(job_id)
                if not job or job.cancel_event.is_set() or job.pause_event.is_set():
                    continue
                run_token = _UploadRunToken(gen=job.run_gen)
                job._run_token = run_token
                self._active_job_id = job_id
            prev_tok = getattr(self._thread_local, "run_token", None)
            self._thread_local.run_token = run_token
            try:
                self._process_job(job)
            except Exception as exc:
                should_emit_err = False
                with self._lock:
                    if job and run_token.gen == job.run_gen and not run_token.stop_event.is_set():
                        job.status = "error"
                        job.error_message = str(exc)
                        should_emit_err = True
                if should_emit_err:
                    self._log("error", f"Lỗi tải lên '{job.title}': {exc}")
                    self._emit_jobs()
            finally:
                self._thread_local.run_token = prev_tok
                with self._queue_cond:
                    if self._active_job_id == job_id:
                        self._active_job_id = None

    def _is_stopped(self, job: UploadJob) -> bool:
        return job.cancel_event.is_set() or job.pause_event.is_set()

    def _is_run_stopped(self, job: UploadJob, run_token: Optional[_UploadRunToken] = None) -> bool:
        if run_token is not None and (run_token.stop_event.is_set() or job.run_gen != run_token.gen):
            return True
        return self._is_stopped(job)

    def _wait_interruptible(
        self,
        job: UploadJob,
        seconds: float,
        run_token: Optional[_UploadRunToken] = None,
    ) -> bool:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._is_run_stopped(job, run_token):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            step = min(remaining, 0.1)
            if run_token is not None:
                if run_token.stop_event.wait(timeout=step):
                    return False
            elif job.cancel_event.wait(timeout=step):
                return False

    def _ensure_drive_folder(
        self,
        svc: Any,
        parent_id: str,
        name: str,
        cache: dict[tuple[str, str], str],
        account_email: str = "",
        stop_event: Optional[threading.Event] = None,
    ) -> str:
        safe_parent = _require_drive_id(parent_id, allow_root=True, label="parent_id")
        key = (safe_parent, name)
        if key in cache:
            return cache[key]
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        q = (
            f"'{safe_parent}' in parents and name = '{escaped}' "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        best: Optional[dict[str, Any]] = None
        page_token: Optional[str] = None
        while True:
            resp = _exec_retry(
                lambda tok=page_token: svc.files()
                .list(
                    q=q,
                    fields="nextPageToken, files(id,modifiedTime)",
                    pageSize=100,
                    pageToken=tok,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(),
                stop_event=stop_event,
            )
            for f in resp.get("files", []):
                best = _pick_preferred_entry(best, f)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        if best is not None:
            fid = best["id"]
        else:
            created = _exec_retry(
                lambda: svc.files()
                .create(
                    body={"name": name, "mimeType": FOLDER_MIME, "parents": [safe_parent]},
                    fields="id,name,mimeType,modifiedTime,webViewLink",
                    supportsAllDrives=True,
                )
                .execute(),
                stop_event=stop_event,
            )
            fid = created["id"]
            self.on_event(
                "explorer_item_added",
                {
                    "account_email": account_email,
                    "parent_id": safe_parent,
                    "item": {
                        "id": fid,
                        "name": created.get("name") or name,
                        "mimeType": created.get("mimeType") or FOLDER_MIME,
                        "is_folder": True,
                        "size": 0,
                        "modifiedTime": (created.get("modifiedTime") or time.strftime("%Y-%m-%d %H:%M"))[:16].replace("T", " "),
                        "webViewLink": created.get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}",
                        "shared": False,
                        "thumbnailLink": "",
                        "hasThumbnail": False,
                    },
                },
            )
        cache[key] = fid
        return fid

    def _list_existing_children(
        self, svc: Any, folder_id: str, stop_event: Optional[threading.Event] = None
    ) -> dict[str, dict[str, Any]]:
        safe_folder = _require_drive_id(folder_id, allow_root=True, label="folder_id")
        out: dict[str, dict[str, Any]] = {}
        page_token: Optional[str] = None
        while True:
            resp = _exec_retry(
                lambda tok=page_token: svc.files()
                .list(
                    q=f"'{safe_folder}' in parents and mimeType != '{FOLDER_MIME}' and trashed = false",
                    fields="nextPageToken, files(id,name,size,md5Checksum,modifiedTime)",
                    pageSize=500,
                    pageToken=tok,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(),
                stop_event=stop_event,
            )
            for f in resp.get("files", []):
                name = f.get("name") or ""
                if not name:
                    continue
                out[name] = _pick_preferred_entry(out.get(name), f)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return out

    def _list_folder_entries(
        self, svc: Any, folder_id: str
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """List non-trashed child files and folder IDs in one Drive folder."""
        safe_folder = _require_drive_id(folder_id, allow_root=True, label="folder_id")
        files_map: dict[str, dict[str, Any]] = {}
        folder_entries: dict[str, dict[str, Any]] = {}
        page_token: Optional[str] = None
        while True:
            resp = _exec_retry(
                lambda tok=page_token: svc.files()
                .list(
                    q=f"'{safe_folder}' in parents and trashed = false",
                    fields="nextPageToken, files(id,name,mimeType,size,md5Checksum,modifiedTime)",
                    pageSize=500,
                    pageToken=tok,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            for f in resp.get("files", []):
                name = f.get("name") or ""
                if not name:
                    continue
                if f.get("mimeType") == FOLDER_MIME:
                    folder_entries[name] = _pick_preferred_entry(folder_entries.get(name), f)
                else:
                    files_map[name] = _pick_preferred_entry(files_map.get(name), f)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        folders_map = {name: entry["id"] for name, entry in folder_entries.items()}
        return files_map, folders_map

    def check_conflicts(self, local_paths: list[str], target_folder_id: str, account_email: str = "") -> dict[str, Any]:
        """Pre-flight scan comparing local files/folders against existing Drive items for overwrite prompts."""
        svc = self._svc_for(account_email)
        if svc is None:
            return {"ok": False, "error": "Chưa kết nối tài khoản Google Drive."}

        total_files = 0
        total_bytes = 0
        conflict_count = 0
        conflicts: list[dict[str, Any]] = []
        matched_folders: list[str] = []

        try:
            root_files, root_folders = self._list_folder_entries(svc, target_folder_id or "root")
            folder_entries_cache: dict[str, tuple[dict[str, dict[str, Any]], dict[str, str]]] = {}

            def get_entries(fid: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
                if fid not in folder_entries_cache:
                    folder_entries_cache[fid] = self._list_folder_entries(svc, fid)
                return folder_entries_cache[fid]

            def record_if_conflict(fpath: Path, rel: str, existing: Optional[dict[str, Any]]) -> None:
                nonlocal conflict_count
                if not existing:
                    return
                conflict_count += 1
                if len(conflicts) >= 300:
                    return
                try:
                    local_sz = fpath.stat().st_size
                except OSError:
                    local_sz = 0
                remote_sz = int(existing.get("size") or 0)
                remote_md5 = existing.get("md5Checksum") or ""
                same_md5: Optional[bool] = None
                if remote_md5 and local_sz == remote_sz and local_sz <= 128 * 1024 * 1024:
                    try:
                        same_md5 = compute_file_md5(fpath) == remote_md5
                    except Exception:
                        same_md5 = None
                conflicts.append(
                    {
                        "name": fpath.name,
                        "rel": rel.replace("\\", "/"),
                        "local_size": local_sz,
                        "remote_size": remote_sz,
                        "same_size": local_sz == remote_sz,
                        "same_md5": same_md5,
                        "modified": existing.get("modifiedTime") or "",
                    }
                )

            def walk_matching_dir(
                local_dir: Path, drive_folder_id: Optional[str], base_rel: str, root_norm: Path
            ) -> None:
                nonlocal total_files, total_bytes
                cur_files: dict[str, dict[str, Any]] = {}
                cur_folders: dict[str, str] = {}
                if drive_folder_id:
                    cur_files, cur_folders = get_entries(drive_folder_id)

                try:
                    entries = sorted(local_dir.iterdir(), key=lambda x: x.name.lower())
                except OSError:
                    return

                for child in entries:
                    if _is_link_or_reparse(child) or not _is_within_root(child, root_norm):
                        continue
                    child_rel = f"{base_rel}/{child.name}" if base_rel else child.name
                    try:
                        if child.is_file():
                            total_files += 1
                            total_bytes += child.stat().st_size
                            if drive_folder_id:
                                record_if_conflict(child, child_rel, cur_files.get(child.name))
                        elif child.is_dir():
                            sub_id = cur_folders.get(child.name) if drive_folder_id else None
                            walk_matching_dir(child, sub_id, child_rel, root_norm)
                    except OSError:
                        pass

            for raw_p in local_paths:
                p = Path(raw_p)
                if _is_link_or_reparse(p) or not p.exists():
                    continue
                if p.is_file():
                    total_files += 1
                    try:
                        total_bytes += p.stat().st_size
                    except OSError:
                        pass
                    record_if_conflict(p, p.name, root_files.get(p.name))
                elif p.is_dir():
                    remote_sub_id = root_folders.get(p.name)
                    if remote_sub_id:
                        matched_folders.append(p.name)
                    walk_matching_dir(p, remote_sub_id, p.name, _norm_local_path(p))

            return {
                "ok": True,
                "total_files": total_files,
                "total_bytes": total_bytes,
                "conflict_count": conflict_count,
                "matched_folders": matched_folders,
                "conflicts": conflicts,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _process_job(self, job: UploadJob, run_token: Optional[_UploadRunToken] = None) -> None:
        if run_token is None:
            run_token = getattr(self._thread_local, "run_token", None)
        if run_token is None:
            with self._queue_cond:
                run_token = _UploadRunToken(gen=job.run_gen)
                job._run_token = run_token
        start_time = time.time()
        prev_elapsed = job.elapsed_sec
        svc = self._svc_for(job.account_email)
        if svc is None:
            raise RuntimeError("Chưa kết nối tài khoản Google Drive.")

        if not job.tasks:
            with self._lock:
                if self._is_run_stopped(job, run_token):
                    return
                job.status = "preparing"
            self._emit_jobs()
            folder_cache: dict[tuple[str, str], str] = {}
            tasks: list[UploadFileTask] = []

            try:
                for raw_p in job.local_paths:
                    p = Path(raw_p)
                    if self._is_run_stopped(job, run_token):
                        break
                    if _is_link_or_reparse(p) or not p.exists():
                        continue
                    if p.is_file():
                        tasks.append(
                            UploadFileTask(
                                local_path=p,
                                name=p.name,
                                size=p.stat().st_size,
                                drive_parent_id=job.target_folder_id,
                                relative_path=p.name,
                            )
                        )
                    elif p.is_dir():
                        root_norm = _norm_local_path(p)
                        root_drive_id = self._ensure_drive_folder(
                            svc,
                            job.target_folder_id,
                            p.name,
                            folder_cache,
                            account_email=job.account_email,
                            stop_event=run_token.stop_event,
                        )
                        self._record_top_level_id(job, root_drive_id, p.name)
                        for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                            if self._is_run_stopped(job, run_token):
                                break
                            cur_dir = Path(dirpath)
                            dirnames[:] = [
                                d
                                for d in dirnames
                                if not _is_link_or_reparse(cur_dir / d) and _is_within_root(cur_dir / d, root_norm)
                            ]
                            rel_parts = cur_dir.relative_to(p).parts
                            parent_drive_id = root_drive_id
                            for part in rel_parts:
                                if self._is_run_stopped(job, run_token):
                                    break
                                parent_drive_id = self._ensure_drive_folder(
                                    svc,
                                    parent_drive_id,
                                    part,
                                    folder_cache,
                                    account_email=job.account_email,
                                    stop_event=run_token.stop_event,
                                )
                            for fname in filenames:
                                fpath = cur_dir / fname
                                if _is_link_or_reparse(fpath) or not _is_within_root(fpath, root_norm):
                                    continue
                                if fpath.is_file():
                                    tasks.append(
                                        UploadFileTask(
                                            local_path=fpath,
                                            name=fname,
                                            size=fpath.stat().st_size,
                                            drive_parent_id=parent_drive_id,
                                            relative_path=str(fpath.relative_to(p.parent)),
                                        )
                                    )
            except InterruptedError:
                pass

            with self._lock:
                if self._is_run_stopped(job, run_token):
                    emit_stopped = job.run_gen == run_token.gen and run_token.reason != "removed"
                    if emit_stopped:
                        job.status = "cancelled" if (run_token.reason == "cancelled" or job.cancel_event.is_set()) else "paused"
                else:
                    emit_stopped = None
            if emit_stopped is not None:
                if emit_stopped:
                    self._emit_jobs()
                return

            job.tasks = tasks
            job.total_files = len(tasks)
            job.total_bytes = sum(t.size for t in tasks)
            job.completed_files = 0
            job.skipped_files = 0
            job.failed_files = 0
            job.uploaded_bytes = 0

        if not job.tasks:
            self._finalize_job(job, notify=False, run_token=run_token)
            return

        # Reconcile uploaded_bytes & pending list accurately (important when resuming after restart)
        pending = [t for t in job.tasks if not t.completed]
        for t in pending:
            t.status = "pending"
            t.error_message = ""
            t.live_offset = t.uploaded_offset
        job.total_files = len(job.tasks)
        job.completed_files = sum(1 for t in job.tasks if t.completed and t.status != "skipped")
        job.skipped_files = sum(1 for t in job.tasks if t.status == "skipped")
        job.failed_files = 0
        job.uploaded_bytes = sum(t.size if t.completed else t.uploaded_offset for t in job.tasks)

        with self._lock:
            if self._is_run_stopped(job, run_token):
                emit_stopped = job.run_gen == run_token.gen and run_token.reason != "removed"
                if emit_stopped:
                    job.status = "cancelled" if (run_token.reason == "cancelled" or job.cancel_event.is_set()) else "paused"
            else:
                emit_stopped = None
        if emit_stopped is not None:
            if emit_stopped:
                self._emit_jobs()
            return

        if not pending:
            done_total = job.completed_files + job.skipped_files
            msg = f"Tải lên hoàn tất '{job.title}': {done_total}/{job.total_files} file"
            self._finalize_job(job, notify=bool(job.notify_on_done), log_message=msg, run_token=run_token)
            return

        # Pre-check existing files only for Drive folders still having pending uploads
        existing_by_folder: dict[str, dict[str, dict[str, Any]]] = {}
        try:
            for t in pending:
                if self._is_run_stopped(job, run_token):
                    break
                if t.drive_parent_id not in existing_by_folder:
                    existing_by_folder[t.drive_parent_id] = self._list_existing_children(
                        svc, t.drive_parent_id, stop_event=run_token.stop_event
                    )
        except InterruptedError:
            pass

        with self._lock:
            if self._is_run_stopped(job, run_token):
                emit_stopped = job.run_gen == run_token.gen and run_token.reason != "removed"
                if emit_stopped:
                    job.status = "cancelled" if (run_token.reason == "cancelled" or job.cancel_event.is_set()) else "paused"
            else:
                emit_stopped = None
                job.status = "uploading"
        if emit_stopped is not None:
            if emit_stopped:
                self._emit_jobs()
            return
        self._log("info", f"Bắt đầu tải lên '{job.title}': {len(pending)}/{len(job.tasks)} file còn lại ({job.upload_workers} luồng).")
        self._emit_jobs()

        progress_lock = threading.Lock()
        transfer_start = time.time()
        last_emit = [transfer_start]
        speed_window = [transfer_start, 0]
        session_bytes = [0]
        ema_speed = [0.0]

        def on_chunk(nbytes: int, counted_for_speed: bool = True) -> None:
            if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                return
            with progress_lock:
                job.uploaded_bytes = max(0, job.uploaded_bytes + nbytes)
                if counted_for_speed and nbytes > 0:
                    speed_window[1] += nbytes
                    session_bytes[0] += nbytes
                now = time.time()
                dt = now - speed_window[0]
                if dt >= 0.5:
                    inst = speed_window[1] / dt
                    if inst > 0:
                        ema_speed[0] = inst if ema_speed[0] <= 0 else (0.3 * inst + 0.7 * ema_speed[0])
                    elif ema_speed[0] > 0:
                        ema_speed[0] *= 0.85
                    job.speed_bps = ema_speed[0]
                    speed_window[0] = now
                    speed_window[1] = 0
                remaining = max(0, job.total_bytes - job.uploaded_bytes)
                job.eta_sec = estimate_eta_seconds(
                    remaining, ema_speed[0], session_bytes[0], now - transfer_start
                )
                job.elapsed_sec = prev_elapsed + (now - start_time)
                if now - last_emit[0] >= 0.2:
                    last_emit[0] = now
                    self._emit_jobs(force_save=False)

        max_pool_workers = 12
        pending_idx = 0
        total_pending = len(pending)
        active_futures: dict[Any, UploadFileTask] = {}

        def _on_future_done(_fut: Any) -> None:
            with self._workers_cond:
                self._workers_cond.notify_all()

        def _run_task_with_token(t: UploadFileTask, existing: dict[str, dict[str, Any]]) -> tuple[str, str]:
            prev_tok = getattr(self._thread_local, "run_token", None)
            self._thread_local.run_token = run_token
            try:
                return self._upload_one(job, t, existing, on_chunk)
            finally:
                self._thread_local.run_token = prev_tok

        with ThreadPoolExecutor(max_workers=max_pool_workers) as pool:
            try:
                while True:
                    done_batch: list[tuple[Any, UploadFileTask]] = []
                    with self._workers_cond:
                        while not self._is_run_stopped(job, run_token):
                            limit = max(1, min(max_pool_workers, int(job.upload_workers or 4)))
                            if pending_idx >= total_pending or len(active_futures) >= limit:
                                break
                            t = pending[pending_idx]
                            pending_idx += 1
                            fut = pool.submit(
                                _run_task_with_token,
                                t,
                                existing_by_folder.get(t.drive_parent_id, {}),
                            )
                            active_futures[fut] = t
                            fut.add_done_callback(_on_future_done)

                        for f in list(active_futures.keys()):
                            if f.done():
                                done_batch.append((f, active_futures.pop(f)))

                        should_stop = self._is_run_stopped(job, run_token)
                        finished_all = pending_idx >= total_pending and not active_futures
                        if not done_batch and not should_stop and not finished_all:
                            self._workers_cond.wait(timeout=0.5)

                    if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                        break

                    for fut, task in done_batch:
                        try:
                            status, err = fut.result()
                        except Exception as exc:
                            status, err = "error", str(exc)
                        if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                            break
                        with progress_lock:
                            if status == "ok":
                                job.completed_files += 1
                                task.status = "done"
                                task.error_message = ""
                            elif status == "skipped":
                                job.skipped_files += 1
                                task.status = "skipped"
                                task.error_message = ""
                            elif status == "stopped":
                                task.status = "cancelled" if job.cancel_event.is_set() else "paused"
                            else:
                                job.failed_files += 1
                                task.status = "error"
                                task.error_message = err or f"Lỗi tải lên '{task.name}'"
                                if err:
                                    self._log("error", err)
                            job.elapsed_sec = prev_elapsed + (time.time() - start_time)

                    if done_batch and not (run_token.stop_event.is_set() or job.run_gen != run_token.gen):
                        self._emit_jobs(force_save=False)

                    if self._is_run_stopped(job, run_token) or (pending_idx >= total_pending and not active_futures):
                        break
            finally:
                for f in list(active_futures.keys()):
                    f.cancel()

            with self._lock:
                if run_token.stop_event.is_set() or job.run_gen != run_token.gen:
                    if job.run_gen == run_token.gen and run_token.reason != "removed":
                        job.speed_bps = 0.0
                        job.eta_sec = 0.0
                        job.elapsed_sec = prev_elapsed + (time.time() - start_time)
                        job.status = "cancelled" if (run_token.reason == "cancelled" or job.cancel_event.is_set()) else "paused"
                        emit_stopped = True
                    else:
                        emit_stopped = False
                else:
                    emit_stopped = None
            if emit_stopped is not None:
                if emit_stopped:
                    self._emit_jobs()
                return

        job.speed_bps = 0.0
        job.eta_sec = 0.0
        job.elapsed_sec = prev_elapsed + (time.time() - start_time)

        if job.failed_files > 0 and job.completed_files == 0:
            self._finalize_job(
                job,
                notify=False,
                status="error",
                error_message=f"Thất bại {job.failed_files}/{job.total_files} file",
                run_token=run_token,
            )
        else:
            done_total = job.completed_files + job.skipped_files
            if job.failed_files > 0:
                msg = (
                    f"Tải lên hoàn tất một phần '{job.title}': "
                    f"{done_total}/{job.total_files} file ({job.failed_files} lỗi) "
                    f"trong {format_duration_vi(job.elapsed_sec)}"
                )
                self._finalize_job(job, notify=False, log_message=msg, run_token=run_token)
            else:
                msg = f"Tải lên hoàn tất '{job.title}': {done_total}/{job.total_files} file trong {format_duration_vi(job.elapsed_sec)}"
                self._finalize_job(job, notify=bool(job.notify_on_done), log_message=msg, run_token=run_token)

    def _record_top_level_id(self, job: UploadJob, file_id: str, name: str) -> None:
        fid = str(file_id or "").strip()
        if not fid:
            return
        with self._lock:
            if any(item.get("id") == fid for item in job.top_level_ids):
                return
            job.top_level_ids.append({"id": fid, "name": str(name or "")})

    def _auto_share_job(self, job: UploadJob) -> None:
        try:
            explorer = DriveExplorer(auth=self.auth)
            links: list[dict[str, Any]] = []
            permission_warning = False
            for entry in list(job.top_level_ids):
                fid = entry.get("id") or ""
                name = entry.get("name") or fid
                if not fid:
                    continue
                detail = explorer.get_or_create_share_link_detail(fid, account_email=job.account_email)
                if detail.get("permission_warning"):
                    permission_warning = True
                links.append({"id": fid, "name": name, "link": detail["link"]})
            if not links:
                return
            text = (
                links[0]["link"]
                if len(links) == 1
                else "\n".join(f"{item['name']}: {item['link']}" for item in links)
            )
            self.on_event(
                "upload_auto_shared",
                {
                    "ok": True,
                    "job_id": job.job_id,
                    "title": job.title,
                    "text": text,
                    "links": links,
                    "count": len(links),
                    "permission_warning": permission_warning,
                },
            )
        except Exception as exc:
            self.on_event(
                "upload_auto_shared",
                {
                    "ok": False,
                    "error": str(exc),
                    "job_id": job.job_id,
                    "title": job.title,
                },
            )

    def _finalize_job(
        self,
        job: UploadJob,
        *,
        notify: bool = True,
        log_message: str = "",
        status: str = "done",
        error_message: str = "",
        run_token: Optional[_UploadRunToken] = None,
    ) -> None:
        with self._lock:
            if run_token is not None and (run_token.stop_event.is_set() or job.run_gen != run_token.gen):
                return
            job.status = status
            if error_message:
                job.error_message = error_message
        if log_message:
            log_level = "error" if status != "done" else ("warn" if job.failed_files > 0 else "success")
            self._log(log_level, log_message)
        if status == "done" and job.failed_files == 0 and notify and job.notify_on_done:
            notify_desktop("DriveFlow — Tải lên xong", log_message or f"Tải lên hoàn tất '{job.title}'")
        self._emit_jobs()
        if not job.auto_copy_share_link:
            return
        if job.failed_files > 0 or status != "done":
            self.on_event(
                "upload_auto_shared",
                {
                    "ok": False,
                    "skipped_partial": True,
                    "job_id": job.job_id,
                    "title": job.title,
                    "failed_files": job.failed_files,
                },
            )
            return
        if job.top_level_ids:
            self._auto_share_job(job)

    def _emit_uploaded_item(
        self,
        task: UploadFileTask,
        resp: Any,
        mime_type: str,
        overwrite_id: Optional[str] = None,
        account_email: str = "",
    ) -> str:
        """Emit complete Drive item payload to Explorer right as each uploaded file completes."""
        meta: dict[str, Any] = {}
        try:
            parsed = resp.json() if resp is not None else None
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
        file_id = meta.get("id") or overwrite_id or ""
        if not file_id:
            return ""
        mod_raw = meta.get("modifiedTime") or ""
        self.on_event(
            "explorer_item_added",
            {
                "account_email": account_email,
                "parent_id": task.drive_parent_id,
                "item": {
                    "id": file_id,
                    "name": meta.get("name") or task.name,
                    "mimeType": meta.get("mimeType") or mime_type,
                    "is_folder": False,
                    "size": int(meta.get("size") or task.size or 0),
                    "modifiedTime": (mod_raw or time.strftime("%Y-%m-%d %H:%M"))[:16].replace("T", " "),
                    "modifiedTimeRaw": mod_raw,
                    "md5Checksum": meta.get("md5Checksum") or "",
                    "webViewLink": meta.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
                    "shared": False,
                    "thumbnailLink": meta.get("thumbnailLink") or "",
                    "hasThumbnail": bool(meta.get("hasThumbnail", False)),
                },
            },
        )
        return str(file_id)

    def _upload_one(
        self,
        job: UploadJob,
        task: UploadFileTask,
        existing_files: dict[str, dict[str, Any]],
        on_chunk: Callable[..., None],
        run_token: Optional[_UploadRunToken] = None,
    ) -> tuple[str, str]:
        if run_token is None:
            run_token = getattr(self._thread_local, "run_token", None)
        if _is_link_or_reparse(task.local_path):
            err = f"Từ chối tải lên liên kết symlink/junction: '{task.local_path}'"
            task.status = "error"
            task.error_message = err
            return "error", err
        if not task.local_path.exists():
            err = f"Không tìm thấy file nguồn '{task.local_path}' để tiếp tục tải lên."
            task.status = "error"
            task.error_message = err
            return "error", err

        def _mark_stopped() -> tuple[str, str]:
            if run_token is None or job.run_gen == run_token.gen:
                task.status = "cancelled" if job.cancel_event.is_set() else "paused"
            return "stopped", ""

        def _record_remote_entry(resp: Any, fallback_id: Optional[str]) -> str:
            meta: dict[str, Any] = {}
            try:
                parsed = resp.json() if resp is not None else None
                if isinstance(parsed, dict):
                    meta = parsed
            except Exception:
                meta = {}
            fid = str(meta.get("id") or fallback_id or "")
            if fid:
                existing_files[task.name] = {
                    "id": fid,
                    "name": meta.get("name") or task.name,
                    "size": str(meta.get("size") if meta.get("size") is not None else task.size),
                    "md5Checksum": meta.get("md5Checksum") or "",
                    "modifiedTime": meta.get("modifiedTime") or "",
                }
            return fid

        with self._target_lock(task.drive_parent_id, task.name):
            if self._is_run_stopped(job, run_token):
                return _mark_stopped()
            task.status = "uploading"
            task.error_message = ""
            task.live_offset = task.uploaded_offset

            def on_task_chunk(delta: int, counted_for_speed: bool = True) -> None:
                task.live_offset = max(
                    0,
                    min(task.size, task.live_offset + delta) if task.size > 0 else max(0, task.live_offset + delta),
                )
                on_chunk(delta, counted_for_speed=counted_for_speed)

            existing = existing_files.get(task.name)
            overwrite_id: Optional[str] = None
            if existing:
                if job.conflict_mode == "skip_all":
                    if task.drive_parent_id == job.target_folder_id and existing.get("id"):
                        self._record_top_level_id(job, existing["id"], existing.get("name") or task.name)
                    delta = task.size - task.uploaded_offset
                    if delta:
                        on_task_chunk(delta, counted_for_speed=False)
                    task.uploaded_offset = task.size
                    task.live_offset = task.size
                    task.completed = True
                    task.status = "skipped"
                    return "skipped", ""
                elif job.conflict_mode == "skip_same":
                    raw_size = existing.get("size")
                    existing_size = int(raw_size) if raw_size is not None else -1
                    if existing_size == task.size:
                        remote_md5 = existing.get("md5Checksum")
                        if not remote_md5 or compute_file_md5(task.local_path) == remote_md5:
                            if task.drive_parent_id == job.target_folder_id and existing.get("id"):
                                self._record_top_level_id(job, existing["id"], existing.get("name") or task.name)
                            delta = task.size - task.uploaded_offset
                            if delta:
                                on_task_chunk(delta, counted_for_speed=False)
                            task.uploaded_offset = task.size
                            task.live_offset = task.size
                            task.completed = True
                            task.status = "skipped"
                            return "skipped", ""
                elif job.conflict_mode == "overwrite":
                    overwrite_id = existing["id"]

            if overwrite_id is not None and not is_valid_drive_id(overwrite_id, allow_root=False):
                err = f"ID Google Drive không hợp lệ (overwrite_id): {overwrite_id!r}"
                task.status = "error"
                task.error_message = err
                return "error", err

            sess = self._get_http_session()
            mime_type = mimetypes.guess_type(str(task.local_path))[0] or "application/octet-stream"

            def reconcile_offset(new_offset: int) -> None:
                clamped = max(0, min(task.size, new_offset))
                delta = clamped - task.uploaded_offset
                if delta:
                    on_task_chunk(delta, counted_for_speed=False)
                task.uploaded_offset = clamped
                task.live_offset = clamped

            consecutive_errors = 0
            needs_offset_sync = bool(task.session_uri)

            while consecutive_errors < 5:
                if self._is_run_stopped(job, run_token):
                    return _mark_stopped()
                try:
                    token = self._token_for(job.account_email)
                    if not token:
                        raise RuntimeError("Mất kết nối OAuth token.")

                    # Sync exact committed offset with Google when resuming or after a network hiccup
                    if task.session_uri and needs_offset_sync and task.size > 0:
                        state, next_off = self._query_resume_offset(sess, task, token=token)
                        if state == "ok":
                            resumed_fid = getattr(task, "_resumed_file_id", "")
                            if resumed_fid and task.drive_parent_id == job.target_folder_id:
                                self._record_top_level_id(job, resumed_fid, task.name)
                            reconcile_offset(task.size)
                            task.completed = True
                            task.status = "done"
                            return "ok", ""
                        if state == "resume":
                            reconcile_offset(next_off)
                            needs_offset_sync = False
                        elif state == "unauthorized":
                            self._refresh_for(job.account_email)
                            raise RuntimeError("HTTP 401 (đang làm mới token và tiếp tục)")
                        elif state == "expired":
                            reconcile_offset(0)
                            task.session_uri = None
                            needs_offset_sync = False
                        else:
                            raise RuntimeError("Không thể đồng bộ vị trí upload với Google Drive")

                    if not task.session_uri:
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json; charset=UTF-8",
                            "X-Upload-Content-Type": mime_type,
                            "X-Upload-Content-Length": str(task.size),
                        }
                        if overwrite_id:
                            safe_ow = _require_drive_id(overwrite_id, allow_root=False, label="overwrite_id")
                            init_url = (
                                f"https://www.googleapis.com/upload/drive/v3/files/{safe_ow}"
                                "?uploadType=resumable&supportsAllDrives=true"
                                "&fields=id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,hasThumbnail,"
                                "md5Checksum,thumbnailVersion,imageMediaMetadata(width,height,rotation,time),resourceKey"
                            )
                            init_resp = sess.patch(
                                init_url,
                                headers=headers,
                                data=json.dumps({"name": task.name}),
                                timeout=30,
                            )
                        else:
                            safe_parent = _require_drive_id(task.drive_parent_id, allow_root=True, label="drive_parent_id")
                            init_url = (
                                "https://www.googleapis.com/upload/drive/v3/files"
                                "?uploadType=resumable&supportsAllDrives=true"
                                "&fields=id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,hasThumbnail,"
                                "md5Checksum,thumbnailVersion,imageMediaMetadata(width,height,rotation,time),resourceKey"
                            )
                            init_resp = sess.post(
                                init_url,
                                headers=headers,
                                data=json.dumps({"name": task.name, "parents": [safe_parent]}),
                                timeout=30,
                            )
                        if init_resp.status_code == 401:
                            self._refresh_for(job.account_email)
                            raise RuntimeError("HTTP 401 (đang làm mới token)")
                        init_resp.raise_for_status()
                        loc = init_resp.headers["Location"]
                        if not _is_valid_session_uri(loc):
                            raise RuntimeError("Invalid Drive resumable upload session URI.")
                        task.session_uri = loc
                        reconcile_offset(0)
                        needs_offset_sync = False

                    # Handle 0-byte file
                    if task.size == 0:
                        put_resp = sess.put(
                            task.session_uri,
                            headers={"Content-Length": "0"},
                            data=b"",
                            timeout=30,
                            allow_redirects=False,
                        )
                        if put_resp.status_code == 401:
                            task.session_uri = None
                            self._refresh_for(job.account_email)
                            raise RuntimeError("HTTP 401 (đang làm mới token)")
                        if put_resp.status_code in (404, 410):
                            task.session_uri = None
                            raise RuntimeError(f"HTTP {put_resp.status_code} (khởi tạo lại phiên upload)")
                        if 300 <= put_resp.status_code < 400:
                            raise RuntimeError(f"Unexpected upload HTTP {put_resp.status_code}")
                        put_resp.raise_for_status()
                        _record_remote_entry(put_resp, overwrite_id)
                        task.completed = True
                        task.status = "done"
                        task.overwritten = bool(overwrite_id)
                        fid = self._emit_uploaded_item(task, put_resp, mime_type, overwrite_id=overwrite_id, account_email=job.account_email)
                        if fid and task.drive_parent_id == job.target_folder_id:
                            self._record_top_level_id(job, fid, task.name)
                        return "ok", ""

                    with open(task.local_path, "rb") as f:
                        while task.uploaded_offset < task.size:
                            if self._is_run_stopped(job, run_token):
                                return _mark_stopped()
                            remaining = task.size - task.uploaded_offset
                            chunk_len = self.choose_chunk_size(job.speed_bps, remaining)
                            if chunk_len <= 0:
                                break
                            slice_size = (
                                65536
                                if (0 < self.limiter.rate < 2 * 1024 * 1024)
                                else self.STREAM_SLICE_SIZE
                            )
                            start_offset = task.uploaded_offset
                            end_byte = start_offset + chunk_len - 1
                            stream = _ChunkUploadStream(
                                file_obj=f,
                                start_offset=start_offset,
                                length=chunk_len,
                                slice_size=slice_size,
                                limiter=self.limiter,
                                is_stopped=lambda: self._is_run_stopped(job, run_token),
                                on_progress=on_task_chunk,
                            )
                            put_headers = {
                                "Content-Length": str(chunk_len),
                                "Content-Range": f"bytes {start_offset}-{end_byte}/{task.size}",
                            }
                            try:
                                put_resp = sess.put(
                                    task.session_uri,
                                    headers=put_headers,
                                    data=stream,
                                    timeout=(12, 120),
                                    allow_redirects=False,
                                )
                            except _UploadStoppedError:
                                if stream.bytes_reported:
                                    on_task_chunk(-stream.bytes_reported, counted_for_speed=False)
                                return _mark_stopped()
                            except Exception:
                                if stream.bytes_reported:
                                    on_task_chunk(-stream.bytes_reported, counted_for_speed=False)
                                needs_offset_sync = True
                                raise

                            if put_resp.status_code in (200, 201):
                                delta = (task.size - start_offset) - stream.bytes_reported
                                if delta:
                                    on_task_chunk(delta, counted_for_speed=False)
                                _record_remote_entry(put_resp, overwrite_id)
                                task.uploaded_offset = task.size
                                task.live_offset = task.size
                                task.completed = True
                                task.status = "done"
                                task.overwritten = bool(overwrite_id)
                                consecutive_errors = 0
                                fid = self._emit_uploaded_item(task, put_resp, mime_type, overwrite_id=overwrite_id, account_email=job.account_email)
                                if fid and task.drive_parent_id == job.target_folder_id:
                                    self._record_top_level_id(job, fid, task.name)
                                return "ok", ""

                            if put_resp.status_code == 308:
                                parsed_next = self._parse_range_next_offset(put_resp.headers.get("Range"))
                                confirmed_offset = (
                                    max(0, min(task.size, parsed_next))
                                    if parsed_next is not None
                                    else 0
                                )
                                delta = (confirmed_offset - start_offset) - stream.bytes_reported
                                if delta:
                                    on_task_chunk(delta, counted_for_speed=False)
                                if confirmed_offset > task.uploaded_offset:
                                    consecutive_errors = 0
                                    task.uploaded_offset = confirmed_offset
                                    task.live_offset = confirmed_offset
                                    continue
                                task.uploaded_offset = confirmed_offset
                                task.live_offset = confirmed_offset
                                raise RuntimeError(
                                    f"HTTP 308 không tăng vị trí upload ({confirmed_offset}/{task.size})"
                                )

                            # Non-success status: roll back unconfirmed streamed bytes before handling
                            if stream.bytes_reported:
                                on_task_chunk(-stream.bytes_reported, counted_for_speed=False)

                            if put_resp.status_code == 401:
                                self._refresh_for(job.account_email)
                                needs_offset_sync = True
                                raise RuntimeError("HTTP 401 (đang làm mới token và tiếp tục)")
                            if put_resp.status_code in (404, 410):
                                reconcile_offset(0)
                                task.session_uri = None
                                needs_offset_sync = False
                                raise RuntimeError(f"HTTP {put_resp.status_code} (khởi tạo lại phiên upload)")
                            if put_resp.status_code in (429, 500, 502, 503, 504):
                                needs_offset_sync = True
                                raise RuntimeError(f"HTTP {put_resp.status_code}")
                            if 300 <= put_resp.status_code < 400:
                                raise RuntimeError(f"Unexpected upload HTTP {put_resp.status_code}")
                            put_resp.raise_for_status()

                    task.completed = True
                    task.status = "done"
                    task.overwritten = bool(overwrite_id)
                    task.live_offset = task.size
                    return "ok", ""
                except Exception as exc:
                    if self._is_run_stopped(job, run_token):
                        return _mark_stopped()
                    if maybe_enable_ipv4_fallback(exc):
                        self._log(
                            "warn",
                            "Phát hiện kết nối IPv6 không phản hồi (WinError 10060) — tự động chuyển sang IPv4 ổn định.",
                        )
                    consecutive_errors += 1
                    if consecutive_errors < 5:
                        delay = min(15.0, (1.5 ** consecutive_errors) + random.uniform(0.1, 0.5))
                        if not self._wait_interruptible(job, delay, run_token=run_token):
                            return _mark_stopped()
                        continue
                    err_msg = f"Lỗi tải lên '{task.name}': {format_network_error_vi(exc)}"
                    task.status = "error"
                    task.error_message = err_msg
                    return "error", err_msg

            return "error", f"Lỗi tải lên '{task.name}'"
