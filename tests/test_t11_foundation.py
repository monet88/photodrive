"""Seam 1 (backend) and Seam 3 (browser) foundation tests for Ticket #11."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest


def _make_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import core.config as cfg_mod
    import main as main_mod
    from core.drive_auth import DriveAuthManager

    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(DriveAuthManager, "get_config_dir", staticmethod(lambda: tmp_path), raising=False)
    monkeypatch.setattr(main_mod, "set_autostart", lambda *a, **kw: None)
    monkeypatch.setattr(main_mod, "notify_desktop", lambda *a, **kw: None)
    return main_mod.AppBridge()


def test_updater_fully_closed_across_core_and_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import requests as _req
    from core import updater

    def fail_net(*args, **kwargs):
        raise AssertionError("PhotoDrive must never make updater network requests")

    monkeypatch.setattr(_req, "get", fail_net)
    monkeypatch.setattr(_req, "post", fail_net)

    info = updater.check_for_updates("2.7.11")
    assert info == {
        "ok": True,
        "has_update": False,
        "disabled": True,
        "current_version": "2.7.11",
        "latest_version": "2.7.11",
    }
    assert updater.record_download_hit("https://example.com/DriveFlow-Setup.exe") is False

    with pytest.raises(RuntimeError, match="disabled"):
        updater.download_installer("https://example.com/DriveFlow-Setup.exe", version="9.9.9")
    with pytest.raises(RuntimeError, match="disabled"):
        updater.launch_windows_installer(tmp_path / "DriveFlow-Setup.exe")

    bridge = _make_bridge(tmp_path, monkeypatch)
    for method in (bridge.check_updates, bridge.check_updates_quiet, bridge.perform_update_check):
        res = method()
        assert res["ok"] is True
        assert res["has_update"] is False
        assert res["disabled"] is True

    auto_res = bridge.start_auto_update("https://example.com/DriveFlow-Setup.exe", "9.9.9")
    assert auto_res["ok"] is False
    assert auto_res["disabled"] is True

    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "_bg_update_loop" not in main_src
    assert "def on_shown" not in main_src


def test_pywebview_version_pin_and_file_dialog_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import webview
    from core.gallery_bridge import GalleryBridgeMixin, open_file_dialog, open_single_file_dialog

    req_txt = (Path(__file__).resolve().parent.parent / "requirements.txt").read_text(encoding="utf-8")
    assert "pywebview>=5.0,<7.0" in req_txt

    # 1. pywebview 6.x FileDialog enum path
    class FakeFileDialog:
        OPEN = "ENUM_OPEN"
        FOLDER = "ENUM_FOLDER"
        SAVE = "ENUM_SAVE"

    class FakeWin:
        def __init__(self, ret: Any):
            self.ret = ret
            self.calls: list[tuple[Any, dict[str, Any]]] = []

        def create_file_dialog(self, dialog_type: Any, **kwargs: Any):
            self.calls.append((dialog_type, kwargs))
            return self.ret

    monkeypatch.setattr(webview, "FileDialog", FakeFileDialog, raising=False)
    win_tuple = FakeWin(("C:/a.jpg", "C:/b.jpg"))
    assert open_file_dialog(win_tuple, "open", allow_multiple=True) == ["C:/a.jpg", "C:/b.jpg"]
    assert win_tuple.calls[-1][0] == "ENUM_OPEN"

    win_str = FakeWin("C:/out.txt")
    assert open_single_file_dialog(win_str, "save", save_filename="out.txt") == "C:/out.txt"
    assert win_str.calls[-1][0] == "ENUM_SAVE"

    # 2. pywebview 5.x fallback when FileDialog is absent
    monkeypatch.delattr(webview, "FileDialog", raising=False)
    monkeypatch.setattr(webview, "FOLDER_DIALOG", "LEGACY_FOLDER", raising=False)
    win_none = FakeWin(None)
    assert open_file_dialog(win_none, "folder") == []
    assert win_none.calls[-1][0] == "LEGACY_FOLDER"

    # 3. AppBridge composition & routing
    bridge = _make_bridge(tmp_path, monkeypatch)
    assert isinstance(bridge, GalleryBridgeMixin)
    fake_win = FakeWin([str(tmp_path / "dl")])
    bridge._set_window(fake_win)
    monkeypatch.setattr(webview, "FileDialog", FakeFileDialog, raising=False)
    dl_res = bridge.choose_download_dir()
    assert dl_res["ok"] is True
    assert dl_res["path"] == str(tmp_path / "dl")
    assert fake_win.calls[-1][0] == "ENUM_FOLDER"


def test_settings_atomic_locked_and_photodrive_defaults_clamping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import core.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local_app"))

    defaults = cfg_mod.load_settings()
    assert defaults["gallery_mode"] is False
    assert defaults["gallery_thumb_size"] == 200
    assert defaults["gallery_fit_mode"] == "contain"
    assert defaults["gallery_media_filter"] == "all"
    assert defaults["lb_slideshow_sec"] == 3
    assert defaults["pixel_cache_max_mb"] == 150
    assert defaults["edit_cache_dir"] == ""
    assert defaults["local_editor_path"] == ""
    assert defaults["local_editor_mode"] == "default"
    assert defaults["auto_copy_share_link"] is True
    assert defaults["hide_legacy_cross_copy_controls"] is True
    assert defaults["drivelink_exe_path"] == ""

    px_dir = cfg_mod.get_pixel_cache_dir()
    edit_dir = cfg_mod.get_default_edit_cache_dir()
    assert px_dir.name == "pixel_cache"
    assert edit_dir.name == "PhotoDrive Edit Cache"
    assert "Pictures" not in str(edit_dir)

    # Concurrent save_settings stress test
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            for step in range(15):
                cfg_mod.save_settings({"worker": idx, "step": step, "gallery_thumb_size": 200})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert list(tmp_path.glob("*.tmp*")) == []
    reloaded = cfg_mod.load_settings()
    assert "worker" in reloaded

    # Clamping in save_ui_state & save_user_settings
    bridge = _make_bridge(tmp_path, monkeypatch)
    bridge.save_ui_state({
        "gallery_mode": 1,
        "gallery_thumb_size": 999,
        "gallery_fit_mode": "invalid",
        "gallery_media_filter": "bogus",
        "lb_slideshow_sec": 7,
        "unallowed_key": "nope",
    })
    assert bridge._settings["gallery_mode"] is True
    assert bridge._settings["gallery_thumb_size"] == 320
    assert bridge._settings["gallery_fit_mode"] == "contain"
    assert bridge._settings["gallery_media_filter"] == "all"
    assert bridge._settings["lb_slideshow_sec"] == 3
    assert "unallowed_key" not in bridge._settings

    bridge.save_ui_state({"gallery_thumb_size": 50, "lb_slideshow_sec": 10})
    assert bridge._settings["gallery_thumb_size"] == 140
    assert bridge._settings["lb_slideshow_sec"] == 10

    bridge.save_user_settings({
        "pixel_cache_max_mb": 50,
        "gallery_thumb_size": 1000,
        "local_editor_mode": "unknown",
        "auto_copy_share_link": 0,
        "hide_legacy_cross_copy_controls": 1,
    })
    assert bridge._settings["pixel_cache_max_mb"] == 100
    assert bridge._settings["gallery_thumb_size"] == 320
    assert bridge._settings["local_editor_mode"] == "default"
    assert bridge._settings["auto_copy_share_link"] is False
    assert bridge._settings["hide_legacy_cross_copy_controls"] is True


def test_enriched_drive_metadata_in_uploader_and_cleaner(tmp_path: Path):
    from core.cleaner import DriveCleaner
    from core.drive_auth import DriveAuthManager
    from core.uploader import DriveExplorer, UploadFileTask, UploadManager

    captured_fields: list[str] = []

    class FakeFilesResource:
        def get(self, **kwargs):
            class Exec:
                def execute(self):
                    return {"id": "fld1", "name": "Shoot", "parents": ["root"], "mimeType": "application/vnd.google-apps.folder"}
            return Exec()

        def list(self, **kwargs):
            captured_fields.append(kwargs.get("fields", ""))
            class Exec:
                def execute(self):
                    return {
                        "files": [
                            {
                                "id": "img1",
                                "name": "DSC_0001.JPG",
                                "mimeType": "image/jpeg",
                                "size": "12345",
                                "modifiedTime": "2026-12-10T08:30:45.123Z",
                                "webViewLink": "https://drive.google.com/file/d/img1/view",
                                "thumbnailLink": "https://lh3.googleusercontent.com/thumb1=s220",
                                "hasThumbnail": True,
                                "thumbnailVersion": "9",
                                "md5Checksum": "deadbeef1234",
                                "imageMediaMetadata": {"width": 6000, "height": 4000, "rotation": 0, "time": "2026:12:10 08:30:00"},
                                "shortcutDetails": {"targetId": "t1", "targetMimeType": "image/jpeg", "targetResourceKey": "rk1"},
                                "resourceKey": "rk_file",
                            }
                        ]
                    }
            return Exec()

    class FakeService:
        def files(self):
            return FakeFilesResource()

    class FakeAuth(DriveAuthManager):
        def get_service(self):
            return FakeService()

        def get_service_for_account(self, email: str = ""):
            return FakeService()

    explorer = DriveExplorer(FakeAuth(project_root=tmp_path))
    listing = explorer.list_folder("fld1")
    assert "thumbnailVersion" in captured_fields[0]
    assert "md5Checksum" in captured_fields[0]
    assert "imageMediaMetadata(width,height,rotation,time)" in captured_fields[0]
    assert "shortcutDetails(targetId,targetMimeType,targetResourceKey)" in captured_fields[0]
    assert "resourceKey" in captured_fields[0]

    item = listing["items"][0]
    assert item["modifiedTime"] == "2026-12-10 08:30"
    assert item["modifiedTimeRaw"] == "2026-12-10T08:30:45.123Z"
    assert item["thumbnailVersion"] == "9"
    assert item["md5Checksum"] == "deadbeef1234"
    assert item["imageMediaMetadata"]["width"] == 6000
    assert item["shortcutDetails"]["targetId"] == "t1"
    assert item["resourceKey"] == "rk_file"

    # UploadManager._emit_uploaded_item preserves modifiedTimeRaw & md5Checksum
    emitted: list[tuple[str, dict[str, Any]]] = []
    mgr = UploadManager(
        FakeAuth(project_root=tmp_path),
        on_event=lambda t, p: emitted.append((t, p)),
        history_path=tmp_path / "up_hist.json",
    )
    class FakeResp:
        def json(self):
            return {
                "id": "up1",
                "name": "a.jpg",
                "mimeType": "image/jpeg",
                "size": 100,
                "modifiedTime": "2026-12-10T09:00:11.000Z",
                "md5Checksum": "cafebabe",
            }

    task = UploadFileTask(local_path=tmp_path / "a.jpg", name="a.jpg", size=100, drive_parent_id="fld1", relative_path="a.jpg")
    mgr._emit_uploaded_item(task, FakeResp(), "image/jpeg")
    assert emitted[-1][0] == "explorer_item_added"
    up_item = emitted[-1][1]["item"]
    assert up_item["modifiedTimeRaw"] == "2026-12-10T09:00:11.000Z"
    assert up_item["md5Checksum"] == "cafebabe"

    # DriveCleaner.search_cached_items preserves enriched metadata
    cleaner = DriveCleaner(
        FakeAuth(project_root=tmp_path),
        on_event=lambda *a: None,
        cache_path=tmp_path / "cleaner.json.gz",
    )
    cleaner._raw_items = [
        {
            "id": "c1",
            "name": "RAW_001.CR3",
            "mimeType": "image/x-canon-cr3",
            "size": 50000000,
            "modifiedTime": "2026-12-10T07:15:22.000Z",
            "md5Checksum": "abc123",
            "thumbnailVersion": "4",
            "imageMediaMetadata": {"width": 8192, "height": 5464},
            "parents": ["root"],
        }
    ]
    cleaner._search_dirty = True
    res = cleaner.search_cached_items("RAW_001")
    assert res["total_matches"] == 1
    c_item = res["items"][0]
    assert c_item["modifiedTimeRaw"] == "2026-12-10T07:15:22.000Z"
    assert c_item["md5Checksum"] == "abc123"
    assert c_item["thumbnailVersion"] == "4"
    assert c_item["imageMediaMetadata"] == {"width": 8192, "height": 5464}


@pytest.mark.browser
def test_browser_init_order_and_no_updater_ui():
    from tests.browser_harness import PhotoDriveBrowserHarness

    spy_script = """
(() => {
  let __hooks = undefined;
  Object.defineProperty(window, "PhotoDriveHooks", {
    configurable: true,
    enumerable: true,
    get() { return __hooks; },
    set(val) {
      if (val && typeof val.onInit === "function") {
        const origOnInit = val.onInit;
        val = Object.assign({}, val, {
          onInit(state, settings, ctx) {
            window.__hookOrder.push({
              event: "onInit",
              lastAuthEmail: ctx.getLastAuthEmail(),
              explorerListCallsBeforeInit: window.__apiCalls.filter((c) => c.method === "explorer_list").length,
            });
            return origOnInit(state, settings, ctx);
          },
        });
      }
      __hooks = val;
    },
  });
})();
"""
    with PhotoDriveBrowserHarness(extra_init_script=spy_script) as h:
        assert h.page_errors == []
        assert h.console_errors == []

        hook_order = h.evaluate("() => window.__hookOrder")
        assert len(hook_order) == 1
        assert hook_order[0]["lastAuthEmail"] == "photodrive@example.com"
        assert hook_order[0]["explorerListCallsBeforeInit"] == 0
        assert len(h.api_calls("explorer_list")) >= 1

        # No updater UI or focus-check calls
        assert h.evaluate("() => Boolean(document.getElementById('updateBanner'))") is False
        assert h.evaluate("() => Boolean(document.getElementById('checkUpdateBtn'))") is False
        assert h.evaluate("() => Boolean(document.getElementById('updateWebBtn'))") is False
        assert h.evaluate("() => typeof window.triggerFocusUpdateCheck") == "undefined"

        h.evaluate("() => { window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange')); }")
        assert h.api_calls("check_updates") == []
        assert h.api_calls("check_updates_quiet") == []
        assert h.api_calls("start_auto_update") == []


@pytest.mark.browser
def test_browser_non_clobbering_settings_sync():
    from tests.browser_harness import PhotoDriveBrowserHarness

    with PhotoDriveBrowserHarness() as h:
        assert h.page_errors == []
        h.evaluate("() => window.PhotoDriveGallery.syncSettings({ gallery_mode: true, pixel_cache_max_mb: 185 })")

        h.page.click("#clipWatchBtn")
        h.page.click("#settingsBtn")
        h.page.click("#saveSettingsBtn")

        save_calls = h.api_calls("save_user_settings")
        assert len(save_calls) == 2
        # #clipWatchBtn sends a partial patch so unrelated settings are never clobbered.
        assert save_calls[0]["args"][0] == {"clipboard_watch": True}
        saved_modal = save_calls[1]["args"][0]
        assert saved_modal["gallery_mode"] is True
        assert saved_modal["pixel_cache_max_mb"] == 185


@pytest.mark.browser
def test_browser_platform_helpers_and_modal_visibility_gating():
    from tests.browser_harness import PhotoDriveBrowserHarness

    with PhotoDriveBrowserHarness(platform_override="Win32") as h:
        assert h.evaluate("() => window.PhotoDriveHelpers.isMacPlatform()") is False
        assert "Mac" not in h.evaluate("() => navigator.userAgent")
        assert h.evaluate("() => window.PhotoDriveHelpers.isModKey({ ctrlKey: true, metaKey: false })") is True
        assert h.evaluate("() => window.PhotoDriveHelpers.isModKey({ ctrlKey: false, metaKey: true })") is False

        assert h.evaluate("() => window.PhotoDriveHelpers.isExplorerVisible()") is True
        h.page.click("#toggleExpandUploadBtn")
        assert h.evaluate("() => window.PhotoDriveHelpers.isExplorerVisible()") is False

        assert h.evaluate("() => window.PhotoDriveHelpers.hasOpenModal()") is False
        h.evaluate("""() => {
          const el = document.createElement('div');
          el.id = 'customGalleryModal';
          document.body.appendChild(el);
          window.PhotoDriveGallery.registerModal('customGalleryModal');
        }""")
        assert h.evaluate("() => window.PhotoDriveHelpers.hasOpenModal()") is True
        h.evaluate("() => document.getElementById('customGalleryModal').classList.add('hidden')")
        assert h.evaluate("() => window.PhotoDriveHelpers.hasOpenModal()") is False

    with PhotoDriveBrowserHarness(platform_override="MacIntel") as h_mac:
        assert h_mac.evaluate("() => window.PhotoDriveHelpers.isMacPlatform()") is True
        assert "Macintosh" in h_mac.evaluate("() => navigator.userAgent")
        assert h_mac.evaluate("() => window.PhotoDriveHelpers.isModKey({ ctrlKey: false, metaKey: true })") is True
        assert h_mac.evaluate("() => window.PhotoDriveHelpers.isModKey({ ctrlKey: true, metaKey: false })") is False
