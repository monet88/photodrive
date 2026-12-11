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
    store.put(acct_empty, "f1", "v1", 400, _png_bytes(b"1", 40), "image/png")
    store.put(acct_empty, "f2", "v1", 400, _png_bytes(b"2", 40), "image/png")
    assert store.get(acct_empty, "f1", "v1", 400) is not None
    store.put(acct_empty, "f3", "v1", 400, _png_bytes(b"3", 40), "image/png")

    assert store.get(acct_empty, "f2", "v1", 400) is None
    assert store.get(acct_empty, "f1", "v1", 400) is not None
    assert store.get(acct_empty, "f3", "v1", 400) is not None

    # Lightbox pool is independent and does not evict grid
    store.put(acct_other, "f1", "v1", 2048, _png_bytes(b"L1", 120), "image/png")
    stats = store.stats()
    assert stats["grid_bytes"] == 80
    assert stats["lightbox_bytes"] == 120
    assert stats["used_bytes"] == 200
    assert stats["count"] == 3
    assert stats["max_mb"] == 150

    # Restart: reload from disk
    reloaded = PixelCacheStore(cache_dir=tmp_path, max_mb=150, auth=auth, pool_caps_bytes=(100, 200))
    assert reloaded.get(acct_empty, "f1", "v1", 400) is not None
    assert reloaded.get(acct_other, "f1", "v1", 2048) is not None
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

    class _FakeSession:
        def get(self, url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> _FakeResp:
            captured_calls.append((url, dict(headers or {})))
            return _FakeResp(200, img_data, "image/png")

    server = PixelCacheServer(store=store, auth=auth, session_factory=_FakeSession)
    try:
        server.register_items(
            [
                {
                    "id": "file-1",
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
        conn.request("GET", "/v1/wrong-token/img/user@example.com/file-1?s=400&v=42")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 2. Invalid Host header -> 403
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.putrequest("GET", f"/v1/{server.token}/img/user@example.com/file-1?s=400&v=42", skip_host=True)
        conn.putheader("Host", "evil.example.com")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 3. Valid request -> 200 with security/cache headers + Bearer + ResourceKey upstream
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        path = f"/v1/{server.token}/img/user@example.com/file-1?s=400&v=42"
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

    class _FakeSession:
        def get(self, url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> _FakeResp:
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
                    "id": "raw-1",
                    "thumbnailLink": "",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                },
                {
                    "id": "photo-1",
                    "thumbnailLink": "https://lh3.googleusercontent.com/p1=s220",
                    "modifiedTimeRaw": "2026-12-10T10:00:00Z",
                },
            ],
            account_email="user@example.com",
        )

        # Missing thumbnail -> 404 + X-PhotoDrive-No-Thumb: 1 + status "no_thumb"
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/raw-1?s=400")
        r_missing = conn.getresponse()
        r_missing.read()
        assert r_missing.status == 404
        assert r_missing.getheader("X-PhotoDrive-No-Thumb") == "1"
        assert r_missing.getheader("Cache-Control") == "no-store"
        assert server.get_thumb_status("raw-1", "user@example.com") == "no_thumb"

        # 401 refresh + =s2048 -> =s1600 fallback
        conn.request("GET", f"/v1/{server.token}/img/user@example.com/photo-1?s=2048")
        r_ok = conn.getresponse()
        body = r_ok.read()
        assert r_ok.status == 200
        assert body == preview_bytes
        assert server.get_thumb_status("photo-1", "user@example.com") == "ok"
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
    store.put("photodrive@example.com", "img-1", "7", 400, png_1x1, "image/png")
    store.put("second@example.com", "img-1", "7", 400, png_1x1, "image/png")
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
                        "id": "img-1",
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

            # Single-pane thumbnail uses loopback proxy URL without crossorigin
            page.wait_for_selector("#explorerList img.exp-thumb-img", state="attached")
            img = page.locator("#explorerList img.exp-thumb-img").first
            src = img.get_attribute("src") or ""
            assert src == f"{server.base_url}/v1/{server.token}/img/photodrive%40example.com/img-1?s=400&v=7"
            assert img.get_attribute("crossorigin") is None

            # Dual-pane secondary account passes second@example.com
            page.click('button.exp-layout-btn[data-layout="dual"]')
            page.wait_for_selector("#dualRightList img", state="attached")
            right_img = page.locator("#dualRightList img").first
            right_src = right_img.get_attribute("src") or ""
            assert right_src == f"{server.base_url}/v1/{server.token}/img/second%40example.com/img-1?s=400&v=7"
            assert right_img.get_attribute("crossorigin") is None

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
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import requests
    from core.pixel_cache import PixelCacheServer, PixelCacheStore

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/svg"):
                body = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"\xff\xd8\xff\xe0" + b"J" * 32
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    up_port = up.server_address[1]
    threading.Thread(target=up.serve_forever, daemon=True).start()

    cache_dir = tmp_path / "px_sec"
    store = PixelCacheStore(cache_dir=cache_dir, max_mb=200)
    srv = PixelCacheServer(store=store)
    try:
        srv.register_items(
            [
                {"id": "svg_1", "thumbnailLink": f"http://127.0.0.1:{up_port}/svg", "thumbnailVersion": "1"},
                {"id": "jpg_1", "thumbnailLink": f"http://127.0.0.1:{up_port}/jpg", "thumbnailVersion": "1"},
            ],
            account_email="a@example.com",
        )
        import http.client
        from urllib.parse import urlsplit

        def _direct_get(url: str):
            parts = urlsplit(url)
            conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5.0)
            conn.request("GET", parts.path + (f"?{parts.query}" if parts.query else ""), headers={"Host": f"{parts.hostname}:{parts.port}"})
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            status = resp.status
            conn.close()
            return status, hdrs, body

        s_svg, _, _ = _direct_get(srv.image_url("svg_1", size=400, account_email="a@example.com", version="1"))
        assert s_svg == 503
        assert store.stats()["count"] == 0

        s_jpg, h_jpg, _ = _direct_get(srv.image_url("jpg_1", size=400, account_email="a@example.com", version="1"))
        assert s_jpg == 200
        # AdGuard LSP on Windows dev machines may augment CSP on loopback HTTP; check sandbox token + exact header when unmodified
        csp = h_jpg.get("content-security-policy") or ""
        assert "sandbox" in csp
        if "local.adguard.org" not in csp:
            assert csp == "default-src 'none'; sandbox"

        # Both grid and lightbox must evict independently when shrinking max_mb
        store._pool_caps_override = (1024, 2048)
        store.put("a@example.com", "g1", "1", 400, b"a" * 900, "image/jpeg")
        store.put("a@example.com", "g2", "1", 400, b"b" * 900, "image/jpeg")
        store.put("a@example.com", "l1", "1", 2048, b"c" * 1800, "image/jpeg")
        store._pool_caps_override = None
        # Force both pools over 100 MB? Use small pool_caps_override? Wait: set_max_mb resets override,
        # so test with 100 MB (grid=33.3MB, lightbox=66.6MB) or verify _evict_pool_locked on both directly:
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
        up.shutdown()
        up.server_close()
