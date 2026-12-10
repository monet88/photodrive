"""Unit tests for Drive Downloader v2 core logic."""

import hashlib
from pathlib import Path

from core.config import sanitize_filename
from core.downloader import BandwidthLimiter, compute_file_md5, resolve_unique_path
from core.drive_parser import parse_links, parse_single_link


def test_parse_folder_links():
    t1 = parse_single_link("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz?usp=sharing")
    assert t1 is not None
    assert t1.item_id == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    assert t1.kind_hint == "folder"

    t2 = parse_single_link("https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz")
    assert t2 is not None
    assert t2.kind_hint == "folder"


def test_parse_file_and_docs_links():
    f1 = parse_single_link("https://drive.google.com/file/d/1XyZ9876543210AbCdEf/view?usp=drive_link")
    assert f1 is not None
    assert f1.item_id == "1XyZ9876543210AbCdEf"
    assert f1.kind_hint == "file"

    f2 = parse_single_link("https://docs.google.com/spreadsheets/d/1SheetId1234567890/edit")
    assert f2 is not None
    assert f2.item_id == "1SheetId1234567890"
    assert f2.kind_hint == "file"


def test_parse_multiple_links_deduplicates():
    text = """
    https://drive.google.com/drive/folders/1FolderAAAA11111111
    https://drive.google.com/file/d/1FileBBBB22222222/view
    https://drive.google.com/drive/folders/1FolderAAAA11111111
    """
    items = parse_links(text)
    assert len(items) == 2
    assert items[0].item_id == "1FolderAAAA11111111"
    assert items[1].item_id == "1FileBBBB22222222"


def test_sanitize_filename_cross_platform():
    assert sanitize_filename('photo: "test"/1?.jpg') == "photo_ _test__1_.jpg"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("   ...") == "untitled"


def test_resolve_unique_path_handles_duplicates(tmp_path: Path):
    used = {}
    p1, r1 = resolve_unique_path(tmp_path, "image.png", used, "rename")
    p2, r2 = resolve_unique_path(tmp_path, "image.png", used, "rename")
    p3, r3 = resolve_unique_path(tmp_path, "Image.png", used, "rename")

    assert p1 == tmp_path / "image.png" and not r1
    assert p2 == tmp_path / "image (1).png" and r2
    assert p3 == tmp_path / "Image (2).png" and r3


def test_compute_file_md5(tmp_path: Path):
    f = tmp_path / "sample.bin"
    payload = b"hello drive downloader v2"
    f.write_bytes(payload)
    assert compute_file_md5(f) == hashlib.md5(payload).hexdigest()


def test_bandwidth_limiter_unlimited_returns_immediately():
    limiter = BandwidthLimiter(0)
    limiter.consume(10_000_000, lambda: False)


def test_ui_state_defaults_present():
    from core.config import load_settings

    s = load_settings()
    for key in (
        "window_width",
        "window_height",
        "active_tab",
        "exp_view_mode",
        "exp_sort_by",
        "exp_sort_dir",
        "logs_expanded",
    ):
        assert key in s


def test_log_trim_keeps_recent_lines(tmp_path: Path):
    from core.downloader import DownloadManager
    from core.drive_auth import DriveAuthManager

    mgr = DownloadManager(auth=DriveAuthManager(), on_event=lambda *_: None, get_api_key=lambda: "")
    mgr._log_path = tmp_path / "app.log"
    mgr._log_path.write_text("\n".join(f"line-{i}" for i in range(1500)) + "\n", encoding="utf-8")
    mgr._trim_log_file(max_lines=1000)
    lines = mgr._log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1000
    assert lines[0] == "line-500"
    assert lines[-1] == "line-1499"


def test_updater_semver_comparison():
    from core.updater import is_newer_version

    assert is_newer_version("v2.4.0", "2.3.0") is True
    assert is_newer_version("v2.4.1", "2.4.0") is True
    assert is_newer_version("v2.4.2", "2.4.1") is True
    assert is_newer_version("v2.4.0", "2.4.0") is False
    assert is_newer_version("v2.3.9", "2.4.0") is False


def test_format_duration_vi_and_eta_estimation():
    from core.config import estimate_eta_seconds, format_duration_vi

    assert format_duration_vi(0) == "0s"
    assert format_duration_vi(45.2) == "45s"
    assert format_duration_vi(1396.4) == "23p 16s"
    assert format_duration_vi(3780) == "1g 03p"
    assert format_duration_vi(90000) == "1 ngày 1g"

    # Remaining 20 MB at 5 MB/s (EMA & session avg aligned) -> 4s
    eta = estimate_eta_seconds(20 * 1024 * 1024, 5 * 1024 * 1024, 50 * 1024 * 1024, 10.0)
    assert abs(eta - 4.0) < 0.01

    # Remaining 0 -> 0s
    assert estimate_eta_seconds(0, 5 * 1024 * 1024, 10 * 1024 * 1024, 5.0) == 0.0
    # Zero speed -> 0s
    assert estimate_eta_seconds(10_000, 0.0, 0, 0.0) == 0.0


def test_upload_prescan_local_stats(tmp_path: Path):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadJob, UploadManager

    sub = tmp_path / "album"
    sub.mkdir()
    (sub / "a.nef").write_bytes(b"x" * 1200)
    (sub / "b.nef").write_bytes(b"y" * 800)

    mgr = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None)
    job = UploadJob(
        job_id="t1",
        local_paths=[str(sub)],
        target_folder_id="root",
        target_folder_name="My Drive",
        status="queued",
    )
    mgr._prescan_local_stats(job)
    assert job.total_files == 2
    assert job.total_bytes == 2000


def test_upload_adaptive_chunk_size_and_range_parser():
    from core.uploader import UploadManager

    # All targets must be exact multiples of 256 KiB per Google Drive API spec
    for sz in (
        UploadManager.MIN_CHUNK_SIZE,
        UploadManager.DEFAULT_CHUNK_SIZE,
        UploadManager.TURBO_CHUNK_SIZE,
    ):
        assert sz % (256 * 1024) == 0

    assert UploadManager.choose_chunk_size(0.0, 100 * 1024 * 1024) == 32 * 1024 * 1024
    assert UploadManager.choose_chunk_size(6.6 * 1024 * 1024, 100 * 1024 * 1024) == 32 * 1024 * 1024
    assert UploadManager.choose_chunk_size(500 * 1024, 100 * 1024 * 1024) == 8 * 1024 * 1024
    assert UploadManager.choose_chunk_size(20 * 1024 * 1024, 100 * 1024 * 1024) == 64 * 1024 * 1024
    # Capped at remaining bytes for final chunk / small files
    assert UploadManager.choose_chunk_size(6.6 * 1024 * 1024, 30 * 1024 * 1024) == 30 * 1024 * 1024
    assert UploadManager._parse_range_next_offset("bytes=0-33554431") == 33554432
    assert UploadManager._parse_range_next_offset(None) is None


def test_streaming_upload_resumes_and_preserves_exact_bytes(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import re
    import threading
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    # Create a 1.5 MiB test file with deterministic pseudo-random bytes
    payload = bytes((i * 31 + 7) % 256 for i in range(1536 * 1024))
    src_file = tmp_path / "big_sample.bin"
    src_file.write_bytes(payload)

    received = bytearray()
    state = {"fail_once": True, "saw_chunked_encoding": False, "offset_queries": 0}

    class MockDriveHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_PUT(self):
            if "transfer-encoding" in {k.lower() for k in self.headers.keys()}:
                state["saw_chunked_encoding"] = True
            cr = self.headers.get("Content-Range", "")
            cl = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(cl) if cl > 0 else b""

            if cr.startswith("bytes */"):
                state["offset_queries"] += 1
                self.send_response(308)
                if len(received) > 0:
                    self.send_header("Range", f"bytes=0-{len(received) - 1}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            m = re.match(r"bytes (\d+)-(\d+)/(\d+)", cr)
            assert m, f"Invalid Content-Range: {cr}"
            start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
            assert len(body) == end - start + 1

            # Inject a transient 503 error on the second chunk to test rollback + bytes */total sync
            if start > 0 and state["fail_once"]:
                state["fail_once"] = False
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            assert start == len(received), f"Expected offset {len(received)}, got {start}"
            received.extend(body)
            if len(received) >= total:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            else:
                self.send_response(308)
                self.send_header("Range", f"bytes=0-{len(received) - 1}")
                self.send_header("Content-Length", "0")
                self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), MockDriveHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        class DummyAuth:
            def get_access_token(self):
                return "fake-token"

            def force_refresh_token(self):
                return "fake-token"

        mgr = UploadManager(auth=DummyAuth(), on_event=lambda *_: None)
        # Use 512 KiB chunks with 256 KiB streaming slices for a fast 3-chunk test
        monkeypatch.setattr(mgr, "DEFAULT_CHUNK_SIZE", 512 * 1024)
        monkeypatch.setattr(mgr, "STREAM_SLICE_SIZE", 256 * 1024)

        job = UploadJob(
            job_id="u1",
            local_paths=[str(src_file)],
            target_folder_id="root",
            target_folder_name="My Drive",
            total_files=1,
            total_bytes=len(payload),
            status="uploading",
        )
        task = UploadFileTask(
            local_path=src_file,
            name=src_file.name,
            size=len(payload),
            drive_parent_id="root",
            relative_path=src_file.name,
            session_uri=f"http://127.0.0.1:{port}/upload/session1",
        )

        progress_calls = []

        def on_chunk(nbytes: int, counted_for_speed: bool = True) -> None:
            job.uploaded_bytes = max(0, job.uploaded_bytes + nbytes)
            progress_calls.append((nbytes, counted_for_speed))

        status, err = mgr._upload_one(job, task, {}, on_chunk)
        assert status == "ok", f"Unexpected status={status}, err={err}"
        assert bytes(received) == payload
        assert job.uploaded_bytes == len(payload)
        assert task.uploaded_offset == len(payload)
        assert task.completed is True
        assert state["saw_chunked_encoding"] is False
        assert state["offset_queries"] >= 1
        # Verify streaming reported multiple 256 KiB slices per chunk
        assert sum(1 for n, spd in progress_calls if spd and n == 256 * 1024) >= 6
    finally:
        server.shutdown()
        server.server_close()


def test_download_choose_stream_count():
    from core.downloader import DownloadManager

    # Small file (< 32 MiB) -> 1 stream
    assert DownloadManager.choose_stream_count(10 * 1024 * 1024, 6, 1) == 1
    # Single huge 34 GiB file -> scales with workers up to 8 streams
    assert DownloadManager.choose_stream_count(34 * 1024**3, 6, 1) == 6
    assert DownloadManager.choose_stream_count(34 * 1024**3, 12, 1) == 8
    # 2 large files -> 4 streams each
    assert DownloadManager.choose_stream_count(5 * 1024**3, 6, 2) == 4
    # 500 x 30 MiB RAW photos -> 1 stream per file (already parallel across files)
    assert DownloadManager.choose_stream_count(30 * 1024**2, 6, 500) == 1
    # Giant 500 MiB video inside a large folder -> 3 streams
    assert DownloadManager.choose_stream_count(500 * 1024**2, 6, 500) == 3


def test_multistream_download_with_retry_and_exact_md5(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import re
    import threading
    from core.downloader import DownloadJob, DownloadManager, FileTask
    from core.drive_parser import DriveTarget

    payload = bytes((i * 17 + 13) % 256 for i in range(1024 * 1024))  # 1 MiB
    expected_md5 = hashlib.md5(payload).hexdigest()
    state = {"lock": threading.Lock(), "range_hits": 0, "fail_once": True}

    class MockRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            rng = self.headers.get("Range", "")
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            assert m, f"Expected Range header, got: {rng}"
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(payload) - 1

            with state["lock"]:
                state["range_hits"] += 1
                should_fail = state["fail_once"] and start > 0
                if should_fail:
                    state["fail_once"] = False

            if should_fail:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockRangeHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        class DummyAuth:
            def get_access_token(self):
                return "fake-token"

            def force_refresh_token(self):
                return "fake-token"

        mgr = DownloadManager(auth=DummyAuth(), on_event=lambda *_: None, get_api_key=lambda: "")
        monkeypatch.setattr(mgr, "MULTISTREAM_MIN_SIZE", 512 * 1024)
        monkeypatch.setattr(
            mgr,
            "_build_api_download_request",
            lambda task, token, api_key, acknowledge_abuse=False: (
                f"http://127.0.0.1:{port}/files/{task.file_id}",
                {"Authorization": f"Bearer {token}"},
                {},
            ),
        )

        out_file = tmp_path / "archive.rar"
        job = DownloadJob(
            job_id="d1",
            target=DriveTarget(original_url="https://drive.google.com/file/d/abc/view", item_id="abc", kind_hint="file"),
            dest_root=str(tmp_path),
            total_files=1,
            total_bytes=len(payload),
            verify_md5=True,
        )
        task = FileTask(
            file_id="abc",
            name="archive.rar",
            mime_type="application/octet-stream",
            size=len(payload),
            local_dir=tmp_path,
            local_path=out_file,
            md5_checksum=expected_md5,
        )

        def on_chunk(nbytes: int, counted_for_speed: bool = True) -> None:
            job.downloaded_bytes = max(0, job.downloaded_bytes + nbytes)

        ok, err = mgr._download_one(job, task, "", on_chunk, stream_count=4)
        assert ok is True, f"Download failed: {err}"
        assert out_file.exists()
        assert out_file.read_bytes() == payload
        assert job.downloaded_bytes == len(payload)
        assert state["range_hits"] >= 5  # 4 streams + 1 retried 503 stream
        assert not out_file.with_name(out_file.name + ".part").exists()
        assert not out_file.with_name(out_file.name + ".part.meta").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_single_stream_keeps_part_on_early_disconnect_and_resumes(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import re
    import threading
    from core.downloader import DownloadJob, DownloadManager, FileTask
    from core.drive_parser import DriveTarget

    payload = bytes((i * 29 + 3) % 256 for i in range(512 * 1024))
    expected_md5 = hashlib.md5(payload).hexdigest()
    half = len(payload) // 2
    state = {"calls": 0, "resumed_from": None}

    class CutMidwayHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            state["calls"] += 1
            rng = self.headers.get("Range", "")
            if state["calls"] == 1:
                # Deliberately send only half of payload and close early
                self.send_response(200)
                self.send_header("Content-Length", str(half))
                self.end_headers()
                self.wfile.write(payload[:half])
                return

            m = re.match(r"bytes=(\d+)-", rng)
            assert m, f"Expected resume Range header, got: {rng}"
            start = int(m.group(1))
            state["resumed_from"] = start
            rest = payload[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(rest)))
            self.end_headers()
            self.wfile.write(rest)

    server = HTTPServer(("127.0.0.1", 0), CutMidwayHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        class DummyAuth:
            def get_access_token(self):
                return "fake-token"

            def force_refresh_token(self):
                return "fake-token"

        mgr = DownloadManager(auth=DummyAuth(), on_event=lambda *_: None, get_api_key=lambda: "")
        monkeypatch.setattr(
            mgr,
            "_build_api_download_request",
            lambda task, token, api_key, acknowledge_abuse=False: (
                f"http://127.0.0.1:{port}/files/{task.file_id}",
                {"Authorization": f"Bearer {token}"},
                {},
            ),
        )

        out_file = tmp_path / "photo.nef"
        job = DownloadJob(
            job_id="d2",
            target=DriveTarget(original_url="https://drive.google.com/file/d/xyz/view", item_id="xyz", kind_hint="file"),
            dest_root=str(tmp_path),
            total_files=1,
            total_bytes=len(payload),
            verify_md5=True,
        )
        task = FileTask(
            file_id="xyz",
            name="photo.nef",
            mime_type="application/octet-stream",
            size=len(payload),
            local_dir=tmp_path,
            local_path=out_file,
            md5_checksum=expected_md5,
        )

        def on_chunk(nbytes: int, counted_for_speed: bool = True) -> None:
            job.downloaded_bytes = max(0, job.downloaded_bytes + nbytes)

        ok, err = mgr._download_one(job, task, "", on_chunk, stream_count=1)
        assert ok is True, f"Resume download failed: {err}"
        assert state["resumed_from"] == half
        assert out_file.read_bytes() == payload
        assert job.downloaded_bytes == len(payload)
    finally:
        server.shutdown()
        server.server_close()


def test_network_error_formatting_and_scan_error_retry(tmp_path: Path):
    from core.config import format_network_error_vi, load_settings
    from core.downloader import DownloadJob, DownloadManager
    from core.drive_auth import DriveAuthManager
    from core.drive_parser import DriveTarget

    msg_10060 = format_network_error_vi(TimeoutError("[WinError 10060] A connection attempt failed"))
    assert "WinError 10060" in msg_10060 and "Thử lại" in msg_10060

    s = load_settings()
    assert isinstance(s["exp_last_stack"], list) and s["exp_last_stack"][0]["id"] == "root"
    assert "exp_last_account" in s

    mgr = DownloadManager(auth=DriveAuthManager(), on_event=lambda *_: None, get_api_key=lambda: "")
    mgr._history_path = tmp_path / "history.json"
    mgr._log_path = tmp_path / "app.log"
    dispatched = []
    mgr._process_job = lambda j, retry_only=False: dispatched.append((j.job_id, retry_only))

    job = DownloadJob(
        job_id="err1",
        target=DriveTarget(original_url="https://drive.google.com/drive/folders/abc123", item_id="abc123", kind_hint="folder"),
        dest_root=str(tmp_path),
        status="error",
        error_message=msg_10060,
    )
    assert job.to_dict()["can_retry_failed"] is True
    mgr._jobs["err1"] = job
    mgr._job_order.append("err1")
    assert mgr.retry_failed("err1") is True
    mgr._queue.join()
    assert job.error_message == ""
    assert dispatched == [("err1", False)]


def test_updater_prefers_windows_setup_and_builds_silent_cmd(tmp_path: Path, monkeypatch):
    import platform as plat
    from core.autostart import build_autostart_command
    from core.updater import build_installer_command, download_installer, pick_download_url

    monkeypatch.setattr(plat, "system", lambda: "Windows")
    assets = [
        {"name": "DriveFlow.exe", "browser_download_url": "https://example.com/DriveFlow.exe"},
        {"name": "DriveFlow-Setup.exe", "browser_download_url": "https://example.com/DriveFlow-Setup.exe"},
        {"name": "DriveFlow-macOS-arm64.dmg", "browser_download_url": "https://example.com/mac.dmg"},
    ]
    assert pick_download_url(assets) == "https://example.com/DriveFlow-Setup.exe"

    # Fallback to portable exe when older release has no Setup
    assert pick_download_url([assets[0]]) == "https://example.com/DriveFlow.exe"

    cmd_on = build_installer_command(tmp_path / "DriveFlow-Setup.exe", autostart_enabled=True)
    assert "/SILENT" in cmd_on
    assert "/CLOSEAPPLICATIONS" in cmd_on
    assert "/MERGETASKS=desktopicon,autostart" in cmd_on

    cmd_off = build_installer_command(tmp_path / "DriveFlow-Setup.exe", autostart_enabled=False)
    assert "/MERGETASKS=desktopicon,!autostart" in cmd_off

    assert "--minimized" in build_autostart_command()

    # Verify download_installer validates PE MZ header and Content-Length against a local server
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    fake_pe = b"MZ" + b"\x90" * 4094
    class SetupHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(fake_pe)))
            self.end_headers()
            self.wfile.write(fake_pe)

    srv = HTTPServer(("127.0.0.1", 0), SetupHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        prog_events = []
        dl_path = download_installer(
            f"http://127.0.0.1:{port}/DriveFlow-Setup.exe",
            version="2.5.0-test",
            on_progress=lambda d, tot: prog_events.append((d, tot)),
        )
        assert dl_path.exists()
        assert dl_path.read_bytes() == fake_pe
        assert prog_events[-1] == (len(fake_pe), len(fake_pe))
        dl_path.unlink(missing_ok=True)
    finally:
        srv.shutdown()
        srv.server_close()

    # Verify multi-stream HTTP Range download path for >2 MiB PE installer
    from http.server import ThreadingHTTPServer
    import re as _re

    big_pe = b"MZ" + bytes((i * 19 + 5) % 256 for i in range(2_500_000))
    ms_state = {"range_calls": 0}

    class RangeSetupHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_HEAD(self):
            if self.path == "/missing":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(big_pe)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            if self.path == "/missing":
                self.send_response(404)
                self.end_headers()
                return
            rng = self.headers.get("Range", "")
            m = _re.match(r"bytes=(\d+)-(\d*)", rng)
            if not m:
                self.send_response(200)
                self.send_header("Content-Length", str(len(big_pe)))
                self.end_headers()
                self.wfile.write(big_pe)
                return
            ms_state["range_calls"] += 1
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(big_pe) - 1
            body = big_pe[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(big_pe)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), RangeSetupHandler)
    port2 = srv2.server_address[1]
    t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    t2.start()
    try:
        dl2 = download_installer(
            f"http://127.0.0.1:{port2}/DriveFlow-Setup.exe",
            version="2.6.1-ms",
            streams=6,
        )
        assert ms_state["range_calls"] == 6
        assert dl2.read_bytes() == big_pe
        dl2.unlink(missing_ok=True)

        # Verify R2 404 cleanly falls back to fallback_url in <1s
        dl_fb = download_installer(
            f"http://127.0.0.1:{port2}/missing",
            version="2.6.2-fb",
            fallback_url=f"http://127.0.0.1:{port2}/DriveFlow-Setup.exe",
            streams=4,
        )
        assert dl_fb.read_bytes() == big_pe
        dl_fb.unlink(missing_ok=True)
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_upload_history_persistence_and_resume_across_restart(tmp_path: Path):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    hist_file = tmp_path / "upload_history.json"
    sample_file = tmp_path / "RAW_28_11.rar"
    sample_file.write_bytes(b"A" * 2048)

    mgr1 = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=hist_file)
    job = UploadJob(
        job_id="up_persist_1",
        local_paths=[str(sample_file)],
        target_folder_id="root",
        target_folder_name="My Drive",
        status="uploading",
        title="RAW_28_11.rar",
        total_files=2,
        completed_files=1,
        total_bytes=4096,
        uploaded_bytes=3072,
        elapsed_sec=120.5,
        tasks=[
            UploadFileTask(
                local_path=tmp_path / "done.jpg",
                name="done.jpg",
                size=2048,
                drive_parent_id="root",
                relative_path="done.jpg",
                uploaded_offset=2048,
                completed=True,
            ),
            UploadFileTask(
                local_path=sample_file,
                name="RAW_28_11.rar",
                size=2048,
                drive_parent_id="root",
                relative_path="RAW_28_11.rar",
                session_uri="https://upload.example.com/resumable/abc123",
                uploaded_offset=1024,
                completed=False,
            ),
        ],
    )
    with mgr1._lock:
        mgr1._jobs[job.job_id] = job
        mgr1._job_order.append(job.job_id)
    mgr1.flush_history()
    assert hist_file.exists()

    # Simulate fresh app restart loading saved upload_history.json
    mgr2 = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=hist_file)
    restored = mgr2._jobs.get("up_persist_1")
    assert restored is not None
    # Active upload from previous session must safely start as paused so user controls resume
    assert restored.status == "paused"
    assert restored.pause_event.is_set()
    assert len(restored.tasks) == 2
    assert restored.tasks[0].completed is True
    assert restored.tasks[1].session_uri == "https://upload.example.com/resumable/abc123"
    assert restored.tasks[1].uploaded_offset == 1024
    assert restored.elapsed_sec == 120.5


def test_storage_cleaner_analyzes_duplicates_folders_and_categories():
    from core.cleaner import analyze_drive_items
    from core.config import FOLDER_MIME

    raw_items = [
        {"id": "fld_2026", "name": "2026", "mimeType": FOLDER_MIME, "parents": ["root_id"]},
        {"id": "fld_a", "name": "Wedding A", "mimeType": FOLDER_MIME, "parents": ["fld_2026"]},
        {"id": "fld_b", "name": "Backup B", "mimeType": FOLDER_MIME, "parents": ["root_id"]},
        {
            "id": "f1",
            "name": "DIP_0001.NEF",
            "mimeType": "image/x-nikon-nef",
            "size": "30000000",
            "md5Checksum": "deadbeef1111",
            "parents": ["fld_a"],
            "modifiedTime": "2026-11-28T10:00:00Z",
        },
        {
            "id": "f2",
            "name": "DIP_0001_copy.NEF",
            "mimeType": "image/x-nikon-nef",
            "size": "30000000",
            "md5Checksum": "deadbeef1111",
            "parents": ["fld_b"],
            "modifiedTime": "2026-11-29T12:00:00Z",
        },
        {
            "id": "f3",
            "name": "Highlight.mp4",
            "mimeType": "video/mp4",
            "size": "500000000",
            "md5Checksum": "cafebabe2222",
            "parents": ["fld_a"],
            "modifiedTime": "2026-11-29T15:00:00Z",
        },
    ]
    quota = {
        "limit": "2199023255552",
        "usage": "565000000",
        "usageInDrive": "560000000",
        "usageInDriveTrash": "5000000",
    }

    res = analyze_drive_items(raw_items, quota_info=quota, root_id="root_id")
    s = res["summary"]
    assert s["total_files"] == 3
    assert s["total_folders"] == 3
    assert s["duplicate_groups_count"] == 1
    assert s["duplicate_extra_files"] == 1
    assert s["reclaimable_bytes"] == 30000000
    assert s["trash_bytes"] == 5000000

    # Verify oldest copy is kept by default and paths resolved cleanly
    dup = res["duplicate_groups"][0]
    assert dup["keep_id"] == "f1"
    assert dup["items"][0]["folder_path"] == "My Drive / 2026 / Wedding A"
    assert dup["items"][1]["folder_path"] == "My Drive / Backup B"

    # Top file should be Highlight.mp4, top folder should be 2026 (recursive sum of Wedding A)
    assert res["top_files"][0]["id"] == "f3"
    assert res["top_folders"][0]["id"] == "fld_2026"
    assert res["top_folders"][0]["bytes"] == 530000000
    assert res["top_folders"][0]["file_count"] == 2

    # Category totals check
    cats = {c["key"]: c for c in res["categories"]}
    assert cats["images"]["count"] == 2 and cats["images"]["bytes"] == 60000000
    assert cats["videos"]["count"] == 1 and cats["videos"]["bytes"] == 500000000


def test_probe_candidate_sources_and_auto_switch_on_stall():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import re as _re
    import threading
    import time

    from core.updater import _probe_candidate_sources, download_installer

    big_pe = b"MZ" + bytes((i * 11 + 3) % 256 for i in range(2_400_000))
    calls = {"stalled_get": 0, "fast_get": 0}

    class MirrorHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_HEAD(self):
            if self.path == "/missing":
                self.send_response(404)
                self.end_headers()
                return
            if self.path == "/slow_head" or self.path == "/fast.exe":
                time.sleep(0.12)
            self.send_response(200)
            self.send_header("Content-Length", str(len(big_pe)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range", "")
            m = _re.match(r"bytes=(\d+)-(\d*)", rng)
            start = int(m.group(1)) if m else 0
            end = int(m.group(2)) if (m and m.group(2)) else len(big_pe) - 1
            body = big_pe[start : end + 1]

            if self.path == "/stalled.exe":
                calls["stalled_get"] += 1
                self.send_response(206 if m else 200)
                if m:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(big_pe)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    # Send partial bytes then freeze connection to simulate hung CDN stream
                    self.wfile.write(body[: min(4096, len(body))])
                    self.wfile.flush()
                    time.sleep(4.0)
                except Exception:
                    pass
                return

            if self.path == "/fast.exe":
                calls["fast_get"] += 1
                self.send_response(206 if m else 200)
                if m:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(big_pe)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception:
                    pass
                return

            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MirrorHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ranked = _probe_candidate_sources(
            [
                f"http://127.0.0.1:{port}/missing",
                f"http://127.0.0.1:{port}/slow_head",
                f"http://127.0.0.1:{port}/stalled.exe",
            ]
        )
        assert all("/missing" not in r["url"] for r in ranked)
        assert ranked[0]["url"].endswith("/stalled.exe")

        statuses: list[str] = []
        started = time.monotonic()
        dl = download_installer(
            f"http://127.0.0.1:{port}/stalled.exe",
            version="2.6.3-stall",
            fallback_url=f"http://127.0.0.1:{port}/fast.exe",
            streams=4,
            on_status=statuses.append,
            stall_timeout=0.5,
        )
        elapsed = time.monotonic() - started
        assert dl.read_bytes() == big_pe
        dl.unlink(missing_ok=True)
        assert calls["stalled_get"] >= 1
        assert calls["fast_get"] == 4
        assert elapsed < 3.5
        assert any("chững" in s.lower() or "chuyển" in s.lower() for s in statuses)
    finally:
        srv.shutdown()
        srv.server_close()


def test_storage_cleaner_persists_cache_across_restart(tmp_path: Path):
    import threading
    from core.cleaner import DriveCleaner
    from core.drive_auth import DriveAuthManager

    class FakeAuth(DriveAuthManager):
        def get_access_token(self):
            return "fake-token"

    cache_file = tmp_path / "cleaner_cache.json.gz"
    done_ev = threading.Event()
    trash_done_ev = threading.Event()
    events: list[tuple[str, dict]] = []

    def on_ev(name: str, payload: dict):
        events.append((name, payload))
        if payload.get("stage") == "done":
            done_ev.set()
        elif payload.get("stage") == "trash_done":
            trash_done_ev.set()

    c1 = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)

    raw_items = [
        {"id": "dup1", "name": "IMG_01.CR3", "mimeType": "image/x-canon-cr3", "size": "25000000", "md5Checksum": "abc123", "parents": ["root_id"], "modifiedTime": "2026-11-28T10:00:00Z"},
        {"id": "dup2", "name": "IMG_01_copy.CR3", "mimeType": "image/x-canon-cr3", "size": "25000000", "md5Checksum": "abc123", "parents": ["root_id"], "modifiedTime": "2026-11-29T10:00:00Z"},
    ]

    def fake_api_1(method, path, params=None, json_body=None):
        if path == "about":
            return {"storageQuota": {"limit": "1000000000", "usage": "50000000", "usageInDrive": "50000000", "usageInDriveTrash": "0"}}
        if path == "files/root":
            return {"id": "root_id"}
        if path == "files":
            return {"files": raw_items}
        return {}

    c1._api_request = fake_api_1  # type: ignore[method-assign]
    assert c1.start_scan()["ok"] is True
    assert done_ev.wait(timeout=3.0)
    assert cache_file.exists()

    # Restart simulation: brand new DriveCleaner loads cache without any API calls
    c2 = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)
    restored = c2.get_last_result()
    assert restored is not None
    assert restored["summary"]["total_files"] == 2
    assert restored["summary"]["duplicate_groups_count"] == 1
    assert restored["summary"]["reclaimable_bytes"] == 25000000

    # Trashing from restored cache updates disk cache too
    def fake_trash_api(method, path, params=None, json_body=None):
        assert method == "PATCH" and path == "files/dup2"
        return {}

    c2._api_request = fake_trash_api  # type: ignore[method-assign]
    assert c2.trash_files(["dup2"])["ok"] is True
    assert trash_done_ev.wait(timeout=3.0)

    c3 = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)
    after_trash = c3.get_last_result()
    assert after_trash is not None
    assert after_trash["summary"]["total_files"] == 1
    assert after_trash["summary"]["duplicate_groups_count"] == 0
    assert after_trash["summary"]["trash_bytes"] == 25000000

    c3.clear_cache()
    assert not cache_file.exists()
    assert c3.get_last_result() is None


def test_check_for_updates_r2_fast_and_github_fallback(monkeypatch):
    import platform as plat
    import requests as _req
    from core import updater

    monkeypatch.setattr(plat, "system", lambda: "Windows")
    seen_urls: list[str] = []

    class FakeResp:
        def __init__(self, status_code: int, data: dict):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    def fake_get_r2_ok(url, headers=None, timeout=5):
        seen_urls.append(url)
        if "version.json" in url:
            return FakeResp(
                200,
                {
                    "tag": "v2.6.5",
                    "version": "2.6.5",
                    "assets": [{"name": "DriveFlow-Setup.exe", "size": 27000000}],
                },
            )
        raise AssertionError(f"Should not hit GitHub API when R2 has update: {url}")

    monkeypatch.setattr(_req, "get", fake_get_r2_ok)
    info = updater.check_for_updates("2.6.4", prefer_r2_only=True)
    assert info["ok"] is True
    assert info["has_update"] is True
    assert info["latest_version"] == "2.6.5"
    assert info["download_url"].startswith(updater.R2_MIRROR_BASE)
    assert "github.com" in info["fallback_url"]
    assert info["can_auto_install"] is True
    assert len(seen_urls) == 1

    # When R2 fails, fall back cleanly to GitHub Releases API
    seen_urls.clear()

    def fake_get_fallback(url, headers=None, timeout=5):
        seen_urls.append(url)
        if "version.json" in url:
            return FakeResp(503, {})
        return FakeResp(
            200,
            {
                "tag_name": "v2.6.6",
                "html_url": "https://github.com/hoangdiep99/DriveFlow/releases/tag/v2.6.6",
                "assets": [
                    {
                        "name": "DriveFlow-Setup.exe",
                        "browser_download_url": "https://github.com/hoangdiep99/DriveFlow/releases/download/v2.6.6/DriveFlow-Setup.exe",
                    }
                ],
                "body": "Notes",
            },
        )

    monkeypatch.setattr(_req, "get", fake_get_fallback)
    fb = updater.check_for_updates("2.6.5", prefer_r2_only=True)
    assert fb["ok"] is True
    assert fb["has_update"] is True
    assert fb["latest_version"] == "2.6.6"
    assert len(seen_urls) == 2


def test_download_job_files_status_and_preview_counts(tmp_path: Path, monkeypatch):
    import core.downloader as dl_mod
    from core.downloader import DownloadJob, DownloadManager, FileTask
    from core.drive_auth import DriveAuthManager
    from core.drive_parser import parse_single_link

    monkeypatch.setattr(dl_mod, "get_config_dir", lambda: tmp_path)
    mgr = DownloadManager(auth=DriveAuthManager(), on_event=lambda *_: None, get_api_key=lambda: "fake-key")
    t1 = FileTask(file_id="id1", name="a.NEF", mime_type="image/x-nikon-nef", size=1000, local_dir=tmp_path, relative_path="Sub/a.NEF", reported_bytes=1000, status="done")
    t2 = FileTask(file_id="id2", name="b.MP4", mime_type="video/mp4", size=5000, local_dir=tmp_path, relative_path="Sub/b.MP4", reported_bytes=2000, status="downloading")
    t3 = FileTask(file_id="id3", name="c.JPG", mime_type="image/jpeg", size=500, local_dir=tmp_path, relative_path="c.JPG", status="error", error_message="Timeout")

    tgt1 = parse_single_link("https://drive.google.com/drive/folders/1AbCdeFgHiJkLmNoPqRsTuVwXyZ01")
    tgt2 = parse_single_link("https://drive.google.com/drive/folders/1AbCdeFgHiJkLmNoPqRsTuVwXyZ02")
    assert tgt1 is not None and tgt2 is not None

    job = DownloadJob(
        job_id="job_ui_1",
        target=tgt1,
        dest_root=str(tmp_path),
        status="downloading",
        title="Job 10h",
        output_path=str(tmp_path),
        tasks=[t1, t2, t3],
    )
    mgr._jobs["job_ui_1"] = job

    res = mgr.get_job_files("job_ui_1")
    assert res["ok"] is True
    assert res["counts"]["all"] == 3
    assert res["counts"]["done"] == 1
    assert res["counts"]["downloading"] == 1
    assert res["counts"]["error"] == 1
    assert res["files"][1]["downloaded"] == 2000

    # Fallback disk inspection for historical job without in-memory tasks
    hist_dir = tmp_path / "OldFolder"
    hist_dir.mkdir()
    (hist_dir / "photo.jpg").write_bytes(b"123456")
    (hist_dir / "temp.part").write_bytes(b"partial")
    hist_job = DownloadJob(
        job_id="job_hist_1",
        target=tgt2,
        dest_root=str(tmp_path),
        status="done",
        title="OldFolder",
        output_path=str(hist_dir),
    )
    mgr._jobs["job_hist_1"] = hist_job
    hres = mgr.get_job_files("job_hist_1")
    assert hres["ok"] is True
    assert hres["counts"]["all"] == 1
    assert hres["files"][0]["name"] == "photo.jpg"

    # scan_preview extension byte totals and folder count
    mgr.get_api_key = lambda: "fake-key"
    mgr._scan_via_api = lambda *args, **kwargs: [t1, t2, t3]  # type: ignore[method-assign]
    prev = mgr.scan_preview(job.target, str(tmp_path))
    assert prev["total_files"] == 3
    assert prev["total_folders"] == 1
    assert prev["total_bytes"] == 6500
    assert prev["ext_bytes"][".nef"] == 1000
    assert prev["ext_bytes"][".mp4"] == 5000


def test_record_download_hit_extracts_filename_and_handles_errors(monkeypatch):
    import requests as _req
    from core import updater

    posted = []

    class FakePostResp:
        def __init__(self, code: int):
            self.status_code = code

    def fake_post(url, headers=None, timeout=2.0):
        posted.append((url, timeout))
        return FakePostResp(204)

    monkeypatch.setattr(_req, "post", fake_post)
    assert updater.record_download_hit("https://pub-x.r2.dev/v2.6.6/DriveFlow-Setup.exe?foo=1") is True
    assert posted[-1][0] == f"{updater.COUNTER_BASE}/hit/DriveFlow-Setup.exe"
    assert updater.record_download_hit("https://example.com/not-installer.txt") is False

    def broken_post(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(_req, "post", broken_post)
    assert updater.record_download_hit("DriveFlow-macOS-arm64.dmg") is False


def test_cleaner_cached_search_and_sync(tmp_path: Path):
    import threading
    from core.cleaner import DriveCleaner
    from core.config import FOLDER_MIME
    from core.drive_auth import DriveAuthManager

    class FakeAuth(DriveAuthManager):
        def get_access_token(self):
            return "fake-token"

    cache_file = tmp_path / "cleaner_cache.json.gz"
    done_ev = threading.Event()

    def on_ev(name: str, payload: dict):
        if payload.get("stage") == "done":
            done_ev.set()

    c = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)

    # Without cache yet
    empty_res = c.search_cached_items("cuoi")
    assert empty_res["has_cache"] is False
    assert empty_res["items"] == []

    raw_items = [
        {"id": "fld1", "name": "Ảnh Cưới 2026", "mimeType": FOLDER_MIME, "parents": ["root_id"], "modifiedTime": "2026-11-20T08:00:00Z"},
        {"id": "fld2", "name": "File Gốc RAW", "mimeType": FOLDER_MIME, "parents": ["fld1"], "modifiedTime": "2026-11-21T08:00:00Z"},
        {"id": "f1", "name": "DSC_0001_Cuoi.NEF", "mimeType": "image/x-nikon-nef", "size": "32000000", "parents": ["fld2"], "modifiedTime": "2026-11-22T09:15:00Z"},
        {"id": "f2", "name": "Hợp Đồng Chụp Ảnh.pdf", "mimeType": "application/pdf", "size": "500000", "parents": ["root_id"], "modifiedTime": "2026-11-23T10:00:00Z"},
    ]

    def fake_api(method, path, params=None, json_body=None):
        if path == "about":
            return {"storageQuota": {"limit": "1000000000", "usage": "32500000", "usageInDrive": "32500000", "usageInDriveTrash": "0"}}
        if path == "files/root":
            return {"id": "root_id"}
        if path == "files":
            return {"files": raw_items}
        return {}

    c._api_request = fake_api  # type: ignore[method-assign]
    assert c.start_scan()["ok"] is True
    assert done_ev.wait(timeout=3.0)

    # Accent-insensitive Vietnamese search across whole cached tree
    r1 = c.search_cached_items("anh cuoi")
    assert r1["has_cache"] is True
    assert r1["total_indexed"] == 4
    assert r1["total_matches"] == 1
    assert r1["items"][0]["id"] == "fld1"
    assert r1["items"][0]["folder_path"] == "My Drive"

    # Nested file retains full folder_path & breadcrumbs
    r2 = c.search_cached_items("dsc cuoi")
    assert r2["total_matches"] == 1
    hit = r2["items"][0]
    assert hit["id"] == "f1"
    assert hit["parent_id"] == "fld2"
    assert hit["folder_path"] == "My Drive / Ảnh Cưới 2026 / File Gốc RAW"
    assert [b["id"] for b in hit["breadcrumbs"]] == ["root", "fld1", "fld2"]

    # Sync rename, add folder, move, and trash keep cached search consistent
    c.sync_cache_rename("f2", "Hop Dong Chinh Thuc.pdf")
    assert c.search_cached_items("hop dong")["items"][0]["name"] == "Hop Dong Chinh Thuc.pdf"

    c.sync_cache_add_folder({"id": "fld3", "name": "Backup Raw"}, "fld1")
    assert c.search_cached_items("backup raw")["items"][0]["folder_path"] == "My Drive / Ảnh Cưới 2026"

    c.sync_cache_move(["f1"], "fld3")
    assert c.search_cached_items("dsc cuoi")["items"][0]["folder_path"] == "My Drive / Ảnh Cưới 2026 / Backup Raw"

    c.sync_cache_trash(["f1"])
    assert c.search_cached_items("dsc cuoi")["total_matches"] == 0


def test_cleaner_parallel_sharded_scan_and_delta_sync(tmp_path: Path):
    import re
    import threading
    from datetime import datetime
    from core.cleaner import DriveCleaner
    from core.drive_auth import DriveAuthManager

    class FakeAuth(DriveAuthManager):
        def get_access_token(self):
            return "fake-token"

    cache_file = tmp_path / "cleaner_delta_cache.json.gz"
    done_ev = threading.Event()
    last_done: list[dict] = []

    def on_ev(name: str, payload: dict):
        if payload.get("stage") == "done":
            last_done.append(payload)
            done_ev.set()

    c = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)

    all_items = [
        {"id": "f1", "name": "Old_1.jpg", "mimeType": "image/jpeg", "size": "1000", "parents": ["root_id"], "modifiedTime": "2024-01-10T00:00:00.000Z"},
        {"id": "f2", "name": "Mid_2.jpg", "mimeType": "image/jpeg", "size": "2000", "parents": ["root_id"], "modifiedTime": "2025-06-15T12:00:00.000Z"},
        {"id": "f3", "name": "New_3.jpg", "mimeType": "image/jpeg", "size": "3000", "parents": ["root_id"], "modifiedTime": "2026-11-30T09:00:00.000Z"},
    ]
    shard_queries = 0

    def fake_api_full(method, path, params=None, json_body=None):
        nonlocal shard_queries
        p = params or {}
        if path == "about":
            return {"storageQuota": {"limit": "1000000", "usage": "6000", "usageInDrive": "6000", "usageInDriveTrash": "0"}}
        if path == "files/root":
            return {"id": "root_id"}
        if path == "changes/startPageToken":
            return {"startPageToken": "tok_100"}
        if path == "files":
            q = p.get("q") or ""
            if p.get("pageSize") == 1:
                if "asc" in (p.get("orderBy") or ""):
                    return {"files": [all_items[0]]}
                return {"files": [all_items[-1]]}
            if "modifiedTime" not in q:
                # Force parallel sharding branch by pretending page 1 has nextPageToken
                return {"files": all_items[:1], "nextPageToken": "p2"}
            shard_queries += 1
            m_ge = re.search(r"modifiedTime >= '([^']+)'", q)
            m_lt = re.search(r"modifiedTime < '([^']+)'", q)
            ge_dt = datetime.fromisoformat(m_ge.group(1).replace("Z", "+00:00")) if m_ge else None
            lt_dt = datetime.fromisoformat(m_lt.group(1).replace("Z", "+00:00")) if m_lt else None
            matched = []
            for it in all_items:
                dt = datetime.fromisoformat(it["modifiedTime"].replace("Z", "+00:00"))
                if ge_dt and dt < ge_dt:
                    continue
                if lt_dt and dt >= lt_dt:
                    continue
                matched.append(it)
            return {"files": matched}
        raise AssertionError(f"Unexpected path: {path}")

    c._api_request = fake_api_full  # type: ignore[method-assign]
    assert c.start_scan()["ok"] is True
    assert done_ev.wait(timeout=4.0)
    assert shard_queries >= 12
    assert last_done[-1]["mode"] == "full"
    assert c.has_delta_token() is True
    assert c.search_cached_items("")["total_indexed"] == 3

    # Simulate restart loading cached change_token -> next scan uses Delta Sync (no files.list!)
    done_ev.clear()
    c2 = DriveCleaner(auth=FakeAuth(), on_event=on_ev, cache_path=cache_file)
    assert c2.has_delta_token() is True

    def fake_api_delta(method, path, params=None, json_body=None):
        if path == "about":
            return {"storageQuota": {"limit": "1000000", "usage": "8000", "usageInDrive": "8000", "usageInDriveTrash": "0"}}
        if path == "changes":
            assert (params or {}).get("pageToken") == "tok_100"
            return {
                "newStartPageToken": "tok_200",
                "changes": [
                    {"fileId": "f1", "removed": True},
                    {
                        "fileId": "f4",
                        "removed": False,
                        "file": {
                            "id": "f4",
                            "name": "Added_Delta_4.nef",
                            "mimeType": "image/x-nikon-nef",
                            "size": "4000",
                            "parents": ["root_id"],
                            "modifiedTime": "2026-12-01T10:00:00.000Z",
                            "trashed": False,
                            "ownedByMe": True,
                        },
                    },
                ],
            }
        raise AssertionError(f"Delta sync should not call {path}")

    c2._api_request = fake_api_delta  # type: ignore[method-assign]
    assert c2.start_scan()["ok"] is True
    assert done_ev.wait(timeout=3.0)
    assert last_done[-1]["mode"] == "delta"
    assert c2.search_cached_items("old_1")["total_matches"] == 0
    assert c2.search_cached_items("added_delta")["total_matches"] == 1
    assert c2.search_cached_items("")["total_indexed"] == 3


def test_download_history_persistence_and_crash_resume_without_duplicates(tmp_path: Path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import re as _re
    import threading
    from core.downloader import DownloadJob, DownloadManager, FileTask
    from core.drive_auth import DriveAuthManager
    from core.drive_parser import parse_single_link

    hist_file = tmp_path / "history.json"
    out_dir = tmp_path / "dl"
    out_dir.mkdir()

    payload_done = b"DONE_" * 200
    payload_almost = b"ALMOST_" * 200
    payload_part = bytes((i * 19 + 5) % 256 for i in range(65536))
    half = len(payload_part) // 2

    (out_dir / "done.bin").write_bytes(payload_done)
    (out_dir / "almost.bin").write_bytes(payload_almost)
    (out_dir / "partial.bin.part").write_bytes(payload_part[:half])

    state = {"requested_ids": [], "resumed_start": None}

    class CrashResumeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            fid = self.path.rsplit("/", 1)[-1].split("?")[0]
            state["requested_ids"].append(fid)
            assert fid == "f_part", f"Should only download partial file, not {fid}"
            rng = self.headers.get("Range", "")
            m = _re.match(r"bytes=(\d+)-", rng)
            assert m, f"Expected Range resume header, got: {rng}"
            start = int(m.group(1))
            state["resumed_start"] = start
            rest = payload_part[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(payload_part) - 1}/{len(payload_part)}")
            self.send_header("Content-Length", str(len(rest)))
            self.end_headers()
            self.wfile.write(rest)

    server = HTTPServer(("127.0.0.1", 0), CrashResumeHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        tgt1 = parse_single_link("https://drive.google.com/drive/folders/1CrashFolderId000000000001")
        tgt2 = parse_single_link("https://drive.google.com/drive/folders/1PausedFolderId00000000002")
        assert tgt1 is not None and tgt2 is not None

        mgr1 = DownloadManager(
            auth=DriveAuthManager(),
            on_event=lambda *_: None,
            get_api_key=lambda: "fake-key",
            history_path=hist_file,
        )

        t_done = FileTask(
            file_id="f_done",
            name="done.bin",
            mime_type="application/octet-stream",
            size=len(payload_done),
            local_dir=out_dir,
            local_path=out_dir / "done.bin",
            md5_checksum=hashlib.md5(payload_done).hexdigest(),
            reported_bytes=len(payload_done),
            status="done",
        )
        t_almost = FileTask(
            file_id="f_almost",
            name="almost.bin",
            mime_type="application/octet-stream",
            size=len(payload_almost),
            local_dir=out_dir,
            local_path=out_dir / "almost.bin",
            md5_checksum=hashlib.md5(payload_almost).hexdigest(),
            reported_bytes=len(payload_almost) - 10,
            status="downloading",
        )
        t_part = FileTask(
            file_id="f_part",
            name="partial.bin",
            mime_type="application/octet-stream",
            size=len(payload_part),
            local_dir=out_dir,
            local_path=out_dir / "partial.bin",
            md5_checksum=hashlib.md5(payload_part).hexdigest(),
            reported_bytes=half,
            status="downloading",
        )

        crash_job = DownloadJob(
            job_id="dl_crash_1",
            target=tgt1,
            dest_root=str(out_dir),
            duplicate_mode="rename",
            status="downloading",
            title="Crash Job",
            output_path=str(out_dir),
            total_files=3,
            completed_files=1,
            total_bytes=len(payload_done) + len(payload_almost) + len(payload_part),
            downloaded_bytes=len(payload_done) + len(payload_almost) + half,
            selected_ids={"f_done", "f_almost", "f_part"},
            tasks=[t_done, t_almost, t_part],
        )
        manual_paused_job = DownloadJob(
            job_id="dl_manual_2",
            target=tgt2,
            dest_root=str(out_dir),
            status="paused",
            title="Manual Pause Job",
            output_path=str(out_dir),
        )
        with mgr1._lock:
            mgr1._jobs["dl_crash_1"] = crash_job
            mgr1._jobs["dl_manual_2"] = manual_paused_job
            mgr1._job_order = ["dl_crash_1", "dl_manual_2"]
        mgr1.flush_history()
        assert hist_file.exists()
        assert not hist_file.with_suffix(".json.tmp").exists()

        # Simulate fresh app startup after unexpected power outage
        done_ev = threading.Event()

        def on_ev(name: str, payload: dict):
            if name == "queue_idle":
                done_ev.set()

        mgr2 = DownloadManager(
            auth=DriveAuthManager(),
            on_event=on_ev,
            get_api_key=lambda: "fake-key",
            history_path=hist_file,
        )
        restored = mgr2._jobs.get("dl_crash_1")
        restored_manual = mgr2._jobs.get("dl_manual_2")
        assert restored is not None and restored_manual is not None
        assert restored.status == "paused"
        assert restored.pause_event.is_set()
        assert restored.interrupted_by_shutdown is True
        assert restored.selected_ids == {"f_done", "f_almost", "f_part"}
        assert len(restored.tasks) == 3
        assert restored_manual.interrupted_by_shutdown is False

        # Only power-interrupted jobs are returned for auto-resume (manual pause stays paused)
        interrupted_ids = mgr2.get_interrupted_job_ids()
        assert interrupted_ids == ["dl_crash_1"]
        assert mgr2.get_interrupted_job_ids() == []

        # Must NOT re-scan Drive when resuming restored FileTasks
        monkeypatch.setattr(
            mgr2,
            "_scan_via_api",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not re-scan")),
        )
        monkeypatch.setattr(
            mgr2,
            "_scan_via_public",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not re-scan")),
        )
        monkeypatch.setattr(
            mgr2,
            "_build_api_download_request",
            lambda task, token, api_key, acknowledge_abuse=False: (
                f"http://127.0.0.1:{port}/files/{task.file_id}",
                {},
                {},
            ),
        )

        assert mgr2.resume_job("dl_crash_1") is True
        assert done_ev.wait(timeout=5.0)

        assert restored.status == "done"
        assert restored.completed_files == 3
        assert restored.duplicate_files == 0
        assert restored.downloaded_bytes == restored.total_bytes
        assert state["requested_ids"] == ["f_part"]
        assert state["resumed_start"] == half
        assert (out_dir / "partial.bin").read_bytes() == payload_part
        assert not (out_dir / "done (1).bin").exists()
        assert not (out_dir / "almost (1).bin").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_upload_job_files_status_and_fallback(tmp_path: Path):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    mgr = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=tmp_path / "uh.json")
    t1 = UploadFileTask(
        local_path=tmp_path / "a.jpg",
        name="a.jpg",
        size=1000,
        drive_parent_id="p1",
        relative_path="Album/a.jpg",
        uploaded_offset=1000,
        completed=True,
        status="done",
    )
    t2 = UploadFileTask(
        local_path=tmp_path / "b.mov",
        name="b.mov",
        size=5000,
        drive_parent_id="p1",
        relative_path="Album/b.mov",
        uploaded_offset=2000,
        live_offset=2500,
        completed=False,
        status="uploading",
    )
    t3 = UploadFileTask(
        local_path=tmp_path / "c.raw",
        name="c.raw",
        size=3000,
        drive_parent_id="p1",
        relative_path="Album/c.raw",
        completed=False,
        status="error",
        error_message="Network drop",
    )
    job = UploadJob(
        job_id="up_ui_1",
        local_paths=[str(tmp_path)],
        target_folder_id="p1",
        target_folder_name="tets",
        status="uploading",
        title="Album (+2 mục)",
        tasks=[t1, t2, t3],
    )
    with mgr._lock:
        mgr._jobs["up_ui_1"] = job

    res = mgr.get_job_files("up_ui_1")
    assert res["ok"] is True
    assert res["target_folder_name"] == "tets"
    assert res["counts"]["all"] == 3
    assert res["counts"]["done"] == 1
    assert res["counts"]["uploading"] == 1
    assert res["counts"]["error"] == 1
    assert res["files"][1]["uploaded"] == 2500
    assert res["files"][2]["error"] == "Network drop"

    # Fallback disk scan when job tasks haven't populated yet (queued)
    src_dir = tmp_path / "Shoot"
    src_dir.mkdir()
    (src_dir / "img1.jpg").write_bytes(b"1234")
    queued_job = UploadJob(
        job_id="up_q_1",
        local_paths=[str(src_dir)],
        target_folder_id="p1",
        target_folder_name="tets",
        status="queued",
        title="Shoot",
    )
    with mgr._lock:
        mgr._jobs["up_q_1"] = queued_job
    qres = mgr.get_job_files("up_q_1")
    assert qres["ok"] is True
    assert qres["counts"]["all"] == 1
    assert qres["counts"]["pending"] == 1
    assert qres["files"][0]["name"] == "img1.jpg"


def test_upload_check_conflicts_and_skip_all_mode(tmp_path: Path, monkeypatch):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    album = tmp_path / "Album"
    album.mkdir()
    same_file = album / "same.jpg"
    diff_file = album / "changed.jpg"
    new_file = album / "brand_new.jpg"
    same_data = b"SAME_CONTENT_123"
    diff_data = b"NEW_CONTENT_123456"
    same_file.write_bytes(same_data)
    diff_file.write_bytes(diff_data)
    new_file.write_bytes(b"NEW")

    mgr = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=tmp_path / "uh2.json")
    monkeypatch.setattr(mgr.auth, "get_service", lambda: object())

    def fake_list_entries(svc, folder_id):
        if folder_id == "target_root":
            return {}, {"Album": "drive_album_id"}
        if folder_id == "drive_album_id":
            return {
                "same.jpg": {
                    "id": "d1",
                    "name": "same.jpg",
                    "size": str(len(same_data)),
                    "md5Checksum": hashlib.md5(same_data).hexdigest(),
                },
                "changed.jpg": {
                    "id": "d2",
                    "name": "changed.jpg",
                    "size": "99",
                    "md5Checksum": "0000",
                },
            }, {}
        return {}, {}

    monkeypatch.setattr(mgr, "_list_folder_entries", fake_list_entries)

    res = mgr.check_conflicts([str(album)], "target_root")
    assert res["ok"] is True
    assert res["total_files"] == 3
    assert res["conflict_count"] == 2
    assert res["matched_folders"] == ["Album"]
    by_name = {c["name"]: c for c in res["conflicts"]}
    assert by_name["same.jpg"]["same_md5"] is True
    assert by_name["changed.jpg"]["same_size"] is False

    # skip_all skips existing conflicting files even when size/MD5 differ
    skip_job = UploadJob(
        job_id="up_skip_all",
        local_paths=[str(diff_file)],
        target_folder_id="drive_album_id",
        target_folder_name="Album",
        conflict_mode="skip_all",
    )
    t_diff = UploadFileTask(
        local_path=diff_file,
        name="changed.jpg",
        size=len(diff_data),
        drive_parent_id="drive_album_id",
        relative_path="Album/changed.jpg",
    )
    status, err = mgr._upload_one(
        skip_job,
        t_diff,
        {"changed.jpg": {"id": "d2", "size": "99", "md5Checksum": "0000"}},
        lambda *a, **kw: None,
    )
    assert status == "skipped" and err == ""
    assert t_diff.completed is True
    assert t_diff.status == "skipped"


def test_explorer_download_items_parses_multiple_ids(tmp_path, monkeypatch):
    from main import AppBridge

    captured = {}

    class DummyMgr:
        def enqueue(self, **kwargs):
            captured.update(kwargs)

        def register_window_callback(self, cb):
            pass

    bridge = AppBridge.__new__(AppBridge)
    bridge._settings = {"download_dir": str(tmp_path)}
    bridge._manager = DummyMgr()

    empty_res = bridge.explorer_download_items(["", "   "])
    assert empty_res["ok"] is False

    res = bridge.explorer_download_items(["1AbCdEfGhIjKlMnOpQrStUvWx", "2ZyXwVuTsRqPoNmLkJiHgFeDc"])
    assert res == {"ok": True, "count": 2}
    assert [t.item_id for t in captured["targets"]] == [
        "1AbCdEfGhIjKlMnOpQrStUvWx",
        "2ZyXwVuTsRqPoNmLkJiHgFeDc",
    ]


def test_upload_dynamic_worker_scaling_mid_job(tmp_path, monkeypatch):
    import threading
    import time
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    mgr = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=tmp_path / "dyn_up.json")
    monkeypatch.setattr(mgr.auth, "get_service", lambda: object())
    monkeypatch.setattr(mgr, "_list_existing_children", lambda svc, fid: {})

    tasks = []
    for i in range(6):
        f = tmp_path / f"f{i}.bin"
        f.write_bytes(b"ABCD")
        tasks.append(
            UploadFileTask(
                local_path=f,
                name=f"f{i}.bin",
                size=4,
                drive_parent_id="root",
                relative_path=f"f{i}.bin",
            )
        )

    job = UploadJob(
        job_id="up_dyn_workers",
        local_paths=[str(tmp_path)],
        target_folder_id="root",
        target_folder_name="My Drive",
        upload_workers=2,
        conflict_mode="rename",
        tasks=tasks,
    )
    with mgr._lock:
        mgr._jobs[job.job_id] = job
        mgr._job_order.insert(0, job.job_id)

    gate = threading.Event()
    state_lock = threading.Lock()
    active_count = [0]
    reached_two = threading.Event()
    reached_four = threading.Event()

    def fake_upload_one(j, task, existing, on_chunk):
        with state_lock:
            active_count[0] += 1
            if active_count[0] >= 2:
                reached_two.set()
            if active_count[0] >= 4:
                reached_four.set()
        gate.wait(timeout=5.0)
        task.completed = True
        task.uploaded_offset = task.size
        on_chunk(task.size)
        with state_lock:
            active_count[0] -= 1
        return "ok", ""

    monkeypatch.setattr(mgr, "_upload_one", fake_upload_one)

    t = threading.Thread(target=mgr._process_job, args=(job,), daemon=True)
    t.start()

    assert reached_two.wait(timeout=3.0), "Expected 2 initial concurrent upload workers"
    time.sleep(0.15)
    assert active_count[0] == 2

    # Scale from 2 -> 4 while tasks 0 and 1 are STILL blocked inside fake_upload_one
    mgr.set_upload_workers(4)
    assert reached_four.wait(timeout=3.0), f"Expected live scale to 4 workers, active={active_count[0]}"
    assert active_count[0] == 4

    gate.set()
    t.join(timeout=5.0)
    assert job.status == "done"
    assert job.completed_files == 6


def test_save_user_settings_updates_upload_workers_and_mkdir_shape(tmp_path):
    from main import AppBridge

    calls = {}

    class DummyDl:
        def set_speed_limit_mbps(self, v): calls["dl_mbps"] = v
        def set_tuning(self, w, r, speed_mode=None): calls["dl_tuning"] = (w, r, speed_mode)

    class DummyUp:
        def set_speed_limit_mbps(self, v): calls["up_mbps"] = v
        def set_upload_workers(self, w): calls["up_workers"] = w

    class DummyExplorer:
        def create_folder(self, pid, name, account_email=""):
            return {
                "id": "new_fid_123",
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "modifiedTime": "2026-12-06T03:00:00.000Z",
                "webViewLink": "https://drive.google.com/drive/folders/new_fid_123",
            }

    class DummyCleaner:
        def sync_cache_add_folder(self, created, pid): calls["cleaner_add"] = (created["id"], pid)

    bridge = AppBridge.__new__(AppBridge)
    bridge._settings = {"download_dir": str(tmp_path)}
    bridge._manager = DummyDl()
    bridge._uploader = DummyUp()
    bridge._explorer = DummyExplorer()
    bridge._cleaner = DummyCleaner()

    res_save = bridge.save_user_settings({"upload_workers": 4, "max_speed_mbps": 8, "custom_workers": 6})
    assert res_save["ok"] is True
    assert calls["up_workers"] == 4
    assert calls["up_mbps"] == 8

    res_mk = bridge.explorer_mkdir("parent_1", "New Album")
    assert res_mk["ok"] is True
    assert res_mk["folder"]["id"] == "new_fid_123"
    assert res_mk["folder"]["is_folder"] is True
    assert res_mk["folder"]["modifiedTime"] == "2026-12-06 03:00"
    assert calls["cleaner_add"] == ("new_fid_123", "parent_1")


def test_upload_emits_explorer_item_added_on_completion(tmp_path):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadManager

    events = []
    mgr = UploadManager(
        auth=DriveAuthManager(),
        on_event=lambda ev_type, payload: events.append((ev_type, payload)),
        history_path=tmp_path / "emit_up.json",
    )

    f = tmp_path / "DIP_4000.NEF"
    f.write_bytes(b"RAWBYTES")
    task = UploadFileTask(
        local_path=f,
        name="DIP_4000.NEF",
        size=8,
        drive_parent_id="folder_target_1",
        relative_path="DIP_4000.NEF",
    )

    class DummyResp:
        def json(self):
            return {
                "id": "drv_file_999",
                "name": "DIP_4000.NEF",
                "mimeType": "image/x-nikon-nef",
                "size": "8",
                "modifiedTime": "2026-12-06T03:45:00.000Z",
                "webViewLink": "https://drive.google.com/file/d/drv_file_999/view",
                "thumbnailLink": "https://lh3.googleusercontent.com/thumb=s220",
                "hasThumbnail": True,
            }

    mgr._emit_uploaded_item(task, DummyResp(), "application/octet-stream")
    added = [p for et, p in events if et == "explorer_item_added"]
    assert len(added) == 1
    assert added[0]["parent_id"] == "folder_target_1"
    it = added[0]["item"]
    assert it["id"] == "drv_file_999"
    assert it["name"] == "DIP_4000.NEF"
    assert it["is_folder"] is False
    assert it["size"] == 8
    assert it["thumbnailLink"] == "https://lh3.googleusercontent.com/thumb=s220"


def test_multi_account_auth_switch_and_remove(tmp_path: Path, monkeypatch):
    from google.oauth2.credentials import Credentials
    from core.drive_auth import DriveAuthManager

    monkeypatch.setattr("core.drive_auth.get_config_dir", lambda: tmp_path)
    auth = DriveAuthManager(project_root=tmp_path)

    c1 = Credentials(token="tok_a1", refresh_token="ref_a1")
    c2 = Credentials(token="tok_b2", refresh_token="ref_b2")
    with auth._lock:
        auth._creds = c1
        auth._active_email = "studio1@gmail.com"
        auth._account_creds["studio1@gmail.com"] = c1
        auth._account_profiles["studio1@gmail.com"] = {"email": "studio1@gmail.com", "name": "Studio 1"}
        auth._account_order = ["studio1@gmail.com", "studio2@gmail.com"]
        auth._account_creds["studio2@gmail.com"] = c2
        auth._account_profiles["studio2@gmail.com"] = {"email": "studio2@gmail.com", "name": "Studio 2"}
        auth._save_token(c1, email="studio1@gmail.com")
        auth._save_token(c2, email="studio2@gmail.com")
        auth._save_accounts_index()

    accounts = auth.list_accounts()
    assert len(accounts) == 2
    assert accounts[0]["email"] == "studio1@gmail.com" and accounts[0]["active"] is True
    assert accounts[1]["email"] == "studio2@gmail.com" and accounts[1]["active"] is False

    # Per-account access token works independently of active account
    assert auth.get_access_token_for_account("studio2@gmail.com") == "tok_b2"

    # Switch active account -> studio2 becomes active and persists across reload
    auth.switch_account("studio2@gmail.com")
    assert auth.get_active_email() == "studio2@gmail.com"
    assert auth.get_access_token() == "tok_b2"

    # Remove studio2 -> falls back cleanly to studio1
    res = auth.remove_account("studio2@gmail.com")
    assert auth.get_active_email() == "studio1@gmail.com"
    assert len(res["accounts"]) == 1
    assert not (auth.accounts_dir / "studio2@gmail.com.json").exists()


def test_download_manager_live_worker_scaling_and_priority(tmp_path: Path):
    import threading
    from core.downloader import DownloadJob, DownloadManager
    from core.drive_parser import DriveTarget

    class StubAuth:
        def is_connected(self):
            return False

    events = []
    mgr = DownloadManager(
        auth=StubAuth(),
        on_event=lambda et, p: events.append((et, p)),
        get_api_key=lambda: "",
        custom_workers=4,
        history_path=tmp_path / "dl_hist.json",
    )

    # Dynamic live worker scaling without restart
    mgr.set_tuning(12, 15, speed_mode="custom")
    assert mgr.custom_workers == 12
    assert mgr._live_workers == 12
    mgr.set_tuning(12, 15, speed_mode="standard")
    assert mgr._live_workers == 3

    # Priority queue reordering and preemption (verified deterministically while worker holds j1)
    gate = threading.Event()
    started_j1 = threading.Event()
    dispatched = []

    def _fake_process(j, retry_only=False):
        dispatched.append(j.job_id)
        if j.job_id == "j1":
            started_j1.set()
            gate.wait(timeout=3.0)

    mgr._process_job = _fake_process

    t1 = DriveTarget(original_url="https://drive.google.com/file/d/id1", item_id="id1", kind_hint="file")
    t2 = DriveTarget(original_url="https://drive.google.com/file/d/id2", item_id="id2", kind_hint="file")
    t3 = DriveTarget(original_url="https://drive.google.com/file/d/id3", item_id="id3", kind_hint="file")
    j1 = DownloadJob(job_id="j1", target=t1, dest_root=str(tmp_path), status="downloading", pause_event=threading.Event())
    j2 = DownloadJob(job_id="j2", target=t2, dest_root=str(tmp_path), status="queued", pause_event=threading.Event())
    j3 = DownloadJob(job_id="j3", target=t3, dest_root=str(tmp_path), status="queued", pause_event=threading.Event())

    with mgr._queue_cond:
        mgr._jobs = {"j1": j1, "j2": j2, "j3": j3}
        mgr._job_order = ["j3", "j2", "j1"]
        mgr._pending_queue = [("j1", False), ("j2", False), ("j3", False)]
        mgr._queue_cond.notify_all()

    assert started_j1.wait(timeout=2.0)
    # While worker is busy inside j1, prioritize j3 without preempt -> j3 moves ahead of j2
    assert mgr.prioritize_job("j3", preempt=False) is True
    with mgr._queue_cond:
        assert [x[0] for x in mgr._pending_queue] == ["j3", "j2"]
    assert not j1.pause_event.is_set()

    # Now prioritize j2 WITH preempt -> j2 moves to front AND j1 is paused
    assert mgr.prioritize_job("j2", preempt=True) is True
    with mgr._queue_cond:
        assert [x[0] for x in mgr._pending_queue] == ["j2", "j3"]
    assert j1.pause_event.is_set()
    assert j1.status == "paused"
    gate.set()
    mgr._queue.join()
    assert dispatched == ["j1", "j2", "j3"]


def test_upload_manager_prioritize_job(tmp_path: Path):
    import threading
    from core.uploader import UploadJob, UploadManager

    class StubAuth:
        def is_connected(self):
            return False

    events = []
    mgr = UploadManager(
        auth=StubAuth(),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "up_hist.json",
    )

    gate = threading.Event()
    started_u1 = threading.Event()
    dispatched = []

    def _fake_up(j):
        dispatched.append(j.job_id)
        if j.job_id == "u1":
            started_u1.set()
            gate.wait(timeout=3.0)

    mgr._process_job = _fake_up

    u1 = UploadJob(job_id="u1", title="Up 1", local_paths=[], target_folder_id="root", target_folder_name="My Drive", status="uploading", pause_event=threading.Event())
    u2 = UploadJob(job_id="u2", title="Up 2", local_paths=[], target_folder_id="root", target_folder_name="My Drive", status="queued", pause_event=threading.Event())
    u3 = UploadJob(job_id="u3", title="Up 3", local_paths=[], target_folder_id="root", target_folder_name="My Drive", status="queued", pause_event=threading.Event())
    with mgr._queue_cond:
        mgr._jobs = {"u1": u1, "u2": u2, "u3": u3}
        mgr._job_order = ["u3", "u2", "u1"]
        mgr._pending_queue = ["u1", "u2", "u3"]
        mgr._queue_cond.notify_all()

    assert started_u1.wait(timeout=2.0)
    assert mgr.prioritize_job("u3", preempt=True) is True
    with mgr._queue_cond:
        assert list(mgr._pending_queue) == ["u3", "u2"]
    assert u1.pause_event.is_set()
    assert u1.status == "paused"
    gate.set()
    # Wait briefly for worker to finish u3 & u2 in prioritized order
    for _ in range(40):
        if len(dispatched) == 3:
            break
        threading.Event().wait(0.05)
    assert dispatched == ["u1", "u3", "u2"]


def test_cross_account_transfer_copy_fallback_and_move(tmp_path: Path):
    import threading
    from core.transfer import CrossAccountTransferManager, TransferFileTask, TransferJob

    calls = {"perms_create": [], "perms_delete": [], "copy": [], "trash": []}

    class Exec:
        def __init__(self, fn):
            self._fn = fn

        def execute(self):
            return self._fn()

    class SrcFiles:
        def update(self, fileId, body, supportsAllDrives=True):
            calls["trash"].append((fileId, body))
            return Exec(lambda: {"id": fileId})

    class SrcPerms:
        def create(self, fileId, body, **kwargs):
            calls["perms_create"].append((fileId, body))
            return Exec(lambda: {"id": "perm_tmp_1"})

        def delete(self, fileId, permissionId, **kwargs):
            calls["perms_delete"].append((fileId, permissionId))
            return Exec(lambda: {})

    class SrcSvc:
        def permissions(self):
            return SrcPerms()

        def files(self):
            return SrcFiles()

    class DstFiles:
        def __init__(self, fail_copy=False):
            self.fail_copy = fail_copy

        def copy(self, fileId, body, **kwargs):
            def _do():
                if self.fail_copy:
                    raise RuntimeError("403 Forbidden cross-domain copy")
                calls["copy"].append((fileId, body))
                return {
                    "id": "dst_copied_1",
                    "name": body["name"],
                    "mimeType": "image/jpeg",
                    "size": "1024",
                    "modifiedTime": "2026-12-06T08:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/dst_copied_1/view",
                    "thumbnailLink": "",
                    "hasThumbnail": False,
                }
            return Exec(_do)

    class DstSvc:
        def __init__(self, fail_copy=False):
            self.fail_copy = fail_copy

        def files(self):
            return DstFiles(self.fail_copy)

    class StubAuth:
        def __init__(self, fail_copy=False):
            self.fail_copy = fail_copy

        def get_service_for_account(self, email):
            return SrcSvc() if email == "src@gmail.com" else DstSvc(self.fail_copy)

    events = []
    # 1) Server-side copy in MOVE mode
    mgr = CrossAccountTransferManager(
        auth=StubAuth(fail_copy=False),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "tr_hist.json",
    )
    job = TransferJob(
        job_id="tr1",
        src_email="src@gmail.com",
        dst_email="dst@gmail.com",
        items=[],
        dst_folder_id="dst_dir",
        dst_folder_name="Dst",
        mode="move",
        conflict_mode="skip",
    )
    task = TransferFileTask(
        src_id="src_f1",
        name="wedding.jpg",
        mime_type="image/jpeg",
        size=1024,
        src_parent_id="root",
        dst_parent_id="dst_dir",
        relative_path="wedding.jpg",
    )
    status, err = mgr._transfer_one(job, task, {"dst_dir": {}}, threading.Lock(), lambda b, c: None)
    assert status == "ok" and err == ""
    assert task.method == "server_copy"
    assert calls["perms_create"][0][1]["emailAddress"] == "dst@gmail.com"
    assert calls["perms_delete"] == [("src_f1", "perm_tmp_1")]
    assert calls["copy"] == [("src_f1", {"name": "wedding.jpg", "parents": ["dst_dir"]})]
    assert calls["trash"] == [("src_f1", {"trashed": True})]
    added = [p for et, p in events if et == "explorer_item_added"]
    assert len(added) == 1 and added[0]["account_email"] == "dst@gmail.com"

    # 2) Blocked server-side copy -> fallback to _stream_bridge_copy
    mgr2 = CrossAccountTransferManager(
        auth=StubAuth(fail_copy=True),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "tr_hist2.json",
    )
    mgr2._stream_bridge_copy = lambda j, t, tn, rp: {
        "id": "dst_stream_1",
        "name": tn,
        "mimeType": "image/jpeg",
        "size": "1024",
    }
    job2 = TransferJob(
        job_id="tr2",
        src_email="src@gmail.com",
        dst_email="dst@gmail.com",
        items=[],
        dst_folder_id="dst_dir",
        dst_folder_name="Dst",
        mode="copy",
    )
    task2 = TransferFileTask(
        src_id="src_f2",
        name="raw.nef",
        mime_type="image/x-nikon-nef",
        size=1024,
        src_parent_id="root",
        dst_parent_id="dst_dir",
        relative_path="raw.nef",
    )
    status2, err2 = mgr2._transfer_one(job2, task2, {"dst_dir": {}}, threading.Lock(), lambda b, c: None)
    assert status2 == "ok" and err2 == ""
    assert task2.method == "stream_bridge"
    assert task2.copied_id == "dst_stream_1"


def test_transfer_quota_precheck_retry_and_job_files(tmp_path: Path):
    import threading
    from core.transfer import CrossAccountTransferManager, TransferFileTask, TransferJob

    class Exec:
        def __init__(self, fn):
            self._fn = fn

        def execute(self):
            return self._fn()

    class DstAbout:
        def get(self, fields="storageQuota"):
            # Only 500 MB free while pending task needs 2 GB
            return Exec(lambda: {"storageQuota": {"limit": str(5 * 1024**3), "usage": str(int(4.5 * 1024**3))}})

    class DstSvc:
        def about(self):
            return DstAbout()

        def files(self):
            raise AssertionError("Should abort before listing or copying when quota is insufficient")

    class StubAuth:
        def get_service_for_account(self, email):
            return DstSvc() if email == "dst@gmail.com" else object()

    events = []
    mgr = CrossAccountTransferManager(
        auth=StubAuth(),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "tr_quota.json",
    )
    t_big = TransferFileTask(
        src_id="big_1",
        name="big_raw.nef",
        mime_type="image/x-nikon-nef",
        size=2 * 1024**3,
        src_parent_id="root",
        dst_parent_id="dst_dir",
        relative_path="big_raw.nef",
    )
    job = TransferJob(
        job_id="tr_quota",
        src_email="src@gmail.com",
        dst_email="dst@gmail.com",
        items=[{"id": "big_1", "name": "big_raw.nef", "size": 2 * 1024**3}],
        dst_folder_id="dst_dir",
        dst_folder_name="Backup",
        tasks=[t_big],
        total_files=1,
        total_bytes=2 * 1024**3,
    )
    with mgr._lock:
        mgr._jobs["tr_quota"] = job
        mgr._job_order = ["tr_quota"]

    mgr._process_job(job)
    assert job.status == "error"
    assert "không đủ dung lượng" in job.error_message

    # Verify get_job_files & retry_failed behavior
    t_ok = TransferFileTask(
        src_id="ok_1",
        name="done.jpg",
        mime_type="image/jpeg",
        size=100,
        src_parent_id="root",
        dst_parent_id="dst_dir",
        relative_path="done.jpg",
        completed=True,
        status="done",
        method="server_copy",
    )
    t_err = TransferFileTask(
        src_id="err_1",
        name="fail.jpg",
        mime_type="image/jpeg",
        size=200,
        src_parent_id="root",
        dst_parent_id="dst_dir",
        relative_path="fail.jpg",
        completed=False,
        status="error",
        error_message="403",
    )
    job.tasks = [t_ok, t_err]
    job.failed_files = 1

    gf = mgr.get_job_files("tr_quota")
    assert gf["ok"] is True
    assert gf["counts"]["done"] == 1
    assert gf["counts"]["error"] == 1
    assert gf["files"][0]["method"] == "server_copy"

    # Block worker with dummy gate so retry_failed queue state can be inspected safely
    gate = threading.Event()
    started = threading.Event()
    dispatched = []

    def _fake_proc(j):
        dispatched.append(j.job_id)
        if j.job_id == "hold":
            started.set()
            gate.wait(timeout=2.0)

    mgr._process_job = _fake_proc
    hold_job = TransferJob(job_id="hold", src_email="a", dst_email="b", items=[], dst_folder_id="r", dst_folder_name="R")
    with mgr._queue_cond:
        mgr._jobs["hold"] = hold_job
        mgr._pending_queue = ["hold"]
        mgr._queue_cond.notify_all()
    assert started.wait(timeout=2.0)

    assert mgr.retry_failed("tr_quota") is True
    assert t_err.status == "pending"
    assert t_err.error_message == ""
    assert job.status == "queued"
    gate.set()


def test_uploader_and_downloader_route_account_email(tmp_path: Path):
    from core.downloader import DownloadManager
    from core.drive_parser import DriveTarget
    from core.uploader import UploadFileTask, UploadManager

    class MultiAuth:
        def is_connected(self): return True
        def get_access_token(self): return "tok_default"
        def get_access_token_for_account(self, email): return f"tok:{email}"
        def get_service(self): return "svc_default"
        def get_service_for_account(self, email): return f"svc:{email}"
        def force_refresh_token(self, email=""): return f"ref:{email}"

    events = []
    up = UploadManager(auth=MultiAuth(), on_event=lambda et, p: events.append((et, p)), history_path=tmp_path / "u.json")
    assert up._token_for("acc2@gmail.com") == "tok:acc2@gmail.com"
    assert up._svc_for("acc2@gmail.com") == "svc:acc2@gmail.com"

    f = tmp_path / "photo.jpg"
    f.write_bytes(b"123")
    task = UploadFileTask(local_path=f, name="photo.jpg", size=3, drive_parent_id="p1", relative_path="photo.jpg")

    class R:
        def json(self):
            return {"id": "f1", "name": "photo.jpg"}

    up._emit_uploaded_item(task, R(), "image/jpeg", account_email="acc2@gmail.com")
    added = [p for et, p in events if et == "explorer_item_added"]
    assert added[0]["account_email"] == "acc2@gmail.com"

    dl = DownloadManager(auth=MultiAuth(), on_event=lambda *_: None, get_api_key=lambda: "", history_path=tmp_path / "d.json")
    assert dl._token_for("acc2@gmail.com") == "tok:acc2@gmail.com"
    gate = [False]
    dl._process_job = lambda j, retry_only=False: gate.__setitem__(0, j.account_email == "acc2@gmail.com")
    dl.enqueue([DriveTarget(original_url="https://drive.google.com/file/d/abc", item_id="abc", kind_hint="file")], str(tmp_path), account_email="acc2@gmail.com")
    dl._queue.join()
    assert gate[0] is True


def test_drive_explorer_shared_detection():
    from core.config import FOLDER_MIME
    from core.uploader import DriveExplorer

    assert DriveExplorer._is_item_shared({"shared": True}) is True
    assert DriveExplorer._is_item_shared({"shared": False, "permissionIds": ["anyoneWithLink"]}) is True
    assert DriveExplorer._is_item_shared({"shared": False, "permissionIds": ["owner1", "guest2"]}) is True
    assert DriveExplorer._is_item_shared({"shared": False, "permissionIds": ["owner1"]}) is False

    class Exec:
        def __init__(self, data):
            self._data = data

        def execute(self):
            return self._data

    class FakeFiles:
        def list(self, **kwargs):
            return Exec({
                "files": [
                    {"id": "d_pub", "name": "2026", "mimeType": FOLDER_MIME, "shared": False, "permissionIds": ["owner1", "anyoneWithLink"]},
                    {"id": "d_priv", "name": "Google AI Studio", "mimeType": FOLDER_MIME, "shared": False, "permissionIds": ["owner1"]},
                ]
            })

    class FakeSvc:
        def files(self):
            return FakeFiles()

    exp = DriveExplorer.__new__(DriveExplorer)
    exp._require_service = lambda email="": FakeSvc()
    subs = exp.list_subfolders("root")
    assert subs == [
        {"id": "d_pub", "name": "2026", "shared": True},
        {"id": "d_priv", "name": "Google AI Studio", "shared": False},
    ]
    res = exp.list_folder("root")
    by_id = {x["id"]: x for x in res["items"]}
    assert by_id["d_pub"]["shared"] is True
    assert by_id["d_priv"]["shared"] is False


def test_updater_cleanup_old_installers(tmp_path: Path):
    from core.updater import cleanup_old_installers

    upd_dir = tmp_path / "DriveFlow-Update"
    upd_dir.mkdir()
    old1 = upd_dir / "DriveFlow-Setup-2.6.0.exe"
    old2 = upd_dir / "DriveFlow-Setup-2.7.7.exe"
    old_part = upd_dir / "DriveFlow-Setup-2.7.8.exe.part"
    keep_new = upd_dir / "DriveFlow-Setup-2.7.9.exe"
    unrelated = upd_dir / "notes.txt"
    for p in (old1, old2, old_part, keep_new, unrelated):
        p.write_bytes(b"data")

    # During download of new version: deletes older installers & .part, keeps current & unrelated files
    removed = cleanup_old_installers(keep_path=keep_new, update_dir=upd_dir)
    assert removed == 3
    assert keep_new.exists()
    assert unrelated.exists()
    assert not old1.exists() and not old2.exists() and not old_part.exists()

    # After update finishes on next startup (keep_path=None): removes finished installer too
    removed2 = cleanup_old_installers(keep_path=None, update_dir=upd_dir)
    assert removed2 == 1
    assert not keep_new.exists()
    assert unrelated.exists()


def test_transfer_folder_level_permission_and_concurrency(tmp_path: Path):
    from core.transfer import CrossAccountTransferManager, TransferJob

    perm_creates = []
    perm_deletes = []
    copies = []

    class Exec:
        def __init__(self, data):
            self._data = data

        def execute(self):
            return self._data

    class SrcFiles:
        def list(self, **kwargs):
            return Exec({
                "files": [
                    {"id": "c1", "name": "IMG_1.NEF", "mimeType": "image/x-nikon-nef", "size": "1000"},
                    {"id": "c2", "name": "IMG_2.NEF", "mimeType": "image/x-nikon-nef", "size": "2000"},
                    {"id": "c3", "name": "IMG_3.NEF", "mimeType": "image/x-nikon-nef", "size": "3000"},
                ]
            })

    class SrcPerms:
        def create(self, fileId, body, **kwargs):
            perm_creates.append((fileId, body["emailAddress"]))
            return Exec({"id": f"p_{fileId}"})

        def delete(self, fileId, permissionId, **kwargs):
            perm_deletes.append((fileId, permissionId))
            return Exec({})

    class SrcSvc:
        def files(self): return SrcFiles()
        def permissions(self): return SrcPerms()

    class DstAbout:
        def get(self, fields="storageQuota"):
            return Exec({"storageQuota": {"limit": "0", "usage": "0"}})

    class DstFiles:
        def list(self, **kwargs):
            return Exec({"files": []})

        def create(self, body, **kwargs):
            return Exec({"id": "dst_folder_1", "name": body["name"]})

        def copy(self, fileId, body, **kwargs):
            copies.append((fileId, body["name"], body["parents"]))
            return Exec({"id": f"copied_{fileId}", "name": body["name"], "mimeType": "image/x-nikon-nef", "size": "1000"})

    class DstSvc:
        def about(self): return DstAbout()
        def files(self): return DstFiles()

    class StubAuth:
        def get_service_for_account(self, email):
            return SrcSvc() if email == "src@gmail.com" else DstSvc()

    mgr = CrossAccountTransferManager(
        auth=StubAuth(),
        on_event=lambda *_: None,
        history_path=tmp_path / "tr_folder_perm.json",
    )
    job = TransferJob(
        job_id="tr_fast",
        src_email="src@gmail.com",
        dst_email="dst@gmail.com",
        items=[{"id": "root_fld_7h", "name": "job 7h", "is_folder": True}],
        dst_folder_id="dst_parent",
        dst_folder_name="2026",
        mode="copy",
        notify_on_done=False,
    )
    with mgr._lock:
        mgr._jobs["tr_fast"] = job
        mgr._job_order = ["tr_fast"]

    mgr._process_job(job)
    assert job.status == "done"
    assert job.completed_files == 3
    assert mgr.WORKERS == 24
    # Folder permission granted ONLY ONCE on root_fld_7h (zero per-file permission overhead!)
    assert perm_creates == [("root_fld_7h", "dst@gmail.com")]
    assert perm_deletes == [("root_fld_7h", "p_root_fld_7h")]
    assert len(copies) == 3
    assert job.to_dict()["server_copy_count"] == 3
    assert job.to_dict()["stream_bridge_count"] == 0


def test_updater_waits_for_os_asset_before_notifying(monkeypatch):
    import platform as plat
    from core import updater

    monkeypatch.setattr(plat, "system", lambda: "Windows")
    # While only macOS dmg has been uploaded during parallel CI build, Windows must NOT offer webpage fallback
    info_mac_only = updater._build_update_info(
        "v2.7.11",
        "2.7.10",
        [{"name": "DriveFlow-macOS-arm64.dmg", "browser_download_url": "https://example.com/mac.dmg"}],
    )
    assert info_mac_only["has_update"] is False

    # Once Windows setup is uploaded, auto-install update becomes active
    info_with_win = updater._build_update_info(
        "v2.7.11",
        "2.7.10",
        [
            {"name": "DriveFlow-macOS-arm64.dmg", "browser_download_url": "https://example.com/mac.dmg"},
            {"name": "DriveFlow-Setup.exe", "browser_download_url": "https://example.com/DriveFlow-Setup.exe"},
        ],
    )
    assert info_with_win["has_update"] is True
    assert info_with_win["can_auto_install"] is True


def test_transfer_fast_http_copy_rate_limit_and_batch_events(tmp_path: Path, monkeypatch):
    import json as py_json
    import threading
    from core import transfer as tr_mod
    from core.transfer import CrossAccountTransferManager, TransferJob

    monkeypatch.setattr(tr_mod.time, "sleep", lambda _s: None)

    class Exec:
        def __init__(self, data):
            self._data = data

        def execute(self):
            return self._data

    src_items = [
        {"id": f"raw_{i}", "name": f"IMG_{i:04d}.NEF", "mimeType": "image/x-nikon-nef", "size": "2048"}
        for i in range(30)
    ]

    class SrcFiles:
        def list(self, **kwargs):
            return Exec({"files": src_items})

    class SrcPerms:
        def create(self, fileId, body, **kwargs):
            return Exec({"id": "perm_folder"})

        def delete(self, fileId, permissionId, **kwargs):
            return Exec({})

    class SrcSvc:
        def files(self): return SrcFiles()
        def permissions(self): return SrcPerms()

    class DstAbout:
        def get(self, fields="storageQuota"):
            return Exec({"storageQuota": {"limit": "0", "usage": "0"}})

    class DstFiles:
        def list(self, **kwargs):
            return Exec({"files": []})

        def create(self, body, **kwargs):
            return Exec({"id": "dst_fld", "name": body["name"]})

        def copy(self, **kwargs):
            raise AssertionError("Should use keep-alive HTTP session when access token is available")

    class DstSvc:
        def about(self): return DstAbout()
        def files(self): return DstFiles()

    token_state = {"val": "tok_old", "refreshed": 0}

    class FastAuth:
        def get_service_for_account(self, email):
            return SrcSvc() if email == "src@gmail.com" else DstSvc()

        def get_access_token_for_account(self, email):
            return token_state["val"]

        def force_refresh_token(self, email):
            token_state["refreshed"] += 1
            token_state["val"] = "tok_new"
            return token_state["val"]

    events = []
    mgr = CrossAccountTransferManager(
        auth=FastAuth(),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "tr_http.json",
    )

    seen_lock = threading.Lock()
    state = {"rate_hits": 0, "posts": 0}

    class FakeResp:
        def __init__(self, code, data=None, text=""):
            self.status_code = code
            self._data = data or {}
            self.text = text

        def json(self):
            return self._data

    class FakeSess:
        def post(self, url, headers=None, data=None, timeout=45):
            assert "fields=id,name,mimeType,size,modifiedTime" in url
            with seen_lock:
                state["posts"] += 1
            if headers.get("Authorization") == "Bearer tok_old":
                return FakeResp(401, text="expired")
            with seen_lock:
                if state["rate_hits"] == 0 and "raw_5" in url:
                    state["rate_hits"] += 1
                    return FakeResp(429, text="userRateLimitExceeded")
            fid = url.split("/files/")[1].split("/copy")[0]
            body = py_json.loads(data.decode("utf-8"))
            return FakeResp(
                200,
                {
                    "id": f"copied_{fid}",
                    "name": body["name"],
                    "mimeType": "image/x-nikon-nef",
                    "size": "2048",
                },
            )

    mgr._get_session = lambda: FakeSess()

    job = TransferJob(
        job_id="tr_http",
        src_email="src@gmail.com",
        dst_email="dst@gmail.com",
        items=[{"id": "src_raw_dir", "name": "RAW Batch", "is_folder": True}],
        dst_folder_id="dst_parent",
        dst_folder_name="2026",
        mode="copy",
        notify_on_done=False,
    )
    with mgr._lock:
        mgr._jobs["tr_http"] = job
        mgr._job_order = ["tr_http"]

    mgr._process_job(job)
    assert job.status == "done"
    assert job.completed_files == 30
    assert token_state["refreshed"] >= 1
    assert state["rate_hits"] == 1
    assert job.to_dict()["server_copy_count"] == 30
    assert job.to_dict()["stream_bridge_count"] == 0
    # Jobs > 25 coalesce copied files into explorer_items_batch events instead of 30 single-file events
    single_added = [p for et, p in events if et == "explorer_item_added"]
    batch_added = [p for et, p in events if et == "explorer_items_batch"]
    assert len(single_added) == 1 and single_added[0]["item"]["is_folder"] is True
    assert sum(len(b) for b in batch_added) == 30


def test_acquire_single_instance_ephemeral_port_and_wake(tmp_path, monkeypatch):
    import threading
    import main

    monkeypatch.setattr(main, "get_config_dir", lambda: tmp_path)
    woke = threading.Event()
    srv = main._acquire_single_instance(woke.set)
    assert srv is not None
    try:
        port_file = tmp_path / main._SINGLE_INSTANCE_FILE
        assert int(port_file.read_text(encoding="utf-8").strip()) == srv.getsockname()[1]
        second = main._acquire_single_instance(lambda: None)
        assert second is None
        assert woke.wait(timeout=2.0)
    finally:
        srv.close()

    # Stale port file after exit/crash recovers cleanly on next launch
    recovered = main._acquire_single_instance(lambda: None)
    assert recovered is not None
    recovered.close()

