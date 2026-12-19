"""Targeted hardening tests for Issue #30 (download integrity, pinning, limiter, retry)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from core.downloader import (
    BandwidthLimiter,
    DownloadJob,
    DownloadManager,
    FileTask,
)
from core.drive_parser import DriveTarget
from core.retry import RetryPolicy, execute_with_retry


class _StubAuth:
    def __init__(self, active_email: str = "alice@gmail.com") -> None:
        self._active = active_email
        self.tokens_requested: list[str] = []
        self.refreshes_requested: list[str] = []

    def get_active_email(self) -> str:
        return self._active

    def switch_active(self, email: str) -> None:
        self._active = email

    def get_access_token(self) -> str:
        self.tokens_requested.append(f"active:{self._active}")
        return f"tok:{self._active}"

    def get_access_token_for_account(self, email: str) -> str:
        self.tokens_requested.append(email)
        return f"tok:{email}"

    def force_refresh_token(self, email: str = "") -> str:
        self.refreshes_requested.append(email or f"active:{self._active}")
        return f"ref:{email or self._active}"


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks if chunks is not None else []
        self.text = text
        self.closed = False

    def iter_content(self, chunk_size: int = 256 * 1024):
        for chunk in self._chunks:
            yield chunk

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def close(self) -> None:
        self.closed = True


def _make_manager(tmp_path: Path, auth: Any = None) -> tuple[DownloadManager, list[tuple[str, Any]]]:
    events: list[tuple[str, Any]] = []
    mgr = DownloadManager(
        auth=auth or _StubAuth(),
        on_event=lambda et, payload: events.append((et, payload)),
        get_api_key=lambda: "",
        history_path=tmp_path / "history.json",
    )
    mgr._log_path = tmp_path / "app.log"
    return mgr, events


def test_bandwidth_limiter_rate_below_chunk_size_does_not_deadlock() -> None:
    # Rate (2000 B/s) strictly below requested chunk (2500 B) must wait ~0.25s and return instead of deadlocking.
    limiter = BandwidthLimiter(max_bytes_per_sec=2000.0)
    done = threading.Event()
    t = threading.Thread(target=lambda: (limiter.consume(2500, lambda: False), done.set()), daemon=True)
    t.start()
    assert done.wait(timeout=1.5), "BandwidthLimiter.consume deadlocked when nbytes > rate"


def test_public_content_disposition_rename_uses_lock_and_duplicate_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, _events = _make_manager(tmp_path)
    existing = tmp_path / "report.pdf"
    existing.write_bytes(b"ORIGINAL_EXISTING")

    class _NoTokenAuth:
        def get_active_email(self) -> str:
            return ""

        def get_access_token(self) -> None:
            return None

        def get_access_token_for_account(self, email: str) -> None:
            return None

        def force_refresh_token(self, email: str = "") -> None:
            return None

    mgr.auth = _NoTokenAuth()  # type: ignore[assignment]

    def _fake_public_resp(file_id: str, sess: Any, timeout: int = 30):
        return _FakeStreamResponse(
            status_code=200,
            headers={
                "Content-Disposition": 'attachment; filename="report.pdf"',
                "Content-Length": "4",
            },
            chunks=[b"NEW_"],
        )

    monkeypatch.setattr("core.downloader.resolve_public_download_response", _fake_public_resp)

    # 1. rename mode preserves existing file and writes "report (1).pdf"
    job = DownloadJob(
        job_id="pub_rename",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1PubFileId00001",
            item_id="1PubFileId00001",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
        duplicate_mode="rename",
    )
    t1 = FileTask(
        file_id="1PubFileId00001",
        name="file_1PubFileId00001",
        mime_type="application/pdf",
        size=0,
        local_dir=tmp_path,
        local_path=tmp_path / "file_1PubFileId00001",
    )
    t2 = FileTask(
        file_id="1PubFileId00002",
        name="file_1PubFileId00002",
        mime_type="application/pdf",
        size=0,
        local_dir=tmp_path,
        local_path=tmp_path / "file_1PubFileId00002",
    )

    results: list[tuple[bool, str]] = []
    threads = [
        threading.Thread(
            target=lambda tk=tk: results.append(mgr._download_one(job, tk, "", lambda *a, **kw: None))
        )
        for tk in (t1, t2)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)

    assert results == [(True, ""), (True, "")]
    assert existing.read_bytes() == b"ORIGINAL_EXISTING"
    assert {t1.local_path.name, t2.local_path.name} == {"report (1).pdf", "report (2).pdf"}  # type: ignore[union-attr]
    assert (tmp_path / "report (1).pdf").read_bytes() == b"NEW_"
    assert (tmp_path / "report (2).pdf").read_bytes() == b"NEW_"
    assert list(tmp_path.glob("*.part*")) == []

    # 2. skip mode does not overwrite existing file
    job_skip = DownloadJob(
        job_id="pub_skip",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1PubFileId00003",
            item_id="1PubFileId00003",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
        duplicate_mode="skip",
    )
    t3 = FileTask(
        file_id="1PubFileId00003",
        name="file_1PubFileId00003",
        mime_type="application/pdf",
        size=0,
        local_dir=tmp_path,
        local_path=tmp_path / "file_1PubFileId00003",
    )
    ok, err = mgr._download_one(job_skip, t3, "", lambda *a, **kw: None)
    assert ok is True and err == ""
    assert t3.status == "skipped"
    assert existing.read_bytes() == b"ORIGINAL_EXISTING"


def test_pause_then_resume_never_marks_incomplete_run_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, _events = _make_manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def _slow_download(
        job: DownloadJob,
        task: FileTask,
        api_key: str,
        on_chunk: Any,
        stream_count: int = 1,
        run_token: Any = None,
    ):
        entered.set()
        release.wait(timeout=3.0)
        return False, "stopped"

    monkeypatch.setattr(mgr, "_download_one", _slow_download)

    t1 = FileTask(
        file_id="1PauseResumeId01",
        name="big.bin",
        mime_type="application/octet-stream",
        size=100,
        local_dir=tmp_path,
        local_path=tmp_path / "big.bin",
        status="pending",
    )
    job = DownloadJob(
        job_id="pr_job",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1PauseResumeId01",
            item_id="1PauseResumeId01",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
        status="queued",
        total_files=1,
        total_bytes=100,
        tasks=[t1],
    )
    with mgr._lock:
        mgr._jobs["pr_job"] = job
        mgr._job_order.append("pr_job")

    run_thread = threading.Thread(target=mgr._process_job, args=(job,), daemon=True)
    run_thread.start()
    assert entered.wait(timeout=2.0)

    # Pause then immediately Resume while Run #1 is still unwinding
    assert mgr.pause_job("pr_job") is True
    assert mgr.resume_job("pr_job") is True
    # Release Run #1 after pause_event has already been cleared by resume_job()
    release.set()
    run_thread.join(timeout=3.0)

    # Run #1 must NEVER mark this incomplete job as "done" or "error"
    assert job.status != "done"
    assert job.status != "error"


def test_cancel_tolerates_locked_part_and_meta_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, _events = _make_manager(tmp_path)
    out_file = tmp_path / "locked.bin"
    part = tmp_path / "locked.bin.part"
    meta = tmp_path / "locked.bin.part.meta"
    part.write_bytes(b"abc")
    meta.write_text("{}", encoding="utf-8")

    task = FileTask(
        file_id="1LockedFileId001",
        name="locked.bin",
        mime_type="application/octet-stream",
        size=100,
        local_dir=tmp_path,
        local_path=out_file,
        status="paused",
    )
    job = DownloadJob(
        job_id="lock_job",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1LockedFileId001",
            item_id="1LockedFileId001",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
        status="paused",
        tasks=[task],
    )
    job.pause_event.set()
    with mgr._lock:
        mgr._jobs["lock_job"] = job
        mgr._job_order.append("lock_job")

    orig_unlink = Path.unlink

    def _raise_locked(self: Path, missing_ok: bool = False) -> None:
        if self in (part, meta):
            raise PermissionError(32, "The process cannot access the file because it is being used")
        return orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _raise_locked)

    assert mgr.cancel_job("lock_job") is True
    assert job.status == "cancelled"
    assert task.status == "cancelled"


def test_enqueue_and_scan_preview_pin_account_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _StubAuth(active_email="alice@gmail.com")
    mgr, _events = _make_manager(tmp_path, auth=auth)
    seen_job_emails: list[str] = []
    monkeypatch.setattr(mgr, "_process_job", lambda j, retry_only=False: seen_job_emails.append(j.account_email))

    target = DriveTarget(
        original_url="https://drive.google.com/file/d/1PinAccountId001",
        item_id="1PinAccountId001",
        kind_hint="file",
    )
    # Enqueue with empty account_email must pin current active account ("alice@gmail.com")
    added = mgr.enqueue([target], str(tmp_path))
    assert added[0]["account_email"] == "alice@gmail.com"
    # Switch account before worker runs
    auth.switch_active("bob@gmail.com")
    mgr._queue.join()
    assert seen_job_emails == ["alice@gmail.com"]

    # scan_preview accepts explicit account_email and uses that account's token
    captured_scan_emails: list[str] = []

    def _fake_scan_api(job: DownloadJob, service: Any, api_key: str, emit: bool = True):
        captured_scan_emails.append(job.account_email)
        return []

    monkeypatch.setattr(mgr, "_scan_via_api", _fake_scan_api)
    auth.tokens_requested.clear()
    mgr.scan_preview(target, str(tmp_path), account_email="alice@gmail.com")
    assert captured_scan_emails == ["alice@gmail.com"]
    assert "alice@gmail.com" in auth.tokens_requested
    assert "bob@gmail.com" not in auth.tokens_requested


def test_partial_download_failure_reports_error_and_persists_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, _events = _make_manager(tmp_path)

    def _fake_dl(
        job: DownloadJob,
        task: FileTask,
        api_key: str,
        on_chunk: Any,
        stream_count: int = 1,
        run_token: Any = None,
    ):
        if task.file_id == "1PartialFailId02":
            return False, "HTTP 403 denied"
        on_chunk(task.size)
        return True, ""

    monkeypatch.setattr(mgr, "_download_one", _fake_dl)

    t_ok = FileTask(
        file_id="1PartialOkId0001",
        name="ok.jpg",
        mime_type="image/jpeg",
        size=100,
        local_dir=tmp_path,
        local_path=tmp_path / "ok.jpg",
        status="pending",
    )
    t_bad = FileTask(
        file_id="1PartialFailId02",
        name="bad.jpg",
        mime_type="image/jpeg",
        size=100,
        local_dir=tmp_path,
        local_path=tmp_path / "bad.jpg",
        status="pending",
    )
    job = DownloadJob(
        job_id="partial_job",
        target=DriveTarget(
            original_url="https://drive.google.com/drive/folders/1PartialFolder01",
            item_id="1PartialFolder01",
            kind_hint="folder",
        ),
        dest_root=str(tmp_path),
        status="queued",
        title="Shoot",
        total_files=2,
        total_bytes=200,
        tasks=[t_ok, t_bad],
    )
    with mgr._lock:
        mgr._jobs["partial_job"] = job
        mgr._job_order.append("partial_job")

    mgr._process_job(job)

    assert job.status == "error"
    assert job.completed_files == 1
    assert job.failed_files == 1
    d = job.to_dict()
    assert d["percent"] < 100.0
    assert d["can_retry_failed"] is True
    assert "1/2" in d["error_message"]

    # History must persist tasks so failed item survives restart
    hist = json.loads((tmp_path / "history.json").read_text(encoding="utf-8"))
    saved = next(h for h in hist if h["job_id"] == "partial_job")
    assert len(saved["tasks"]) == 2
    assert any(t["file_id"] == "1PartialFailId02" and t["status"] == "error" for t in saved["tasks"])

    mgr2, _ = _make_manager(tmp_path)
    restored = mgr2._jobs["partial_job"]
    assert restored.status == "error"
    assert [t.file_id for t in restored.failed_tasks] == ["1PartialFailId02"]


def test_single_stream_part_meta_identity_content_range_and_zero_size_content_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"0123456789ABCDEF" * 64  # 1024 bytes
    md5_hex = hashlib.md5(payload).hexdigest()
    state = {"mode": "bad_range", "requests": []}

    class _RangeCheckHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            rng = self.headers.get("Range", "")
            state["requests"].append((state["mode"], rng))
            if state["mode"] == "bad_range" and rng:
                # Wrong start offset (bytes 0- instead of requested bytes 256-)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), _RangeCheckHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        mgr, _ = _make_manager(tmp_path)
        monkeypatch.setattr(
            mgr,
            "_build_api_download_request",
            lambda task, token, api_key, acknowledge_abuse=False: (
                f"http://127.0.0.1:{port}/files/{task.file_id}",
                {},
                {},
            ),
        )
        # Speed up retry waits in test
        monkeypatch.setattr("core.downloader.random.uniform", lambda a, b: 0.0)
        monkeypatch.setattr(mgr, "_wait_stoppable", lambda *a, **kw: False)

        # Case A: mismatched file_id in .part.meta must discard stale .part and send NO Range header
        out_a = tmp_path / "a.bin"
        out_a.with_name("a.bin.part").write_bytes(b"X" * 256)
        out_a.with_name("a.bin.part.meta").write_text(
            json.dumps({"file_id": "1WrongFileId0001", "size": len(payload), "md5_checksum": md5_hex}),
            encoding="utf-8",
        )
        job = DownloadJob(
            job_id="meta_j",
            target=DriveTarget(
                original_url="https://drive.google.com/file/d/1RightFileId0001",
                item_id="1RightFileId0001",
                kind_hint="file",
            ),
            dest_root=str(tmp_path),
            verify_md5=True,
        )
        task_a = FileTask(
            file_id="1RightFileId0001",
            name="a.bin",
            mime_type="application/octet-stream",
            size=len(payload),
            local_dir=tmp_path,
            local_path=out_a,
            md5_checksum=md5_hex,
        )
        state["mode"] = "fresh"
        state["requests"].clear()
        ok, err = mgr._download_one(job, task_a, "", lambda *a, **kw: None, stream_count=1)
        assert ok is True, err
        assert state["requests"] == [("fresh", "")]
        assert out_a.read_bytes() == payload
        assert not out_a.with_name("a.bin.part.meta").exists()

        # Case B: matching .part.meta but server returns wrong Content-Range start offset -> never appends
        out_b = tmp_path / "b.bin"
        out_b.with_name("b.bin.part").write_bytes(payload[:256])
        out_b.with_name("b.bin.part.meta").write_text(
            json.dumps({"file_id": "1RightFileId0002", "size": len(payload), "md5_checksum": md5_hex}),
            encoding="utf-8",
        )
        task_b = FileTask(
            file_id="1RightFileId0002",
            name="b.bin",
            mime_type="application/octet-stream",
            size=len(payload),
            local_dir=tmp_path,
            local_path=out_b,
            md5_checksum=md5_hex,
        )
        state["mode"] = "bad_range"
        state["requests"].clear()
        ok, err = mgr._download_one(job, task_b, "", lambda *a, **kw: None, stream_count=1)
        assert ok is True, err
        # First attempt got bad 206 offset -> discarded .part -> second attempt sent NO Range header
        assert state["requests"][0] == ("bad_range", "bytes=256-")
        assert state["requests"][1] == ("bad_range", "")
        assert out_b.read_bytes() == payload
    finally:
        srv.shutdown()
        srv.server_close()

    # Case C: size == 0 validates written bytes against HTTP Content-Length
    mgr2, _ = _make_manager(tmp_path)

    class _FakeSess:
        def get(self, *args: Any, **kwargs: Any):
            return _FakeStreamResponse(
                status_code=200,
                headers={"Content-Length": "100"},
                chunks=[b"short"],
            )

    monkeypatch.setattr(mgr2, "_get_http_session", lambda: _FakeSess())
    monkeypatch.setattr(mgr2, "_wait_stoppable", lambda *a, **kw: False)
    job_z = DownloadJob(
        job_id="zero_j",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1ZeroSizeFile001",
            item_id="1ZeroSizeFile001",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
    )
    task_z = FileTask(
        file_id="1ZeroSizeFile001",
        name="zero.bin",
        mime_type="application/octet-stream",
        size=0,
        local_dir=tmp_path,
        local_path=tmp_path / "zero.bin",
    )
    ok, err = mgr2._download_one(job_z, task_z, "", lambda *a, **kw: None, stream_count=1)
    assert ok is False
    assert "Content-Length" in err
    assert not (tmp_path / "zero.bin").exists()


def test_drive_id_validation_and_leaving_auto_resets_limiter(tmp_path: Path) -> None:
    mgr, _ = _make_manager(tmp_path)
    task_bad = FileTask(
        file_id="bad'id;drop",
        name="x.bin",
        mime_type="application/octet-stream",
        size=10,
        local_dir=tmp_path,
        local_path=tmp_path / "x.bin",
    )
    with pytest.raises(ValueError, match="Drive"):
        mgr._build_api_download_request(task_bad, "tok", "")

    job_bad = DownloadJob(
        job_id="bad_scan",
        target=DriveTarget(
            original_url="https://drive.google.com/drive/folders/invalid!id",
            item_id="invalid!id",
            kind_hint="folder",
        ),
        dest_root=str(tmp_path),
    )
    with pytest.raises(ValueError, match="Drive"):
        mgr._scan_via_api(job_bad, None, "")

    # Leaving "auto" speed mode resets shared limiter to user's cap (e.g. 2.5 MB/s)
    mgr.set_speed_limit_mbps(2.5)
    mgr.limiter.set_limit_mbps(99.0)
    mgr._auto_limiter_active = True
    mgr.set_tuning(6, 20, speed_mode="max")
    assert mgr.limiter.rate == pytest.approx(2.5 * 1024 * 1024)


def test_retry_backoff_raises_interrupted_error_with_custom_sleep_fn() -> None:
    stop = threading.Event()
    calls = 0

    def _always_transient() -> str:
        nonlocal calls
        calls += 1
        raise TimeoutError("transient network blip")

    def _cancel_during_sleep(delay: float) -> None:
        stop.set()

    with pytest.raises(InterruptedError):
        execute_with_retry(
            _always_transient,
            policy=RetryPolicy(max_attempts=5, base_delay=0.1, max_delay=1.0, jitter=False),
            stop_event=stop,
            sleep_fn=_cancel_during_sleep,
        )
    assert calls == 1

    # Also without custom sleep_fn (uses stop_event.wait)
    stop2 = threading.Event()
    timer = threading.Timer(0.05, stop2.set)
    timer.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(InterruptedError):
            execute_with_retry(
                lambda: (_ for _ in ()).throw(TimeoutError("blip")),
                policy=RetryPolicy(max_attempts=5, base_delay=5.0, max_delay=5.0, jitter=False),
                stop_event=stop2,
            )
        assert time.monotonic() - t0 < 1.0
    finally:
        timer.cancel()


def test_downloader_retry_wait_aborts_promptly_on_pause_or_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, _ = _make_manager(tmp_path)

    class _FailSess:
        def get(self, *args: Any, **kwargs: Any):
            return _FakeStreamResponse(status_code=503)

    monkeypatch.setattr(mgr, "_get_http_session", lambda: _FailSess())
    job = DownloadJob(
        job_id="wait_j",
        target=DriveTarget(
            original_url="https://drive.google.com/file/d/1WaitCancelId001",
            item_id="1WaitCancelId001",
            kind_hint="file",
        ),
        dest_root=str(tmp_path),
    )
    task = FileTask(
        file_id="1WaitCancelId001",
        name="wait.bin",
        mime_type="application/octet-stream",
        size=100,
        local_dir=tmp_path,
        local_path=tmp_path / "wait.bin",
    )
    timer = threading.Timer(0.1, job.pause_event.set)
    timer.start()
    try:
        t0 = time.monotonic()
        ok, _err = mgr._download_one(job, task, "", lambda *a, **kw: None, stream_count=1)
        elapsed = time.monotonic() - t0
    finally:
        timer.cancel()

    assert ok is False
    # Without cancellable wait, attempt 1 sleeps ~1.6-2.1s even after pause_event is set at 0.1s
    assert elapsed < 0.8
