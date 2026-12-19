"""Unit tests for Issue #33: account-scoped IPC, partial settings, macOS --minimized, and clean shutdown."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest


def _make_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any):
    import core.config as cfg_mod
    import core.pixel_cache as pc_mod
    import main as main_mod
    from core.drive_auth import DriveAuthManager

    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(cfg_mod, "get_pixel_cache_dir", lambda: tmp_path / "pixel_cache")
    monkeypatch.setattr(pc_mod, "get_pixel_cache_dir", lambda: tmp_path / "pixel_cache")
    monkeypatch.setattr(main_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(DriveAuthManager, "get_config_dir", staticmethod(lambda: tmp_path), raising=False)
    monkeypatch.setattr(main_mod, "notify_desktop", lambda *a, **kw: None)
    return main_mod.AppBridge(**kwargs)


# ---------------------------------------------------------------------------
# AC 1: add / switch / remove account cancels loads/handoffs, resets state,
#       removes _account_root_ids, and calls pixel_cache.purge_account
# ---------------------------------------------------------------------------


def test_account_add_switch_remove_resets_state_and_purges_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        active = {"email": "alice@example.com"}
        monkeypatch.setattr(bridge._auth, "get_active_email", lambda: active["email"])
        monkeypatch.setattr(bridge._auth, "list_accounts", lambda: [{"email": active["email"]}])
        monkeypatch.setattr(bridge._auth, "get_account_info", lambda: {"connected": "true", "email": active["email"]})
        monkeypatch.setattr(bridge._auth, "has_client_secret", lambda: True)

        def _fake_connect():
            active["email"] = "carol@example.com"

        def _fake_switch(email: str):
            active["email"] = email.strip().lower()

        def _fake_remove(email: str = ""):
            if not email or email.strip().lower() == active["email"]:
                active["email"] = "bob@example.com"

        monkeypatch.setattr(bridge._auth, "connect_oauth", _fake_connect)
        monkeypatch.setattr(bridge._auth, "switch_account", _fake_switch)
        monkeypatch.setattr(bridge._auth, "remove_account", _fake_remove)
        monkeypatch.setattr(bridge._cleaner, "start_scan", lambda *a, **kw: {"ok": True})

        handoff_cancels: list[int] = []
        monkeypatch.setattr(bridge._editor_handoff, "cancel", lambda *a, **kw: handoff_cancels.append(1) or True)
        purge_calls: list[str] = []
        orig_purge = bridge._pixel_cache.purge_account

        def _spy_purge(email: str):
            purge_calls.append(email)
            return orig_purge(email)

        monkeypatch.setattr(bridge._pixel_cache, "purge_account", _spy_purge)
        cleaner_cancels: list[int] = []
        monkeypatch.setattr(bridge._cleaner, "cancel_scan", lambda: cleaner_cancels.append(1))

        # Seed active load, folder, drop target, root ID cache, and undo stash
        def _seed_state(folder_id: str = "fld_123"):
            ev = threading.Event()
            bridge._single_pane_cancel_event = ev
            bridge._current_exp_folder_id = folder_id
            bridge._current_exp_folder_name = "Shoot A"
            bridge._os_drop_target = {"account_email": active["email"], "folder_id": folder_id}
            return ev

        # 1. Switch account
        ev_sw = _seed_state("fld_sw")
        res_sw = bridge.switch_google_account("Bob@Example.com")
        assert res_sw["ok"] is True
        assert ev_sw.is_set()
        assert len(handoff_cancels) == 1
        assert len(cleaner_cancels) == 1
        assert bridge._current_exp_folder_id == "root"
        assert bridge._current_exp_folder_name == "My Drive"
        assert bridge._os_drop_target == {}

        # 2. Add / connect account
        ev_add = _seed_state("fld_add")
        res_add = bridge.add_google_account()
        assert res_add["ok"] is True
        assert ev_add.is_set()
        assert len(handoff_cancels) == 2
        assert bridge._current_exp_folder_id == "root"
        assert bridge._current_exp_folder_name == "My Drive"
        assert bridge._os_drop_target == {}

        # 3. Remove account (case/whitespace normalized)
        bridge._account_root_ids["carol@example.com"] = "root_carol"
        bridge._account_root_ids["bob@example.com"] = "root_bob"
        bridge._pixel_cache.register_items(
            [{"id": "1ImgCarol0001", "thumbnailLink": "https://lh3.googleusercontent.com/c1=s220"}],
            account_email="carol@example.com",
        )
        bridge._pixel_cache.register_items(
            [{"id": "1ImgBob00001", "thumbnailLink": "https://lh3.googleusercontent.com/b1=s220"}],
            account_email="bob@example.com",
        )
        ev_rm = _seed_state("fld_rm")
        res_rm = bridge.remove_google_account("  Carol@Example.COM ")
        assert res_rm["ok"] is True
        assert ev_rm.is_set()
        assert len(handoff_cancels) == 3
        assert bridge._current_exp_folder_id == "root"
        assert bridge._current_exp_folder_name == "My Drive"
        assert bridge._os_drop_target == {}
        assert "carol@example.com" not in bridge._account_root_ids
        assert bridge._account_root_ids["bob@example.com"] == "root_bob"
        assert purge_calls == ["carol@example.com"]
        assert ("carol@example.com", "1ImgCarol0001") not in bridge._pixel_cache._items
        assert ("bob@example.com", "1ImgBob00001") in bridge._pixel_cache._items
    finally:
        bridge.shutdown()


def test_switch_account_failure_does_not_reset_active_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        bridge._current_exp_folder_id = "fld_keep"
        bridge._current_exp_folder_name = "Keep Me"
        bridge._os_drop_target = {"folder_id": "fld_keep"}
        ev = threading.Event()
        bridge._single_pane_cancel_event = ev

        res = bridge.switch_google_account("nonexistent@example.com")
        assert res["ok"] is False
        assert not ev.is_set()
        assert bridge._current_exp_folder_id == "fld_keep"
        assert bridge._os_drop_target == {"folder_id": "fld_keep"}
    finally:
        bridge.shutdown()


# ---------------------------------------------------------------------------
# AC 2: optional account_email snapshot & forwarding on paste / preview / enqueue
# ---------------------------------------------------------------------------


def test_paste_preview_enqueue_snapshot_normalized_account_email(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import main as main_mod

    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        active = {"email": "Alice@Example.com"}
        monkeypatch.setattr(bridge._auth, "get_active_email", lambda: active["email"])

        # 1. explorer_paste_drive_items snapshots normalized account_email before thread runs
        exp_calls: list[tuple[str, str, str, str]] = []
        cleaner_moves: list[tuple[list[str], str, str]] = []
        emitted: list[tuple[str, Any]] = []
        bridge._emit_to_ui = lambda t, p: emitted.append((t, p))

        def _fake_move(fid: str, target_id: str, account_email: str = ""):
            exp_calls.append(("move", fid, target_id, account_email))

        def _fake_copy(fid: str, target_id: str, account_email: str = ""):
            exp_calls.append(("copy", fid, target_id, account_email))

        bridge._explorer.move_item = _fake_move
        bridge._explorer.copy_item = _fake_copy
        bridge._cleaner.sync_cache_move = lambda ids, tid, account_email="": cleaner_moves.append((ids, tid, account_email))

        spawned: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _capture_thread(*args, **kwargs):
            t = orig_thread(*args, **kwargs)
            spawned.append(t)
            return t

        monkeypatch.setattr(main_mod.threading, "Thread", _capture_thread)

        res_cut = bridge.explorer_paste_drive_items("cut", ["f1"], "dst_1", account_email="  Bob@Example.COM ")
        active["email"] = "eve@example.com"
        assert res_cut["ok"] is True
        for t in spawned:
            t.join(timeout=2.0)
        spawned.clear()

        assert exp_calls == [("move", "f1", "dst_1", "bob@example.com")]
        assert cleaner_moves == [(["f1"], "dst_1", "bob@example.com")]
        assert any(t == "explorer_op" and p.get("account_email") == "bob@example.com" for t, p in emitted)

        # Copy with empty account_email resolves active normalized upfront
        active["email"] = "Alice@Example.com"
        res_copy = bridge.explorer_paste_drive_items("copy", ["f2"], "dst_2")
        active["email"] = "eve@example.com"
        assert res_copy["ok"] is True
        for t in spawned:
            t.join(timeout=2.0)
        assert exp_calls[-1] == ("copy", "f2", "dst_2", "alice@example.com")

        # 2. explorer_paste_os_files forwards normalized account_email to explorer_upload_paths
        upload_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            bridge,
            "explorer_upload_paths",
            lambda paths, folder_id="", folder_name="", account_email="", auto_copy_share_link=None: (
                upload_calls.append(
                    {
                        "paths": paths,
                        "folder_id": folder_id,
                        "folder_name": folder_name,
                        "account_email": account_email,
                        "auto_copy_share_link": auto_copy_share_link,
                    }
                )
                or {"ok": True}
            ),
        )
        fake_win32clip = SimpleNamespace(
            OpenClipboard=lambda: None,
            CloseClipboard=lambda: None,
            IsClipboardFormatAvailable=lambda fmt: True,
            GetClipboardData=lambda fmt: [str(tmp_path / "a.jpg")],
        )
        fake_win32con = SimpleNamespace(CF_HDROP=15)
        monkeypatch.setattr(main_mod.platform, "system", lambda: "Windows")
        monkeypatch.setitem(__import__("sys").modules, "win32clipboard", fake_win32clip)
        monkeypatch.setitem(__import__("sys").modules, "win32con", fake_win32con)

        res_os = bridge.explorer_paste_os_files("fld_os", "OS Folder", auto_copy_share_link=False, account_email="  Carol@Example.COM ")
        assert res_os["ok"] is True
        assert upload_calls[-1]["account_email"] == "carol@example.com"
        assert upload_calls[-1]["auto_copy_share_link"] is False

        # 3. preview_link forwards normalized account_email to scan_preview
        scan_calls: list[str] = []
        bridge._manager.scan_preview = lambda target, dest_root="", export_google_docs=True, account_email="": (
            scan_calls.append(account_email)
            or {"title": "T", "url": target.original_url, "total_files": 1, "total_folders": 0, "total_bytes": 10, "extensions": {}, "ext_bytes": {}, "files": []}
        )
        res_prev = bridge.preview_link("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQr/view", account_email="  Dana@Example.COM ")
        assert res_prev["ok"] is True
        assert scan_calls == ["dana@example.com"]

        # 4. enqueue_filtered forwards normalized account_email to manager.enqueue
        enqueue_calls: list[str] = []
        bridge._manager.enqueue = lambda **kw: enqueue_calls.append(kw.get("account_email", "")) or []
        res_enq = bridge.enqueue_filtered("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQr/view", ["id1"], account_email="  Erin@Example.COM ")
        assert res_enq["ok"] is True
        assert enqueue_calls == ["erin@example.com"]
    finally:
        bridge.shutdown()


# ---------------------------------------------------------------------------
# AC 3: explorer_list/search_cached/mkdir/rename normalize upfront;
#       explorer_delete_permanent_many/empty_trash emit account_email + file_ids & sync cleaner
# ---------------------------------------------------------------------------


def test_explorer_ops_normalize_email_and_permanent_delete_syncs_cleaner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import main as main_mod

    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        active = {"email": "alice@example.com"}
        monkeypatch.setattr(bridge._auth, "get_active_email", lambda: active["email"])

        # explorer_list normalizes account_email and updates current folder when matching active case-insensitively
        list_accts: list[str] = []
        bridge._explorer.list_folder = lambda fid, sq="", account_email="": (
            list_accts.append(account_email)
            or {
                "folder_id": fid,
                "folder_name": "Album X",
                "parents": [],
                "is_trash": False,
                "items": [{"id": "1ItemList0001", "thumbnailLink": "https://lh3.googleusercontent.com/i1=s220"}],
            }
        )
        res_list = bridge.explorer_list("fld_x", "", "  ALICE@example.com ")
        assert res_list["ok"] is True
        assert list_accts == ["alice@example.com"]
        assert bridge._current_exp_folder_id == "fld_x"
        assert bridge._current_exp_folder_name == "Album X"
        assert ("alice@example.com", "1ItemList0001") in bridge._pixel_cache._items

        # explorer_search_cached accepts & forwards normalized account_email
        search_accts: list[str] = []
        bridge._cleaner.search_cached_items = lambda q, account_email="": (
            search_accts.append(account_email)
            or {"has_cache": True, "items": [{"id": "1ItemSearch01", "thumbnailLink": "https://lh3.googleusercontent.com/s1=s220"}]}
        )
        res_search = bridge.explorer_search_cached("wedding", account_email="  BOB@Example.COM ")
        assert res_search["ok"] is True
        assert search_accts == ["bob@example.com"]
        assert ("bob@example.com", "1ItemSearch01") in bridge._pixel_cache._items

        # explorer_mkdir and explorer_rename normalize account_email and sync cleaner cache
        mk_calls: list[tuple[str, str]] = []
        rn_calls: list[tuple[str, str, str]] = []
        bridge._explorer.create_folder = lambda pid, name, account_email="": (
            mk_calls.append((name, account_email))
            or {"id": "fld_new", "name": name, "mimeType": "application/vnd.google-apps.folder"}
        )
        bridge._explorer.rename_item = lambda fid, name, account_email="": rn_calls.append((fid, name, account_email))
        cleaner_add: list[tuple[str, str, str]] = []
        cleaner_ren: list[tuple[str, str, str]] = []
        bridge._cleaner.sync_cache_add_folder = lambda created, pid, account_email="": cleaner_add.append((created["id"], pid, account_email))
        bridge._cleaner.sync_cache_rename = lambda fid, name, account_email="": cleaner_ren.append((fid, name, account_email))

        assert bridge.explorer_mkdir("p1", "New", account_email="  ALICE@Example.com ")["ok"] is True
        assert mk_calls == [("New", "alice@example.com")]
        assert cleaner_add == [("fld_new", "p1", "alice@example.com")]

        assert bridge.explorer_rename("f1", "Renamed", account_email="  ALICE@Example.com ")["ok"] is True
        assert rn_calls == [("f1", "Renamed", "alice@example.com")]
        assert cleaner_ren == [("f1", "Renamed", "alice@example.com")]

        # explorer_delete_permanent_many emits account_email + file_ids and syncs cleaner cache
        emitted: list[tuple[str, Any]] = []
        bridge._emit_to_ui = lambda t, p: emitted.append((t, p))
        bridge._explorer.delete_permanently = lambda fid, account_email="": None
        trash_syncs: list[tuple[list[str], str]] = []
        bridge._cleaner.sync_cache_trash = lambda fids, account_email="": trash_syncs.append((fids, account_email)) or []

        spawned: list[threading.Thread] = []
        orig_thread = threading.Thread

        def _capture(*args, **kwargs):
            t = orig_thread(*args, **kwargs)
            spawned.append(t)
            return t

        monkeypatch.setattr(main_mod.threading, "Thread", _capture)

        res_del = bridge.explorer_delete_permanent_many(["f10", "f11"], account_email="  ALICE@Example.com ")
        assert res_del["ok"] is True
        for t in spawned:
            t.join(timeout=2.0)
        spawned.clear()

        perm_ev = [p for t, p in emitted if t == "explorer_permanent_delete"]
        assert perm_ev == [{"action": "delete_permanent_many", "account_email": "alice@example.com", "file_ids": ["f10", "f11"]}]
        assert trash_syncs == [(["f10", "f11"], "alice@example.com")]

        # explorer_empty_trash emits account_email + file_ids and clears cleaner trash quota
        emitted.clear()
        bridge._cleaner._account_email = "alice@example.com"
        bridge._cleaner._cache_loaded = True
        bridge._cleaner._raw_items = [
            {"id": "keep1", "name": "keep.jpg", "mimeType": "image/jpeg", "size": "100", "parents": ["root_a"]}
        ]
        bridge._cleaner._root_id = "root_a"
        bridge._cleaner._quota_info = {"usage": "500", "usageInDrive": "100", "usageInDriveTrash": "400"}
        bridge._explorer.empty_trash = lambda account_email="": None

        res_empty = bridge.explorer_empty_trash(account_email="  ALICE@Example.com ")
        assert res_empty["ok"] is True
        for t in spawned:
            t.join(timeout=2.0)

        perm_empty = [p for t, p in emitted if t == "explorer_permanent_delete"]
        assert perm_empty == [{"action": "explorer_empty_trash", "account_email": "alice@example.com", "file_ids": []}]
        assert bridge._cleaner._quota_info["usageInDriveTrash"] == 0
        assert bridge._cleaner._quota_info["usage"] == 100
    finally:
        bridge.shutdown()


# ---------------------------------------------------------------------------
# AC 4: save_user_settings numeric coercion, partial patches, changed-key side effects,
#       and auto_start_minimized default = False
# ---------------------------------------------------------------------------


def test_default_auto_start_minimized_is_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import core.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: tmp_path)
    settings = cfg_mod.load_settings()
    assert settings["auto_start_minimized"] is False


def test_save_user_settings_partial_patch_and_numeric_coercion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import main as main_mod

    autostart_calls: list[bool] = []
    monkeypatch.setattr(main_mod, "set_autostart", lambda en: autostart_calls.append(en) or True)

    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        dl_speed_calls: list[float] = []
        up_speed_calls: list[float] = []
        up_worker_calls: list[int] = []
        dl_tuning_calls: list[tuple[int, int, Any]] = []
        pc_max_calls: list[int] = []

        monkeypatch.setattr(bridge._manager, "set_speed_limit_mbps", lambda v: dl_speed_calls.append(v))
        monkeypatch.setattr(bridge._uploader, "set_speed_limit_mbps", lambda v: up_speed_calls.append(v))
        monkeypatch.setattr(bridge._uploader, "set_upload_workers", lambda v: up_worker_calls.append(v))
        monkeypatch.setattr(bridge._manager, "set_tuning", lambda w, r, speed_mode=None: dl_tuning_calls.append((w, r, speed_mode)))
        monkeypatch.setattr(bridge._pixel_cache.store, "set_max_mb", lambda v: pc_max_calls.append(v))

        # User opted out of per-upload auto-share while global setting stays True
        bridge._settings["auto_copy_share_link"] = True
        bridge._auto_copy_share_next = False

        # 1. Partial patch { clipboard_watch: False } has ZERO side effects on unrelated keys
        res1 = bridge.save_user_settings({"clipboard_watch": False})
        assert res1["ok"] is True
        assert bridge._settings["clipboard_watch"] is False
        assert bridge._auto_copy_share_next is False
        assert autostart_calls == []
        assert dl_speed_calls == []
        assert up_speed_calls == []
        assert up_worker_calls == []
        assert dl_tuning_calls == []
        assert pc_max_calls == []

        # 2. Saving auto_copy_share_link=True when already True keeps _auto_copy_share_next False
        bridge.save_user_settings({"auto_copy_share_link": True})
        assert bridge._auto_copy_share_next is False

        # 3. Changing auto_copy_share_link=True -> False updates _auto_copy_share_next
        bridge.save_user_settings({"auto_copy_share_link": False})
        assert bridge._auto_copy_share_next is False
        bridge.save_user_settings({"auto_copy_share_link": True})
        assert bridge._auto_copy_share_next is True

        # 4. Autostart only called when auto_start_minimized actually changes
        bridge.save_user_settings({"auto_start_minimized": False})
        assert autostart_calls == []
        bridge.save_user_settings({"auto_start_minimized": True})
        assert autostart_calls == [True]
        bridge.save_user_settings({"auto_start_minimized": True})
        assert autostart_calls == [True]
        bridge.save_user_settings({"auto_start_minimized": False})
        assert autostart_calls == [True, False]

        # 5. Numeric validation/coercion before persisting
        bridge.save_user_settings(
            {
                "custom_workers": 99,
                "upload_workers": "bad",
                "max_speed_mbps": float("nan"),
                "reserve_bandwidth_pct": 0,
                "pixel_cache_max_mb": 500,
            }
        )
        assert bridge._settings["custom_workers"] == 16
        assert bridge._settings["upload_workers"] == 4
        assert bridge._settings["max_speed_mbps"] == 0.0
        assert bridge._settings["reserve_bandwidth_pct"] == 0
        assert bridge._settings["pixel_cache_max_mb"] == 200
        assert up_worker_calls == []  # coerced 4 == existing 4
        assert pc_max_calls == [200]
        assert dl_tuning_calls[-1] == (16, 0, "auto")

        # Verify persisted JSON matches coerced values
        saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved["custom_workers"] == 16
        assert saved["upload_workers"] == 4
        assert saved["max_speed_mbps"] == 0.0
        assert saved["reserve_bandwidth_pct"] == 0
        assert saved["pixel_cache_max_mb"] == 200
    finally:
        bridge.shutdown()


# ---------------------------------------------------------------------------
# AC 5: macOS login launch with --minimized minimizes window
# ---------------------------------------------------------------------------


def test_parse_start_minimized_macos_and_windows():
    import main as main_mod

    assert main_mod._parse_start_minimized(["app"], "Darwin") == (False, False)
    assert main_mod._parse_start_minimized(["app", "--minimized"], "Darwin") == (False, True)
    assert main_mod._parse_start_minimized(["app", "--autostart"], "Darwin") == (False, True)
    assert main_mod._parse_start_minimized(["app", "--minimized"], "Windows") == (True, False)
    assert main_mod._parse_start_minimized(["app", "--autostart"], "Linux") == (True, False)


# ---------------------------------------------------------------------------
# AC 6: shutdown order, POSIX open_folder reaps process with timeout,
#       and closing instance socket cleans up photodrive_instance.port
# ---------------------------------------------------------------------------


def test_shutdown_stops_active_workers_before_flushing_and_cleans_port_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = _make_bridge(tmp_path, monkeypatch)
    events: list[str] = []

    bridge._cleaner.cancel_scan = lambda: events.append("cleaner_cancel")
    bridge._editor_handoff.cancel = lambda *a, **kw: events.append("handoff_cancel") or True
    bridge._pixel_cache.cancel_pending = lambda: events.append("pc_cancel")
    bridge._pixel_cache.shutdown = lambda: events.append("pc_shutdown")

    bridge._manager.get_all_jobs = lambda: [
        {"job_id": "dl_active", "status": "downloading"},
        {"job_id": "dl_done", "status": "done"},
    ]
    bridge._manager.pause_job = lambda jid: events.append(f"dl_pause:{jid}") or True
    bridge._manager.flush_history = lambda: events.append("dl_flush")

    bridge._uploader.get_all_jobs = lambda: [{"job_id": "up_active", "status": "uploading"}]
    bridge._uploader.pause_job = lambda jid: events.append(f"up_pause:{jid}") or True
    bridge._uploader.flush_history = lambda: events.append("up_flush")

    bridge._transfer.get_all_jobs = lambda: [{"job_id": "tr_active", "status": "running"}]
    bridge._transfer.pause_job = lambda jid: events.append(f"tr_pause:{jid}") or True
    bridge._transfer.flush_history = lambda: events.append("tr_flush")

    # Bind real ephemeral instance socket + port file
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    port_file = tmp_path / "photodrive_instance.port"
    port_file.write_text(str(port), encoding="utf-8")
    bridge._set_instance_socket(srv)

    bridge.shutdown()

    assert "dl_pause:dl_active" in events
    assert "dl_pause:dl_done" not in events
    assert "up_pause:up_active" in events
    assert "tr_pause:tr_active" in events
    assert events.index("cleaner_cancel") < events.index("dl_flush")
    assert events.index("handoff_cancel") < events.index("dl_flush")
    assert events.index("dl_pause:dl_active") < events.index("dl_flush")
    assert events.index("up_pause:up_active") < events.index("up_flush")
    assert events.index("tr_pause:tr_active") < events.index("tr_flush")
    assert not port_file.exists()


def test_close_instance_socket_preserves_other_instance_port_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = _make_bridge(tmp_path, monkeypatch)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port_file = tmp_path / "photodrive_instance.port"
    port_file.write_text("54321", encoding="utf-8")  # different port owned by another instance
    bridge._set_instance_socket(srv)
    bridge._close_instance_socket()
    assert port_file.exists()
    assert port_file.read_text(encoding="utf-8") == "54321"
    bridge.shutdown()


def test_posix_open_folder_uses_bounded_run_instead_of_popen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import main as main_mod

    bridge = _make_bridge(tmp_path, monkeypatch)
    try:
        target = tmp_path / "shots"
        target.mkdir()
        run_calls: list[tuple[list[str], dict[str, Any]]] = []
        popen_mock = MagicMock(side_effect=AssertionError("Popen should not be used on POSIX open_folder"))

        monkeypatch.setattr(main_mod.subprocess, "Popen", popen_mock)
        monkeypatch.setattr(
            main_mod.subprocess,
            "run",
            lambda argv, **kw: run_calls.append((argv, kw)) or subprocess.CompletedProcess(argv, 0),
        )

        monkeypatch.setattr(main_mod.platform, "system", lambda: "Darwin")
        bridge.open_folder(str(target))
        assert run_calls[-1][0] == ["open", "--", str(target)]
        assert run_calls[-1][1].get("timeout") == 10
        assert run_calls[-1][1].get("stdin") == subprocess.DEVNULL

        monkeypatch.setattr(main_mod.platform, "system", lambda: "Linux")
        bridge.open_folder(str(target))
        assert run_calls[-1][0] == ["xdg-open", str(target)]
        assert run_calls[-1][1].get("timeout") == 10
        assert run_calls[-1][1].get("stdin") == subprocess.DEVNULL
    finally:
        bridge.shutdown()
