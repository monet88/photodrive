"""Seam 1 (backend), Seam 2 (clipboard adapter), and Seam 3 (Playwright UI) tests for Ticket #14."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state


def _make_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    clipboard_copy=None,
    clipboard_paste=None,
):
    import core.config as cfg_mod
    import main as main_mod
    from core.drive_auth import DriveAuthManager

    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(DriveAuthManager, "get_config_dir", staticmethod(lambda: tmp_path), raising=False)
    monkeypatch.setattr(main_mod, "set_autostart", lambda *a, **kw: None)
    monkeypatch.setattr(main_mod, "notify_desktop", lambda *a, **kw: None)
    return main_mod.AppBridge(clipboard_copy=clipboard_copy, clipboard_paste=clipboard_paste)


# ---------------------------------------------------------------------------
# Seam 1: DriveExplorer 403 fallback, UploadJob top_level_ids, completion gate
# ---------------------------------------------------------------------------


def test_drive_explorer_share_link_403_fallback(monkeypatch: pytest.MonkeyPatch):
    from core.drive_auth import DriveAuthManager
    from core.uploader import DriveExplorer

    class Http403(Exception):
        def __init__(self):
            self.resp = type("Resp", (), {"status": 403})()

    class FakeExec:
        def __init__(self, fn):
            self._fn = fn

        def execute(self):
            return self._fn()

    class FakePerms:
        def list(self, **kwargs):
            def _raise():
                raise Http403()

            return FakeExec(_raise)

        def create(self, **kwargs):
            return FakeExec(lambda: {})

    class FakeFiles:
        def get(self, **kwargs):
            return FakeExec(lambda: {"webViewLink": "https://drive.google.com/file/d/f403/view"})

    class FakeSvc:
        def permissions(self):
            return FakePerms()

        def files(self):
            return FakeFiles()

    explorer = DriveExplorer(auth=DriveAuthManager())
    monkeypatch.setattr(explorer, "_require_service", lambda email="": FakeSvc())

    detail = explorer.get_or_create_share_link_detail("f403", account_email="a@example.com")
    assert detail == {
        "link": "https://drive.google.com/file/d/f403/view",
        "permission_warning": True,
    }
    assert explorer.get_or_create_share_link("f403", account_email="a@example.com") == detail["link"]

    # Transient 403 rateLimitExceeded must retry and succeed rather than returning permission_warning=True
    attempts = {"n": 0}
    class _Rate403(Exception):
        def __init__(self, body: bytes):
            self.resp = type("Resp", (), {"status": 403})()
            self.content = body
    class _RateLimitPerms:
        def list(self, **_kw):
            def _exec():
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise _Rate403(b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}')
                return {"permissions": [{"id": "p1", "type": "anyone", "role": "reader"}]}
            return FakeExec(_exec)
    class _RateSvc(FakeSvc):
        def permissions(self):
            return _RateLimitPerms()
    monkeypatch.setattr(explorer, "_require_service", lambda email="": _RateSvc())
    ok_detail = explorer.get_or_create_share_link_detail("f403", account_email="a@example.com")
    assert ok_detail["permission_warning"] is False
    assert attempts["n"] == 2

    # Backslash in search query must be escaped before quotes
    captured_q: list[str] = []
    class _SearchFiles:
        def list(self, **kwargs):
            captured_q.append(kwargs.get("q", ""))
            return FakeExec(lambda: {"files": []})
    class _SearchSvc:
        def files(self):
            return _SearchFiles()
    monkeypatch.setattr(explorer, "_require_service", lambda email="": _SearchSvc())
    explorer.list_folder("root", search_query="a\\b'c")
    assert "a\\\\b\\'c" in captured_q[0]


def test_upload_job_top_level_ids_persistence_and_partial_tasks(tmp_path: Path):
    from core.drive_auth import DriveAuthManager
    from core.uploader import UploadFileTask, UploadJob, UploadManager

    hist = tmp_path / "upload_history.json"
    mgr1 = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=hist)

    job = UploadJob(
        job_id="j14",
        local_paths=["C:/photos/shoot"],
        target_folder_id="parent1",
        target_folder_name="Clients",
        account_email="studio@example.com",
        top_level_ids=[{"id": "drv_shoot", "name": "shoot"}],
        auto_copy_share_link=False,
        status="done",
        failed_files=1,
        completed_files=1,
        total_files=2,
        tasks=[
            UploadFileTask(
                local_path=Path("C:/photos/shoot/a.jpg"),
                name="a.jpg",
                size=10,
                drive_parent_id="drv_shoot",
                relative_path="shoot/a.jpg",
                completed=True,
                status="done",
            ),
            UploadFileTask(
                local_path=Path("C:/photos/shoot/b.jpg"),
                name="b.jpg",
                size=20,
                drive_parent_id="drv_shoot",
                relative_path="shoot/b.jpg",
                completed=False,
                status="error",
            ),
        ],
    )
    mgr1._jobs["j14"] = job
    mgr1._job_order = ["j14"]
    mgr1.flush_history()

    mgr2 = UploadManager(auth=DriveAuthManager(), on_event=lambda *_: None, history_path=hist)
    restored = mgr2._jobs["j14"]
    assert restored.account_email == "studio@example.com"
    assert restored.top_level_ids == [{"id": "drv_shoot", "name": "shoot"}]
    assert restored.auto_copy_share_link is False
    assert len(restored.tasks) == 2
    assert restored.tasks[1].status == "error"


def test_top_level_ids_skip_all_skip_same_zero_byte_and_resume_200(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from core.drive_auth import DriveAuthManager
    from core.uploader import DriveExplorer, UploadFileTask, UploadJob, UploadManager

    zero_file = tmp_path / "empty.txt"
    zero_file.write_bytes(b"")
    skip_all_file = tmp_path / "skip_all.jpg"
    skip_all_file.write_bytes(b"abc")
    resumed_file = tmp_path / "resumed.jpg"
    resumed_file.write_bytes(b"12345")

    events: list[tuple[str, Any]] = []
    mgr = UploadManager(
        auth=DriveAuthManager(),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "uh.json",
    )
    monkeypatch.setattr(mgr, "_token_for", lambda email="": "tok_test")

    job = UploadJob(
        job_id="j_top",
        local_paths=[str(zero_file), str(skip_all_file), str(resumed_file)],
        target_folder_id="root_target",
        target_folder_name="Delivery",
        account_email="photog@example.com",
        conflict_mode="skip_same",
        auto_copy_share_link=True,
    )

    # 1. skip_same with 0-byte existing file (size=0 must NOT become -1)
    t_zero = UploadFileTask(
        local_path=zero_file,
        name="empty.txt",
        size=0,
        drive_parent_id="root_target",
        relative_path="empty.txt",
    )
    res_zero = mgr._upload_one(
        job,
        t_zero,
        {"empty.txt": {"id": "id_zero", "name": "empty.txt", "size": 0}},
        lambda *a, **kw: None,
    )
    assert res_zero == ("skipped", "")

    # 2. skip_all on loose top-level file
    job.conflict_mode = "skip_all"
    t_skip = UploadFileTask(
        local_path=skip_all_file,
        name="skip_all.jpg",
        size=3,
        drive_parent_id="root_target",
        relative_path="skip_all.jpg",
    )
    res_skip = mgr._upload_one(
        job,
        t_skip,
        {"skip_all.jpg": {"id": "id_skip_all", "name": "skip_all.jpg", "size": 3}},
        lambda *a, **kw: None,
    )
    assert res_skip == ("skipped", "")

    # 3. _query_resume_offset returning HTTP 200 on loose top-level file
    class FakeResp200:
        status_code = 200
        headers = {}

        def json(self):
            return {"id": "id_resumed_200", "name": "resumed.jpg"}

    class FakeSess:
        def put(self, *a, **kw):
            return FakeResp200()

    monkeypatch.setattr(mgr, "_get_http_session", lambda: FakeSess())
    t_resumed = UploadFileTask(
        local_path=resumed_file,
        name="resumed.jpg",
        size=5,
        drive_parent_id="root_target",
        relative_path="resumed.jpg",
        session_uri="https://www.googleapis.com/upload/drive/v3/files?upload_id=sess1",
    )
    res_200 = mgr._upload_one(job, t_resumed, {}, lambda *a, **kw: None)
    assert res_200 == ("ok", "")

    # 4. Nested child must NOT be recorded in top_level_ids
    t_nested = UploadFileTask(
        local_path=skip_all_file,
        name="nested.jpg",
        size=3,
        drive_parent_id="nested_subfolder_id",
        relative_path="sub/nested.jpg",
    )
    mgr._upload_one(
        job,
        t_nested,
        {"nested.jpg": {"id": "id_nested_child", "name": "nested.jpg", "size": 3}},
        lambda *a, **kw: None,
    )

    assert [x["id"] for x in job.top_level_ids] == ["id_zero", "id_skip_all", "id_resumed_200"]

    # Verify multi-item formatting in _finalize_job
    monkeypatch.setattr(
        DriveExplorer,
        "get_or_create_share_link_detail",
        lambda self, fid, account_email="": {
            "link": f"https://drive.google.com/file/d/{fid}/view",
            "permission_warning": False,
        },
    )
    mgr._finalize_job(job, notify=False)
    auto_events = [p for et, p in events if et == "upload_auto_shared"]
    assert len(auto_events) == 1
    assert auto_events[0]["ok"] is True
    assert auto_events[0]["text"] == (
        "empty.txt: https://drive.google.com/file/d/id_zero/view\n"
        "skip_all.jpg: https://drive.google.com/file/d/id_skip_all/view\n"
        "resumed.jpg: https://drive.google.com/file/d/id_resumed_200/view"
    )


def test_finalize_job_gates_partial_failure_and_empty_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from core.drive_auth import DriveAuthManager
    from core.uploader import DriveExplorer, UploadJob, UploadManager

    events: list[tuple[str, Any]] = []
    mgr = UploadManager(
        auth=DriveAuthManager(),
        on_event=lambda et, p: events.append((et, p)),
        history_path=tmp_path / "uh_gate.json",
    )
    monkeypatch.setattr(
        DriveExplorer,
        "get_or_create_share_link_detail",
        lambda self, fid, account_email="": {
            "link": f"https://drive.google.com/drive/folders/{fid}",
            "permission_warning": False,
        },
    )

    import core.uploader as uploader_mod

    toasts: list[tuple[str, str]] = []
    log_entries: list[tuple[str, str]] = []
    monkeypatch.setattr(uploader_mod, "notify_desktop", lambda t, m: toasts.append((t, m)))
    monkeypatch.setattr(mgr, "_log", lambda lvl, msg: log_entries.append((lvl, msg)))

    # Partial failure skips auto-share, skips desktop toast, logs warn, and emits skipped_partial warning
    partial_job = UploadJob(
        job_id="j_partial",
        local_paths=["C:/p"],
        target_folder_id="root",
        target_folder_name="My Drive",
        failed_files=1,
        completed_files=2,
        total_files=3,
        top_level_ids=[{"id": "folder_1", "name": "p"}],
        auto_copy_share_link=True,
        notify_on_done=True,
    )
    mgr._finalize_job(partial_job, notify=True, log_message="partial")
    assert toasts == []
    assert log_entries == [("warn", "partial")]
    assert events[-1] == (
        "upload_auto_shared",
        {
            "ok": False,
            "skipped_partial": True,
            "job_id": "j_partial",
            "title": "",
            "failed_files": 1,
        },
    )

    # Empty folder with 1 top-level folder returns raw URL
    events.clear()
    empty_folder_job = UploadJob(
        job_id="j_empty",
        local_paths=["C:/empty_dir"],
        target_folder_id="root",
        target_folder_name="My Drive",
        failed_files=0,
        top_level_ids=[{"id": "folder_empty", "name": "empty_dir"}],
        auto_copy_share_link=True,
    )
    mgr._finalize_job(empty_folder_job, notify=False)
    assert events[-1][0] == "upload_auto_shared"
    assert events[-1][1]["ok"] is True
    assert events[-1][1]["text"] == "https://drive.google.com/drive/folders/folder_empty"

    # Full failure (failed_files > 0, completed_files == 0) routes through _finalize_job with status="error"
    events.clear()
    failed_job = UploadJob(
        job_id="j_all_failed",
        local_paths=["C:/bad"],
        target_folder_id="root",
        target_folder_name="My Drive",
        title="bad",
        failed_files=2,
        completed_files=0,
        total_files=2,
        top_level_ids=[{"id": "folder_bad", "name": "bad"}],
        auto_copy_share_link=True,
    )
    mgr._finalize_job(
        failed_job,
        notify=False,
        status="error",
        error_message="Thất bại 2/2 file",
    )
    assert failed_job.status == "error"
    assert failed_job.error_message == "Thất bại 2/2 file"
    assert events[-1] == (
        "upload_auto_shared",
        {
            "ok": False,
            "skipped_partial": True,
            "job_id": "j_all_failed",
            "title": "bad",
            "failed_files": 2,
        },
    )


def test_bridge_opt_out_and_os_drop_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = _make_bridge(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge._auth, "get_active_email", lambda: "pinned@example.com")
    monkeypatch.setattr(bridge._uploader, "_prescan_local_stats", lambda job: None)

    sample = tmp_path / "shot.jpg"
    sample.write_bytes(b"jpg")

    enqueued: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bridge._uploader,
        "enqueue",
        lambda **kw: enqueued.append(kw) or {"job_id": "j1"},
    )

    # Opt-out synced from UI
    bridge.gallery_set_auto_share_opt_out(False)
    bridge._settings["upload_conflict_mode"] = "skip_same"

    # Drop while not on explorer tab is ignored and clears _os_drop_target
    bridge._settings["active_tab"] = "download"
    bridge.set_os_drop_target("dual@example.com", "f_dual", "DualFolder", "dual")
    res_ignored = bridge._handle_os_drop([str(sample)])
    assert res_ignored["ok"] is False
    assert bridge._os_drop_target == {}
    assert enqueued == []

    # Drop on explorer tab honors opt-out, dual target, and consumes _os_drop_target
    bridge._settings["active_tab"] = "explorer"
    bridge.set_os_drop_target("dual@example.com", "f_dual", "DualFolder", "dual")
    res_drop = bridge._handle_os_drop([str(sample)])
    assert res_drop["ok"] is True
    assert bridge._os_drop_target == {}
    assert enqueued[-1]["auto_copy_share_link"] is False
    assert enqueued[-1]["target_folder_id"] == "f_dual"
    assert enqueued[-1]["account_email"] == "dual@example.com"

    # Conflict confirm honors explicit opt-out and pins active account
    bridge.upload_confirm_conflict([str(sample)], "f1", "Folder1", "overwrite", auto_copy_share_link=False)
    assert enqueued[-1]["auto_copy_share_link"] is False
    assert enqueued[-1]["account_email"] == "pinned@example.com"


# ---------------------------------------------------------------------------
# Seam 2: Watcher-scoped clipboard suppression vs manual Paste
# ---------------------------------------------------------------------------


def test_clipboard_suppression_watcher_vs_manual_paste(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clip_state = {"text": ""}
    events_order: list[str] = []
    notifications: list[tuple[str, str]] = []

    def fake_copy(val: str) -> None:
        events_order.append(f"copy:{val}")
        clip_state["text"] = val

    def fake_paste() -> str:
        return clip_state["text"]

    bridge = _make_bridge(tmp_path, monkeypatch, clipboard_copy=fake_copy, clipboard_paste=fake_paste)
    import main as main_mod

    monkeypatch.setattr(main_mod, "notify_desktop", lambda t, m: notifications.append((t, m)))

    # Spy on _ignored_clipboard_text before copy
    orig_copy = bridge._clipboard_copy

    def checking_copy(val: str) -> None:
        assert bridge._ignored_clipboard_text == val
        orig_copy(val)

    bridge._clipboard_copy = checking_copy

    bridge._emit_to_ui(
        "upload_auto_shared",
        {
            "ok": True,
            "job_id": "j1",
            "title": "Wedding",
            "text": "https://drive.google.com/drive/folders/abc123",
            "count": 1,
        },
    )

    assert events_order == ["copy:https://drive.google.com/drive/folders/abc123"]
    assert len(notifications) == 1
    assert bridge.read_clipboard(for_watcher=True) == ""
    assert bridge.read_clipboard(for_watcher=False) == "https://drive.google.com/drive/folders/abc123"

    # External link copied by user is still picked up by watcher
    clip_state["text"] = "https://drive.google.com/file/d/external999/view"
    assert bridge.read_clipboard(for_watcher=True) == "https://drive.google.com/file/d/external999/view"


# ---------------------------------------------------------------------------
# Seam 3: Playwright UI integration (Settings, Toolbar/Queue sync, Watcher, Toast)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_seam3_auto_share_ui_watcher_and_toasts():
    state = default_initial_state()
    state["settings"]["clipboard_watch"] = True
    state["settings"]["active_tab"] = "explorer"

    with PhotoDriveBrowserHarness(
        initial_state=state,
        api_responses={
            "explorer_quota": {"ok": True, "info": {"user_name": "PhotoDrive"}},
            "upload_pick_files": {"ok": True, "count": 1},
            "explorer_paste_os_files": {"ok": True, "count": 1},
            "upload_confirm_conflict": {"ok": True},
            "read_clipboard": "https://drive.google.com/file/d/startup_link/view",
        },
    ) as h:
        page = h.page
        assert page is not None

        # 1. Settings toggle defaults to checked, toolbar & queue checkboxes are synced
        assert page.locator("#settingAutoCopyShareLinkCheck").is_checked() is True
        assert page.locator("#expAutoShareCheck").is_checked() is True
        assert page.locator("#queueAutoShareCheck").is_checked() is True

        # 2. Unchecking toolbar checkbox syncs queue checkbox & backend opt-out
        page.locator("#expAutoShareCheck").uncheck()
        assert page.locator("#queueAutoShareCheck").is_checked() is False
        opt_calls = h.api_calls("gallery_set_auto_share_opt_out")
        assert opt_calls[-1]["args"] == [False]

        # 3. Upload button forwards opt-out (false)
        page.locator("#expUploadFilesBtn").click()
        up_calls = h.api_calls("upload_pick_files")
        assert up_calls[-1]["args"][3] is False

        # 4. Switch to Download tab: startup seeded lastClipText so watcher doesn't auto-paste,
        #    watcher passes for_watcher=True, while manual #pasteBtn calls read_clipboard() and pastes real link
        page.locator('.mode-tab[data-tab="download"]').click()
        page.wait_for_function(
            "() => window.__apiCalls.some(c => c.method === 'read_clipboard' && c.args[0] === true)",
            timeout=4000,
        )
        assert page.locator("#linkInput").input_value() == ""
        page.locator("#pasteBtn").click()
        page.wait_for_function("() => document.getElementById('linkInput').value.includes('startup_link')")
        clip_calls = h.api_calls("read_clipboard")
        assert any(c["args"] == [True] for c in clip_calls)
        assert any(c["args"] == [] for c in clip_calls)

        # 5. Toast on upload_auto_shared (success + partial warning)
        page.evaluate(
            """() => window.onBackendEvent('upload_auto_shared', {
              ok: true,
              count: 1,
              text: 'https://drive.google.com/drive/folders/xyz',
              links: [{ id: 'xyz', name: 'Shoot', link: 'https://drive.google.com/drive/folders/xyz' }],
              permission_warning: true
            })"""
        )
        toast_text = page.locator("#photodriveToastContainer .pd-toast").first.inner_text()
        assert "https://drive.google.com/drive/folders/xyz" in toast_text
        assert "hạn chế quyền" in toast_text

        page.evaluate(
            """() => window.onBackendEvent('upload_auto_shared', {
              ok: false,
              skipped_partial: true,
              failed_files: 2
            })"""
        )
        warn_text = page.locator("#photodriveToastContainer .pd-toast-warn").last.inner_text()
        assert "2 file lỗi" in warn_text

        # 6. Toggling #clipWatchBtn must NOT clobber per-upload Auto-Share opt-out
        page.locator('.mode-tab[data-tab="explorer"]').click()
        page.locator("#expAutoShareCheck").uncheck()
        assert page.locator("#expAutoShareCheck").is_checked() is False
        opt_before = len(h.api_calls("gallery_set_auto_share_opt_out"))
        page.locator('.mode-tab[data-tab="download"]').click()
        page.locator("#clipWatchBtn").click()
        page.locator('.mode-tab[data-tab="explorer"]').click()
        assert page.locator("#expAutoShareCheck").is_checked() is False
        assert page.locator("#queueAutoShareCheck").is_checked() is False
        opt_after = h.api_calls("gallery_set_auto_share_opt_out")
        assert len(opt_after) == opt_before

        assert h.page_errors == []
        assert h.console_errors == []
