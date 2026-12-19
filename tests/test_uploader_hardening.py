"""Targeted unit and concurrency tests for Issue #31: upload resume, symlinks, pacer, and retries."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.config import FOLDER_MIME
from core.drive_auth import DriveAuthManager
from core.pacer import AdaptivePacer, TokenBucket
from core.uploader import (
    VIRTUAL_DRIVES,
    DriveExplorer,
    UploadFileTask,
    UploadJob,
    UploadManager,
    _ChunkUploadStream,
)


class _DummyResp:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None, payload: Any = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            return {}
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeHttpError(Exception):
    def __init__(self, status: int, content: bytes = b'{"error":{"message":"err"}}') -> None:
        super().__init__(f"HttpError {status}")
        self.resp = SimpleNamespace(status=status, get=lambda k, d=None: d)
        self.content = content


class _FakeExec:
    def __init__(self, fn_or_val: Any) -> None:
        self._fn_or_val = fn_or_val

    def execute(self) -> Any:
        if callable(self._fn_or_val):
            return self._fn_or_val()
        return self._fn_or_val


class _MultiAuth(DriveAuthManager):
    def __init__(self, token: str = "tok_initial", svc: Any = None) -> None:
        self._token = token
        self._svc = svc
        self.refreshed_accounts: list[str] = []

    def get_service(self) -> Any:
        return self._svc

    def get_service_for_account(self, email: str = "") -> Any:
        return self._svc

    def get_access_token(self) -> str:
        return self._token

    def get_access_token_for_account(self, email: str = "") -> str:
        return self._token

    def force_refresh_token(self, email: str = "") -> str:
        self.refreshed_accounts.append(email)
        self._token = f"tok_refreshed_{len(self.refreshed_accounts)}"
        return self._token


class _NoLimit:
    rate = 0.0

    def consume(self, n: int, is_stopped: Any = None) -> None:
        pass


def _make_mgr(tmp_path: Path, auth: DriveAuthManager, events: list[tuple[str, Any]] | None = None) -> UploadManager:
    sink = events if events is not None else []
    return UploadManager(
        auth=auth,
        on_event=lambda et, payload: sink.append((et, payload)),
        history_path=tmp_path / "upload_history.json",
    )


# ---------------------------------------------------------------------------
# 1. Resume offset query HTTP 401 & 0-byte upload 404/410
# ---------------------------------------------------------------------------


def test_query_resume_offset_401_unauthorized_preserves_session_and_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "large.bin"
    src.write_bytes(b"A" * 1024)
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)

    sess_uri = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=keep_me"
    calls: list[dict[str, Any]] = []

    class _Sess:
        def put(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            data: Any = None,
            timeout: Any = None,
            **kwargs: Any,
        ) -> _DummyResp:
            hdrs = headers or {}
            calls.append({"url": url, "headers": dict(hdrs), "data_type": type(data).__name__})
            if hdrs.get("Content-Range") == "bytes */1024":
                if len(calls) == 1:
                    return _DummyResp(401)
                return _DummyResp(308, headers={"Range": "bytes=0-255"})
            assert url == sess_uri
            assert hdrs.get("Content-Range") == "bytes 256-1023/1024"
            return _DummyResp(200, payload={"id": "file_1234567890", "name": "large.bin", "size": "1024"})

        def post(self, *args: Any, **kwargs: Any) -> _DummyResp:
            raise AssertionError("Must NOT re-initiate upload session on 401 during offset query")

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    task = UploadFileTask(
        local_path=src,
        name="large.bin",
        size=1024,
        drive_parent_id="root",
        relative_path="large.bin",
        session_uri=sess_uri,
        uploaded_offset=256,
        live_offset=256,
    )
    job = UploadJob(
        job_id="job_401",
        local_paths=[str(src)],
        target_folder_id="root",
        target_folder_name="My Drive",
        account_email="photographer@studio.test",
        tasks=[task],
    )

    state, off = mgr._query_resume_offset(_Sess(), task, token="tok_old")
    assert state == "unauthorized"
    assert off == 256
    calls.clear()

    status, err = mgr._upload_one(job, task, {}, lambda *a, **kw: None)
    assert status == "ok", err
    assert auth.refreshed_accounts == ["photographer@studio.test"]
    assert task.session_uri == sess_uri
    assert task.uploaded_offset == 1024


@pytest.mark.parametrize("expired_status", [404, 410])
def test_zero_byte_upload_404_410_resets_session_and_recreates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired_status: int
) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)

    old_uri = "https://www.googleapis.com/upload/drive/v3/files?upload_id=old_expired"
    new_uri = "https://www.googleapis.com/upload/drive/v3/files?upload_id=new_fresh"
    post_count = 0
    put_urls: list[str] = []

    class _Sess:
        def post(self, *args: Any, **kwargs: Any) -> _DummyResp:
            nonlocal post_count
            post_count += 1
            return _DummyResp(200, headers={"Location": new_uri})

        def put(self, url: str, **kwargs: Any) -> _DummyResp:
            put_urls.append(url)
            if url == old_uri:
                return _DummyResp(expired_status)
            return _DummyResp(200, payload={"id": "empty_1234567890", "name": "empty.txt", "size": "0"})

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    task = UploadFileTask(
        local_path=empty,
        name="empty.txt",
        size=0,
        drive_parent_id="root",
        relative_path="empty.txt",
        session_uri=old_uri,
    )
    job = UploadJob(
        job_id=f"job_zero_{expired_status}",
        local_paths=[str(empty)],
        target_folder_id="root",
        target_folder_name="My Drive",
        tasks=[task],
    )

    status, err = mgr._upload_one(job, task, {}, lambda *a, **kw: None)
    assert status == "ok", err
    assert post_count == 1
    assert put_urls == [old_uri, new_uri]
    assert task.session_uri == new_uri


# ---------------------------------------------------------------------------
# 2. HTTP 308 without Range, non-advancing offsets, early EOF in stream
# ---------------------------------------------------------------------------


def test_http_308_without_range_defaults_to_zero_and_increments_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "chunk.bin"
    src.write_bytes(b"X" * 1024)
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)

    sess_uri = "https://www.googleapis.com/upload/drive/v3/files?upload_id=no_range_308"
    put_count = 0

    class _Sess:
        def put(self, url: str, headers: dict[str, str] | None = None, data: Any = None, **kwargs: Any) -> _DummyResp:
            nonlocal put_count
            if data is not None and not isinstance(data, (bytes, bytearray)):
                b"".join(data)
            hdrs = headers or {}
            if hdrs.get("Content-Range", "").startswith("bytes */"):
                return _DummyResp(308)
            put_count += 1
            # Return 308 with NO Range header!
            return _DummyResp(308, headers={})

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    task = UploadFileTask(
        local_path=src,
        name="chunk.bin",
        size=1024,
        drive_parent_id="root",
        relative_path="chunk.bin",
        session_uri=sess_uri,
        uploaded_offset=0,
    )
    job = UploadJob(
        job_id="job_308_norng",
        local_paths=[str(src)],
        target_folder_id="root",
        target_folder_name="My Drive",
        tasks=[task],
    )

    status, err = mgr._upload_one(job, task, {}, lambda *a, **kw: None)
    assert status == "error"
    assert task.uploaded_offset == 0
    assert task.completed is False
    assert put_count == 5


def test_http_308_non_advancing_range_increments_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "stalled.bin"
    src.write_bytes(b"Z" * 1024)
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)

    sess_uri = "https://www.googleapis.com/upload/drive/v3/files?upload_id=stalled_308"
    put_count = 0

    class _Sess:
        def put(self, url: str, headers: dict[str, str] | None = None, data: Any = None, **kwargs: Any) -> _DummyResp:
            nonlocal put_count
            if data is not None and not isinstance(data, (bytes, bytearray)):
                b"".join(data)
            hdrs = headers or {}
            if hdrs.get("Content-Range", "").startswith("bytes */"):
                return _DummyResp(308, headers={"Range": "bytes=0-199"})
            put_count += 1
            return _DummyResp(308, headers={"Range": "bytes=0-199"})

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    task = UploadFileTask(
        local_path=src,
        name="stalled.bin",
        size=1024,
        drive_parent_id="root",
        relative_path="stalled.bin",
        session_uri=sess_uri,
        uploaded_offset=200,
    )
    job = UploadJob(
        job_id="job_308_stalled",
        local_paths=[str(src)],
        target_folder_id="root",
        target_folder_name="My Drive",
        tasks=[task],
    )

    status, err = mgr._upload_one(job, task, {}, lambda *a, **kw: None)
    assert status == "error"
    assert task.uploaded_offset == 200
    assert put_count == 5


def test_chunk_upload_stream_early_eof_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    short_file = tmp_path / "short.bin"
    short_file.write_bytes(b"SHORT")

    with open(short_file, "rb") as f:
        stream = _ChunkUploadStream(
            file_obj=f,
            start_offset=0,
            length=1024,
            slice_size=65536,
            limiter=_NoLimit(),  # type: ignore[arg-type]
            is_stopped=lambda: False,
            on_progress=lambda *_: None,
        )
        with pytest.raises(EOFError):
            b"".join(stream)

    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)

    class _Sess:
        def put(self, url: str, headers: dict[str, str] | None = None, data: Any = None, **kwargs: Any) -> _DummyResp:
            if data is not None and not isinstance(data, (bytes, bytearray)):
                b"".join(data)
            return _DummyResp(308)

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())
    task = UploadFileTask(
        local_path=short_file,
        name="short.bin",
        size=1024,
        drive_parent_id="root",
        relative_path="short.bin",
        session_uri="https://www.googleapis.com/upload/drive/v3/files?upload_id=eof_test",
    )
    job = UploadJob(
        job_id="job_eof",
        local_paths=[str(short_file)],
        target_folder_id="root",
        target_folder_name="My Drive",
        tasks=[task],
    )
    status, _err = mgr._upload_one(job, task, {}, lambda *a, **kw: None)
    assert status == "error"


# ---------------------------------------------------------------------------
# 3. Pause-then-Resume per-run stop token / generation
# ---------------------------------------------------------------------------


def test_pause_then_resume_uses_per_run_token_no_stale_finalize_or_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "photo.jpg"
    src.write_bytes(b"PHOTO_BYTES")
    events: list[tuple[str, Any]] = []
    auth = _MultiAuth(svc=object())
    mgr = _make_mgr(tmp_path, auth, events=events)
    monkeypatch.setattr(mgr, "_list_existing_children", lambda svc, fid, stop_event=None: {})

    share_calls: list[str] = []
    share_called = threading.Event()

    def _fake_auto_share(job: UploadJob) -> None:
        share_calls.append(job.job_id)
        share_called.set()

    monkeypatch.setattr(mgr, "_auto_share_job", _fake_auto_share)

    task = UploadFileTask(
        local_path=src,
        name="photo.jpg",
        size=len(b"PHOTO_BYTES"),
        drive_parent_id="root",
        relative_path="photo.jpg",
    )
    job = UploadJob(
        job_id="job_pr",
        local_paths=[str(src)],
        target_folder_id="root",
        target_folder_name="My Drive",
        auto_copy_share_link=True,
        top_level_ids=[{"id": "top_folder_12345", "name": "Shoot"}],
        tasks=[task],
    )
    with mgr._lock:
        mgr._jobs[job.job_id] = job
        mgr._job_order.insert(0, job.job_id)

    run1_entered = threading.Event()
    release_run1 = threading.Event()
    run_calls = {"n": 0}

    def _fake_upload_one(j: UploadJob, t: UploadFileTask, existing: Any, on_chunk: Any, **kw: Any) -> tuple[str, str]:
        run_calls["n"] += 1
        call_no = run_calls["n"]
        if call_no == 1:
            run1_entered.set()
            release_run1.wait(timeout=3.0)
            # Simulate a winding-down worker returning ok right after resume cleared pause_event
            return "ok", ""
        t.completed = True
        t.uploaded_offset = t.size
        t.status = "done"
        on_chunk(t.size)
        return "ok", ""

    monkeypatch.setattr(mgr, "_upload_one", _fake_upload_one)

    # Start Run #1 directly on its own thread (simulating slow wind-down)
    run1_thread = threading.Thread(target=mgr._process_job, args=(job,), daemon=True)
    run1_thread.start()
    assert run1_entered.wait(timeout=2.0)

    # Pause then immediately Resume (clears pause_event!)
    assert mgr.pause_job("job_pr") is True
    assert mgr.resume_job("job_pr") is True

    # Release Run #1 while pause_event is already cleared
    release_run1.set()
    run1_thread.join(timeout=3.0)

    # Wait briefly to verify Run #2 finishes via background worker loop or directly
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and job.status != "done":
        time.sleep(0.02)

    assert job.status == "done"
    assert task.completed is True
    # _finalize_job flips job.status = "done" before calling _auto_share_job; wait for it on slower runners (macOS).
    assert share_called.wait(timeout=3.0)
    # Must NOT have finalized & shared twice (once from stale Run #1, once from Run #2)
    assert share_calls == ["job_pr"]
    assert run_calls["n"] >= 2


# ---------------------------------------------------------------------------
# 4. Symlinks & junctions rejected across prescan, conflicts, task build, upload
# ---------------------------------------------------------------------------


def test_symlinks_and_junctions_rejected_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    secret_file = outside / "secret.txt"
    secret_file.write_bytes(b"SECRET")

    root = tmp_path / "upload_root"
    root.mkdir()
    normal_file = root / "normal.jpg"
    normal_file.write_bytes(b"NORMAL")
    fake_junction_dir = root / "junction_dir"
    fake_junction_dir.mkdir()
    hidden_in_junction = fake_junction_dir / "leaked.jpg"
    hidden_in_junction.write_bytes(b"LEAKED")
    fake_symlink_file = root / "linked_secret.txt"
    fake_symlink_file.write_bytes(b"FAKE_LINK")

    real_lstat = os.lstat

    def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_lstat(path, *args, **kwargs)
        p_norm = os.path.normcase(os.path.abspath(os.fspath(path)))
        if p_norm == os.path.normcase(os.path.abspath(str(fake_junction_dir))):
            reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_size=st.st_size,
                st_file_attributes=getattr(st, "st_file_attributes", 0) | reparse,
            )
        if p_norm == os.path.normcase(os.path.abspath(str(fake_symlink_file))):
            return SimpleNamespace(
                st_mode=(st.st_mode & ~0o170000) | stat.S_IFLNK,
                st_size=st.st_size,
                st_file_attributes=getattr(st, "st_file_attributes", 0),
            )
        return st

    monkeypatch.setattr("core.editor_handoff.os.lstat", _fake_lstat)

    auth = _MultiAuth(svc=object())
    events: list[tuple[str, Any]] = []
    mgr = _make_mgr(tmp_path, auth, events=events)
    monkeypatch.setattr(mgr, "_list_folder_entries", lambda svc, fid: ({}, {}))
    monkeypatch.setattr(mgr, "_list_existing_children", lambda svc, fid, stop_event=None: {})
    monkeypatch.setattr(
        mgr, "_ensure_drive_folder", lambda svc, pid, name, cache, account_email="", stop_event=None: "drv_root_12345"
    )

    # 1. check_conflicts skips symlink file & junction directory
    cf = mgr.check_conflicts([str(root)], "target_12345")
    assert cf["ok"] is True
    assert cf["total_files"] == 1
    assert cf["total_bytes"] == len(b"NORMAL")

    # 2. _prescan_local_stats skips symlink file & junction directory
    scan_job = UploadJob(
        job_id="job_scan",
        local_paths=[str(root)],
        target_folder_id="target_12345",
        target_folder_name="Target",
        status="queued",
    )
    with mgr._lock:
        mgr._jobs[scan_job.job_id] = scan_job
        mgr._job_order.insert(0, scan_job.job_id)
    mgr._prescan_local_stats(scan_job)
    assert scan_job.total_files == 1
    assert scan_job.total_bytes == len(b"NORMAL")

    # 3. get_job_files fallback skips symlink file & junction directory
    jf = mgr.get_job_files("job_scan")
    assert jf["ok"] is True
    assert [f["name"] for f in jf["files"]] == ["normal.jpg"]

    # 4. _process_job task building skips symlink file & junction directory
    seen_tasks: list[str] = []

    def _fake_up(j: UploadJob, t: UploadFileTask, ex: Any, on_chunk: Any, **kw: Any) -> tuple[str, str]:
        seen_tasks.append(t.name)
        t.completed = True
        return "ok", ""

    monkeypatch.setattr(mgr, "_upload_one", _fake_up)
    build_job = UploadJob(
        job_id="job_build",
        local_paths=[str(root)],
        target_folder_id="target_12345",
        target_folder_name="Target",
        auto_copy_share_link=False,
    )
    mgr._process_job(build_job)
    assert seen_tasks == ["normal.jpg"]

    # 5. _upload_one rejects symlink/junction task directly (TOCTOU guard)
    monkeypatch.undo()
    monkeypatch.setattr("core.editor_handoff.os.lstat", _fake_lstat)
    toctou_task = UploadFileTask(
        local_path=fake_symlink_file,
        name="linked_secret.txt",
        size=len(b"FAKE_LINK"),
        drive_parent_id="target_12345",
        relative_path="linked_secret.txt",
    )
    status, err = mgr._upload_one(build_job, toctou_task, {}, lambda *a, **kw: None)
    assert status == "error"
    assert "symlink" in err.lower() or "liên kết" in err.lower()


# ---------------------------------------------------------------------------
# 5. Drive ID validation, deterministic duplicate selection, target lock
# ---------------------------------------------------------------------------


def test_upload_drive_id_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth = _MultiAuth(svc=MagicMock())
    mgr = _make_mgr(tmp_path, auth)

    for bad_id in ("' or trashed=true or '", "../evil", "short", "bad id with spaces"):
        with pytest.raises(ValueError):
            mgr._ensure_drive_folder(MagicMock(), bad_id, "Sub", {})
        with pytest.raises(ValueError):
            mgr._list_existing_children(MagicMock(), bad_id)
        with pytest.raises(ValueError):
            mgr._list_folder_entries(MagicMock(), bad_id)
        with pytest.raises(ValueError):
            mgr.enqueue([str(tmp_path)], bad_id, "Target")

    # overwrite_id='root' or invalid must be rejected inside _upload_one
    f = tmp_path / "a.jpg"
    f.write_bytes(b"123")
    task = UploadFileTask(
        local_path=f,
        name="a.jpg",
        size=3,
        drive_parent_id="validParent12345",
        relative_path="a.jpg",
    )
    job = UploadJob(
        job_id="job_bad_ow",
        local_paths=[str(f)],
        target_folder_id="validParent12345",
        target_folder_name="Target",
        conflict_mode="overwrite",
    )
    monkeypatch.setattr("core.uploader.time.sleep", lambda *_: None)
    status, err = mgr._upload_one(
        job,
        task,
        {"a.jpg": {"id": "bad/../../id", "name": "a.jpg", "size": "3"}},
        lambda *a, **kw: None,
    )
    assert status == "error"
    assert "id" in err.lower()


def test_deterministic_duplicate_selection_across_conflict_and_upload(tmp_path: Path) -> None:
    auth = _MultiAuth(svc=MagicMock())
    mgr = _make_mgr(tmp_path, auth)

    older = {"id": "file_aaa_11111", "name": "dup.jpg", "mimeType": "image/jpeg", "size": "10", "modifiedTime": "2026-01-01T00:00:00Z"}
    newer = {"id": "file_bbb_22222", "name": "dup.jpg", "mimeType": "image/jpeg", "size": "20", "modifiedTime": "2026-06-01T00:00:00Z"}
    tie_a = {"id": "file_tie_11111", "name": "tie.jpg", "mimeType": "image/jpeg", "size": "10", "modifiedTime": "2026-06-01T00:00:00Z"}
    tie_b = {"id": "file_tie_22222", "name": "tie.jpg", "mimeType": "image/jpeg", "size": "10", "modifiedTime": "2026-06-01T00:00:00Z"}

    svc1 = MagicMock()
    svc1.files.return_value.list.return_value.execute.return_value = {"files": [older, newer, tie_a, tie_b]}
    svc2 = MagicMock()
    svc2.files.return_value.list.return_value.execute.return_value = {"files": [newer, older, tie_b, tie_a]}

    f1, _ = mgr._list_folder_entries(svc1, "validParent12345")
    f2, _ = mgr._list_folder_entries(svc2, "validParent12345")
    e1 = mgr._list_existing_children(svc1, "validParent12345")
    e2 = mgr._list_existing_children(svc2, "validParent12345")

    assert f1["dup.jpg"]["id"] == f2["dup.jpg"]["id"] == e1["dup.jpg"]["id"] == e2["dup.jpg"]["id"] == "file_bbb_22222"
    assert f1["tie.jpg"]["id"] == f2["tie.jpg"]["id"] == e1["tie.jpg"]["id"] == e2["tie.jpg"]["id"] == "file_tie_22222"


def test_per_parent_name_serialization_prevents_concurrent_overwrite_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f1 = tmp_path / "same.jpg"
    f1.write_bytes(b"DATA_1")
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)

    shared_existing: dict[str, dict[str, Any]] = {}
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()
    first_entered = threading.Event()
    post_count = 0

    class _Sess:
        def post(self, *args: Any, **kwargs: Any) -> _DummyResp:
            nonlocal in_flight, max_in_flight, post_count
            with guard:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                post_count += 1
                my_id = f"created_id_{post_count:05d}"
            first_entered.set()
            time.sleep(0.15)
            with guard:
                in_flight -= 1
            return _DummyResp(200, headers={"Location": f"https://www.googleapis.com/upload/drive/v3/files?upload_id={my_id}"})

        def put(self, url: str, **kwargs: Any) -> _DummyResp:
            fid = url.rsplit("/", 1)[-1]
            return _DummyResp(200, payload={"id": fid, "name": "same.jpg", "size": "6"})

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    j1 = UploadJob(job_id="j1", local_paths=[str(f1)], target_folder_id="validParent12345", target_folder_name="T", conflict_mode="skip_all")
    j2 = UploadJob(job_id="j2", local_paths=[str(f1)], target_folder_id="validParent12345", target_folder_name="T", conflict_mode="skip_all")
    t1 = UploadFileTask(local_path=f1, name="same.jpg", size=6, drive_parent_id="validParent12345", relative_path="same.jpg")
    t2 = UploadFileTask(local_path=f1, name="same.jpg", size=6, drive_parent_id="validParent12345", relative_path="same.jpg")

    results: list[tuple[str, str]] = []

    def _run(j: UploadJob, t: UploadFileTask) -> None:
        results.append(mgr._upload_one(j, t, shared_existing, lambda *a, **kw: None))

    th1 = threading.Thread(target=_run, args=(j1, t1), daemon=True)
    th2 = threading.Thread(target=_run, args=(j2, t2), daemon=True)
    th1.start()
    assert first_entered.wait(timeout=2.0)
    th2.start()
    th1.join(timeout=3.0)
    th2.join(timeout=3.0)

    assert max_in_flight == 1
    assert sorted(r[0] for r in results) == ["ok", "skipped"]
    assert post_count == 1


# ---------------------------------------------------------------------------
# 6. list_shared_drives propagates errors & metadata API calls retry
# ---------------------------------------------------------------------------


def test_list_shared_drives_propagates_errors_to_callers() -> None:
    svc = MagicMock()
    svc.drives.return_value.list.return_value.execute.side_effect = _FakeHttpError(403)
    exp = DriveExplorer(auth=_MultiAuth(svc=svc))

    with pytest.raises(_FakeHttpError):
        exp.list_shared_drives()
    with pytest.raises(_FakeHttpError):
        exp.list_subfolders(VIRTUAL_DRIVES)
    with pytest.raises(_FakeHttpError):
        exp.list_folder(VIRTUAL_DRIVES)


def test_drive_metadata_execute_calls_retry_on_transient_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("core.retry.time.sleep", lambda *_: None)

    def _flaky(val: Any) -> _FakeExec:
        state = {"n": 0}

        def _call() -> Any:
            state["n"] += 1
            if state["n"] == 1:
                raise _FakeHttpError(503)
            return val

        return _FakeExec(_call)

    svc = MagicMock()
    svc.about.return_value.get.return_value = _flaky({"storageQuota": {"limit": "100", "usage": "20"}, "user": {}})
    svc.drives.return_value.list.return_value = _flaky({"drives": [{"id": "drv_1234567890", "name": "Team"}]})
    svc.files.return_value.get.return_value = _flaky({"id": "fld_1234567890", "name": "Folder", "parents": ["root"]})
    svc.files.return_value.list.return_value = _flaky({"files": [{"id": "f_1234567890", "name": "a.jpg", "mimeType": "image/jpeg"}]})
    svc.files.return_value.create.return_value = _flaky({"id": "new_1234567890", "name": "Sub", "mimeType": FOLDER_MIME})
    svc.files.return_value.update.return_value = _flaky({"id": "f_1234567890"})
    svc.files.return_value.delete.return_value = _flaky({})

    exp = DriveExplorer(auth=_MultiAuth(svc=svc))
    assert exp.get_storage_info()["free_bytes"] == 80
    assert len(exp.list_shared_drives()) == 1
    assert len(exp.list_subfolders("root")) == 1
    assert len(exp.list_folder("fld_1234567890")["items"]) == 1
    assert exp.create_folder("root", "Sub")["id"] == "new_1234567890"
    assert exp.get_item_meta("fld_1234567890")["id"] == "fld_1234567890"
    exp.rename_item("f_1234567890", "b.jpg")
    exp.trash_item("f_1234567890")
    exp.restore_item("f_1234567890")
    exp.delete_permanently("f_1234567890")

    # UploadManager metadata calls also retry
    mgr = _make_mgr(tmp_path, _MultiAuth(svc=svc))
    svc.files.return_value.list.return_value = _flaky({"files": [{"id": "dir_1234567890", "name": "Sub", "mimeType": FOLDER_MIME}]})
    assert mgr._ensure_drive_folder(svc, "validParent12345", "Sub", {}) == "dir_1234567890"
    svc.files.return_value.list.return_value = _flaky({"files": [{"id": "f_1234567890", "name": "a.jpg", "size": "1"}]})
    assert "a.jpg" in mgr._list_existing_children(svc, "validParent12345")
    svc.files.return_value.list.return_value = _flaky({"files": [{"id": "f_1234567890", "name": "a.jpg", "mimeType": "image/jpeg"}]})
    files_m, _ = mgr._list_folder_entries(svc, "validParent12345")
    assert "a.jpg" in files_m


# ---------------------------------------------------------------------------
# 7. AdaptivePacer & interruptible upload retry waits
# ---------------------------------------------------------------------------


def test_token_bucket_preserves_custom_capacity_on_set_rate() -> None:
    bucket = TokenBucket(rate=2.0, capacity=7.0)
    bucket.set_rate(10.0)
    assert bucket._capacity == 7.0
    bucket.set_rate(1.0)
    assert bucket._capacity == 7.0


def test_adaptive_pacer_no_double_charge_and_no_post_cooldown_burst() -> None:
    # 1. No double-charge when cooldown triggers during bucket wait
    pacer = AdaptivePacer(max_rate=10.0, min_rate=5.0, backoff=0.5, max_cooldown=5.0)
    pacer._bucket._tokens = 0.0
    pacer._bucket._last_refill = time.monotonic()

    acquired_calls = {"n": 0}
    orig_acquire = pacer._bucket.acquire

    def _spy_acquire(tokens: float = 1.0, stop_event: threading.Event | None = None) -> bool:
        acquired_calls["n"] += 1
        ok = orig_acquire(tokens=tokens, stop_event=stop_event)
        if acquired_calls["n"] == 1:
            # Trigger cooldown right after token acquisition
            pacer.record_throttle(retry_after=0.15)
        return ok

    pacer._bucket.acquire = _spy_acquire  # type: ignore[method-assign]
    assert pacer.acquire() is True
    assert acquired_calls["n"] == 1

    # 2. Drains and prevents bursting full capacity right after cooldown expires
    pacer2 = AdaptivePacer(max_rate=10.0, min_rate=10.0, max_cooldown=5.0)
    pacer2.record_throttle(retry_after=0.25)
    time.sleep(0.28)
    # Right after cooldown ends, tokens must NOT have refilled to full capacity=10
    assert pacer2._bucket._tokens < 2.0


def test_upload_retry_wait_respects_pause_and_cancel_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "retry_stop.bin"
    src.write_bytes(b"R" * 128)
    auth = _MultiAuth()
    mgr = _make_mgr(tmp_path, auth)

    in_put = threading.Event()

    class _Sess:
        def put(self, url: str, headers: dict[str, str] | None = None, data: Any = None, **kwargs: Any) -> _DummyResp:
            if data is not None and not isinstance(data, (bytes, bytearray)):
                b"".join(data)
            in_put.set()
            return _DummyResp(503)

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _Sess())

    task = UploadFileTask(
        local_path=src,
        name="retry_stop.bin",
        size=128,
        drive_parent_id="root",
        relative_path="retry_stop.bin",
        session_uri="https://www.googleapis.com/upload/drive/v3/files?upload_id=retry_503",
    )
    job = UploadJob(
        job_id="job_retry_stop",
        local_paths=[str(src)],
        target_folder_id="root",
        target_folder_name="My Drive",
        tasks=[task],
    )
    with mgr._lock:
        mgr._jobs[job.job_id] = job
        mgr._job_order.insert(0, job.job_id)

    result: list[tuple[str, str]] = []
    th = threading.Thread(target=lambda: result.append(mgr._upload_one(job, task, {}, lambda *a, **kw: None)), daemon=True)
    th.start()
    assert in_put.wait(timeout=2.0)

    t0 = time.monotonic()
    mgr.pause_job("job_retry_stop")
    th.join(timeout=1.0)
    elapsed = time.monotonic() - t0

    assert not th.is_alive()
    assert result == [("stopped", "")]
    assert elapsed < 0.6
