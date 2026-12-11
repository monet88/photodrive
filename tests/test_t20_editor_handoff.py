"""Tests for Ticket #20: One-way Local Editor Handoff and separated Edit Cache."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

import pytest


class TestSanitizeEditSegment:
    """Seam 1: Cross-platform path & filename sanitization."""

    def test_nfc_normalization_and_illegal_chars(self):
        from core.editor_handoff import sanitize_edit_segment

        # macOS NFD form of "Ảnh cưới"
        nfd_name = unicodedata.normalize("NFD", "Ảnh cưới: 2026/01*?.jpg")
        result = sanitize_edit_segment(nfd_name)
        assert unicodedata.is_normalized("NFC", result)
        for bad in '<>:"/\\|?*':
            assert bad not in result
        assert result.endswith(".jpg")

    def test_windows_reserved_names_including_space_padded_stem(self):
        from core.editor_handoff import sanitize_edit_segment

        assert sanitize_edit_segment("CON.jpg") == "_CON.jpg"
        assert sanitize_edit_segment("CON .jpg") == "_CON .jpg"
        assert sanitize_edit_segment("aux") == "_aux"
        assert sanitize_edit_segment("LPT1.cr3") == "_LPT1.cr3"
        assert sanitize_edit_segment("com9 .NEF") == "_com9 .NEF"

    def test_trailing_dots_and_spaces_stripped_and_post_truncation_revalidated(self):
        from core.editor_handoff import sanitize_edit_segment

        assert sanitize_edit_segment("photo.jpg. . ") == "photo.jpg"
        assert sanitize_edit_segment("\x00\x1f\x7f") == "untitled"
        # Long UTF-8 string truncated safely without breaking multi-byte chars or leaving trailing dot
        long_name = ("Á" * 120) + ".arw"
        res = sanitize_edit_segment(long_name, max_bytes=60)
        assert len(res.encode("utf-8")) <= 60
        assert res.endswith(".arw")
        assert not res.endswith(" .arw")

    def test_edit_cache_path_budget_and_duplicate_disambiguation(self, tmp_path: Path):
        from core.editor_handoff import build_edit_cache_target

        # Very long folder and file names should stay <= 240 chars without \\?\
        long_folder = "A" * 150
        long_file = ("B" * 150) + ".cr3"
        p1 = build_edit_cache_target(
            cache_root=tmp_path,
            folder_id="folder123456",
            folder_name=long_folder,
            file_id="file111111",
            filename=long_file,
        )
        assert not str(p1).startswith("\\\\?\\")
        assert len(str(p1)) <= 240
        assert p1.name.endswith(".cr3")

        # Duplicate filename for a different file_id gets disambiguated
        p2 = build_edit_cache_target(
            cache_root=tmp_path,
            folder_id="folder123456",
            folder_name="Shoot",
            file_id="file222222",
            filename="IMG_0001.CR3",
            existing_owner_fn=lambda candidate: "file111111" if candidate.name == "IMG_0001.CR3" else None,
        )
        assert p2.name == "IMG_0001_file22.CR3"


class TestCrossPlatformLaunchAndReveal:
    """Seam 2: Safe OS launch & reveal (shell=False, no \\\\?\\\\, no CREATE_NO_WINDOW)."""

    def test_windows_exe_startfile_and_explorer_reveal(self, tmp_path: Path):
        from core.editor_handoff import launch_in_editor, reveal_in_file_manager

        img = tmp_path / "photo.cr3"
        img.write_bytes(b"RAW")
        exe = tmp_path / "Photoshop.exe"
        exe.write_bytes(b"MZ")

        popen_calls = []
        startfile_calls = []

        class FakeRunner:
            system = "Windows"

            def popen(self, argv, **kwargs):
                popen_calls.append((argv, kwargs))
                return object()

            def startfile(self, path):
                startfile_calls.append(path)

            def run(self, argv, **kwargs):
                raise AssertionError("run not expected on Windows")

        # 1. Explicit .exe mode
        res = launch_in_editor(
            img,
            editor_mode="path",
            editor_path=str(exe),
            runner=FakeRunner(),
        )
        assert res["ok"] is True
        argv, kwargs = popen_calls[0]
        assert argv == [str(exe), str(img.resolve())]
        assert kwargs.get("shell") is False
        assert kwargs.get("close_fds") is True
        # Must NOT pass CREATE_NO_WINDOW (0x08000000)
        assert (kwargs.get("creationflags", 0) & 0x08000000) == 0
        assert not argv[1].startswith("\\\\?\\")

        # 2. Default mode -> os.startfile
        res2 = launch_in_editor(img, editor_mode="default", editor_path="", runner=FakeRunner())
        assert res2["ok"] is True
        assert startfile_calls == [str(img.resolve())]

        # 3. Reveal -> explorer /select, <abs_path>
        res3 = reveal_in_file_manager(img, runner=FakeRunner())
        assert res3["ok"] is True
        rev_argv, rev_kwargs = popen_calls[1]
        assert rev_argv == ["explorer", "/select,", str(img.resolve())]
        assert rev_kwargs.get("shell") is False

    def test_macos_open_app_bundle_fallback_and_reveal(self, tmp_path: Path):
        from core.editor_handoff import launch_in_editor, reveal_in_file_manager

        img = tmp_path / "photo.arw"
        img.write_bytes(b"ARW")

        run_calls = []

        class FakeCompleted:
            def __init__(self, rc: int):
                self.returncode = rc

        class FakeRunner:
            system = "Darwin"

            def __init__(self, fail_first: bool = False):
                self.fail_first = fail_first

            def popen(self, argv, **kwargs):
                raise AssertionError("popen not expected on Darwin")

            def startfile(self, path):
                raise AssertionError("startfile not expected on Darwin")

            def run(self, argv, **kwargs):
                run_calls.append((argv, kwargs))
                if self.fail_first and len(run_calls) == 1:
                    return FakeCompleted(1)
                return FakeCompleted(0)

        # 1. bundle_id fails -> falls back to plain `open`
        res = launch_in_editor(
            img,
            editor_mode="bundle_id",
            editor_path="com.adobe.Photoshop",
            runner=FakeRunner(fail_first=True),
        )
        assert res["ok"] is True
        assert run_calls[0][0] == ["open", "-b", "com.adobe.Photoshop", str(img.resolve())]
        assert run_calls[0][1].get("shell") is False
        assert run_calls[1][0] == ["open", str(img.resolve())]
        assert run_calls[1][1].get("shell") is False

        # 2. path mode -> open -a
        run_calls.clear()
        res2 = launch_in_editor(
            img,
            editor_mode="path",
            editor_path="/Applications/Adobe Lightroom Classic/Adobe Lightroom Classic.app",
            runner=FakeRunner(),
        )
        assert res2["ok"] is True
        assert run_calls[0][0] == [
            "open",
            "-a",
            "/Applications/Adobe Lightroom Classic/Adobe Lightroom Classic.app",
            str(img.resolve()),
        ]

        # 3. Reveal -> open -R
        run_calls.clear()
        res3 = reveal_in_file_manager(img, runner=FakeRunner())
        assert res3["ok"] is True
        assert run_calls[0][0] == ["open", "-R", str(img.resolve())]
        assert run_calls[0][1].get("shell") is False

    def test_launch_rejects_missing_file(self, tmp_path: Path):
        from core.editor_handoff import launch_in_editor

        missing = tmp_path / "does_not_exist.jpg"
        res = launch_in_editor(missing, editor_mode="default", editor_path="")
        assert res["ok"] is False


class _FakeAuth:
    def __init__(self, active_email: str = "retoucher@studio.test"):
        self._active = active_email
        self.tokens = {active_email: "tok-initial"}
        self.refresh_calls: list[str] = []

    def get_active_email(self) -> str:
        return self._active

    def get_access_token_for_account(self, email: str = "") -> str | None:
        key = (email or self._active).strip().lower()
        return self.tokens.get(key)

    def force_refresh_token(self, email: str = "") -> str | None:
        key = (email or self._active).strip().lower()
        self.refresh_calls.append(key)
        self.tokens[key] = "tok-refreshed"
        return "tok-refreshed"


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        content: bytes = b"",
        json_data: dict | None = None,
        headers: dict | None = None,
    ):
        self.status_code = status_code
        self._content = content
        self._json_data = json_data
        self.headers = headers or {}
        self.closed = False

    def json(self):
        return self._json_data or {}

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]

    def close(self):
        self.closed = True


class _FakeRunner:
    system = "Windows"

    def __init__(self):
        self.launched: list[str] = []
        self.revealed: list[str] = []

    def popen(self, argv, **kwargs):
        if argv and argv[0] == "explorer":
            self.revealed.append(argv[2])
        else:
            self.launched.append(argv[-1])
        return object()

    def startfile(self, path: str):
        self.launched.append(path)

    def run(self, argv, **kwargs):
        raise AssertionError("not used")


class TestEditorHandoffManager:
    """Seam 1: Direct streaming, index, MD5 reuse, conflicts, shortcuts, Workspace, cancel, concurrency."""

    def test_direct_stream_md5_reuse_and_conflict_resolution(self, tmp_path: Path):
        import hashlib
        from core.editor_handoff import EditorHandoffManager

        edit_cache = tmp_path / "EditCache"
        download_dir = tmp_path / "GeneralDownloads"
        download_dir.mkdir()

        raw_bytes = b"CR3-ORIGINAL-BYTES-12345"
        drive_md5 = hashlib.md5(raw_bytes).hexdigest()
        calls: list[tuple[str, dict]] = []

        class FakeSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                calls.append((url, dict(headers or {})))
                return _FakeResponse(status_code=200, content=raw_bytes)

            def close(self):
                pass

        auth = _FakeAuth("retoucher@studio.test")
        runner = _FakeRunner()
        events = []
        mgr = EditorHandoffManager(
            auth=auth,
            settings={"edit_cache_dir": str(edit_cache), "download_dir": str(download_dir)},
            on_event=lambda t, p: events.append((t, p)),
            session_factory=FakeSession,
            runner=runner,
        )

        item = {
            "id": "file123456",
            "name": "DSC0001.CR3",
            "mimeType": "image/x-canon-cr3",
            "md5Checksum": drive_md5,
            "modifiedTimeRaw": "2026-12-10T09:00:00Z",
            "size": len(raw_bytes),
            "parent_id": "folder999",
            "parent_name": "Wedding Shoot",
            "resourceKey": "rk-abc",
        }

        # 1. First handoff downloads directly to Edit Cache (never GeneralDownloads)
        res1 = mgr.handoff_batch([item], account_email="retoucher@studio.test")
        assert res1["ok"] is True
        assert len(calls) == 1
        assert "alt=media" in calls[0][0]
        assert calls[0][1]["Authorization"] == "Bearer tok-initial"
        assert calls[0][1]["X-Goog-Drive-Resource-Keys"] == "file123456/rk-abc"
        assert list(download_dir.iterdir()) == []
        local_path = Path(res1["launched"][0])
        assert local_path.is_file()
        assert local_path.read_bytes() == raw_bytes
        assert edit_cache in local_path.parents
        assert (edit_cache / ".edit_cache_index.json").is_file()

        # 2. Second handoff with matching MD5 reuses immediately with ZERO download
        calls.clear()
        res2 = mgr.handoff_batch([item], account_email="retoucher@studio.test")
        assert res2["ok"] is True
        assert calls == []
        assert len(runner.launched) == 2

        # 3. Local edit changes file -> conflict descriptor instead of overwrite
        local_path.write_bytes(b"LOCALLY-EDITED-IN-LIGHTROOM")
        res3 = mgr.handoff_batch([item], account_email="retoucher@studio.test")
        assert res3["ok"] is False
        assert res3["status"] == "conflict"
        assert len(res3["conflicts"]) == 1
        assert res3["conflicts"][0]["file_id"] == "file123456"
        assert calls == []

        # 4a. Resolution: open_local launches local edited copy without overwriting
        res4 = mgr.handoff_batch(
            [item],
            account_email="retoucher@studio.test",
            resolutions={"file123456": "open_local"},
        )
        assert res4["ok"] is True
        assert local_path.read_bytes() == b"LOCALLY-EDITED-IN-LIGHTROOM"

        # 4b. Resolution: reveal reveals in Explorer
        res5 = mgr.handoff_batch(
            [item],
            account_email="retoucher@studio.test",
            resolutions={"file123456": "reveal"},
        )
        assert res5["ok"] is True
        assert str(local_path.resolve()) in runner.revealed

        # 4c. Resolution: redownload restores Drive original
        res6 = mgr.handoff_batch(
            [item],
            account_email="retoucher@studio.test",
            resolutions={"file123456": "redownload"},
        )
        assert res6["ok"] is True
        assert local_path.read_bytes() == raw_bytes

    def test_shortcut_resolution_and_workspace_rejection(self, tmp_path: Path):
        import hashlib
        from core.editor_handoff import EditorHandoffManager

        edit_cache = tmp_path / "EditCache"
        target_bytes = b"TARGET-JPEG-BYTES"
        target_md5 = hashlib.md5(target_bytes).hexdigest()

        class FakeSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                if "alt=media" in url:
                    assert "target999" in url
                    assert headers.get("X-Goog-Drive-Resource-Keys") == "target999/trk-1"
                    return _FakeResponse(status_code=200, content=target_bytes)
                # Shortcut metadata lookup
                return _FakeResponse(
                    status_code=200,
                    json_data={
                        "id": "target999",
                        "name": "Target.jpg",
                        "mimeType": "image/jpeg",
                        "md5Checksum": target_md5,
                        "modifiedTime": "2026-12-10T10:00:00Z",
                        "size": str(len(target_bytes)),
                        "resourceKey": "trk-1",
                    },
                )

            def close(self):
                pass

        mgr = EditorHandoffManager(
            auth=_FakeAuth(),
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=FakeSession,
            runner=_FakeRunner(),
        )

        # Google Workspace doc rejected upfront
        ws_item = {
            "id": "doc1",
            "name": "Notes",
            "mimeType": "application/vnd.google-apps.document",
        }
        res_ws = mgr.handoff_batch([ws_item])
        assert res_ws["ok"] is False
        assert "Google" in res_ws["error"]

        # 1-hop shortcut resolves targetId + targetResourceKey
        sc_item = {
            "id": "sc1",
            "name": "Link to Target.jpg",
            "mimeType": "application/vnd.google-apps.shortcut",
            "shortcutDetails": {
                "targetId": "target999",
                "targetMimeType": "image/jpeg",
                "targetResourceKey": "trk-1",
            },
            "parent_id": "fold1",
            "parent_name": "Client",
        }
        res_sc = mgr.handoff_batch([sc_item])
        assert res_sc["ok"] is True
        assert Path(res_sc["launched"][0]).read_bytes() == target_bytes

    def test_401_refresh_abuse_fallback_and_permission_error_outside_retry(self, tmp_path: Path, monkeypatch):
        import hashlib
        from core.editor_handoff import EditorHandoffManager

        edit_cache = tmp_path / "EditCache"
        data = b"ABUSE-ACKNOWLEDGED-BYTES"
        md5 = hashlib.md5(data).hexdigest()
        urls_seen: list[str] = []

        class FakeSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                urls_seen.append(url)
                if len(urls_seen) == 1:
                    return _FakeResponse(status_code=401)
                if "acknowledgeAbuse=true" not in url:
                    return _FakeResponse(
                        status_code=403,
                        json_data={"error": {"errors": [{"reason": "cannotDownloadAbusiveFile"}]}},
                    )
                return _FakeResponse(status_code=200, content=data)

            def close(self):
                pass

        auth = _FakeAuth()
        mgr = EditorHandoffManager(
            auth=auth,
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=FakeSession,
            runner=_FakeRunner(),
        )
        item = {"id": "f401", "name": "test.png", "mimeType": "image/png", "md5Checksum": md5, "size": len(data)}
        res = mgr.handoff_batch([item])
        assert res["ok"] is True
        assert len(auth.refresh_calls) == 1
        assert any("acknowledgeAbuse=true" in u for u in urls_seen)

        # PermissionError on os.replace must NOT re-download
        download_count = 0

        class CountingSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                nonlocal download_count
                download_count += 1
                return _FakeResponse(status_code=200, content=b"NEW-BYTES")

            def close(self):
                pass

        def fail_replace(src, dst):
            raise PermissionError("WinError 32: file in use by Photoshop")

        monkeypatch.setattr(os, "replace", fail_replace)
        mgr2 = EditorHandoffManager(
            auth=auth,
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=CountingSession,
            runner=_FakeRunner(),
        )
        res_perm = mgr2.handoff_batch(
            [{"id": "f_locked", "name": "locked.psd", "mimeType": "image/vnd.adobe.photoshop"}],
            resolutions={"f_locked": "redownload"},
        )
        assert res_perm["ok"] is False
        assert download_count == 1
        assert "mở" in res_perm["error"].lower() or "explorer" in res_perm["error"].lower()
        # No leftover .part files
        assert list(edit_cache.rglob("*.part.*")) == []

    def test_cancel_cleans_part_files_and_max_3_concurrency(self, tmp_path: Path):
        import threading
        import time
        from core.editor_handoff import EditorHandoffManager

        edit_cache = tmp_path / "EditCache"
        active_now = 0
        max_seen = 0
        lock = threading.Lock()

        class SlowSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                nonlocal active_now, max_seen
                with lock:
                    active_now += 1
                    max_seen = max(max_seen, active_now)
                time.sleep(0.05)
                with lock:
                    active_now -= 1
                return _FakeResponse(status_code=200, content=b"IMG")

            def close(self):
                pass

        mgr = EditorHandoffManager(
            auth=_FakeAuth(),
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=SlowSession,
            runner=_FakeRunner(),
        )
        items = [{"id": f"f{i}", "name": f"img_{i}.jpg", "mimeType": "image/jpeg"} for i in range(6)]
        res = mgr.handoff_batch(items)
        assert res["ok"] is True
        assert max_seen <= 3

        # Cancel mid-flight cleans up .part files and never commits destination
        started = threading.Event()
        allow_finish = threading.Event()

        class _StreamingCancelResp:
            status_code = 200
            headers = {}

            def iter_content(self, chunk_size=65536):
                yield b"A" * 65536
                started.set()
                allow_finish.wait(timeout=3.0)
                yield b"B" * 65536

            def close(self):
                pass

        class CancelSession:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                return _StreamingCancelResp()

            def close(self):
                pass

        mgr_cancel = EditorHandoffManager(
            auth=_FakeAuth(),
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=CancelSession,
            runner=_FakeRunner(),
        )
        result_box = {}

        def _worker():
            result_box["res"] = mgr_cancel.handoff_batch(
                [{"id": "fc1", "name": "big.cr3", "mimeType": "image/x-canon-cr3"}],
                handoff_id="h-cancel",
            )

        t = threading.Thread(target=_worker)
        t.start()
        assert started.wait(timeout=2)
        mgr_cancel.cancel("h-cancel")
        allow_finish.set()
        t.join(timeout=5)
        assert result_box["res"]["cancelled"] is True
        assert list(edit_cache.rglob("*.part.*")) == []
        assert list(edit_cache.rglob("big.cr3")) == []

        # Streamed MD5 mismatch must fail/retry and never promote corrupt bytes
        class _BadMd5Session:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                return _FakeResponse(status_code=200, content=b"CORRUPT_BYTES")

            def close(self):
                pass

        mgr_md5 = EditorHandoffManager(
            auth=_FakeAuth(),
            settings={"edit_cache_dir": str(edit_cache)},
            session_factory=_BadMd5Session,
            runner=_FakeRunner(),
        )
        mgr_md5._retry_policy = __import__("core.retry", fromlist=["RetryPolicy"]).RetryPolicy(max_attempts=2, base_delay=0.0, max_delay=0.0)
        res_md5 = mgr_md5.handoff_batch(
            [{"id": "md5_bad", "name": "bad.jpg", "mimeType": "image/jpeg", "md5Checksum": "0" * 32}]
        )
        assert res_md5["ok"] is False
        assert list(edit_cache.rglob("bad.jpg")) == []


def test_detect_windows_editors_scans_adobe_dirs_and_registry(tmp_path: Path):
    from core.editor_handoff import detect_windows_editors

    ps_dir = tmp_path / "Program Files" / "Adobe" / "Adobe Photoshop 2026"
    ps_dir.mkdir(parents=True)
    ps_exe = ps_dir / "Photoshop.exe"
    ps_exe.write_bytes(b"MZ")
    lr_exe = tmp_path / "Lightroom.exe"
    lr_exe.write_bytes(b"MZ")

    found = detect_windows_editors(
        program_files_dirs=[tmp_path / "Program Files"],
        registry_reader=lambda: [str(lr_exe), str(ps_exe)],
        system_fn=lambda: "Windows",
    )
    assert [e["path"] for e in found] == [str(ps_exe), str(lr_exe)]
    assert detect_windows_editors(system_fn=lambda: "Darwin") == []


@pytest.mark.browser
class TestEditorHandoffUI:
    """Seam 3: Playwright tests for Mod+E guards, conflict modals, and Settings controls."""

    def test_mod_e_selection_guards_and_conflict_modals(self):
        from tests.browser_harness import PhotoDriveBrowserHarness

        items = [
            {
                "id": "p1",
                "name": "DSC0001.CR3",
                "mimeType": "image/x-canon-cr3",
                "is_folder": False,
                "size": 1000,
            },
            {
                "id": "p2",
                "name": "DSC0002.JPG",
                "mimeType": "image/jpeg",
                "is_folder": False,
                "size": 2000,
            },
            {
                "id": "v1",
                "name": "clip.mp4",
                "mimeType": "video/mp4",
                "is_folder": False,
                "size": 5000,
            },
        ]
        api_responses = {
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            },
            "gallery_edit_cache_stats": {"ok": True, "path": "C:/EditCache", "used_bytes": 1024, "count": 1},
            "gallery_clear_edit_cache": {"ok": True, "path": "C:/EditCache", "used_bytes": 0, "count": 0},
        }
        with PhotoDriveBrowserHarness(api_responses=api_responses) as h:
            page = h.page
            assert page is not None
            page.wait_for_selector('#explorerList .exp-item[data-id="p1"]')

            # Install spy on Mod+E preventDefault + wrap pywebview.api.gallery_open_in_editor
            page.evaluate("""() => {
              window.__modEPrevented = [];
              document.addEventListener("keydown", (e) => {
                if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "e") {
                  window.__modEPrevented.push(e.defaultPrevented);
                }
              });
              const origApi = window.pywebview.api;
              window.pywebview.api = new Proxy(origApi, {
                get(target, prop) {
                  if (prop === "gallery_open_in_editor") {
                    return async (its, acct, res, hid) => {
                      window.__apiCalls.push({ method: "gallery_open_in_editor", args: [its, acct, res, hid] });
                      if (!res && its.length === 1) {
                        return {
                          ok: false,
                          status: "conflict",
                          handoff_id: "h1",
                          conflicts: [{ file_id: its[0].id, name: its[0].name, local_path: "C:/EditCache/DSC0001.CR3" }],
                        };
                      }
                      if (!res && its.length === 2) {
                        return {
                          ok: false,
                          status: "conflict",
                          handoff_id: "h2",
                          conflicts: its.map((x) => ({ file_id: x.id, name: x.name, local_path: "C:/EditCache/" + x.name })),
                        };
                      }
                      return { ok: true, launched: ["C:/EditCache/ok"] };
                    };
                  }
                  return target[prop];
                },
              });
            }""")

            # 1. Nothing selected -> Mod+E left unhandled
            page.keyboard.press("Control+e")
            assert page.evaluate("() => window.__modEPrevented[0]") is False
            assert h.api_calls("gallery_open_in_editor") == []

            # 2. Mixed photo + video selected -> Mod+E left unhandled
            page.click('#explorerList .exp-item[data-id="p1"]')
            # macOS Chromium intercepts physical Control+Click as a contextmenu event.
            page.locator('#explorerList .exp-item[data-id="v1"]').dispatch_event(
                "click", {"ctrlKey": True, "bubbles": True, "cancelable": True}
            )
            page.keyboard.press("Control+e")
            assert page.evaluate("() => window.__modEPrevented[1]") is False
            assert h.api_calls("gallery_open_in_editor") == []

            # 3. Single photo selected -> Mod+E fires & opens single conflict modal
            page.click('#explorerList .exp-item[data-id="p1"]')
            page.keyboard.press("Control+e")
            page.wait_for_selector("#pdEditConflictModal:not(.hidden)")
            assert len(h.api_calls("gallery_open_in_editor")) == 1
            assert page.evaluate("() => window.PhotoDriveGallery.getContext().hasOpenModal()") is True

            # Click "Mở bản đã chỉnh cục bộ" -> submits open_local resolution
            page.click("#pdConflictOpenLocalBtn")
            page.wait_for_selector("#pdEditConflictModal.hidden", state="attached")
            calls = h.api_calls("gallery_open_in_editor")
            assert len(calls) == 2
            assert calls[1]["args"][2] == {"p1": "open_local"}

            # 4. Two photos selected -> consolidated batch conflict modal
            page.click('#explorerList .exp-item[data-id="p1"]')
            page.locator('#explorerList .exp-item[data-id="p2"]').dispatch_event(
                "click", {"ctrlKey": True, "bubbles": True, "cancelable": True}
            )
            page.keyboard.press("Control+e")
            page.wait_for_selector("#pdEditConflictModal:not(.hidden)")
            assert page.locator("#pdEditConflictList .pd-edit-conflict-row").count() == 2
            page.click("#pdConflictAllRedlBtn")
            page.click("#pdConflictApplyBtn")
            calls = h.api_calls("gallery_open_in_editor")
            assert calls[-1]["args"][2] == {"p1": "redownload", "p2": "redownload"}

            # 5. Settings Editor & Edit Cache controls
            page.click("#settingsBtn")
            page.wait_for_selector("#pdEditorSettingsSection")
            page.select_option("#pdEditorModeSelect", "path")
            page.fill("#pdEditorPathInput", "C:/Program Files/Adobe/Photoshop.exe")
            page.click("#pdClearEditCacheBtn")
            assert len(h.api_calls("gallery_clear_edit_cache")) >= 1
            page.click("#saveSettingsBtn")
            saved_calls = h.api_calls("save_user_settings")
            assert saved_calls[-1]["args"][0]["local_editor_mode"] == "path"
            assert saved_calls[-1]["args"][0]["local_editor_path"] == "C:/Program Files/Adobe/Photoshop.exe"
            assert h.page_errors == []
            assert h.console_errors == []


def test_editor_handoff_sanitizes_traversal_folder_id_and_disambiguates_same_batch_duplicates(tmp_path: Path):
    from types import SimpleNamespace
    from core.editor_handoff import EditorHandoffManager, build_edit_cache_target

    cache_root = tmp_path / "edit_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    evil = build_edit_cache_target(
        cache_root=cache_root,
        folder_id="/../../escape",
        folder_name="Wedding",
        file_id="../bad",
        filename="photo.jpg",
    )
    assert evil.resolve().is_relative_to(cache_root.resolve())

    class _FakeResp:
        def __init__(self, data: bytes):
            self.status_code = 200
            self.headers = {}
            self._data = data
        def iter_content(self, chunk_size=65536):
            yield self._data
        def close(self):
            pass

    class _FakeSession:
        def get(self, url, **_kw):
            return _FakeResp(b"FILE_A" if "id_aaa" in url else b"FILE_B")
        def close(self):
            pass

    launched = []

    class _FakeRunner:
        system = "Windows"
        def popen(self, cmd, **_kw):
            launched.append(cmd[-1])
        def startfile(self, path):
            launched.append(path)

    mgr = EditorHandoffManager(
        auth=SimpleNamespace(get_active_email=lambda: "u@example.com", get_access_token_for_account=lambda _e: "tok"),
        settings={"edit_cache_dir": str(cache_root)},
        session_factory=lambda: _FakeSession(),
        runner=_FakeRunner(),
    )
    res = mgr.handoff_batch(
        [
            {"id": "id_aaa_1", "name": "IMG_0001.JPG", "mimeType": "image/jpeg", "parent_id": "fld1", "parent_name": "Shoot", "size": 6},
            {"id": "id_bbb_2", "name": "IMG_0001.JPG", "mimeType": "image/jpeg", "parent_id": "fld1", "parent_name": "Shoot", "size": 6},
        ]
    )
    assert res["ok"] is True
    assert len(res["launched"]) == 2
    assert len(set(res["launched"])) == 2
    p_a, p_b = Path(res["launched"][0]), Path(res["launched"][1])
    assert p_a.read_bytes() != p_b.read_bytes()
    assert len(launched) == 2
    assert len(set(launched)) == 2


def test_edit_cache_blocks_download_dir_and_unsafe_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from core.editor_handoff import EditorHandoffManager, validate_edit_cache_dir
    from core.gallery_bridge import GalleryBridgeMixin

    dl_dir = tmp_path / "Downloads"
    dl_dir.mkdir()
    keep_file = dl_dir / "keep_me.jpg"
    keep_file.write_bytes(b"important-user-file")

    # Rejects equal, nested-inside-download, parent-of-download, root, and home
    assert validate_edit_cache_dir(dl_dir, dl_dir)[0] is False
    assert validate_edit_cache_dir(dl_dir / "sub", dl_dir)[0] is False
    assert validate_edit_cache_dir(tmp_path, dl_dir)[0] is False
    assert validate_edit_cache_dir(Path.home(), dl_dir)[0] is False
    assert validate_edit_cache_dir(dl_dir.anchor, dl_dir)[0] is False

    separate = tmp_path / "EditCache"
    assert validate_edit_cache_dir(separate, dl_dir) == (True, "")

    # EditorHandoffManager.clear() refuses to delete if edit_cache_dir overlaps download_dir
    mgr = EditorHandoffManager(
        auth=SimpleNamespace(get_active_email=lambda: "u@example.com"),
        settings={"download_dir": str(dl_dir), "edit_cache_dir": str(dl_dir)},
    )
    clear_res = mgr.clear()
    assert clear_res["ok"] is False
    assert keep_file.read_bytes() == b"important-user-file"

    # GalleryBridgeMixin.gallery_choose_edit_cache_dir blocks overlapping folder
    import core.gallery_bridge as gb_mod

    monkeypatch.setattr(gb_mod, "open_single_file_dialog", lambda *_a, **_kw: str(dl_dir / "sub"))

    class _DummyBridge(GalleryBridgeMixin):
        def __init__(self):
            self._window = object()
            self._settings = {"download_dir": str(dl_dir), "edit_cache_dir": str(separate)}
            self._editor_handoff = mgr

    bridge = _DummyBridge()
    pick_res = bridge.gallery_choose_edit_cache_dir()
    assert pick_res["ok"] is False
    assert bridge._settings["edit_cache_dir"] == str(separate)



