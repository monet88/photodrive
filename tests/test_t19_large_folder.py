"""Seam 1 & Seam 3 tests for Ticket #19: Large-folder progressive paging, 10k virtualization, and targeted thumbnail sync."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.uploader import DriveExplorer
from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state


def _make_drive_file(fid: str, name: str, *, thumb: str = "", mod: str = "2026-12-01T10:00:00.000Z") -> dict:
    return {
        "id": fid,
        "name": name,
        "mimeType": "image/jpeg",
        "size": "1048576",
        "modifiedTime": mod,
        "webViewLink": f"https://drive.google.com/file/d/{fid}/view",
        "thumbnailLink": thumb,
        "hasThumbnail": bool(thumb),
        "thumbnailVersion": "1" if thumb else "",
        "md5Checksum": "abc123",
    }


def _make_stub_items(count: int, *, prefix: str = "IMG") -> list[dict]:
    return [
        {
            "id": f"id_{i}",
            "name": f"{prefix}_{i:05d}.jpg",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 1024 * (1 + (i % 10)),
            "modifiedTime": "2026-12-01 10:00",
            "modifiedTimeRaw": f"2026-12-01T10:{i % 60:02d}:00.000Z",
            "thumbnailLink": f"https://lh3.googleusercontent.com/t/{i}",
            "hasThumbnail": True,
            "thumbnailVersion": "1",
            "shared": False,
        }
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# Seam 1: Backend pageSize=1000, load_seq streaming & cancellation,
#         Dual-pane isolation, and targeted explorer_fetch_thumbnails
# ---------------------------------------------------------------------------


def test_list_folder_uses_page_size_1000_and_streams_pages():
    exp = DriveExplorer(auth=MagicMock())
    svc = MagicMock()
    exp._require_service = MagicMock(return_value=svc)

    svc.files.return_value.get.return_value.execute.return_value = {
        "id": "fld_big",
        "name": "Big Shoot",
        "parents": ["root"],
        "mimeType": "application/vnd.google-apps.folder",
    }

    page1 = [_make_drive_file(f"p1_{i}", f"A_{i:04d}.jpg") for i in range(1000)]
    page2 = [_make_drive_file(f"p2_{i}", f"B_{i:04d}.jpg") for i in range(250)]

    call_kwargs = []

    def _fake_list(**kwargs):
        call_kwargs.append(kwargs)
        m = MagicMock()
        if kwargs.get("pageToken") is None:
            m.execute.return_value = {"nextPageToken": "tok_2", "files": page1}
        else:
            m.execute.return_value = {"files": page2}
        return m

    svc.files.return_value.list.side_effect = _fake_list

    streamed = []
    res = exp.list_folder(
        "fld_big",
        on_page=lambda items, idx, done: streamed.append((len(items), idx, done)),
    )

    assert len(call_kwargs) == 2
    assert all(k["pageSize"] == 1000 for k in call_kwargs)
    assert streamed == [(1000, 0, False), (250, 1, True)]
    assert len(res["items"]) == 1250
    assert res.get("cancelled") is not True


def test_explorer_list_load_seq_streaming_and_cancellation():
    from main import AppBridge

    bridge = AppBridge.__new__(AppBridge)
    bridge._single_pane_load_lock = threading.Lock()
    bridge._single_pane_load_seq = 0
    bridge._single_pane_cancel_event = None
    bridge._current_exp_folder_id = "root"
    bridge._current_exp_folder_name = "My Drive"
    bridge._auth = SimpleNamespace(get_active_email=lambda: "a@example.com")
    bridge._pixel_cache = MagicMock()

    events = []
    events_lock = threading.Lock()

    def _capture_emit(event_type, payload):
        with events_lock:
            events.append((event_type, payload))

    bridge._emit_to_ui = _capture_emit

    page1_emitted = threading.Event()
    allow_page2 = threading.Event()

    def _fake_list_folder(folder_id, search_query="", account_email="", on_page=None, cancel_event=None):
        if folder_id == "fld_slow":
            p1 = [_make_drive_file("s1", "slow_1.jpg")]
            if on_page:
                on_page(p1, 0, False)
            page1_emitted.set()
            allow_page2.wait(timeout=3.0)
            if cancel_event and cancel_event.is_set():
                return {"folder_id": folder_id, "folder_name": "Slow", "parents": [], "is_trash": False, "items": p1, "cancelled": True}
            p2 = [_make_drive_file("s2", "slow_2.jpg")]
            if on_page:
                on_page(p2, 1, True)
            return {"folder_id": folder_id, "folder_name": "Slow", "parents": [], "is_trash": False, "items": p1 + p2}
        p_fast = [_make_drive_file("f1", "fast_1.jpg")]
        if on_page:
            on_page(p_fast, 0, True)
        return {"folder_id": folder_id, "folder_name": "Fast", "parents": [], "is_trash": False, "items": p_fast}

    bridge._explorer = SimpleNamespace(list_folder=_fake_list_folder)

    slow_result = {}

    def _run_slow():
        slow_result["res"] = bridge.explorer_list("fld_slow", "", "", load_seq=1, stream_pages=True)

    t = threading.Thread(target=_run_slow, daemon=True)
    t.start()
    assert page1_emitted.wait(timeout=2.0)

    fast_res = bridge.explorer_list("fld_fast", "", "", load_seq=2, stream_pages=True)
    allow_page2.set()
    t.join(timeout=2.0)

    assert fast_res["ok"] is True
    assert fast_res["streamed"] is True
    assert slow_result["res"]["ok"] is False
    assert slow_result["res"]["cancelled"] is True
    assert bridge._pixel_cache.cancel_pending.call_count >= 2

    page_events = [p for (et, p) in events if et == "explorer_list_page"]
    assert any(p["load_seq"] == 1 and p["page_index"] == 0 for p in page_events)
    assert not any(p["load_seq"] == 1 and p["page_index"] == 1 for p in page_events)
    assert any(p["load_seq"] == 2 and p["folder_id"] == "fld_fast" and p["done"] is True for p in page_events)


def test_dual_pane_isolation_stream_pages_false():
    from main import AppBridge

    bridge = AppBridge.__new__(AppBridge)
    bridge._single_pane_load_lock = threading.Lock()
    bridge._single_pane_load_seq = 5
    bridge._single_pane_cancel_event = None
    bridge._current_exp_folder_id = "root"
    bridge._current_exp_folder_name = "My Drive"
    bridge._auth = SimpleNamespace(get_active_email=lambda: "a@example.com")
    bridge._pixel_cache = MagicMock()
    events = []
    bridge._emit_to_ui = lambda et, p: events.append((et, p))
    bridge._explorer = SimpleNamespace(
        list_folder=lambda fid, sq="", account_email="": {
            "folder_id": fid,
            "folder_name": "Dual",
            "parents": [],
            "is_trash": False,
            "items": [_make_drive_file("d1", "dual.jpg")],
        }
    )

    res = bridge.explorer_list("fld_dual", "", "b@example.com")
    assert res["ok"] is True
    assert "streamed" not in res
    assert bridge._single_pane_load_seq == 5
    assert not any(et == "explorer_list_page" for (et, _) in events)


def test_explorer_fetch_thumbnails_targeted_files_get():
    from main import AppBridge

    bridge = AppBridge.__new__(AppBridge)
    svc = MagicMock()
    bridge._explorer = SimpleNamespace(_require_service=MagicMock(return_value=svc))
    bridge._pixel_cache = MagicMock()

    get_calls = []

    def _fake_get(**kwargs):
        get_calls.append(kwargs)
        m = MagicMock()
        fid = kwargs["fileId"]
        m.execute.return_value = {
            "id": fid,
            "thumbnailLink": f"https://lh3.googleusercontent.com/fresh/{fid}",
            "hasThumbnail": True,
            "thumbnailVersion": "2",
            "modifiedTime": "2026-12-01T12:34:56.789Z",
        }
        return m

    svc.files.return_value.get.side_effect = _fake_get

    res = bridge.explorer_fetch_thumbnails(["id_1", "id_2", "id_1"], account_email="a@example.com")
    assert res["ok"] is True
    assert [it["id"] for it in res["items"]] == ["id_1", "id_2"]
    assert len(get_calls) == 2
    assert all(
        c["fields"] == "id,thumbnailLink,hasThumbnail,thumbnailVersion,modifiedTime"
        and c["supportsAllDrives"] is True
        for c in get_calls
    )
    bridge._pixel_cache.register_items.assert_called_once()


# ---------------------------------------------------------------------------
# Seam 3 (Playwright): 10k virtualization, scroll-anchored page append,
#                     arrow navigation, rAF marquee, and < 50 ms Ctrl/Cmd+A
# ---------------------------------------------------------------------------


def _harness_for_items(items: list[dict], **setting_overrides: Any) -> PhotoDriveBrowserHarness:
    state = default_initial_state()
    state["settings"].update(setting_overrides)
    api_responses = {
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "parents": [],
                "is_trash": False,
                "items": items,
            },
        }
    }
    return PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses)


@pytest.mark.browser
def test_gallery_mode_10k_virtualized_scrolling_and_img_cleanup():
    items = _make_stub_items(10000)
    with _harness_for_items(
        items,
        gallery_mode=True,
        gallery_thumb_size=200,
        gallery_fit_mode="contain",
        gallery_media_filter="all",
    ) as h:
        h.page.wait_for_selector("#explorerList.pd-virtualized .exp-item")
        initial = h.evaluate(
            """() => {
              const list = document.getElementById('explorerList');
              const cards = list.querySelectorAll('.exp-item');
              return {
                count: cards.length,
                firstId: cards[0]?.dataset.id,
                scrollHeight: list.scrollHeight,
              };
            }"""
        )
        assert 1 <= initial["count"] <= 120
        assert initial["firstId"] == "id_0"
        assert initial["scrollHeight"] > 50000

        after_scroll = h.evaluate(
            """() => {
              const list = document.getElementById('explorerList');
              const prevImgs = Array.from(list.querySelectorAll('img'));
              list.scrollTop = Math.floor(list.scrollHeight * 0.5);
              list.dispatchEvent(new Event('scroll'));
              const cards = list.querySelectorAll('.exp-item');
              const clearedPrev = prevImgs.every((img) => !img.isConnected && !img.getAttribute('src'));
              return {
                count: cards.length,
                firstId: cards[0]?.dataset.id,
                clearedPrev,
              };
            }"""
        )
        assert 1 <= after_scroll["count"] <= 120
        assert after_scroll["firstId"] != "id_0"
        assert after_scroll["clearedPrev"] is True


@pytest.mark.browser
def test_gallery_mode_trailing_page_append_anchors_scroll():
    page0 = _make_stub_items(1000, prefix="P0")
    page1 = [
        {
            **it,
            "id": f"p1_{i}",
            "name": f"P1_{i:05d}.jpg",
            "size": 99999999 - i,
        }
        for i, it in enumerate(_make_stub_items(500))
    ]
    with _harness_for_items(
        [],
        gallery_mode=True,
        gallery_thumb_size=200,
        exp_sort_by="size",
        exp_sort_dir="desc",
    ) as h:
        res = h.evaluate(
            """([p0, p1]) => {
              // Simulate progressive streaming for current expLoadSeq
              window.pywebview.api.explorer_list = async () => ({
                ok: true,
                streamed: true,
                data: { folder_id: 'big_fld', folder_name: 'Big', is_trash: false, items: [...p0, ...p1] },
              });
              loadExplorer('big_fld', '');
              const seq = expLoadSeq;
              window.onBackendEvent('explorer_list_page', {
                load_seq: seq,
                folder_id: 'big_fld',
                account_email: '',
                page_index: 0,
                items: p0,
                done: false,
              });
              const list = document.getElementById('explorerList');
              list.scrollTop = 1200;
              list.dispatchEvent(new Event('scroll'));
              const beforeAnchor = window.PhotoDriveHooks.getFirstVisibleVirtualAnchor();

              // Append trailing page while non-default sort is active (done: false -> deferred)
              window.onBackendEvent('explorer_list_page', {
                load_seq: seq,
                folder_id: 'big_fld',
                account_email: '',
                page_index: 1,
                items: p1,
                done: false,
              });
              const midAnchor = window.PhotoDriveHooks.getFirstVisibleVirtualAnchor();

              // Final done: true sorts and keeps anchorId in view
              window.onBackendEvent('explorer_list_page', {
                load_seq: seq,
                folder_id: 'big_fld',
                account_email: '',
                page_index: 2,
                items: [],
                done: true,
              });
              const afterAnchor = window.PhotoDriveHooks.getFirstVisibleVirtualAnchor();
              const cols = window.PhotoDriveHooks.getVirtualGridColumns();
              const beforeIdxAfter = expSortedCache.findIndex((x) => x.id === beforeAnchor?.anchorId);
              const afterIdx = expSortedCache.findIndex((x) => x.id === afterAnchor?.anchorId);
              return {
                beforeId: beforeAnchor?.anchorId,
                midId: midAnchor?.anchorId,
                afterId: afterAnchor?.anchorId,
                sameFirstRow: Math.floor(beforeIdxAfter / cols) === Math.floor(afterIdx / cols),
              };
            }""",
            [page0, page1],
        )
        assert res["beforeId"]
        assert res["midId"] == res["beforeId"]
        assert res["sameFirstRow"] is True


@pytest.mark.browser
def test_gallery_mode_arrow_navigation_to_unmounted_items():
    items = _make_stub_items(10000)
    with _harness_for_items(items, gallery_mode=True, gallery_thumb_size=200) as h:
        h.page.wait_for_selector("#explorerList.pd-virtualized .exp-item")
        cols = h.evaluate("() => window.PhotoDriveHooks.getVirtualGridColumns()")
        assert cols >= 2

        # Select an item near the bottom of the currently mounted window, then press ArrowDown past it
        h.evaluate(
            """() => {
              const cards = document.querySelectorAll('#explorerList .exp-item');
              const lastCard = cards[cards.length - 1];
              lastCard.click();
            }"""
        )
        prev_focus = h.evaluate("() => expSelectionFocusId")
        prev_idx = int(prev_focus.split("_")[1])

        h.page.keyboard.press("ArrowDown")
        next_state = h.evaluate(
            """() => {
              const id = expSelectionFocusId;
              const mounted = Boolean(document.querySelector(`#explorerList .exp-item[data-id="${id}"]`));
              return {
                id,
                mounted,
                scrollTop: document.getElementById('explorerList').scrollTop,
              };
            }"""
        )
        assert next_state["id"] == f"id_{prev_idx + cols}"
        assert next_state["mounted"] is True
        assert next_state["scrollTop"] > 0


@pytest.mark.browser
def test_gallery_mode_raf_marquee_and_ctrl_a_under_50ms():
    items = _make_stub_items(10000)
    state = default_initial_state()
    state["settings"].update({"gallery_mode": True, "gallery_thumb_size": 200})
    api_responses = {
        "explorer_quota": {"ok": True, "info": {"free_bytes": 10 * 1024 * 1024 * 1024}},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "parents": [],
                "is_trash": False,
                "items": items,
            },
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses) as h:
        h.page.wait_for_selector("#explorerList.pd-virtualized .exp-item")

        perf = h.evaluate(
            """() => {
              const t0 = performance.now();
              const isMac = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent);
              window.dispatchEvent(new KeyboardEvent('keydown', {
                key: 'a',
                code: 'KeyA',
                ctrlKey: !isMac,
                metaKey: isMac,
                bubbles: true,
              }));
              const elapsed = performance.now() - t0;
              return {
                elapsed,
                selectedCount: expSelectedIds.size,
                quotaText: document.getElementById('expQuotaText')?.textContent || '',
              };
            }"""
        )
        assert perf["selectedCount"] == 10000
        assert perf["elapsed"] < 50.0, f"Ctrl/Cmd+A took {perf['elapsed']:.2f} ms (expected < 50 ms)"
        assert "10000 mục" in perf["quotaText"]

        # Test rAF marquee drag in blank space over virtualized grid
        rect = h.evaluate(
            """() => {
              const r = document.getElementById('explorerList').getBoundingClientRect();
              return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
            }"""
        )
        # Start near top-left padding (blank space inside #explorerList outside .exp-item) and drag across first row
        h.page.mouse.move(rect["left"] + 5, rect["top"] + 5)
        h.page.mouse.down()
        h.page.mouse.move(rect["left"] + 240, rect["top"] + 120)
        h.page.mouse.move(rect["left"] + 360, rect["top"] + 160)
        h.page.wait_for_timeout(40)
        h.page.mouse.up()

        sel_after_marquee = h.evaluate("() => expSelectedIds.size")
        assert sel_after_marquee >= 1


@pytest.mark.browser
def test_inline_card_button_excluded_from_selection_and_cross_account_root_guard():
    items = _make_stub_items(5)
    with _harness_for_items(items, gallery_mode=True, gallery_thumb_size=200) as h:
        h.page.wait_for_selector("#explorerList.pd-virtualized .exp-item")
        # Inject an inline .pd-thumb-retry-btn inside first card and click it
        res = h.evaluate(
            """() => {
              const first = document.querySelector('#explorerList .exp-item');
              const btn = document.createElement('button');
              btn.className = 'pd-thumb-retry-btn';
              btn.textContent = 'Thử lại';
              first.appendChild(btn);
              btn.click();
              const selectedAfterBtn = expSelectedIds.size;

              // Cross-account "root" injection guard
              const beforeLen = expItemsCache.length;
              window.onBackendEvent('explorer_item_added', {
                parent_id: 'root',
                account_email: 'other@example.com',
                item: { id: 'foreign_1', name: 'foreign.jpg', is_folder: false, size: 100 },
              });
              return {
                selectedAfterBtn,
                afterLen: expItemsCache.length,
                beforeLen,
              };
            }"""
        )
        assert res["selectedAfterBtn"] == 0
        assert res["afterLen"] == res["beforeLen"]


@pytest.mark.browser
def test_patch_thumbnails_in_details_and_list_preserves_item_name():
    items = [
        {
            "id": "raw_img",
            "name": "DSC_0042.JPG",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 2048,
            "modifiedTime": "2026-12-01 10:00",
            "modifiedTimeRaw": "2026-12-01T10:00:00.000Z",
            "thumbnailLink": "",
            "hasThumbnail": False,
            "thumbnailVersion": "",
            "shared": False,
        }
    ]
    for mode in ("details", "list"):
        with _harness_for_items(items, exp_view_mode=mode, gallery_mode=False) as h:
            h.page.wait_for_selector("#explorerList .exp-item[data-id='raw_img']")
            h.evaluate(
                """() => {
                  patchExplorerThumbnailsFromServer([{
                    id: 'raw_img',
                    thumbnailLink: 'https://lh3.googleusercontent.com/fresh/raw_img',
                    hasThumbnail: true,
                    thumbnailVersion: '2',
                    modifiedTime: '2026-12-01 10:05',
                    modifiedTimeRaw: '2026-12-01T10:05:00.000Z'
                  }]);
                }"""
            )
            row_state = h.evaluate(
                """() => {
                  const row = document.querySelector("#explorerList .exp-item[data-id='raw_img']");
                  return {
                    hasImg: Boolean(row && row.querySelector('img')),
                    text: row ? row.textContent : '',
                  };
                }"""
            )
            assert row_state["hasImg"] is True
            assert "DSC_0042.JPG" in row_state["text"]
            assert "undefined" not in row_state["text"]
            assert h.page_errors == []
