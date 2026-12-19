"""Seam 1 and Seam 3 tests for Ticket #17: Pixel Cache long-session resilience."""

from __future__ import annotations

import email.utils
import http.client
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests

from core.pacer import AdaptivePacer, NullPacer, make_pacer
from core.retry import (
    ErrorClass,
    RetryEvent,
    RetryPolicy,
    classify_error,
    execute_with_retry,
    parse_http_error,
    parse_retry_after,
)


def test_pacer_aimd_backoff_recovery_and_stop_event_cancellation() -> None:
    pacer = AdaptivePacer(
        max_rate=20.0,
        min_rate=4.0,
        initial_rate=16.0,
        backoff=0.5,
        recover_step=2.0,
        recover_after=3,
    )
    assert pacer.rate == 16.0

    # Multiplicative backoff on throttle
    assert pacer.record_throttle() == 8.0
    assert pacer.record_throttle() == 4.0
    assert pacer.record_throttle() == 4.0  # clamped to min_rate

    # Additive recovery after recover_after consecutive successes
    assert pacer.record_success() == 4.0
    assert pacer.record_success() == 4.0
    assert pacer.record_success() == 6.0

    # Global cooldown honoring Retry-After aborts promptly when stop_event is set
    pacer.record_throttle(retry_after=5.0)
    stop_event = threading.Event()
    timer = threading.Timer(0.05, stop_event.set)
    timer.start()
    t0 = time.monotonic()
    try:
        acquired = pacer.acquire(stop_event=stop_event)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert acquired is False
    assert elapsed < 1.0

    null_pacer = make_pacer(enabled=False)
    assert isinstance(null_pacer, NullPacer)
    assert null_pacer.acquire() is True
    assert null_pacer.acquire(stop_event=stop_event) is False


def test_retry_handles_google_http_error_requests_http_error_and_retry_after() -> None:
    # 1. googleapiclient.errors.HttpError-shaped error
    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
            self.status = status
            self._headers = headers or {}

        def get(self, key: str, default: Any = None) -> Any:
            return self._headers.get(key, default)

        def items(self):
            return self._headers.items()

    class _FakeGoogleHttpError(Exception):
        def __init__(self, status: int, content: bytes, headers: dict[str, str] | None = None) -> None:
            super().__init__(f"HTTP {status}")
            self.resp = _FakeResp(status, headers)
            self.content = content

    quota_err = _FakeGoogleHttpError(
        403,
        json.dumps({"error": {"errors": [{"reason": "userRateLimitExceeded"}], "message": "Rate"}}).encode(),
        {"Retry-After": "12"},
    )
    assert classify_error(quota_err) == ErrorClass.TRANSIENT
    st, reason, _msg, ra = parse_http_error(quota_err)
    assert st == 403
    assert reason == "userRateLimitExceeded"
    assert ra == 12.0

    perm_err = _FakeGoogleHttpError(
        403,
        json.dumps({"error": {"errors": [{"reason": "insufficientFilePermissions"}]}}).encode(),
    )
    assert classify_error(perm_err) == ErrorClass.FATAL_PERMISSION

    err_401 = _FakeGoogleHttpError(401, b"{}")
    assert classify_error(err_401) == ErrorClass.FATAL_PERMISSION

    # 2. requests.HTTPError
    req_resp = requests.Response()
    req_resp.status_code = 429
    req_resp._content = b'{"error": {"message": "Too many"}}'
    future_http_date = email.utils.formatdate(time.time() + 10.0, usegmt=True)
    req_resp.headers["Retry-After"] = future_http_date
    req_err = requests.HTTPError("429 Too Many Requests", response=req_resp)
    assert classify_error(req_err) == ErrorClass.TRANSIENT
    parsed_ra = parse_retry_after(req_err)
    assert parsed_ra is not None and 5.0 <= parsed_ra <= 11.0

    # 3. requests transient network exceptions + execute_with_retry
    assert classify_error(requests.exceptions.Timeout("read timed out")) == ErrorClass.TRANSIENT
    assert classify_error(requests.exceptions.ConnectionError("reset")) == ErrorClass.TRANSIENT
    assert classify_error(requests.exceptions.ChunkedEncodingError("chunk")) == ErrorClass.TRANSIENT

    attempts = 0
    events: list[RetryEvent] = []
    sleeps: list[float] = []

    def _flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise requests.exceptions.ReadTimeout("timed out")
        return "ok"

    result = execute_with_retry(
        _flaky,
        policy=RetryPolicy(max_attempts=4, base_delay=0.1, max_delay=1.0, jitter=False),
        on_event=events.append,
        sleep_fn=sleeps.append,
    )
    assert result == "ok"
    assert attempts == 3
    assert len(events) == 2
    assert sleeps == [0.1, 0.2]


def test_drive_auth_transient_retention_invalid_grant_and_nonblocking_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from google.auth.exceptions import RefreshError
    from core import drive_auth

    monkeypatch.setattr(drive_auth, "get_config_dir", lambda: tmp_path)
    mgr = drive_auth.DriveAuthManager(project_root=tmp_path)

    class _FakeCreds:
        def __init__(self, token: str = "tok-0", expired: bool = True) -> None:
            self.token = token
            self.refresh_token = "ref-tok"
            self.expired = expired
            self.valid = not expired
            self.refresh_calls = 0
            self.side_effect: Any = None

        def refresh(self, _req: Any) -> None:
            self.refresh_calls += 1
            if callable(self.side_effect):
                self.side_effect(self)
                return
            if isinstance(self.side_effect, BaseException):
                raise self.side_effect
            self.token = f"tok-{self.refresh_calls}"
            self.expired = False
            self.valid = True

        def to_json(self) -> str:
            return json.dumps(
                {
                    "token": self.token,
                    "refresh_token": self.refresh_token,
                    "client_id": "cid",
                    "client_secret": "csec",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            )

    creds = _FakeCreds()
    mgr._creds = creds
    mgr._active_email = "user@example.com"
    mgr._account_creds["user@example.com"] = creds

    # 1. Transient network error retains creds in memory
    creds.side_effect = requests.exceptions.ConnectionError("sleep wake")
    assert mgr.get_access_token_for_account("user@example.com") is None
    assert mgr._creds is creds
    assert "user@example.com" in mgr._account_creds

    # 2. Cold-start <5.0s monotonic does not block force_refresh_token
    creds.side_effect = None
    monkeypatch.setattr(drive_auth.time, "monotonic", lambda: 1.2)
    tok = mgr.force_refresh_token("")  # empty legacy email normalizes via active_email
    assert tok == "tok-2"

    # 3. Refresh runs outside self._lock so UI/read calls never block
    started = threading.Event()
    release = threading.Event()

    def _blocking_refresh(c: _FakeCreds) -> None:
        started.set()
        release.wait(timeout=2.0)
        c.token = "tok-unblocked"
        c.expired = False
        c.valid = True

    creds.side_effect = _blocking_refresh
    mgr._last_refresh_ts.clear()
    res_box: dict[str, Any] = {}
    t = threading.Thread(target=lambda: res_box.setdefault("tok", mgr.force_refresh_token("user@example.com")))
    t.start()
    assert started.wait(timeout=1.0)
    # Must not deadlock on self._lock while refresh is in-flight
    t0 = time.monotonic()
    assert mgr.get_active_email() == "user@example.com"
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert t.is_alive()
    release.set()
    t.join(timeout=2.0)
    assert res_box.get("tok") == "tok-unblocked"

    # 4. invalid_grant clears stored credentials
    creds.side_effect = RefreshError("invalid_grant: Token has been expired or revoked.")
    creds.expired = True
    creds.valid = False
    assert mgr.get_access_token_for_account("user@example.com") is None
    assert mgr._creds is None
    assert "user@example.com" not in mgr._account_creds


def _fake_pixel_auth(email: str = "user@example.com", token: str = "tok-1") -> Any:
    class _Auth:
        def get_active_email(self) -> str:
            return email

        def get_access_token_for_account(self, _acct: str = "") -> str:
            return token

        def force_refresh_token(self, _acct: str = "") -> str:
            return f"{token}-refreshed"

    return _Auth()


def test_pixel_cache_singleflight_six_worker_cap_and_cancel_pending(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    auth = _fake_pixel_auth()
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    active_lock = threading.Lock()
    active_count = 0
    max_active = 0
    calls_by_url: dict[str, int] = {}
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes, ctype: str = "image/png") -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"Content-Type": ctype}

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15,
            params: Any = None,
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            nonlocal active_count, max_active
            with active_lock:
                active_count += 1
                max_active = max(max_active, active_count)
                calls_by_url[url] = calls_by_url.get(url, 0) + 1
            try:
                time.sleep(0.05)
                return _FakeResp(200, png_bytes)
            finally:
                with active_lock:
                    active_count -= 1

    pacer = AdaptivePacer(max_rate=200.0, min_rate=50.0)
    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession, pacer=pacer)
    try:
        items = [
            {
                "id": f"file-item-{i:04d}",
                "thumbnailLink": f"https://lh3.googleusercontent.com/t-{i}=s220",
                "modifiedTimeRaw": "2026-12-10T10:00:00Z",
            }
            for i in range(12)
        ]
        server.register_items(items, account_email="user@example.com")

        # 1. Singleflight: 8 concurrent requests for file-item-0000 -> 1 upstream fetch
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(
                    lambda _: server.resolve_image("user@example.com", "file-item-0000", "2026-12-10T10:00:00Z", 400),
                    range(8),
                )
            )
        assert all(st == 200 for st, _ in results)
        assert calls_by_url["https://lh3.googleusercontent.com/t-0=s400"] == 1

        # 2. 6-worker cap across 11 distinct uncached files
        with ThreadPoolExecutor(max_workers=11) as pool:
            res_many = list(
                pool.map(
                    lambda idx: server.resolve_image(
                        "user@example.com", f"file-item-{idx:04d}", "2026-12-10T10:00:00Z", 400
                    ),
                    range(1, 12),
                )
            )
        assert all(st == 200 for st, _ in res_many)
        assert 1 <= max_active <= 6

        # 3. cancel_pending aborts cooldown wait on folder switch
        server._pacer.record_throttle(retry_after=5.0)
        server.register_items(
            [
                {
                    "id": "file-cancel-01",
                    "thumbnailLink": "https://lh3.googleusercontent.com/t-cancel=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                }
            ],
            account_email="user@example.com",
        )
        t0 = time.monotonic()
        timer = threading.Timer(0.05, server.cancel_pending)
        timer.start()
        try:
            st, _ = server.resolve_image("user@example.com", "file-cancel-01", "2026-12-10T10:00:00Z", 400)
        finally:
            timer.cancel()
        assert time.monotonic() - t0 < 1.0
        assert st == 503
    finally:
        server.shutdown()


def test_pixel_cache_resource_key_isolation_8h_expiry_hydration_and_negative_cache(
    tmp_path: Path,
) -> None:
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    auth = _fake_pixel_auth()
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    requests_log: list[tuple[str, dict[str, str]]] = []
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", ctype: str = "image/png") -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"Content-Type": ctype}

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15,
            params: dict[str, str] | None = None,
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            hdrs = dict(headers or {})
            requests_log.append((url, hdrs))
            if url == "https://www.googleapis.com/drive/v3/files/exp-0000001":
                return _FakeResp(
                    200,
                    json.dumps({"thumbnailLink": "https://lh3.googleusercontent.com/fresh-1=s220"}).encode(),
                    "application/json",
                )
            if url == "https://www.googleapis.com/drive/v3/files/cached-jpg-01":
                return _FakeResp(
                    200,
                    json.dumps({"thumbnailLink": "https://lh3.googleusercontent.com/hydrated=s220"}).encode(),
                    "application/json",
                )
            if url == "https://www.googleapis.com/drive/v3/files/dead-000001":
                return _FakeResp(200, json.dumps({"thumbnailLink": ""}).encode(), "application/json")
            if "expired-1" in url:
                return _FakeResp(403, b"expired url", "text/plain")
            if "dead-link" in url:
                return _FakeResp(410, b"gone", "text/plain")
            if "fresh-1" in url or "hydrated" in url:
                return _FakeResp(200, png_bytes, "image/png")
            return _FakeResp(404)

    server = PixelCacheServer(
        store=store,
        auth=auth,
        session_factory=_FakeSession,
        negative_cache_ttl=30.0,
    )
    try:
        server.register_items(
            [
                {
                    "id": "exp-0000001",
                    "thumbnailLink": "https://lh3.googleusercontent.com/expired-1=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                    "resourceKey": "rk-exp",
                },
                {
                    "id": "cached-jpg-01",
                    "name": "DSC0001.JPG",
                    "mimeType": "image/jpeg",
                    "thumbnailLink": "",
                    "from_cache": True,
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                    "resourceKey": "rk-cache",
                },
                {
                    "id": "dead-000001",
                    "thumbnailLink": "https://lh3.googleusercontent.com/dead-link=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                    "resourceKey": "rk-dead",
                },
            ],
            account_email="user@example.com",
        )

        # 1. 8-hour 403 expiry triggers single files.get (with ResourceKey) and recovers; CDN never gets ResourceKey
        st, payload = server.resolve_image("user@example.com", "exp-0000001", "2026-12-10T10:00:00Z", 400)
        assert st == 200 and payload is not None
        cdn_reqs = [h for u, h in requests_log if "googleusercontent.com" in u]
        api_reqs = [(u, h) for u, h in requests_log if "googleapis.com/drive/v3/files/exp-0000001" in u]
        assert len(api_reqs) == 1
        assert api_reqs[0][1]["X-Goog-Drive-Resource-Keys"] == "exp-0000001/rk-exp"
        assert all("X-Goog-Drive-Resource-Keys" not in h for h in cdn_reqs)

        # 2. from_cache: True JPEG hydrates on miss
        st2, payload2 = server.resolve_image("user@example.com", "cached-jpg-01", "2026-12-10T10:00:00Z", 400)
        assert st2 == 200 and payload2 is not None

        # 3. Confirmed missing after 410 + files.get -> negative-cached for ~30s -> repeated call makes 0 upstream requests
        st3, _ = server.resolve_image("user@example.com", "dead-000001", "2026-12-10T10:00:00Z", 400)
        assert st3 == 404
        assert server.get_thumb_status("dead-000001", "user@example.com") == "no_thumb"
        count_before = len(requests_log)
        st4, _ = server.resolve_image("user@example.com", "dead-000001", "2026-12-10T10:00:00Z", 400)
        assert st4 == 404
        assert len(requests_log) == count_before
    finally:
        server.shutdown()


def test_pixel_cache_429_aimd_and_503_transient_status(tmp_path: Path) -> None:
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    auth = _fake_pixel_auth()
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    pacer = AdaptivePacer(max_rate=20.0, min_rate=2.0, backoff=0.5, max_cooldown=0.05)

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self.content = b'{"error": {"message": "Rate limit"}}'
            self.headers = headers or {}

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15,
            params: Any = None,
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            return _FakeResp(429, {"Retry-After": "0.01"})

    server = PixelCacheServer(
        store=store,
        auth=auth,
        session_factory=_FakeSession,
        pacer=pacer,
        retry_policy=RetryPolicy(max_attempts=4, base_delay=0.01, max_delay=0.02, jitter=False),
    )
    try:
        server.register_items(
            [
                {
                    "id": "rate-000001",
                    "thumbnailLink": "https://lh3.googleusercontent.com/rate-1=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                }
            ],
            account_email="user@example.com",
        )
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/rate-000001?s=400")
        resp = conn.getresponse()
        resp.read()
        conn.close()

        assert resp.status == 503
        assert resp.getheader("Cache-Control") == "no-store"
        assert server.get_thumb_status("rate-000001", "user@example.com") == "transient_error"
        assert pacer.rate < 20.0
    finally:
        server.shutdown()


@pytest.mark.browser
def test_seam3_503_transient_error_retry_tile_vs_no_thumb_placeholder(tmp_path: Path) -> None:
    import io
    from PIL import Image
    from core.pixel_cache import PixelCacheServer, PixelCacheStore
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    auth = _fake_pixel_auth("photodrive@example.com")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (40, 120, 220)).save(buf, format="PNG")
    png_1x1 = buf.getvalue()
    should_recover = {"ok": False}

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", ctype: str = "image/png") -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"Content-Type": ctype}

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15,
            params: Any = None,
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            if should_recover["ok"]:
                return _FakeResp(200, png_1x1, "image/png")
            return _FakeResp(503, b"unavailable", "text/plain")

    server = PixelCacheServer(
        store=store,
        auth=auth,
        session_factory=_FakeSession,
        retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0, jitter=False),
    )
    items = [
        {
            "id": "err-503-item",
            "name": "flaky.jpg",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 1024,
            "modifiedTime": "2026-12-10 10:00",
            "modifiedTimeRaw": "2026-12-10T10:00:00Z",
            "thumbnailLink": "https://lh3.googleusercontent.com/flaky=s220",
            "hasThumbnail": True,
            "thumbnailVersion": "1",
            "shared": False,
        },
        {
            "id": "raw-missing-01",
            "name": "shot.cr3",
            "mimeType": "image/x-canon-cr3",
            "is_folder": False,
            "size": 2048,
            "modifiedTime": "2026-12-10 10:00",
            "modifiedTimeRaw": "2026-12-10T10:00:00Z",
            "thumbnailLink": "",
            "hasThumbnail": False,
            "thumbnailVersion": "1",
            "shared": False,
        },
    ]
    server.register_items(items, account_email="photodrive@example.com")

    state = default_initial_state()
    state["gallery_proxy"] = server.proxy_info()
    state["auth"]["accounts"] = [{"email": "photodrive@example.com", "active": True}]

    api_responses: dict[str, Any] = {
        "explorer_tree_children": {"ok": True, "folders": []},
        "explorer_quota": {"ok": True, "limit": 1000, "usage": 100},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "breadcrumbs": [{"id": "root", "name": "My Drive"}],
                "items": items,
            },
        },
        "gallery_thumb_status": {
            "ok": True,
            "file_id": "err-503-item",
            "status": "transient_error",
        },
    }

    try:
        with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses) as harness:
            page = harness.page
            retry_btn = page.locator('.pd-thumb-retry-btn[data-file-id="err-503-item"]')
            retry_btn.wait_for(state="visible", timeout=10000)

            # Permanent RAW placeholder rendered without retry button
            assert page.locator('.pd-thumb-retry-btn[data-file-id="raw-missing-01"]').count() == 0
            assert page.locator('.pd-no-thumb-placeholder').count() >= 1

            # Flip upstream to recover, click retry button, and verify image loads cleanly
            should_recover["ok"] = True
            retry_btn.click()
            img = page.locator('img[data-file-id="err-503-item"]')
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('img[data-file-id="err-503-item"]');
                    return Boolean(el && el.complete && el.naturalWidth > 0 && el.src.includes('retry='));
                }""",
                timeout=10000,
            )
            assert retry_btn.count() == 0
            assert img.is_visible()
    finally:
        server.shutdown()


def test_drive_auth_remove_account_during_refresh_and_revoked_quarantine(tmp_path: Path, monkeypatch):
    import threading
    from google.auth.exceptions import RefreshError
    import core.config as cfg
    from core.drive_auth import DriveAuthManager

    monkeypatch.setattr(cfg, "get_config_dir", lambda: tmp_path)
    mgr = DriveAuthManager(project_root=tmp_path)
    tp = mgr._account_token_path("race@example.com")
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("{}", encoding="utf-8")

    started = threading.Event()
    release = threading.Event()

    class _SlowCreds:
        expired = True
        valid = False
        refresh_token = "rt"
        token = "new_tok"

        def refresh(self, _req):
            started.set()
            release.wait(timeout=3.0)
            self.expired = False
            self.valid = True

        def to_json(self):
            return '{"token": "new_tok"}'

    with mgr._lock:
        mgr._active_email = "race@example.com"
        mgr._creds = _SlowCreds()
        mgr._account_creds["race@example.com"] = mgr._creds
        mgr._account_order = ["race@example.com"]

    res_box = {}
    t = threading.Thread(target=lambda: res_box.__setitem__("tok", mgr.get_access_token_for_account("race@example.com")), daemon=True)
    t.start()
    assert started.wait(timeout=2.0)

    mgr.remove_account("race@example.com")
    release.set()
    t.join(timeout=2.0)

    assert res_box["tok"] is None
    assert not tp.exists()

    # Revoked non-active account should quarantine token file so subsequent reads do zero network refreshes
    rev_tp = mgr._account_token_path("rev@example.com")
    rev_tp.write_text("{}", encoding="utf-8")
    mgr._account_profiles["rev@example.com"] = {"email": "rev@example.com", "name": "Revoked"}
    refresh_calls = {"n": 0}

    class _RevokedCreds:
        expired = True
        valid = False
        refresh_token = "rt"
        token = None

        def refresh(self, _req):
            refresh_calls["n"] += 1
            raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(mgr, "_load_creds_file", lambda p, persist_email="", allow_refresh=True: _RevokedCreds())
    assert mgr.get_access_token_for_account("rev@example.com") is None
    assert not rev_tp.exists()
    assert mgr.get_access_token_for_account("rev@example.com") is None
    assert refresh_calls["n"] == 1


def test_pacer_and_retry_edge_cases_capacity_cooldown_and_closed_stream():
    from datetime import datetime, timezone
    from core.pacer import AdaptivePacer, TokenBucket
    from core.retry import ErrorClass, RetryPolicy, execute_with_retry, parse_http_error, parse_retry_after

    bucket = TokenBucket(rate=2.0, capacity=2.0)
    with pytest.raises(ValueError, match="exceeds bucket capacity"):
        bucket.acquire(tokens=5.0)

    # AdaptivePacer re-checks cooldown after bucket wait
    pacer = AdaptivePacer(max_rate=2.0, min_rate=1.0, max_cooldown=5.0)
    assert pacer.acquire() is True
    assert pacer.acquire() is True  # drain bucket capacity=2

    def _trigger_cooldown():
        time.sleep(0.05)
        pacer.record_throttle(retry_after=0.35)

    t = threading.Thread(target=_trigger_cooldown, daemon=True)
    t.start()
    t0 = time.monotonic()
    assert pacer.acquire() is True
    assert (time.monotonic() - t0) >= 0.25
    t.join(timeout=1.0)

    # parse_retry_after rejects inf/nan and normalizes naive HTTP dates to UTC
    assert parse_retry_after({"Retry-After": "inf"}) is None
    assert parse_retry_after({"Retry-After": "nan"}) is None
    now_ts = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    delta = parse_retry_after({"Retry-After": "Fri, 11 Dec 2026 12:00:10"}, now=now_ts)
    assert delta is not None and 9.5 <= delta <= 10.5

    # Closed chunked response whose .content raises still classifies status_code
    class _BrokenResp:
        status_code = 503
        headers = {"Retry-After": "2"}
        @property
        def content(self):
            raise RuntimeError("The content for this response was already consumed")

    status, reason, _msg, ra = parse_http_error(requests.HTTPError("503", response=_BrokenResp()))
    assert status == 503
    assert reason == ""
    assert ra == 2.0

    # execute_with_retry caps Retry-After at policy.max_retry_after
    seen_delays: list[float] = []
    calls = {"n": 0}
    def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.HTTPError("429", response=type("R", (), {"status_code": 429, "headers": {"Retry-After": "9999"}, "content": b""})())
        return "ok"

    assert execute_with_retry(_flaky, policy=RetryPolicy(max_attempts=2, base_delay=0.0, max_delay=0.0, max_retry_after=1.5), sleep_fn=seen_delays.append) == "ok"
    assert seen_delays == [1.5]
    assert ErrorClass.TRANSIENT.value == "transient"


def test_pixel_cache_purge_account_and_clear_cache_ordering(tmp_path: Path) -> None:
    import main as app_main
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    auth = _fake_pixel_auth("acct-a@example.com", "tok-1")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    server = PixelCacheServer(store=store, auth=auth)
    try:
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        store.put("acct-a@example.com", "file-acct-a01", "v1", 400, png, "image/png")
        store.put("acct-b@example.com", "file-acct-b01", "v1", 400, png, "image/png")

        # Persisted index tracks hashed account_key
        from core.pixel_cache import normalize_account_key

        idx = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
        assert {e["account_key"] for e in idx["entries"]} == {
            normalize_account_key("acct-a@example.com"),
            normalize_account_key("acct-b@example.com"),
        }

        # Empty email purge must be a safe no-op (never wipes active account)
        stats_noop = server.purge_account("")
        assert stats_noop["count"] == 2

        # Purge account A leaves account B intact in memory and on disk
        server.register_items(
            [{"id": "file-acct-a01", "thumbnailLink": "https://lh3.googleusercontent.com/a=s220"}],
            account_email="acct-a@example.com",
        )
        server.register_items(
            [{"id": "file-acct-b01", "thumbnailLink": "https://lh3.googleusercontent.com/b=s220"}],
            account_email="acct-b@example.com",
        )
        server._thumb_status[("acct-a@example.com", "file-acct-a01")] = "ok"
        server._thumb_status[("acct-b@example.com", "file-acct-b01")] = "ok"
        server._negative_cache[("acct-a@example.com", "file-acct-a01")] = time.monotonic() + 30.0
        server._negative_cache[("acct-b@example.com", "file-acct-b01")] = time.monotonic() + 30.0

        after_purge = server.purge_account("acct-a@example.com")
        assert after_purge["count"] == 1
        assert store.get("acct-a@example.com", "file-acct-a01", "v1", 400) is None
        assert store.get("acct-b@example.com", "file-acct-b01", "v1", 400) is not None
        assert ("acct-a@example.com", "file-acct-a01") not in server._items
        assert ("acct-b@example.com", "file-acct-b01") in server._items
        assert ("acct-a@example.com", "file-acct-a01") not in server._thumb_status
        assert ("acct-b@example.com", "file-acct-b01") in server._thumb_status

        # gallery_clear_pixel_cache cancels pending and resets status/negative caches before clearing disk
        events: list[str] = []
        orig_cancel = server.cancel_pending
        orig_clear = store.clear

        def _spy_cancel() -> None:
            events.append("cancel")
            orig_cancel()

        def _spy_clear() -> dict[str, int]:
            events.append(f"clear:status={len(server._thumb_status)}:neg={len(server._negative_cache)}")
            return orig_clear()

        server.cancel_pending = _spy_cancel  # type: ignore[method-assign]
        store.clear = _spy_clear  # type: ignore[method-assign]

        class _DummyBridge(app_main.GalleryBridgeMixin):
            def __init__(self, px: PixelCacheServer) -> None:
                self._pixel_cache = px

        res = _DummyBridge(server).gallery_clear_pixel_cache()
        assert res["ok"] is True and res["count"] == 0
        assert events == ["cancel", "clear:status=0:neg=0"]
    finally:
        server.shutdown()


def test_pixel_cache_future_timeout_shutdown_race_and_handler_bound(tmp_path: Path) -> None:
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    auth = _fake_pixel_auth("user@example.com", "tok-1")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    release = threading.Event()

    class _SlowResp:
        def __init__(self) -> None:
            self.status_code = 200
            self.content = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
            self.headers = {"Content-Type": "image/png"}

        def iter_content(self, chunk_size: int = 65536):
            yield self.content

        def close(self) -> None:
            pass

    class _SlowSession:
        def get(self, url: str, **kwargs: Any) -> _SlowResp:
            release.wait(timeout=2.0)
            return _SlowResp()

    server = PixelCacheServer(
        store=store,
        auth=auth,
        session_factory=_SlowSession,
        future_timeout=0.1,
        max_concurrent_requests=2,
    )
    try:
        server.register_items(
            [{"id": "slow-item-001", "thumbnailLink": "https://lh3.googleusercontent.com/slow=s220"}],
            account_email="user@example.com",
        )
        # 1. future.result timeout returns 503 promptly
        t0 = time.monotonic()
        st, payload = server.resolve_image("user@example.com", "slow-item-001", "", 400)
        assert st == 503 and payload is None
        assert time.monotonic() - t0 < 1.0

        # 2. Saturated handler semaphore returns 503 + no-store cleanly
        assert server._httpd._conn_sem.acquire(blocking=False)
        assert server._httpd._conn_sem.acquire(blocking=False)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn.request("GET", f"/v1/{server.token}/img/user@example.com/slow-item-001?s=400")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 503
            assert resp.getheader("Cache-Control") == "no-store"
            conn.close()
        finally:
            server._httpd._conn_sem.release()
            server._httpd._conn_sem.release()
    finally:
        release.set()
        server.shutdown()

    # 3. submit() after shutdown() returns 503 cleanly instead of raising RuntimeError
    server.register_items(
        [{"id": "after-stop-001", "thumbnailLink": "https://lh3.googleusercontent.com/after=s220"}],
        account_email="user@example.com",
    )
    st_after, payload_after = server.resolve_image("user@example.com", "after-stop-001", "", 400)
    assert st_after == 503 and payload_after is None

    # Also verify direct executor submit race bypassing _shutdown_event guard returns 503
    server._shutdown_event.clear()
    st_race, payload_race = server.resolve_image("user@example.com", "after-stop-001", "", 400)
    assert st_race == 503 and payload_race is None
