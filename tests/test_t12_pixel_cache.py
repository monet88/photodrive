"""Seam 1 and Seam 3 tests for Ticket #12: Pixel Cache proxy & partitioned disk LRU."""

from __future__ import annotations

import http.client
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.pixel_cache import (
    PixelCacheServer,
    PixelCacheStore,
    build_thumbnail_fallback_urls,
    rewrite_thumbnail_url,
)
from core.retry import RetryPolicy


def _png_bytes(tag: bytes = b"a", pad: int = 0) -> bytes:
    """Return minimal valid-looking PNG-prefixed bytes of controllable size."""
    header = b"\x89PNG\r\n\x1a\n" + tag
    if pad > len(header):
        return header + (b"x" * (pad - len(header)))
    return header


def _fake_auth(active_email: str = "primary@example.com", token: str = "tok-1") -> MagicMock:
    auth = MagicMock()
    auth.get_active_email.return_value = active_email
    auth.get_access_token_for_account.return_value = token
    auth.force_refresh_token.return_value = "tok-refreshed"
    return auth


def test_rewrite_thumbnail_url_handles_fife_and_docs_vt_and_preserves_aspect() -> None:
    assert (
        rewrite_thumbnail_url("https://lh3.googleusercontent.com/drive-storage/abc=s220", 400)
        == "https://lh3.googleusercontent.com/drive-storage/abc=s400"
    )
    assert (
        rewrite_thumbnail_url("https://lh4.googleusercontent.com/xyz=s220-c", 2048)
        == "https://lh4.googleusercontent.com/xyz=s2048"
    )
    assert (
        rewrite_thumbnail_url("https://lh5.ggpht.com/tok", 400)
        == "https://lh5.ggpht.com/tok=s400"
    )
    assert (
        rewrite_thumbnail_url(
            "https://docs.google.com/feeds/vt?gd=true&id=123&sz=s220", 2048
        )
        == "https://docs.google.com/feeds/vt?gd=true&id=123&sz=s2048"
    )
    assert (
        rewrite_thumbnail_url("https://example.com/custom/thumb.jpg", 2048)
        == "https://example.com/custom/thumb.jpg"
    )
    fallbacks = build_thumbnail_fallback_urls(
        "https://lh3.googleusercontent.com/abc=s220", 2048
    )
    assert fallbacks == [
        "https://lh3.googleusercontent.com/abc=s2048",
        "https://lh3.googleusercontent.com/abc=s1600",
        "https://lh3.googleusercontent.com/abc=s220",
    ]


def test_store_partitioned_lru_survives_restart_and_sweeps_orphan_temps(tmp_path: Path) -> None:
    orphan = tmp_path / "grid_abc.bin.tmp.deadbeef"
    orphan.write_bytes(b"orphan")

    auth = _fake_auth("Team@Example.com")
    # 100 bytes for grid, 200 bytes for lightbox (1/3 + 2/3 ratio)
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth, pool_caps_bytes=(100, 200))
    assert not orphan.exists()

    # Empty legacy account_email resolves to normalized active email
    acct_empty = store.normalize_account("")
    acct_explicit = store.normalize_account("Team@Example.com")
    acct_other = store.normalize_account("secondary@example.com")
    assert acct_empty == acct_explicit == "team@example.com"
    assert acct_other == "secondary@example.com"

    # Fill grid pool: f1 (40B), f2 (40B), touch f1, add f3 (40B) -> f2 evicted, f1+f3 kept
    store.put(acct_empty, "file-000001", "v1", 400, _png_bytes(b"1", 40), "image/png")
    store.put(acct_empty, "file-000002", "v1", 400, _png_bytes(b"2", 40), "image/png")
    assert store.get(acct_empty, "file-000001", "v1", 400) is not None
    store.put(acct_empty, "file-000003", "v1", 400, _png_bytes(b"3", 40), "image/png")

    assert store.get(acct_empty, "file-000002", "v1", 400) is None
    assert store.get(acct_empty, "file-000001", "v1", 400) is not None
    assert store.get(acct_empty, "file-000003", "v1", 400) is not None

    # Lightbox pool is independent and does not evict grid
    store.put(acct_other, "file-000001", "v1", 2048, _png_bytes(b"L1", 120), "image/png")
    stats = store.stats()
    assert stats["grid_bytes"] == 80
    assert stats["lightbox_bytes"] == 120
    assert stats["used_bytes"] == 200
    assert stats["count"] == 3
    assert stats["max_mb"] == 150

    # Restart: reload from disk
    reloaded = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth, pool_caps_bytes=(100, 200))
    assert reloaded.get(acct_empty, "file-000001", "v1", 400) is not None
    assert reloaded.get(acct_other, "file-000001", "v1", 2048) is not None
    assert reloaded.stats()["count"] == 3

    # Clamping and clear()
    reloaded.set_max_mb(999)
    assert reloaded.stats()["max_mb"] == 200
    reloaded.set_max_mb(10)
    assert reloaded.stats()["max_mb"] == 100
    cleared = reloaded.clear()
    assert cleared["used_bytes"] == 0
    assert cleared["count"] == 0


def test_server_security_headers_etag_304_and_windowed_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = _fake_auth("user@example.com", "secret-bearer")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)

    captured_calls: list[tuple[str, dict[str, str]]] = []
    img_data = _png_bytes(b"img1", 32)

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", ctype: str = "image/png") -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"Content-Type": ctype}
            self.closed = False

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            self.closed = True

    class _FakeSession:
        def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: int = 15,
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            captured_calls.append((url, dict(headers or {})))
            return _FakeResp(200, img_data, "image/png")

    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession)
    try:
        server.register_items(
            [
                {
                    "id": "file-000001",
                    "thumbnailLink": "https://lh3.googleusercontent.com/abc=s220",
                    "thumbnailVersion": "42",
                    "resourceKey": "rk-9",
                }
            ],
            account_email="user@example.com",
        )
        assert server.base_url.startswith("http://127.0.0.1:")

        # Simulate PyInstaller --windowed where sys.stderr is None
        monkeypatch.setattr(sys, "stderr", None)

        # 1. Invalid token -> 403
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/v1/wrong-token/img/user@example.com/file-000001?s=400&v=42")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 2. Invalid Host header -> 403
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.putrequest("GET", f"/v1/{server.token}/img/user@example.com/file-000001?s=400&v=42", skip_host=True)
        conn.putheader("Host", "evil.example.com")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 3. Valid request -> 200 with security/cache headers + Bearer + ResourceKey upstream
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        path = f"/v1/{server.token}/img/user@example.com/file-000001?s=400&v=42"
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert body == img_data
        assert resp.getheader("Content-Type") == "image/png"
        assert resp.getheader("Content-Length") == str(len(img_data))
        assert resp.getheader("Cache-Control") == "private, max-age=86400, immutable"
        assert resp.getheader("X-Content-Type-Options") == "nosniff"
        assert resp.getheader("Cross-Origin-Resource-Policy") == "cross-origin"
        etag = resp.getheader("ETag")
        assert etag
        assert len(captured_calls) == 1
        assert captured_calls[0][0] == "https://lh3.googleusercontent.com/abc=s400"
        assert captured_calls[0][1]["Authorization"] == "Bearer secret-bearer"
        assert "X-Goog-Drive-Resource-Keys" not in captured_calls[0][1]

        # 4. Keep-alive reuse + If-None-Match -> 304 Not Modified (no second upstream call)
        conn.request("GET", path, headers={"If-None-Match": etag})
        resp304 = conn.getresponse()
        resp304.read()
        assert resp304.status == 304
        assert len(captured_calls) == 1
        conn.close()
    finally:
        server.shutdown()


def test_server_fallback_chain_401_refresh_and_no_thumb_404(tmp_path: Path) -> None:
    auth = _fake_auth("user@example.com", "expired-tok")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    seen_urls: list[str] = []
    seen_auths: list[str] = []
    preview_bytes = _png_bytes(b"1600", 24)

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes = b"", ctype: str = "image/jpeg") -> None:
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
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            seen_urls.append(url)
            tok = (headers or {}).get("Authorization", "")
            seen_auths.append(tok)
            if tok == "Bearer expired-tok":
                return _FakeResp(401)
            if url.endswith("=s2048"):
                return _FakeResp(404)
            if url.endswith("=s1600"):
                return _FakeResp(200, preview_bytes, "image/jpeg")
            return _FakeResp(200, preview_bytes, "image/jpeg")

    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession)
    try:
        server.register_items(
            [
                {
                    "id": "raw-0000001",
                    "thumbnailLink": "",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                },
                {
                    "id": "photo-00001",
                    "thumbnailLink": "https://lh3.googleusercontent.com/p1=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                },
            ],
            account_email="user@example.com",
        )

        # Missing thumbnail -> 404 + X-PhotoDrive-No-Thumb: 1 + status "no_thumb"
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/raw-0000001?s=400")
        r_missing = conn.getresponse()
        r_missing.read()
        assert r_missing.status == 404
        assert r_missing.getheader("X-PhotoDrive-No-Thumb") == "1"
        assert r_missing.getheader("Cache-Control") == "no-store"
        assert server.get_thumb_status("raw-0000001", "user@example.com") == "no_thumb"

        # 401 refresh + =s2048 -> =s1600 fallback
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/photo-00001?s=2048")
        r_ok = conn.getresponse()
        body = r_ok.read()
        assert r_ok.status == 200
        assert body == preview_bytes
        assert server.get_thumb_status("photo-00001", "user@example.com") == "ok"
        assert seen_urls == [
            "https://lh3.googleusercontent.com/p1=s2048",
            "https://lh3.googleusercontent.com/p1=s2048",
            "https://lh3.googleusercontent.com/p1=s1600",
        ]
        assert seen_auths[0] == "Bearer expired-tok"
        assert seen_auths[1] == "Bearer tok-refreshed"
        conn.close()
    finally:
        server.shutdown()


def test_app_bridge_pixel_cache_lifecycle_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main as app_main

    cfg_dir = tmp_path / "cfg"
    cache_dir = tmp_path / "pixel_cache"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr("core.config.get_config_dir", lambda: cfg_dir)
    monkeypatch.setattr("core.config.get_pixel_cache_dir", lambda: cache_dir)
    monkeypatch.setattr("core.pixel_cache.get_pixel_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(app_main, "get_config_dir", lambda: cfg_dir)
    monkeypatch.setattr(app_main, "set_autostart", lambda _enabled: None)

    bridge = app_main.AppBridge()
    try:
        init_state = bridge.get_initial_state()
        proxy = init_state["gallery_proxy"]
        assert proxy["base_url"].startswith("http://127.0.0.1:")
        assert len(proxy["token"]) >= 32
        assert bridge.gallery_proxy_info() == proxy

        res = bridge.save_user_settings({"pixel_cache_max_mb": 180})
        assert res["ok"] is True
        stats = bridge.gallery_pixel_cache_stats()
        assert stats["ok"] is True
        assert stats["max_mb"] == 180

        cleared = bridge.gallery_clear_pixel_cache()
        assert cleared["ok"] is True
        assert cleared["used_bytes"] == 0
    finally:
        bridge.shutdown()


@pytest.mark.browser
def test_seam3_proxy_urls_no_crossorigin_and_settings_controls(tmp_path: Path) -> None:
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    auth = _fake_auth("photodrive@example.com")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00"
        b"\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    store.put("photodrive@example.com", "img-0000001", "7", 400, png_1x1, "image/png")
    store.put("second@example.com", "img-0000001", "7", 400, png_1x1, "image/png")
    server = PixelCacheServer(store=store, auth=auth)

    state = default_initial_state()
    state["gallery_proxy"] = server.proxy_info()
    state["auth"]["accounts"] = [
        {"email": "photodrive@example.com", "active": True},
        {"email": "second@example.com", "active": False},
    ]

    api_responses: dict[str, Any] = {
        "explorer_tree_children": {"ok": True, "folders": []},
        "explorer_quota": {"ok": True, "limit": 1000, "usage": 100},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "breadcrumbs": [{"id": "root", "name": "My Drive"}],
                "items": [
                    {
                        "id": "img-0000001",
                        "name": "photo.jpg",
                        "mimeType": "image/jpeg",
                        "is_folder": False,
                        "size": 1024,
                        "modifiedTime": "2026-12-10 10:00",
                        "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                        "thumbnailLink": "https://lh3.googleusercontent.com/p1=s220",
                        "hasThumbnail": True,
                        "thumbnailVersion": "7",
                        "shared": False,
                    }
                ],
            },
        },
        "gallery_pixel_cache_stats": {
            "ok": True,
            "used_bytes": 5 * 1024 * 1024,
            "grid_bytes": 2 * 1024 * 1024,
            "lightbox_bytes": 3 * 1024 * 1024,
            "max_mb": 150,
            "count": 4,
        },
        "gallery_clear_pixel_cache": {
            "ok": True,
            "used_bytes": 0,
            "grid_bytes": 0,
            "lightbox_bytes": 0,
            "max_mb": 150,
            "count": 0,
        },
        "save_user_settings": {"ok": True},
    }

    try:
        with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses) as h:
            page = h.page
            assert page is not None

            # Single-pane thumbnail uses loopback proxy URL without crossorigin, with referrerpolicy, and no inline onerror
            page.wait_for_selector("#explorerList img.exp-thumb-img", state="attached")
            img = page.locator("#explorerList img.exp-thumb-img").first
            src = img.get_attribute("src") or ""
            assert src == f"{server.base_url}/v1/{server.token}/img/photodrive%40example.com/img-0000001?s=400&v=7"
            assert img.get_attribute("crossorigin") is None
            assert img.get_attribute("referrerpolicy") == "no-referrer"
            assert img.get_attribute("onerror") is None

            # Dual-pane secondary account passes second@example.com
            page.click('button.exp-layout-btn[data-layout="dual"]')
            page.wait_for_selector("#dualRightList img", state="attached")
            right_img = page.locator("#dualRightList img").first
            right_src = right_img.get_attribute("src") or ""
            assert right_src == f"{server.base_url}/v1/{server.token}/img/second%40example.com/img-0000001?s=400&v=7"
            assert right_img.get_attribute("crossorigin") is None
            assert right_img.get_attribute("referrerpolicy") == "no-referrer"
            assert right_img.get_attribute("onerror") is None

            # Settings modal: live usage, 100-200 MB limit, and Clear button
            page.click("#settingsBtn")
            page.wait_for_selector("#pdPixelCacheSection", state="visible")
            assert "5.0 MB / 150 MB (4 mục)" in (page.text_content("#pdPixelCacheUsageText") or "")

            page.fill("#pdPixelCacheMaxMbInput", "180")
            page.click("#saveSettingsBtn")
            save_calls = h.api_calls("save_user_settings")
            assert save_calls
            assert save_calls[-1]["args"][0]["pixel_cache_max_mb"] == 180

            page.click("#settingsBtn")
            page.click("#pdClearPixelCacheBtn")
            page.wait_for_function(
                "() => (document.getElementById('pdPixelCacheUsageText')?.textContent || '').includes('0.0 MB')"
            )
            clear_calls = h.api_calls("gallery_clear_pixel_cache")
            assert len(clear_calls) == 1
            assert not h.page_errors
            assert not h.console_errors
    finally:
        server.shutdown()


def test_loopback_server_swallows_connection_aborted_when_stderr_none(tmp_path: Path, monkeypatch):
    import socket
    import requests
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    store = PixelCacheStore(cache_dir=tmp_path / "px", max_mb=100)
    srv = PixelCacheServer(store=store)
    try:
        monkeypatch.setattr(sys, "stderr", None)
        # Connect and immediately RST/close socket without sending HTTP request
        sock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        sock.close()
        # Verify server still responds normally afterward
        resp = requests.get(f"{srv.base_url}/bad", timeout=2.0)
        assert resp.status_code == 404
        # Directly invoke handle_error with sys.stderr=None to ensure sys is imported and never raises NameError
        try:
            raise ConnectionAbortedError("client aborted")
        except ConnectionAbortedError:
            srv._httpd.handle_error(None, ("127.0.0.1", 12345))
        try:
            raise RuntimeError("unexpected handler boom")
        except RuntimeError:
            srv._httpd.handle_error(None, ("127.0.0.1", 12345))
    finally:
        srv.shutdown()


def test_pixel_cache_rejects_svg_adds_csp_evicts_both_pools_and_sweeps_orphans(tmp_path: Path):
    from urllib.parse import urlsplit
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes, ctype: str) -> None:
            self.status_code = status_code
            self.content = content
            self.headers = {"Content-Type": ctype, "Content-Length": str(len(content))}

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
            stream: bool = False,
            allow_redirects: bool = True,
        ) -> _FakeResp:
            if "/svg" in url:
                return _FakeResp(
                    200,
                    b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
                    "image/svg+xml",
                )
            return _FakeResp(200, b"\xff\xd8\xff\xe0" + b"J" * 32, "image/jpeg")

    cache_dir = tmp_path / "px_sec"
    store = PixelCacheStore(cache_dir=cache_dir, max_mb=200)
    srv = PixelCacheServer(store=store, session_factory=_FakeSession)
    try:
        srv.register_items(
            [
                {"id": "svg-0000001", "thumbnailLink": "https://lh3.googleusercontent.com/svg=s220", "thumbnailVersion": "1"},
                {"id": "jpg-0000001", "thumbnailLink": "https://lh3.googleusercontent.com/jpg=s220", "thumbnailVersion": "1"},
            ],
            account_email="a@example.com",
        )

        def _direct_get(url: str):
            parts = urlsplit(url)
            conn = http.client.HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=5.0)
            conn.request("GET", parts.path + (f"?{parts.query}" if parts.query else ""), headers={"Host": f"{parts.hostname}:{parts.port}"})
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            status = resp.status
            conn.close()
            return status, hdrs, body

        s_svg, _, _ = _direct_get(srv.image_url("svg-0000001", size=400, account_email="a@example.com", version="1"))
        assert s_svg == 503
        assert store.stats()["count"] == 0

        s_jpg, h_jpg, _ = _direct_get(srv.image_url("jpg-0000001", size=400, account_email="a@example.com", version="1"))
        assert s_jpg == 200
        # AdGuard LSP on Windows dev machines may augment CSP on loopback HTTP; check sandbox token + exact header when unmodified
        csp = h_jpg.get("content-security-policy") or ""
        assert "sandbox" in csp
        if "local.adguard.org" not in csp:
            assert csp == "default-src 'none'; sandbox"

        # Both grid and lightbox must evict independently when shrinking max_mb
        store._pool_caps_override = (1024, 2048)
        store.put("a@example.com", "grid-item-1", "1", 400, b"a" * 900, "image/jpeg")
        store.put("a@example.com", "grid-item-2", "1", 400, b"b" * 900, "image/jpeg")
        store.put("a@example.com", "lb-item-001", "1", 2048, b"c" * 1800, "image/jpeg")
        store._pool_caps_override = None
        store._pools["grid"]["gk"] = {"key": "gk", "pool": "grid", "rel": "grid_gk.bin", "size_bytes": 40 * 1024 * 1024, "content_type": "image/jpeg", "etag": '"1"'}
        store._pool_bytes["grid"] = 40 * 1024 * 1024
        store._pools["lightbox"]["lk"] = {"key": "lk", "pool": "lightbox", "rel": "lightbox_lk.bin", "size_bytes": 80 * 1024 * 1024, "content_type": "image/jpeg", "etag": '"2"'}
        store._pool_bytes["lightbox"] = 80 * 1024 * 1024
        stats = store.set_max_mb(100)
        assert stats["grid_bytes"] <= (100 * 1024 * 1024) // 3
        assert stats["lightbox_bytes"] <= (100 * 1024 * 1024) - ((100 * 1024 * 1024) // 3)

        # Orphan .bin files must be swept on clear() and _load_index()
        orphan = cache_dir / "grid_orphan_dead.bin"
        orphan.write_bytes(b"orphan")
        assert orphan.exists()
        store.clear()
        assert not orphan.exists()
    finally:
        srv.shutdown()


def test_upstream_host_allowlist_redirects_and_bearer_isolation(tmp_path: Path) -> None:
    auth = _fake_auth("user@example.com", "secret-tok")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    calls: list[tuple[str, dict[str, str], bool, bool]] = []
    responses: list[Any] = []
    img = _png_bytes(b"ok", 32)

    class _FakeResp:
        def __init__(self, status: int, content: bytes = b"", headers: dict[str, str] | None = None) -> None:
            self.status_code = status
            self.content = content
            self.headers = dict(headers or {})
            self.closed = False

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            self.closed = True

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
            resp = _FakeResp(404) if not responses else responses.pop(0)
            calls.append((url, dict(headers or {}), stream, allow_redirects))
            return resp

    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession)
    try:
        bad_urls = [
            "http://lh3.googleusercontent.com/insecure=s220",
            "https://evil.example.com/thumb=s220",
            "https://lh3.googleusercontent.com@evil.example.com/thumb=s220",
            "https://lh3.googleusercontent.com:8443/thumb=s220",
            "https://script.googleusercontent.com/macros/echo?user_content_key=x",
            "https://evil-bucket.storage.googleapis.com/thumb.png",
        ]
        for idx, bad_url in enumerate(bad_urls):
            fid = f"bad-host-{idx:04d}"
            server.register_items([{"id": fid, "thumbnailLink": bad_url}], account_email="user@example.com")
            st, _ = server.resolve_image("user@example.com", fid, "", 400)
            assert st == 404
        assert calls == []

        # Redirect to evil host must NOT be followed and must close response handle
        evil_redir = _FakeResp(302, headers={"Location": "https://evil.example.com/steal"})
        responses.append(evil_redir)
        server.register_items(
            [{"id": "redir-evil-01", "thumbnailLink": "https://lh3.googleusercontent.com/r1=s220"}],
            account_email="user@example.com",
        )
        st, _ = server.resolve_image("user@example.com", "redir-evil-01", "", 400)
        assert st == 404
        assert evil_redir.closed is True
        assert all("evil.example.com" not in u for u, _, _, _ in calls)
        assert all(stream is True and allow_redirects is False for _, _, stream, allow_redirects in calls)

        # Redirect to allowlisted Google host succeeds
        calls.clear()
        good_redir = _FakeResp(302, headers={"Location": "https://lh5.ggpht.com/final=s400"})
        good_img = _FakeResp(200, content=img, headers={"Content-Type": "image/png", "Content-Length": str(len(img))})
        responses.extend([good_redir, good_img])
        server.register_items(
            [{"id": "redir-good-01", "thumbnailLink": "https://lh3.googleusercontent.com/r2=s220"}],
            account_email="user@example.com",
        )
        st2, payload2 = server.resolve_image("user@example.com", "redir-good-01", "", 400)
        assert st2 == 200 and payload2 is not None and payload2[0] == img
        assert good_redir.closed is True and good_img.closed is True
        assert calls[0][0] == "https://lh3.googleusercontent.com/r2=s400"
        assert calls[1][0] == "https://lh5.ggpht.com/final=s400"
    finally:
        server.shutdown()


def test_upstream_streaming_byte_caps_and_closes_every_handle(tmp_path: Path) -> None:
    auth = _fake_auth("user@example.com", "old-tok")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth, pool_caps_bytes=(64, 128))
    handles: list[Any] = []
    responses: list[Any] = []

    class _StreamResp:
        def __init__(
            self,
            status_code: int,
            chunks: list[bytes],
            headers: dict[str, str],
            *,
            forbid_iter: bool = False,
        ) -> None:
            self.status_code = status_code
            self._chunks = chunks
            self.headers = headers
            self.closed = False
            self.iter_called = False
            self.forbid_iter = forbid_iter

        def iter_content(self, chunk_size: int = 65536):
            self.iter_called = True
            if self.forbid_iter:
                raise AssertionError("Should abort on Content-Length before iterating stream")
            yield from self._chunks

        @property
        def content(self) -> bytes:
            raise AssertionError("Must stream via iter_content, never buffer resp.content")

        def close(self) -> None:
            self.closed = True

    class _FakeSession:
        def get(self, url: str, **kwargs: Any) -> _StreamResp:
            assert kwargs.get("stream") is True
            assert kwargs.get("allow_redirects") is False
            resp = responses.pop(0)
            handles.append(resp)
            return resp

    server = PixelCacheServer(
        store=store,
        auth=auth,
        session_factory=_FakeSession,
        retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0, jitter=False),
    )
    try:
        # 1. Content-Length exceeding grid cap (64B) aborts before iter_content
        big_cl = _StreamResp(200, [b"x" * 100], {"Content-Type": "image/png", "Content-Length": "100"}, forbid_iter=True)
        responses.append(big_cl)
        server.register_items(
            [{"id": "big-cl-00001", "thumbnailLink": "https://lh3.googleusercontent.com/cl=s220"}],
            account_email="user@example.com",
        )
        assert server.resolve_image("user@example.com", "big-cl-00001", "", 400)[0] == 503
        assert big_cl.closed is True and big_cl.iter_called is False

        # 2. Missing Content-Length with chunked body exceeding cap aborts mid-stream
        big_chunked = _StreamResp(200, [b"a" * 40, b"b" * 40, b"c" * 40], {"Content-Type": "image/png"})
        responses.append(big_chunked)
        server.register_items(
            [{"id": "big-ch-00001", "thumbnailLink": "https://lh3.googleusercontent.com/ch=s220"}],
            account_email="user@example.com",
        )
        assert server.resolve_image("user@example.com", "big-ch-00001", "", 400)[0] == 503
        assert big_chunked.closed is True

        # 3. 401 retry closes BOTH the initial 401 response and the retried response
        r401 = _StreamResp(401, [], {"Content-Type": "text/plain"})
        r_ok = _StreamResp(200, [_png_bytes(b"z", 20)], {"Content-Type": "image/png", "Content-Length": "20"})
        responses.extend([r401, r_ok])
        server.register_items(
            [{"id": "retry-401-01", "thumbnailLink": "https://lh3.googleusercontent.com/401=s220"}],
            account_email="user@example.com",
        )
        st, payload = server.resolve_image("user@example.com", "retry-401-01", "", 400)
        assert st == 200 and payload is not None
        assert r401.closed is True and r_ok.closed is True
        assert all(h.closed for h in handles)
    finally:
        server.shutdown()


def test_drive_id_and_resource_key_validation_and_origin_send_error(tmp_path: Path) -> None:
    import main as app_main

    auth = _fake_auth("user@example.com", "tok-1")
    store = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth)
    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, status: int, content: bytes = b"", ctype: str = "application/json") -> None:
            self.status_code = status
            self.content = content
            self.headers = {"Content-Type": ctype}

        def iter_content(self, chunk_size: int = 65536):
            if self.content:
                yield self.content

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> _FakeResp:
            seen_headers.append(dict(headers or {}))
            if "googleapis.com" in url:
                return _FakeResp(200, b'{"thumbnailLink":"https://lh3.googleusercontent.com/ok=s220"}')
            return _FakeResp(403, b"expired", "text/plain")

    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession)
    try:
        # Invalid Drive ID rejected in resolve_image, image_url, and HTTP route
        assert server.image_url("short", 400, "user@example.com") == ""
        assert server.resolve_image("user@example.com", "short", "", 400) == (400, None)
        assert server.resolve_image("user@example.com", "../etc/passwd", "", 400) == (400, None)

        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/short?s=400")
        r_bad_id = conn.getresponse()
        r_bad_id.read()
        assert r_bad_id.status == 400
        assert r_bad_id.getheader("Cache-Control") == "no-store"

        # Untrusted http/https Origin rejected with 403; null Origin allowed
        for bad_origin in ("http://evil.example.com", "https://evil.example.com", "http://localhost:3000"):
            conn.request(
                "GET",
                f"/v1/{server.token}/img/user@example.com/valid-id-001?s=400",
                headers={"Origin": bad_origin},
            )
            r_orig = conn.getresponse()
            r_orig.read()
            assert r_orig.status == 403
            assert r_orig.getheader("Cache-Control") == "no-store"

        conn.request(
            "GET",
            f"/v1/{server.token}/img/user@example.com/valid-id-001?s=400",
            headers={"Origin": "null"},
        )
        r_null = conn.getresponse()
        r_null.read()
        assert r_null.status == 404  # allowed past Origin guard

        # send_error override returns empty body + no-store
        conn.putrequest("POST", "/bad")
        conn.endheaders()
        r_err = conn.getresponse()
        err_body = r_err.read()
        assert r_err.status == 501
        assert err_body == b""
        assert r_err.getheader("Cache-Control") == "no-store"
        conn.close()

        # Invalid resource key is dropped and never sent in X-Goog-Drive-Resource-Keys header
        server.register_items(
            [
                {
                    "id": "rk-bad-item01",
                    "thumbnailLink": "https://lh3.googleusercontent.com/rk=s220",
                    "resourceKey": "rk\r\nX-Injected: 1",
                }
            ],
            account_email="user@example.com",
        )
        server.resolve_image("user@example.com", "rk-bad-item01", "", 400)
        assert all("X-Goog-Drive-Resource-Keys" not in h for h in seen_headers)

        # Bridge gallery_thumb_status validates Drive ID
        class _DummyBridge(app_main.GalleryBridgeMixin):
            def __init__(self, px: PixelCacheServer) -> None:
                self._pixel_cache = px

        bad_res = _DummyBridge(server).gallery_thumb_status("../bad", "user@example.com")
        assert bad_res["ok"] is False
        assert bad_res["status"] == "no_thumb"
    finally:
        server.shutdown()


def test_tampered_index_rejects_traversal_mismatch_and_symlinks(tmp_path: Path) -> None:
    import json

    cache_dir = tmp_path / "px_idx"
    cache_dir.mkdir()
    outside = tmp_path / "secret.bin"
    outside.write_bytes(b"SECRET")

    valid_key = PixelCacheStore.make_key("a@example.com", "valid-id-001", "v1", 400)
    other_key = PixelCacheStore.make_key("a@example.com", "other-id-002", "v1", 400)
    sub_dir = cache_dir / "sub"
    sub_dir.mkdir()
    (sub_dir / f"grid_{valid_key}.bin").write_bytes(b"SUB")
    (cache_dir / f"grid_{other_key}.bin").write_bytes(b"OTHER")
    (cache_dir / "grid_nothex.bin").write_bytes(b"BAD")

    sym_key = PixelCacheStore.make_key("a@example.com", "sym-item-003", "v1", 400)
    sym_path = cache_dir / f"grid_{sym_key}.bin"
    has_symlink = False
    try:
        sym_path.symlink_to(outside)
        has_symlink = True
    except OSError:
        has_symlink = False

    entries = [
        {"key": valid_key, "pool": "grid", "rel": "../secret.bin", "content_type": "image/png"},
        {"key": valid_key, "pool": "grid", "rel": f"sub/grid_{valid_key}.bin", "content_type": "image/png"},
        {"key": valid_key, "pool": "grid", "rel": f"grid_{other_key}.bin", "content_type": "image/png"},
        {"key": valid_key, "pool": "lightbox", "rel": f"grid_{valid_key}.bin", "content_type": "image/png"},
        {"key": "nothex", "pool": "grid", "rel": "grid_nothex.bin", "content_type": "image/png"},
    ]
    if has_symlink:
        entries.append({"key": sym_key, "pool": "grid", "rel": sym_path.name, "content_type": "image/png"})

    (cache_dir / "index.json").write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")
    store = PixelCacheStore(cache_dir=cache_dir, max_mb=150)
    assert store.stats()["count"] == 0
    assert store.get("a@example.com", "valid-id-001", "v1", 400) is None
    if has_symlink:
        assert store.get("a@example.com", "sym-item-003", "v1", 400) is None
    assert outside.read_bytes() == b"SECRET"


@pytest.mark.browser
def test_seam3_gallery_js_https_fallback_error_delegation_and_cancel_pending(tmp_path: Path) -> None:
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    state = default_initial_state()
    state["gallery_proxy"] = None
    api_responses: dict[str, Any] = {
        "explorer_tree_children": {"ok": True, "folders": []},
        "explorer_quota": {"ok": True, "limit": 1000, "usage": 100},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "breadcrumbs": [{"id": "root", "name": "My Drive"}],
                "items": [
                    {
                        "id": "img-unsafe-01",
                        "name": "bad.jpg",
                        "mimeType": "image/jpeg",
                        "is_folder": False,
                        "size": 100,
                        "modifiedTime": "2026-12-10 10:00",
                        "thumbnailLink": "http://insecure.example.com/a.jpg",
                        "hasThumbnail": True,
                    },
                    {
                        "id": "img-safe-0001",
                        "name": "good.jpg",
                        "mimeType": "image/jpeg",
                        "is_folder": False,
                        "size": 100,
                        "modifiedTime": "2026-12-10 10:00",
                        "thumbnailLink": "https://lh3.googleusercontent.com/safe=s220",
                        "hasThumbnail": True,
                    },
                ],
            },
        },
        "gallery_thumb_status": {"ok": True, "status": "no_thumb"},
        "gallery_cancel_pending": {"ok": True},
    }

    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item", state="attached")

        check = page.evaluate(
            """() => {
                const unsafeUrl = window.PhotoDriveHooks.buildProxyImageUrl(
                    { id: 'img-unsafe-01', thumbnailLink: 'http://evil.example.com/x.jpg' }, 400
                );
                const jsUrl = window.PhotoDriveHooks.buildProxyImageUrl(
                    { id: 'img-unsafe-02', thumbnailLink: 'javascript:alert(1)' }, 400
                );
                const safeUrl = window.PhotoDriveHooks.buildProxyImageUrl(
                    { id: 'img-safe-0001', thumbnailLink: 'https://lh3.googleusercontent.com/safe=s220' }, 400
                );
                const html = window.PhotoDriveHooks.renderThumbHtml(
                    { id: 'img-safe-0001', thumbnailLink: 'https://lh3.googleusercontent.com/safe=s220' }, false, 'a@b.com'
                );
                return { unsafeUrl, jsUrl, safeUrl, html };
            }"""
        )
        assert check["unsafeUrl"] == ""
        assert check["jsUrl"] == ""
        assert check["safeUrl"] == "https://lh3.googleusercontent.com/safe=s220"
        assert "onerror=" not in check["html"].lower()
        assert 'referrerpolicy="no-referrer"' in check["html"].lower()
        assert "crossorigin" not in check["html"].lower()

        # Dispatch non-bubbling error event on rendered <img> and verify capturing listener handles it
        page.evaluate(
            """() => {
                const img = document.querySelector('#explorerList img[data-file-id="img-safe-0001"]');
                img.dispatchEvent(new Event('error', { bubbles: false }));
            }"""
        )
        page.wait_for_function(
            """() => {
                const img = document.querySelector('#explorerList img[data-file-id="img-safe-0001"]');
                return Boolean(img && img.dataset.pdHandlingError === '1');
            }"""
        )

        # abortLightboxPrefetch() and onAccountChanged() invoke gallery_cancel_pending()
        before = len(h.api_calls("gallery_cancel_pending"))
        page.evaluate(
            """() => {
                window.PhotoDriveHooks.abortLightboxPrefetch();
                window.PhotoDriveHooks.onAccountChanged('other@example.com', 'a@b.com');
            }"""
        )
        page.wait_for_function(
            f"() => window.__apiCalls.filter(c => c.method === 'gallery_cancel_pending').length >= {before + 2}"
        )
        assert not h.page_errors
