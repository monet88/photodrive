"""Seam 1 & Seam 3 tests for Ticket #13: Unified 20s Undo Trash & account-scoped restore."""

from __future__ import annotations

import gzip
import json
import time
from pathlib import Path
from typing import Any

import pytest


def _make_auth(tmp_path: Path, active_email: str = "a@example.com"):
    from core.drive_auth import DriveAuthManager

    class FakeAuth(DriveAuthManager):
        def __init__(self) -> None:
            super().__init__(project_root=tmp_path)
            self._active = active_email

        def get_active_email(self) -> str:
            return self._active

        def get_access_token(self) -> str:
            return "fake-token"

    return FakeAuth()


def test_cleaner_sync_cache_trash_descendants_and_account_scoped_restore(tmp_path: Path):
    from core.cleaner import DriveCleaner, FOLDER_MIME

    auth = _make_auth(tmp_path, "alice@example.com")
    cleaner = DriveCleaner(auth, on_event=lambda *_: None)

    alice_items = [
        {"id": "fld_shoot", "name": "Shoot 1", "mimeType": FOLDER_MIME, "size": 0, "parents": ["root_alice"]},
        {"id": "img_1", "name": "DSC0001.JPG", "mimeType": "image/jpeg", "size": 1000, "parents": ["fld_shoot"]},
        {"id": "fld_sub", "name": "RAW", "mimeType": FOLDER_MIME, "size": 0, "parents": ["fld_shoot"]},
        {"id": "raw_1", "name": "DSC0001.CR3", "mimeType": "image/x-canon-cr3", "size": 5000, "parents": ["fld_sub"]},
        {"id": "keep_1", "name": "Keep.JPG", "mimeType": "image/jpeg", "size": 2000, "parents": ["root_alice"]},
    ]
    cleaner._raw_items = [dict(x) for x in alice_items]
    cleaner._root_id = "root_alice"
    cleaner._last_result = {"summary": {"total_files": 3}}
    cleaner._cache_loaded = True
    cleaner._save_cache(cleaner._raw_items, {}, "root_alice", cleaner._last_result)

    # 1. Trashing parent folder BFS-collects folder + nested descendants and returns removed dicts
    removed = cleaner.sync_cache_trash(["fld_shoot"])
    removed_ids = {it["id"] for it in removed}
    assert removed_ids == {"fld_shoot", "img_1", "fld_sub", "raw_1"}
    assert [it["id"] for it in cleaner._raw_items] == ["keep_1"]

    # 2. Switch to Bob; restore Alice's items strictly patches Alice's cache file on disk
    auth._active = "bob@example.com"
    cleaner.switch_account("bob@example.com")
    cleaner._raw_items = [
        {"id": "bob_1", "name": "Bob.JPG", "mimeType": "image/jpeg", "size": 3000, "parents": ["root_bob"]}
    ]
    cleaner._last_result = None
    cleaner._cache_loaded = True

    cleaner.sync_cache_restore(removed, account_email="alice@example.com")

    # Bob's in-memory state and _last_result (None) must stay untouched
    assert [it["id"] for it in cleaner._raw_items] == ["bob_1"]
    assert cleaner._last_result is None

    # Alice's on-disk cache must have all restored items deduped and result recomputed
    alice_cache = auth.config_dir / "cleaner_cache_alice@example.com.json.gz"
    assert alice_cache.exists()
    with gzip.open(alice_cache, "rt", encoding="utf-8") as f:
        alice_data = json.load(f)
    assert {it["id"] for it in alice_data["raw_items"]} == {"fld_shoot", "img_1", "fld_sub", "raw_1", "keep_1"}
    assert alice_data["result"]["summary"]["total_files"] == 3

    # 3. Restore onto active account when _last_result is None must keep _last_result as None
    cleaner.sync_cache_restore(
        [{"id": "bob_2", "name": "Bob2.JPG", "mimeType": "image/jpeg", "size": 4000, "parents": ["root_bob"]}],
        account_email="bob@example.com",
    )
    assert {it["id"] for it in cleaner._raw_items} == {"bob_1", "bob_2"}
    assert cleaner._last_result is None

    # 4. Restore to non-existent account cache file is a safe no-op
    cleaner.sync_cache_restore(
        [{"id": "x1", "name": "X.JPG", "mimeType": "image/jpeg", "size": 100, "parents": ["root"]}],
        account_email="nobody@example.com",
    )
    assert not (auth.config_dir / "cleaner_cache_nobody@example.com.json.gz").exists()


def test_bridge_unified_explorer_trashed_partial_failure_and_cross_account_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import main as main_mod
    from core.cleaner import FOLDER_MIME

    monkeypatch.setattr(main_mod, "load_settings", lambda: {"auto_start_minimized": False})
    bridge = main_mod.AppBridge()
    bridge._auth = _make_auth(tmp_path, "alice@example.com")

    emitted: list[tuple[str, Any]] = []
    bridge._emit_to_ui = lambda t, p: emitted.append((t, p))

    # Populate cleaner cache for Alice with opaque root ID "opaque_root_alice"
    bridge._cleaner = main_mod.DriveCleaner(bridge._auth, on_event=bridge._emit_to_ui)
    bridge._cleaner._raw_items = [
        {"id": "f1", "name": "Photo1.jpg", "mimeType": "image/jpeg", "size": 100, "parents": ["opaque_root_alice"]},
        {"id": "f2", "name": "Photo2.jpg", "mimeType": "image/jpeg", "size": 200, "parents": ["fld_sub"]},
        {"id": "fld_p", "name": "FolderA", "mimeType": FOLDER_MIME, "size": 0, "parents": ["opaque_root_alice"]},
        {"id": "f_child", "name": "Child.cr3", "mimeType": "image/x-canon-cr3", "size": 500, "parents": ["fld_p"]},
    ]
    bridge._cleaner._root_id = "opaque_root_alice"
    bridge._cleaner._last_result = {"summary": {"total_files": 3}}
    bridge._cleaner._cache_loaded = True
    bridge._cleaner._save_cache(bridge._cleaner._raw_items, {}, "opaque_root_alice", bridge._cleaner._last_result)

    class FakeExplorer:
        def __init__(self) -> None:
            self.trashed_calls: list[tuple[str, str]] = []
            self.restored_calls: list[tuple[str, str]] = []
            self.deleted_calls: list[tuple[str, str]] = []
            self.emptied_calls: list[str] = []

        def get_item_meta(self, file_id: str, account_email: str = "") -> dict[str, Any]:
            metas = {
                "f1": {"id": "f1", "name": "Photo1.jpg", "parents": ["opaque_root_alice"]},
                "f2": {"id": "f2", "name": "Photo2.jpg", "parents": ["fld_sub"]},
                "f_fail": {"id": "f_fail", "name": "Fail.jpg", "parents": ["opaque_root_alice"]},
                "fld_p": {"id": "fld_p", "name": "FolderA", "parents": ["opaque_root_alice"]},
            }
            return metas.get(file_id, {"id": file_id, "name": file_id, "parents": []})

        def get_root_id(self, account_email: str = "") -> str:
            return "opaque_root_alice" if account_email == "alice@example.com" else "opaque_root_bob"

        def trash_item(self, file_id: str, account_email: str = "") -> None:
            if file_id == "f_fail":
                raise RuntimeError("403 forbidden")
            self.trashed_calls.append((file_id, account_email))

        def restore_item(self, file_id: str, account_email: str = "") -> None:
            if file_id == "f_restore_fail":
                raise RuntimeError("restore error")
            self.restored_calls.append((file_id, account_email))

        def delete_permanently(self, file_id: str, account_email: str = "") -> None:
            self.deleted_calls.append((file_id, account_email))

        def empty_trash(self, account_email: str = "") -> None:
            self.emptied_calls.append(account_email)

    fake_exp = FakeExplorer()
    bridge._explorer = fake_exp

    # 1. Batch trash with partial failure (f1, f_fail, fld_p) and empty account_email pinned to alice
    res = bridge.explorer_trash_many(["f1", "f_fail", "fld_p"], account_email="")
    assert res["ok"] is True

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if any(t == "explorer_op" and p.get("done") for t, p in emitted):
            break
        time.sleep(0.02)

    op_done = [p for t, p in emitted if t == "explorer_op" and p.get("done")]
    assert len(op_done) == 1
    assert "refresh" not in op_done[0] or op_done[0].get("refresh") is False
    assert op_done[0]["account_email"] == "alice@example.com"

    trashed_events = [p for t, p in emitted if t == "explorer_trashed"]
    assert len(trashed_events) == 1
    ev = trashed_events[0]
    assert ev["account_email"] == "alice@example.com"
    assert [it["id"] for it in ev["items"]] == ["f1", "fld_p"]  # subset without f_fail
    assert ev["items"][0]["parent_id"] == "root"  # opaque_root_alice normalized to "root"

    # 2. Switch active account to Bob, then restore Alice's items (including folder descendant f_child)
    bridge._auth._active = "bob@example.com"
    bridge._cleaner.switch_account("bob@example.com")

    restore_res = bridge.explorer_restore_many(["f1", "fld_p"], account_email="alice@example.com")
    assert restore_res["ok"] is True
    assert restore_res["account_email"] == "alice@example.com"
    assert restore_res["restored"] == ["f1", "fld_p"]
    assert restore_res["failed"] == []
    assert fake_exp.restored_calls == [("f1", "alice@example.com"), ("fld_p", "alice@example.com")]

    # Alice's disk cache has f1, fld_p, AND f_child restored
    alice_cache = bridge._auth.config_dir / "cleaner_cache_alice@example.com.json.gz"
    with gzip.open(alice_cache, "rt", encoding="utf-8") as f:
        alice_data = json.load(f)
    assert {it["id"] for it in alice_data["raw_items"]} == {"f1", "f2", "fld_p", "f_child"}

    # 3. Single-item explorer_trash emits unified explorer_trashed
    emitted.clear()
    single_res = bridge.explorer_trash("f2", account_email="")
    assert single_res["ok"] is True
    trashed_single = [p for t, p in emitted if t == "explorer_trashed"]
    assert len(trashed_single) == 1
    assert trashed_single[0]["account_email"] == "bob@example.com"
    assert trashed_single[0]["items"][0]["id"] == "f2"

    # 4. All three permanent-delete paths emit explorer_permanent_delete
    emitted.clear()
    bridge.explorer_delete_permanent_many(["f1"])
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any(t == "explorer_permanent_delete" for t, _ in emitted):
        time.sleep(0.02)
    assert any(t == "explorer_permanent_delete" for t, _ in emitted)

    emitted.clear()
    bridge.explorer_empty_trash()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any(t == "explorer_permanent_delete" for t, _ in emitted):
        time.sleep(0.02)
    assert any(t == "explorer_permanent_delete" for t, _ in emitted)

    emitted.clear()
    bridge._cleaner.empty_trash = lambda: {"ok": True}
    bridge.cleaner_empty_trash()
    assert any(t == "explorer_permanent_delete" for t, _ in emitted)


def _make_gallery_items(count: int = 40) -> list[dict[str, Any]]:
    items = []
    for i in range(count):
        items.append(
            {
                "id": f"img_{i:03d}",
                "name": f"Photo_{i:03d}.jpg",
                "mimeType": "image/jpeg",
                "is_folder": False,
                "size": 1024 * (i + 1),
                "modifiedTime": "2026-12-10 10:00",
                "modifiedTimeRaw": "2026-12-10T10:00:00.000Z",
                "thumbnailLink": "",
                "shared": False,
            }
        )
    return items


@pytest.mark.browser
def test_browser_scroll_preserving_trash_and_undo_toast_restore():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    items = _make_gallery_items(60)
    state = default_initial_state()
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_trash": {"ok": True},
        "explorer_trash_many": {"ok": True, "async": True},
        "cleaner_get_cached": {
            "ok": True,
            "result": {
                "scanned_at": "2026-12-10 09:00",
                "summary": {"total_files": 60, "total_folders": 0, "duplicate_groups_count": 0},
                "categories": [],
                "duplicate_groups": [],
                "top_files": [],
                "top_folders": [],
            },
        },
    }

    restore_script = """
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'explorer_restore_many') {
            return async (ids, acct = '') => {
              window.__apiCalls.push({ method: 'explorer_restore_many', args: [ids, acct] });
              return { ok: true, restored: [...ids], failed: [], account_email: acct || 'photodrive@example.com' };
            };
          }
          return t[p];
        }
      });
    });
    """
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, extra_init_script=restore_script) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item[data-id='img_000']")

        # Load cleanerResult first so we can verify invalidation on trash & restore
        page.click('.mode-tab[data-tab="cleaner"]')
        page.wait_for_timeout(100)
        page.click('.mode-tab[data-tab="explorer"]')
        page.wait_for_selector("#explorerList .exp-item[data-id='img_000']")

        # Scroll down and record scrollTop
        scroll_before = page.evaluate(
            """() => {
              const el = document.getElementById('explorerList');
              el.scrollTop = 320;
              return el.scrollTop;
            }"""
        )
        assert scroll_before >= 250

        # Emit batch progress while trashing
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_op', {
                busy: true, op: 'trash', message: 'Đang xoá 1/2 mục...', done_count: 1, total: 2,
                account_email: 'photodrive@example.com'
              });
            }"""
        )
        toast = page.locator("#pdUndoToast")
        assert toast.is_visible()
        assert "Đang xoá 1/2 mục" in toast.inner_text()
        assert not page.locator("#pdUndoBtn").is_visible()

        # Finish batch -> explorer_trashed + explorer_op(done)
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'photodrive@example.com',
                items: [
                  { id: 'img_005', name: 'Photo_005.jpg', parent_id: 'root' },
                  { id: 'img_006', name: 'Photo_006.jpg', parent_id: 'root' }
                ]
              });
              window.onBackendEvent('explorer_op', {
                busy: false, done: true, op: 'trash', error: '', account_email: 'photodrive@example.com'
              });
            }"""
        )

        # Undo button now visible, items removed in place, scrollTop preserved
        assert page.locator("#pdUndoBtn").is_visible()
        assert page.locator("#explorerList .exp-item[data-id='img_005']").count() == 0
        assert page.locator("#explorerList .exp-item[data-id='img_006']").count() == 0
        scroll_after_trash = page.evaluate("() => document.getElementById('explorerList').scrollTop")
        assert abs(scroll_after_trash - scroll_before) <= 2

        # Verify cleanerResult was invalidated (switching to cleaner re-fetches cleaner_get_cached)
        calls_before = page.evaluate("() => window.__apiCalls.filter(c => c.method === 'cleaner_get_cached').length")
        page.click('.mode-tab[data-tab="cleaner"]')
        page.wait_for_timeout(100)
        calls_after = page.evaluate("() => window.__apiCalls.filter(c => c.method === 'cleaner_get_cached').length")
        assert calls_after > calls_before
        page.click('.mode-tab[data-tab="explorer"]')
        page.wait_for_timeout(50)

        # Click Undo -> restores in place without resetting scrollTop
        page.click("#pdUndoBtn")
        page.wait_for_selector("#explorerList .exp-item[data-id='img_005']")
        assert page.locator("#explorerList .exp-item[data-id='img_006']").count() == 1
        scroll_after_restore = page.evaluate("() => document.getElementById('explorerList').scrollTop")
        assert abs(scroll_after_restore - scroll_before) <= 2

        restore_calls = page.evaluate("() => window.__apiCalls.filter(c => c.method === 'explorer_restore_many')")
        assert len(restore_calls) == 1
        assert restore_calls[0]["args"][0] == ["img_005", "img_006"]
        assert restore_calls[0]["args"][1] == "photodrive@example.com"


@pytest.mark.browser
def test_browser_undo_above_lightbox_mod_z_and_cross_folder_confirmation():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    items = _make_gallery_items(60)
    items[20]["thumbnailLink"] = "https://lh3.googleusercontent.com/fake20=s400"
    items[21]["thumbnailLink"] = "https://lh3.googleusercontent.com/fake21=s400"
    state = default_initial_state()
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_trash": {"ok": True},
    }
    restore_script = """
    window.confirm = () => true;
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'explorer_restore_many') {
            return async (ids, acct = '') => {
              window.__apiCalls.push({ method: 'explorer_restore_many', args: [ids, acct] });
              return { ok: true, restored: [...ids], failed: [], account_email: acct || 'photodrive@example.com' };
            };
          }
          return t[p];
        }
      });
    });
    """

    with PhotoDriveBrowserHarness(
        initial_state=state,
        api_responses=responses,
        extra_init_script=restore_script,
    ) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item[data-id='img_020']")

        # Scroll down, then double-click img_020 to open Lightbox
        page.dblclick("#explorerList .exp-item[data-id='img_020']")
        page.wait_for_selector("#lightboxModal:not(.hidden)")
        scroll_before = page.evaluate(
            """() => {
              const el = document.getElementById('explorerList');
              el.scrollTop = 180;
              return el.scrollTop;
            }"""
        )
        assert scroll_before >= 150

        # Trash from Lightbox
        page.click("#lbTrashBtn")
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'photodrive@example.com',
                items: [{ id: 'img_020', name: 'Photo_020.jpg', parent_id: 'root' }]
              });
            }"""
        )
        toast = page.locator("#pdUndoToast")
        assert toast.is_visible()

        # Verify toast z-index is above #lightboxModal
        z_check = page.evaluate(
            """() => {
              const lbZ = parseInt(getComputedStyle(document.getElementById('lightboxModal')).zIndex || '0', 10);
              const tZ = parseInt(getComputedStyle(document.getElementById('pdUndoToast')).zIndex || '0', 10);
              return { lbZ, tZ };
            }"""
        )
        assert z_check["tZ"] > z_check["lbZ"]
        assert abs(page.evaluate("() => document.getElementById('explorerList').scrollTop") - scroll_before) <= 2

        # Press Ctrl+Z while Lightbox is open
        page.keyboard.press("Control+z")
        page.wait_for_selector("#explorerList .exp-item[data-id='img_020']")
        assert abs(page.evaluate("() => document.getElementById('explorerList').scrollTop") - scroll_before) <= 2

        # Now close Lightbox, emit trash in another folder ("other_fld"), and press Ctrl+Z
        page.keyboard.press("Escape")
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'other@example.com',
                items: [{ id: 'x_99', name: 'Vacation.jpg', parent_id: 'other_fld' }]
              });
            }"""
        )
        assert page.locator("#pdUndoBtn").is_visible()
        page.keyboard.press("Control+z")
        page.wait_for_timeout(100)
        toast_text = page.locator("#pdUndoToast").inner_text()
        assert "Vacation.jpg" in toast_text
        assert "other@example.com" in toast_text


@pytest.mark.browser
def test_browser_permanent_delete_dismisses_undo_toast():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    with PhotoDriveBrowserHarness(initial_state=default_initial_state()) as h:
        page = h.page
        assert page is not None
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'photodrive@example.com',
                items: [{ id: 'img_001', name: 'Photo_001.jpg', parent_id: 'root' }]
              });
            }"""
        )
        assert page.locator("#pdUndoToast").is_visible()
        page.evaluate("() => window.onBackendEvent('explorer_permanent_delete', { action: 'explorer_empty_trash' })")
        assert not page.locator("#pdUndoToast").is_visible()


def test_cleaner_switch_account_cancels_inflight_scan_and_moves_legacy_cache_once(tmp_path: Path, monkeypatch):
    import threading
    from core.cleaner import DriveCleaner
    import core.config as cfg

    monkeypatch.setattr(cfg, "get_config_dir", lambda: tmp_path)
    legacy = tmp_path / "cleaner_cache.json.gz"
    import gzip
    import json
    with gzip.open(legacy, "wt", encoding="utf-8") as f:
        json.dump({"version": 2, "raw_items": [{"id": "leg_1", "name": "legacy.jpg", "parents": []}], "quota_info": {}, "result": {"total_files": 1}}, f)

    class _FakeAuth:
        config_dir = tmp_path
        def get_active_email(self):
            return "a@example.com"
        def get_access_token(self):
            return "tok"

    cleaner = DriveCleaner(auth=_FakeAuth(), on_event=lambda *_a: None)
    assert (tmp_path / "cleaner_cache_a@example.com.json.gz").exists()
    assert not legacy.exists()

    entered_scan = threading.Event()
    release_scan = threading.Event()
    monkeypatch.setattr(cleaner, "_api_request", lambda *a, **kw: {"storageQuota": {}, "id": "root"})
    monkeypatch.setattr(cleaner, "_fetch_change_start_token", lambda: "tok2")

    def _slow_scan():
        entered_scan.set()
        release_scan.wait(timeout=3.0)
        return [{"id": "a_only", "name": "secret_a.jpg", "parents": []}]

    monkeypatch.setattr(cleaner, "_scan_all_items_parallel", _slow_scan)
    cleaner.start_scan(force_full=True)
    assert entered_scan.wait(timeout=2.0)

    cleaner.switch_account("b@example.com")
    release_scan.set()
    import time
    for _ in range(50):
        if not cleaner._scanning:
            break
        time.sleep(0.02)

    assert not (tmp_path / "cleaner_cache_b@example.com.json.gz").exists()
    assert cleaner._raw_items == []


def test_permanent_delete_and_empty_trash_pin_account_email(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import threading
    import main as main_mod

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(main_mod, "set_autostart", lambda _v: None)

    active_email = {"val": "a@example.com"}
    deleted_calls: list[tuple[str, str]] = []
    emptied_calls: list[str] = []

    class _FakeAuth:
        def get_active_email(self):
            return active_email["val"]
        def get_status(self):
            return {"connected": True, "email": active_email["val"], "accounts": []}

    class _FakeExplorer:
        def delete_permanently(self, file_id: str, account_email: str = ""):
            deleted_calls.append((file_id, account_email))
        def empty_trash(self, account_email: str = ""):
            emptied_calls.append(account_email)

    monkeypatch.setattr(main_mod, "DriveAuthManager", lambda *_a, **_kw: _FakeAuth())
    monkeypatch.setattr(main_mod, "load_settings", lambda: {"auto_start_minimized": False})
    bridge = main_mod.AppBridge()
    bridge._explorer = _FakeExplorer()

    spawned: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _capture_thread(*args, **kwargs):
        t = orig_thread(*args, **kwargs)
        spawned.append(t)
        return t

    monkeypatch.setattr(main_mod.threading, "Thread", _capture_thread)

    # Simulate account switch right after UI triggers delete_permanent_many / empty_trash
    res1 = bridge.explorer_delete_permanent_many(["f1", "f2"], account_email="a@example.com")
    active_email["val"] = "b@example.com"
    assert res1["ok"] is True
    for t in spawned:
        t.join(timeout=2.0)
    spawned.clear()

    active_email["val"] = "a@example.com"
    res2 = bridge.explorer_empty_trash()
    active_email["val"] = "b@example.com"
    assert res2["ok"] is True
    for t in spawned:
        t.join(timeout=2.0)

    assert deleted_calls == [("f1", "a@example.com"), ("f2", "a@example.com")]
    assert emptied_calls == ["a@example.com"]
    bridge.shutdown()

