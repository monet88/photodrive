"""Seam 3 Playwright tests for Ticket #21: 2048px Lightbox, blur-up prefetch, Slideshow, RAW placeholders, and in-place actions."""

from __future__ import annotations

import base64
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

pytestmark = pytest.mark.browser

# 1x1 transparent PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class _StubProxyServer:
    """Real local HTTP server acting as Pixel Cache proxy for Seam 3 Lightbox tests."""

    def __init__(self, *, slow_2048_ids: set[str] | None = None, no_thumb_ids: set[str] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.slow_2048_ids = set(slow_2048_ids or set())
        self.no_thumb_ids = set(no_thumb_ids or set())
        self.release_slow = threading.Event()
        self.lock = threading.Lock()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                parts = parsed.path.strip("/").split("/")
                # /v1/<token>/img/<acct>/<file_id>
                acct = parts[3] if len(parts) >= 5 else ""
                file_id = parts[4] if len(parts) >= 5 else ""
                qs = parse_qs(parsed.query)
                size = int((qs.get("s") or ["400"])[0])
                with server_ref.lock:
                    server_ref.requests.append({"acct": acct, "file_id": file_id, "size": size, "path": self.path})

                if file_id in server_ref.no_thumb_ids:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("X-PhotoDrive-No-Thumb", "1")
                    self.end_headers()
                    return

                if size == 2048 and file_id in server_ref.slow_2048_ids:
                    server_ref.release_slow.wait(timeout=4.0)

                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(_TINY_PNG)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(_TINY_PNG)
                except OSError:
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_StubProxyServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release_slow.set()
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_photo_item(idx: int, *, raw: bool = False, has_thumb: bool = True) -> dict[str, Any]:
    ext = "CR3" if raw else "jpg"
    mime = "image/x-canon-cr3" if raw else "image/jpeg"
    return {
        "id": f"img_{idx:03d}",
        "name": f"Shot_{idx:03d}.{ext}",
        "mimeType": mime,
        "is_folder": False,
        "size": 1024 * (idx + 1),
        "modifiedTime": "2026-04-01 10:00",
        "modifiedTimeRaw": f"2026-04-01T10:{idx:02d}:00Z",
        "thumbnailLink": f"https://lh3.googleusercontent.com/d/img_{idx:03d}=s220" if has_thumb else "",
        "thumbnailVersion": "1" if has_thumb else "",
        "imageMediaMetadata": {"time": f"2026:04:01 10:{idx:02d}:00", "width": 6000, "height": 4000},
        "shared": False,
        "parent_id": "root",
    }


def test_2048px_blurup_render_seq_and_cancellable_prefetch() -> None:
    """Slice 1: Blur-up from =s400 to =s2048, monotonic lbRenderSeq, debounced prefetch, and clean close/account teardown."""
    with _StubProxyServer(slow_2048_ids={"img_001"}) as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        items = [_make_photo_item(i) for i in range(1, 6)]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
        }

        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_001']")

            # Open img_001 in Lightbox (its =s2048 is held on the proxy)
            page.dblclick("#explorerList .exp-item[data-id='img_001']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")

            # Immediately shows =s400 with blur-up class while =s2048 is in-flight
            img_info = page.evaluate(
                """() => {
                  const el = document.getElementById('lightboxImg');
                  return { src: el.getAttribute('src') || el.src, blur: el.classList.contains('pd-lb-blurup') };
                }"""
            )
            assert "img_001" in img_info["src"]
            assert "s=400" in img_info["src"]
            assert img_info["blur"] is True

            # Step to img_002 before img_001's =s2048 resolves
            page.keyboard.press("ArrowRight")
            # Now release img_001's slow =s2048; stale onload must NOT overwrite img_002
            proxy.release_slow.set()
            page.wait_for_function(
                """() => {
                  const el = document.getElementById('lightboxImg');
                  const s = el.getAttribute('src') || '';
                  return s.includes('img_002') && s.includes('s=2048') && !el.classList.contains('pd-lb-blurup');
                }"""
            )
            assert page.text_content("#lightboxTitle") == "Shot_002.jpg"

            # Wait >200ms for debounced prefetch (+1=img_003, +2=img_004, -1=img_001)
            time.sleep(0.25)
            with proxy.lock:
                prefetched_2048 = {r["file_id"] for r in proxy.requests if r["size"] == 2048}
            assert {"img_002", "img_003", "img_004", "img_001"}.issubset(prefetched_2048)

            # Close clears #lightboxImg.src
            page.keyboard.press("Escape")
            page.wait_for_selector("#lightboxModal.hidden", state="attached")
            assert (page.get_attribute("#lightboxImg", "src") or "") == ""

            # Re-open and verify account switch closes Lightbox cleanly
            page.dblclick("#explorerList .exp-item[data-id='img_002']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")
            page.evaluate("() => window.PhotoDriveHooks?.onAccountChanged?.('other@example.com', 'photodrive@example.com')")
            page.wait_for_selector("#lightboxModal.hidden", state="attached")
            assert (page.get_attribute("#lightboxImg", "src") or "") == ""
            assert h.page_errors == []


def test_raw_placeholder_navigation_and_thumb_status_fallback() -> None:
    """Slice 2: Unthumbnailed RAW Assets open & step manually, and gallery_thumb_status='no_thumb' renders RAW metadata card."""
    with _StubProxyServer(no_thumb_ids={"img_003"}) as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        items = [
            _make_photo_item(1, raw=False, has_thumb=True),
            _make_photo_item(2, raw=True, has_thumb=False),
            {**_make_photo_item(3, raw=True, has_thumb=True), "name": "Shot_003.ARW"},
        ]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
            "gallery_thumb_status": {"ok": True, "status": "no_thumb"},
            "gallery_open_in_editor": {"ok": True, "status": "launched"},
        }

        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_002']")

            # Double-clicking unthumbnailed RAW opens Lightbox directly
            page.dblclick("#explorerList .exp-item[data-id='img_002']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")
            page.wait_for_selector("#lbRawPlaceholder:not(.hidden)")

            card_text = page.text_content("#lbRawPlaceholder") or ""
            assert "Shot_002.CR3" in card_text
            assert "CR3" in card_text
            assert "2026:04:01 10:02:00" in card_text
            assert page.locator("#lbRawEditorBtn").is_visible()
            assert page.locator("#lbRawDownloadBtn").is_visible()

            # Click Open in Editor on RAW placeholder
            page.click("#lbRawEditorBtn")
            editor_calls = h.api_calls("gallery_open_in_editor")
            assert len(editor_calls) == 1
            assert editor_calls[0]["args"][0][0]["id"] == "img_002"

            # Step right to img_003 whose proxy returns 404 + gallery_thumb_status -> 'no_thumb'
            page.keyboard.press("ArrowRight")
            page.wait_for_function(
                """() => {
                  const card = document.getElementById('lbRawPlaceholder');
                  return card && !card.classList.contains('hidden') && (card.textContent || '').includes('Shot_003.ARW');
                }"""
            )
            assert "ARW" in (page.text_content("#lbRawPlaceholder") or "")
            assert h.page_errors == []


def test_slideshow_space_raw_autoskip_all_raw_stop_and_html_hints() -> None:
    """Slice 3: Space toggles Slideshow, persists lb_slideshow_sec, auto-skips RAW, stops on all-RAW, Esc closes, and hints match."""
    with _StubProxyServer() as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        items = [
            _make_photo_item(1, raw=False, has_thumb=True),
            _make_photo_item(2, raw=True, has_thumb=False),
            _make_photo_item(3, raw=False, has_thumb=True),
        ]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
        }

        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_001']")

            # Check updated close tooltip and footer hints
            close_title = page.get_attribute("#closeLightboxBtn", "title") or ""
            footer_text = page.text_content(".studio-lb-footer") or ""
            assert "Space" not in close_title
            assert "Esc" in close_title
            assert "Space" in footer_text
            assert "Slideshow" in footer_text

            page.dblclick("#explorerList .exp-item[data-id='img_001']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")

            # Change interval to 2s and verify persistence
            page.select_option("#lbSlideshowSec", "2")
            ui_patches = [c["args"][0] for c in h.api_calls("save_ui_state")]
            assert any(p.get("lb_slideshow_sec") == 2 for p in ui_patches)

            # Press Space to start Slideshow (must NOT close Lightbox!)
            page.keyboard.press("Space")
            assert page.locator("#lightboxModal:not(.hidden)").is_visible()
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "true"

            # Wait for slideshow to advance (2s) and auto-skip RAW img_002 -> land on img_003
            page.wait_for_function(
                "() => document.getElementById('lightboxTitle')?.textContent === 'Shot_003.jpg'",
                timeout=5000,
            )

            # Zooming >100% auto-pauses Slideshow
            page.keyboard.press("+")
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "false"

            # Esc closes Lightbox
            page.keyboard.press("Escape")
            page.wait_for_selector("#lightboxModal.hidden", state="attached")

    # All-RAW folder stops Slideshow with a clear notice
    with _StubProxyServer() as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        raw_only = [_make_photo_item(10, raw=True, has_thumb=False), _make_photo_item(11, raw=True, has_thumb=False)]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": raw_only},
            },
        }
        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_010']")
            page.dblclick("#explorerList .exp-item[data-id='img_010']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")
            page.keyboard.press("Space")
            page.wait_for_selector("#photodriveToastContainer .pd-toast")
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "false"
            assert h.page_errors == []


def test_child_modal_capture_guards_above_lightbox() -> None:
    """Slice 4a: Child modals (#expNameModal, #pdEditConflictModal) above Lightbox receive Space/Esc/Enter normally."""
    with _StubProxyServer() as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        items = [_make_photo_item(1), _make_photo_item(2)]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
            "explorer_rename": {"ok": True},
            "gallery_open_in_editor": {
                "ok": False,
                "status": "conflict",
                "handoff_id": "h1",
                "conflicts": [{"file_id": "img_001", "name": "Shot_001.jpg", "local_path": "C:/EditCache/Shot_001.jpg"}],
            },
        }

        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_001']")
            page.dblclick("#explorerList .exp-item[data-id='img_001']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")

            # 1. Open #expNameModal above Lightbox via F2
            page.keyboard.press("F2")
            page.wait_for_selector("#expNameModal:not(.hidden)")
            page.focus("#expNameInput")
            page.keyboard.type(" edited")
            # Space inside input must NOT start Slideshow
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "false"
            # Esc closes #expNameModal only, Lightbox stays open
            page.keyboard.press("Escape")
            page.wait_for_selector("#expNameModal.hidden", state="attached")
            assert page.locator("#lightboxModal:not(.hidden)").is_visible()

            # 2. Open #pdEditConflictModal above Lightbox via E
            page.keyboard.press("e")
            page.wait_for_selector("#pdEditConflictModal:not(.hidden)")
            page.keyboard.press("Space")
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "false"
            page.keyboard.press("Escape")
            page.wait_for_selector("#pdEditConflictModal.hidden", state="attached")
            # Lightbox must STILL be open (not closed by Escape while child modal was open)
            assert page.locator("#lightboxModal:not(.hidden)").is_visible()
            assert h.page_errors == []


def test_scroll_preserving_delete_rename_share_in_lightbox() -> None:
    """Slice 4b: Rename, Share, and Delete inside Lightbox update Explorer & virtualized/grid DOM in place without scrollTop reset."""
    with _StubProxyServer() as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        items = [_make_photo_item(i) for i in range(1, 61)]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
            "explorer_rename": {"ok": True},
            "explorer_share": {"ok": True, "link": "https://drive.google.com/file/d/img_020/view"},
            "explorer_trash": {"ok": True},
        }
        setup_script = "window.confirm = () => true; window.alert = () => {};"

        with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, extra_init_script=setup_script) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_020']")
            scroll_before = page.evaluate(
                """() => {
                  const el = document.getElementById('explorerList');
                  el.scrollTop = 220;
                  return el.scrollTop;
                }"""
            )
            assert scroll_before >= 200
            list_calls_before = len(h.api_calls("explorer_list"))

            page.dblclick("#explorerList .exp-item[data-id='img_020']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")

            # Rename in Lightbox
            page.keyboard.press("F2")
            page.wait_for_selector("#expNameModal:not(.hidden)")
            page.fill("#expNameInput", "Renamed_020.jpg")
            page.click("#expNameConfirmBtn")
            page.wait_for_selector("#expNameModal.hidden", state="attached")

            assert page.text_content("#lightboxTitle") == "Renamed_020.jpg"
            assert "Renamed_020.jpg" in (page.text_content("#explorerList .exp-item[data-id='img_020']") or "")
            assert abs(page.evaluate("() => document.getElementById('explorerList').scrollTop") - scroll_before) <= 2
            assert len(h.api_calls("explorer_list")) == list_calls_before

            # Share in Lightbox
            page.click("#lbShareBtn")
            page.wait_for_timeout(50)
            assert len(h.api_calls("explorer_share")) == 1
            assert abs(page.evaluate("() => document.getElementById('explorerList').scrollTop") - scroll_before) <= 2

            # Delete in Lightbox -> advances to next photo, removes card in place, preserves scrollTop
            page.keyboard.press("Delete")
            page.wait_for_function("() => document.getElementById('lightboxTitle')?.textContent === 'Shot_021.jpg'")
            assert page.locator("#explorerList .exp-item[data-id='img_020']").count() == 0
            assert abs(page.evaluate("() => document.getElementById('explorerList').scrollTop") - scroll_before) <= 2
            assert h.page_errors == []


def test_dual_pane_account_forwarding_and_macos_shortcuts() -> None:
    """Slice 4c: Dual-pane forwards lbAccountEmail to Pixel Cache, Editor, Reveal, Rename, Share, Trash; macOS Enter & Cmd+Backspace parity."""
    with _StubProxyServer() as proxy:
        state = default_initial_state()
        state["gallery_proxy"] = {"base_url": proxy.base_url, "token": "tok123"}
        state["auth"] = {
            "connected": True,
            "email": "primary@example.com",
            "accounts": [
                {"email": "primary@example.com", "active": True},
                {"email": "secondary@example.com", "active": False},
            ],
        }
        right_items = [_make_photo_item(1, raw=False, has_thumb=True), _make_photo_item(2, raw=True, has_thumb=False)]
        responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": right_items},
            },
            "gallery_open_in_editor": {"ok": True, "status": "launched"},
            "gallery_reveal_edit_file": {"ok": True},
            "explorer_rename": {"ok": True},
            "explorer_trash": {"ok": True},
        }
        mac_script = "window.confirm = () => true; window.alert = () => {};"

        with PhotoDriveBrowserHarness(
            initial_state=state,
            api_responses=responses,
            platform_override="MacIntel",
            extra_init_script=mac_script,
        ) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector("#explorerList .exp-item[data-id='img_001']")

            # Switch to Dual-pane and open img_001 from right pane (secondary@example.com)
            page.click(".exp-layout-btn[data-layout='dual']")
            page.wait_for_selector("#dualRightList .exp-item[data-id='img_001']")
            page.dblclick("#dualRightList .exp-item[data-id='img_001']")
            page.wait_for_selector("#lightboxModal:not(.hidden)")

            # Pixel Cache URL must include secondary@example.com
            src = page.get_attribute("#lightboxImg", "src") or ""
            assert "secondary%40example.com" in src

            # E -> gallery_open_in_editor with secondary@example.com
            page.keyboard.press("e")
            ed_calls = h.api_calls("gallery_open_in_editor")
            assert len(ed_calls) == 1
            assert ed_calls[0]["args"][1] == "secondary@example.com"

            # R -> gallery_reveal_edit_file with secondary@example.com
            page.keyboard.press("r")
            rev_calls = h.api_calls("gallery_reveal_edit_file")
            assert len(rev_calls) == 1
            assert rev_calls[0]["args"][4] == "secondary@example.com"

            # Button-focused Enter and Space on macOS must NOT open Rename modal or toggle Slideshow
            page.focus("#lbZoomInBtn")
            page.keyboard.press("Enter")
            assert page.locator("#expNameModal:not(.hidden)").count() == 0
            page.keyboard.press("Space")
            assert page.evaluate("() => document.getElementById('lbSlideshowBtn')?.getAttribute('aria-pressed')") == "false"

            # Unfocused Enter on macOS opens Rename modal and forwards secondary@example.com
            page.evaluate("() => document.activeElement?.blur()")
            page.keyboard.press("Enter")
            page.wait_for_selector("#expNameModal:not(.hidden)")
            page.fill("#expNameInput", "MacRenamed.jpg")
            page.click("#expNameConfirmBtn")
            page.wait_for_selector("#expNameModal.hidden", state="attached")
            ren_calls = h.api_calls("explorer_rename")
            assert len(ren_calls) == 1
            assert ren_calls[0]["args"][2] == "secondary@example.com"

            # Cmd+Backspace (Meta+Backspace) on macOS trashes with secondary@example.com
            page.keyboard.press("Meta+Backspace")
            page.wait_for_function("() => document.getElementById('lightboxTitle')?.textContent === 'Shot_002.CR3'")
            tr_calls = h.api_calls("explorer_trash")
            assert len(tr_calls) == 1
            assert tr_calls[0]["args"][1] == "secondary@example.com"
            assert h.page_errors == []


