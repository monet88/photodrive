"""Seam 2 & Seam 3 tests for Ticket #15: DriveLink-Desktop coexistence & Explorer shortcuts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# Seam 2: Windows DriveLink-Desktop auto-detection & detached launcher
# ---------------------------------------------------------------------------


def test_drivelink_autodetect_precedence_and_never_probes_userdata(tmp_path: Path):
    from core.gallery_bridge import detect_drivelink_exe

    local_app_data = tmp_path / "LocalAppData"
    velopack_exe = local_app_data / "QuangHuy.DriveLink" / "current" / "DriveLink.exe"
    reg_exe = tmp_path / "RegistryDir" / "DriveLink.exe"
    which_exe = tmp_path / "PathDir" / "DriveLink.exe"
    saved_exe = tmp_path / "SavedDir" / "DriveLink.exe"
    userdata_exe = local_app_data / "DriveLink" / "DriveLink.exe"

    for p in (velopack_exe, reg_exe, which_exe, saved_exe, userdata_exe):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("stub", encoding="utf-8")

    probed_paths: list[str] = []

    def tracking_is_file(p: str) -> bool:
        probed_paths.append(str(p))
        return Path(p).is_file()

    # 1. Velopack wins when present
    found = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: f'"{reg_exe}" --minimized',
        which_fn=lambda _: str(which_exe),
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found == str(velopack_exe)

    # 2. Remove Velopack -> Registry (quoted with args) wins
    velopack_exe.unlink()
    found = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: f'"{reg_exe}" --minimized',
        which_fn=lambda _: str(which_exe),
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found == str(reg_exe)

    # Also test unquoted Registry value with args
    found_unquoted = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: f"{reg_exe} --tray",
        which_fn=lambda _: str(which_exe),
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found_unquoted == str(reg_exe)

    # 3. Remove Registry -> which("DriveLink.exe") wins
    reg_exe.unlink()
    found = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: f'"{reg_exe}" --minimized',
        which_fn=lambda _: str(which_exe),
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found == str(which_exe)

    # 4. Remove which -> saved drivelink_exe_path wins
    which_exe.unlink()
    found = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: "",
        which_fn=lambda _: None,
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found == str(saved_exe)

    # 5. Remove saved -> returns "" and NEVER probed %LOCALAPPDATA%\DriveLink\
    saved_exe.unlink()
    probed_paths.clear()
    found = detect_drivelink_exe(
        env={"LOCALAPPDATA": str(local_app_data)},
        registry_reader=lambda: "",
        which_fn=lambda _: None,
        is_file_fn=tracking_is_file,
        saved_path=str(saved_exe),
        system_fn=lambda: "Windows",
    )
    assert found == ""
    userdata_dir = str(local_app_data / "DriveLink").lower()
    assert not any(userdata_dir in p.lower() for p in probed_paths), f"Probed user-data dir: {probed_paths}"


def test_drivelink_detached_launch_and_picker_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import core.gallery_bridge as gb
    import main as main_mod

    monkeypatch.setattr(main_mod, "load_settings", lambda: {"auto_start_minimized": False, "drivelink_exe_path": ""})
    saved_snapshots: list[dict[str, Any]] = []
    monkeypatch.setattr(gb, "save_settings", lambda s: saved_snapshots.append(dict(s)))
    monkeypatch.setattr(gb.platform, "system", lambda: "Windows")
    monkeypatch.setattr(gb, "detect_drivelink_exe", lambda **_: "")

    picked_exe = tmp_path / "Custom" / "DriveLink.exe"
    picked_exe.parent.mkdir(parents=True, exist_ok=True)
    picked_exe.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(gb, "open_single_file_dialog", lambda *a, **kw: str(picked_exe))

    popen_calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append((cmd, kwargs))

        class DummyProc:
            pid = 4242

        return DummyProc()

    monkeypatch.setattr(gb.subprocess, "Popen", fake_popen)

    bridge = main_mod.AppBridge()
    bridge._window = object()  # type: ignore[assignment]
    res = bridge.gallery_open_drivelink()

    assert res["ok"] is True
    assert res["path"] == str(picked_exe)
    assert bridge._settings["drivelink_exe_path"] == str(picked_exe)
    assert saved_snapshots and saved_snapshots[-1]["drivelink_exe_path"] == str(picked_exe)

    assert len(popen_calls) == 1
    cmd, kwargs = popen_calls[0]
    assert cmd == [str(picked_exe)]
    assert kwargs["shell"] is False
    assert kwargs.get("close_fds") is True
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    flags = int(kwargs.get("creationflags", 0))
    assert (flags & create_no_window) == 0


def test_drivelink_rejected_on_non_windows(monkeypatch: pytest.MonkeyPatch):
    import core.gallery_bridge as gb
    import main as main_mod

    monkeypatch.setattr(main_mod, "load_settings", lambda: {"auto_start_minimized": False})
    monkeypatch.setattr(gb.platform, "system", lambda: "Darwin")

    bridge = main_mod.AppBridge()
    res_open = bridge.gallery_open_drivelink()
    res_pick = bridge.gallery_choose_drivelink_exe()

    assert res_open["ok"] is False
    assert res_pick["ok"] is False


# ---------------------------------------------------------------------------
# Seam 3: Browser UI (legacy dual-pane controls, DriveLink button, shortcuts)
# ---------------------------------------------------------------------------


def _sample_items() -> list[dict[str, Any]]:
    return [
        {
            "id": "img_1",
            "name": "Photo_1.jpg",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 1024,
            "modifiedTime": "2026-12-10 10:00",
            "modifiedTimeRaw": "2026-12-10T10:00:00.000Z",
            "thumbnailLink": "",
            "shared": False,
        },
        {
            "id": "img_2",
            "name": "Photo_2.jpg",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 2048,
            "modifiedTime": "2026-12-10 10:01",
            "modifiedTimeRaw": "2026-12-10T10:01:00.000Z",
            "thumbnailLink": "",
            "shared": False,
        },
    ]


@pytest.mark.browser
def test_browser_legacy_dual_controls_hidden_by_default_and_toggleable():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    state = default_initial_state()
    state["settings"]["exp_view_layout"] = "dual"
    state["settings"]["exp_dual_left_account"] = "alice@example.com"
    state["settings"]["exp_dual_right_account"] = "bob@example.com"
    state["auth"] = {
        "connected": True,
        "email": "alice@example.com",
        "accounts": [
            {"email": "alice@example.com", "active": True},
            {"email": "bob@example.com", "active": False},
        ],
    }
    state["transfer_jobs"] = [
        {
            "job_id": "tr_1",
            "status": "completed",
            "percent": 100,
            "total_files": 1,
            "done_files": 1,
            "failed_files": 0,
            "mode": "copy",
            "src_email": "alice@example.com",
            "dst_email": "bob@example.com",
        }
    ]
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "parents": [],
                "is_trash": False,
                "items": _sample_items(),
            },
        },
        "explorer_quota": {"ok": True, "info": {"user_name": "Test", "free_bytes": 10 * 1024**3}},
    }

    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, platform_override="Win32") as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#dualLeftList .exp-item[data-id='img_1']")

        # 1. Legacy 4 buttons & transferQueueWrap hidden by default
        for btn_id in ("#dualCopyL2RBtn", "#dualMoveL2RBtn", "#dualCopyR2LBtn", "#dualMoveR2LBtn"):
            assert not page.locator(btn_id).is_visible()
        assert not page.locator("#transferQueueWrap").is_visible()

        # 2. Dual swap stays visible and functional
        assert page.locator("#dualSwapBtn").is_visible()
        assert page.locator("#dualLeftAccountSelect").input_value() == "alice@example.com"
        assert page.locator("#dualRightAccountSelect").input_value() == "bob@example.com"
        page.click("#dualSwapBtn")
        assert page.locator("#dualLeftAccountSelect").input_value() == "bob@example.com"
        assert page.locator("#dualRightAccountSelect").input_value() == "alice@example.com"

        # 3. Context menu omits transfer items when hidden
        page.locator("#dualLeftList .exp-item[data-id='img_1']").click(button="right")
        page.wait_for_selector("#expContextMenu:not(.hidden)")
        assert page.locator("#ctxDualCopyOther").count() == 0
        assert page.locator("#ctxDualMoveOther").count() == 0
        assert page.locator("#ctxDualShare").count() == 1
        page.keyboard.press("Escape")

        # 4. Settings toggle re-shows them immediately & persists
        page.click("#settingsBtn")
        page.wait_for_selector("#settingsModal:not(.hidden)")
        chk = page.locator("#hideLegacyCrossCopyCheck")
        assert chk.is_checked()
        chk.uncheck()
        page.click("#saveSettingsBtn")
        page.wait_for_selector("#settingsModal", state="hidden")

        save_calls = h.api_calls("save_user_settings")
        assert save_calls and save_calls[-1]["args"][0]["hide_legacy_cross_copy_controls"] is False

        for btn_id in ("#dualCopyL2RBtn", "#dualMoveL2RBtn", "#dualCopyR2LBtn", "#dualMoveR2LBtn"):
            assert page.locator(btn_id).is_visible()
        assert page.locator("#transferQueueWrap").is_visible()

        page.locator("#dualLeftList .exp-item[data-id='img_1']").click(button="right")
        page.wait_for_selector("#expContextMenu:not(.hidden)")
        assert page.locator("#ctxDualCopyOther").count() == 1
        assert page.locator("#ctxDualMoveOther").count() == 1


@pytest.mark.browser
def test_browser_drivelink_launcher_windows_only():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    state = default_initial_state()
    state["settings"]["exp_view_layout"] = "dual"
    responses = {
        "gallery_open_drivelink": {"ok": True, "path": "C:/DriveLink/DriveLink.exe"},
    }

    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, platform_override="Win32") as h:
        page = h.page
        assert page is not None
        btn = page.locator("#dualOpenDriveLinkBtn")
        assert btn.is_visible()
        btn.click()
        assert len(h.api_calls("gallery_open_drivelink")) == 1

    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, platform_override="MacIntel") as h:
        page = h.page
        assert page is not None
        assert not page.locator("#dualOpenDriveLinkBtn").is_visible()


@pytest.mark.browser
def test_browser_explorer_shortcuts_windows_and_macos_parity_and_guards():
    from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

    def make_responses():
        return {
            "explorer_list": {
                "ok": True,
                "data": {
                    "folder_id": "root",
                    "folder_name": "My Drive",
                    "parents": [],
                    "is_trash": False,
                    "items": _sample_items(),
                },
            },
            "explorer_share": {"ok": True, "link": "https://drive.google.com/file/d/shared/view"},
            "explorer_trash_many": {"ok": True, "async": True},
            "explorer_paste_drive_items": {"ok": True},
        }

    items_json = json.dumps(_sample_items())
    dynamic_list_script = f"""
    window.addEventListener('DOMContentLoaded', () => {{
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {{
        get(t, p) {{
          if (p === 'explorer_list') {{
            return async (folderId = 'root', search = '') => {{
              window.__apiCalls.push({{ method: 'explorer_list', args: [folderId, search] }});
              return {{
                ok: true,
                data: {{
                  folder_id: folderId,
                  folder_name: folderId === 'root' ? 'My Drive' : folderId,
                  parents: [],
                  is_trash: folderId === '__trash__',
                  items: {items_json},
                }},
              }};
            }};
          }}
          return t[p];
        }}
      }});
    }});
    """

    # --- Windows (Control) ---
    with PhotoDriveBrowserHarness(
        initial_state=default_initial_state(),
        api_responses=make_responses(),
        platform_override="Win32",
        extra_init_script=dynamic_list_script,
    ) as h:
        page = h.page
        assert page is not None
        page.on("dialog", lambda d: d.accept())
        page.wait_for_selector("#explorerList .exp-item[data-id='img_1']")

        # Mod+L with empty selection -> shares current folder ("root")
        page.keyboard.press("Control+l")
        page.wait_for_timeout(50)
        shares = h.api_calls("explorer_share")
        assert len(shares) == 1 and shares[0]["args"][0] == "root"

        # Delete with empty selection -> ignored (not swallowed, no API call)
        del_prevented = page.evaluate(
            """() => {
              const ev = new KeyboardEvent('keydown', { key: 'Delete', bubbles: true, cancelable: true });
              document.dispatchEvent(ev);
              return ev.defaultPrevented;
            }"""
        )
        assert del_prevented is False
        assert len(h.api_calls("explorer_trash_many")) == 0

        # Mod+A selects all
        page.keyboard.press("Control+a")
        assert page.locator("#explorerList .exp-item.selected").count() == 2

        # Mod+C then Mod+V
        page.keyboard.press("Control+c")
        page.keyboard.press("Control+v")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_paste_drive_items")) == 1

        # Mod+L with selection -> shares first selected item
        page.keyboard.press("Control+l")
        page.wait_for_timeout(50)
        shares = h.api_calls("explorer_share")
        assert len(shares) == 2 and shares[1]["args"][0] == "img_1"

        # Suppression: input focus
        page.focus("#expSearchInput")
        page.keyboard.press("Control+l")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_share")) == 2
        page.evaluate("() => document.activeElement?.blur?.()")

        # Suppression: expanded Upload Queue hides #explorerCard
        page.click("#toggleExpandUploadBtn")
        page.keyboard.press("Control+l")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_share")) == 2
        page.click("#toggleExpandUploadBtn")

        # Suppression: open modal
        page.click("#settingsBtn")
        page.keyboard.press("Control+l")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_share")) == 2
        page.click("#closeSettingsBtn")

        # Delete with selection -> trashes
        page.keyboard.press("Delete")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_trash_many")) == 1

        # Special views (__drives__ and __trash__) ignore Mod+L and Delete even with a selected item
        for special_id, special_name in (("__drives__", "Bộ nhớ dùng chung"), ("__trash__", "Thùng rác")):
            page.evaluate("([id, name]) => selectTreeFolder(id, name)", [special_id, special_name])
            page.wait_for_timeout(50)
            res = page.evaluate(
                """() => {
                  const first = document.querySelector('#explorerList .exp-item');
                  if (first) first.click();
                  const lEv = new KeyboardEvent('keydown', { key: 'l', ctrlKey: true, bubbles: true, cancelable: true });
                  document.dispatchEvent(lEv);
                  const dEv = new KeyboardEvent('keydown', { key: 'Delete', bubbles: true, cancelable: true });
                  document.dispatchEvent(dEv);
                  return { sel: expSelectedIds.size, l: lEv.defaultPrevented, d: dEv.defaultPrevented };
                }"""
            )
            assert res["sel"] >= 1
            assert res["l"] is False and res["d"] is False
        assert len(h.api_calls("explorer_share")) == 2
        assert len(h.api_calls("explorer_trash_many")) == 1

    # --- macOS (Meta, NOT Control) ---
    with PhotoDriveBrowserHarness(
        initial_state=default_initial_state(), api_responses=make_responses(), platform_override="MacIntel"
    ) as h:
        page = h.page
        assert page is not None
        page.on("dialog", lambda d: d.accept())
        page.wait_for_selector("#explorerList .exp-item[data-id='img_1']")

        # Control+a must NOT select all on macOS
        page.keyboard.press("Control+a")
        assert page.locator("#explorerList .exp-item.selected").count() == 0

        # Meta+a selects all
        page.keyboard.press("Meta+a")
        assert page.locator("#explorerList .exp-item.selected").count() == 2

        # Meta+l shares selected item
        page.keyboard.press("Meta+l")
        page.wait_for_timeout(50)
        shares = h.api_calls("explorer_share")
        assert len(shares) == 1 and shares[0]["args"][0] == "img_1"

        # Meta+Backspace trashes on macOS
        page.keyboard.press("Meta+Backspace")
        page.wait_for_timeout(50)
        assert len(h.api_calls("explorer_trash_many")) == 1

