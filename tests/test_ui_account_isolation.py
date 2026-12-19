"""Browser tests for Issue #34: multi-account UI isolation, Dual Explorer drop routing, and draft settings."""

from __future__ import annotations

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state


def _two_account_state(active_tab: str = "explorer") -> dict:
    state = default_initial_state()
    state["settings"]["active_tab"] = active_tab
    state["settings"]["exp_last_account"] = "alice@example.com"
    state["settings"]["exp_dual_left_account"] = "alice@example.com"
    state["settings"]["exp_dual_right_account"] = "bob@example.com"
    state["auth"] = {
        "connected": True,
        "email": "alice@example.com",
        "accounts": [
            {"email": "alice@example.com", "active": True, "name": "Alice"},
            {"email": "bob@example.com", "active": False, "name": "Bob"},
        ],
    }
    state["gallery_proxy"] = {
        "base_url": "http://127.0.0.1:54321",
        "token": "tok_test_34",
    }
    return state


@pytest.mark.browser
def test_remove_non_active_account_resets_dual_pane_and_dismisses_affected_overlays() -> None:
    state = _two_account_state(active_tab="download")
    api_resp = {
        "gallery_open_in_editor": {
            "ok": False,
            "status": "conflict",
            "handoff_id": "h1",
            "conflicts": [{"file_id": "b1", "name": "bob.jpg", "local_path": "C:/Edit/bob.jpg"}],
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_resp) as h:
        assert h.page is not None
        # Seed Bob on right dual pane and Alice on left dual pane while #tabExplorer is hidden.
        h.evaluate(
            """() => {
                dualState.left.email = "alice@example.com";
                dualState.left.stack = [{ id: "root", name: "My Drive" }, { id: "a_dir", name: "Alice Dir" }];
                dualState.left.items = [{ id: "a1", name: "alice.jpg", is_folder: false }];
                dualState.left.query = "ali";
                dualState.left.quotaInfo = { free_bytes: 100 };
                dualState.left.loaded = true;

                dualState.right.email = "bob@example.com";
                dualState.right.stack = [{ id: "root", name: "My Drive" }, { id: "b_dir", name: "Bob Dir" }];
                dualState.right.items = [{ id: "b1", name: "bob.jpg", is_folder: false }];
                dualState.right.selectedIds.add("b1");
                dualState.right.anchorId = "b1";
                dualState.right.query = "bob";
                dualState.right.quotaInfo = { free_bytes: 200 };
                dualState.right.loaded = true;
                $("dualRightSearch").value = "bob";
                $("dualRightList").innerHTML = `<div class="exp-item" data-id="b1">bob.jpg</div>`;
                $("dualRightQuota").textContent = "Trống 200 B";

                // Open Undo toast, Lightbox, and Edit Conflict modal for Bob.
                window.PhotoDriveHooks.onBackendEvent("explorer_trashed", {
                    items: [{ id: "b1", name: "bob.jpg", parent_id: "b_dir" }],
                    account_email: "bob@example.com",
                });
                openStudioLightbox(
                    { id: "b1", name: "bob.jpg", is_folder: false, mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/b1=s220" },
                    [{ id: "b1", name: "bob.jpg", is_folder: false, mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/b1=s220" }],
                    "bob@example.com"
                );
            }"""
        )
        # Open Edit Conflict modal for Bob via gallery_open_in_editor response.
        h.evaluate(
            """async () => {
                await window.PhotoDriveHooks.openInEditor(
                    [{ id: "b1", name: "bob.jpg", is_folder: false }],
                    "bob@example.com"
                );
            }"""
        )
        assert not h.evaluate("() => $('lightboxModal').classList.contains('hidden')")
        assert not h.evaluate("() => $('pdEditConflictModal').classList.contains('hidden')")
        assert not h.evaluate("() => $('pdUndoToast').classList.contains('hidden')")

        # Remove non-active account Bob while active email stays Alice and #tabExplorer is hidden.
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "alice@example.com",
                "accounts": [{"email": "alice@example.com", "active": True, "name": "Alice"}],
            },
        )
        snap = h.evaluate(
            """() => ({
                rightItems: dualState.right.items.length,
                rightStack: dualState.right.stack,
                rightQuery: dualState.right.query,
                rightQuota: dualState.right.quotaInfo,
                rightLoaded: dualState.right.loaded,
                rightSel: dualState.right.selectedIds.size,
                rightSearchVal: $("dualRightSearch").value,
                rightListHtml: $("dualRightList").innerHTML,
                leftItems: dualState.left.items.length,
                lbHidden: $("lightboxModal").classList.contains("hidden"),
                conflictHidden: $("pdEditConflictModal").classList.contains("hidden"),
                undoHidden: $("pdUndoToast").classList.contains("hidden"),
            })"""
        )
        assert snap["rightItems"] == 0
        assert snap["rightStack"] == [{"id": "root", "name": "My Drive"}]
        assert snap["rightQuery"] == ""
        assert snap["rightQuota"] is None
        assert snap["rightLoaded"] is False
        assert snap["rightSel"] == 0
        assert snap["rightSearchVal"] == ""
        assert snap["rightListHtml"] == ""
        assert snap["leftItems"] == 1
        assert snap["lbHidden"] is True
        assert snap["conflictHidden"] is True
        assert snap["undoHidden"] is True

        # Now ensure Alice's own Undo toast & Lightbox survive removing a different account.
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "alice@example.com",
                "accounts": [
                    {"email": "alice@example.com", "active": True, "name": "Alice"},
                    {"email": "carol@example.com", "active": False, "name": "Carol"},
                ],
            },
        )
        h.evaluate(
            """() => {
                window.PhotoDriveHooks.onBackendEvent("explorer_trashed", {
                    items: [{ id: "a1", name: "alice.jpg", parent_id: "root" }],
                    account_email: "alice@example.com",
                });
                openStudioLightbox(
                    { id: "a1", name: "alice.jpg", is_folder: false, mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/a1=s220" },
                    [{ id: "a1", name: "alice.jpg", is_folder: false, mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/a1=s220" }],
                    "alice@example.com"
                );
            }"""
        )
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "alice@example.com",
                "accounts": [{"email": "alice@example.com", "active": True, "name": "Alice"}],
            },
        )
        assert not h.evaluate("() => $('pdUndoToast').classList.contains('hidden')")
        assert not h.evaluate("() => $('lightboxModal').classList.contains('hidden')")
        assert h.page_errors == []


@pytest.mark.browser
def test_switch_account_clears_transient_ui_state_and_keeps_undo_toast() -> None:
    state = _two_account_state(active_tab="explorer")
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        h.evaluate(
            """() => {
                expClipboard = { mode: "cut", ids: ["f1"] };
                expPinnedNewFolders.set("root", new Map([["new1", { item: { id: "new1", name: "New" }, ts: Date.now() }]]));
                expPendingRenames.set("f1", { name: "Renamed", ts: Date.now() });
                expSearchTimer = setTimeout(() => {}, 60000);
                expThumbSyncTimer = setTimeout(() => {}, 60000);
                isExpTrashView = true;
                expFreeBytesText = "42.0 GB trống";
                $("uploadConflictModal").classList.remove("hidden");
                pendingUploadConflict = { paths: ["a.jpg"] };
                $("cleanerList").innerHTML = `<div class="dup-group">stale</div>`;
                window.PhotoDriveHooks.onBackendEvent("explorer_trashed", {
                    items: [{ id: "a1", name: "alice.jpg", parent_id: "root" }],
                    account_email: "alice@example.com",
                });
            }"""
        )
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "bob@example.com",
                "accounts": [
                    {"email": "alice@example.com", "active": False, "name": "Alice"},
                    {"email": "bob@example.com", "active": True, "name": "Bob"},
                ],
            },
        )
        snap = h.evaluate(
            """() => ({
                clip: expClipboard,
                pinnedSize: expPinnedNewFolders.size,
                pendingRenameSize: expPendingRenames.size,
                searchTimer: expSearchTimer,
                thumbTimer: expThumbSyncTimer,
                isTrash: isExpTrashView,
                freeText: expFreeBytesText,
                upConflictHidden: $("uploadConflictModal").classList.contains("hidden"),
                pendingUpConflict: pendingUploadConflict,
                cleanerHtml: $("cleanerList").innerHTML,
                undoHidden: $("pdUndoToast").classList.contains("hidden"),
            })"""
        )
        assert snap["clip"] == {"mode": None, "ids": []}
        assert snap["pinnedSize"] == 0
        assert snap["pendingRenameSize"] == 0
        assert snap["searchTimer"] is None
        assert snap["thumbTimer"] is None
        assert snap["isTrash"] is False
        assert snap["freeText"] == ""
        assert snap["upConflictHidden"] is True
        assert snap["pendingUpConflict"] is None
        assert snap["cleanerHtml"] == ""
        assert snap["undoHidden"] is False
        assert h.page_errors == []


@pytest.mark.browser
def test_repeat_os_drop_resyncs_dual_pane_target() -> None:
    state = _two_account_state(active_tab="explorer")
    state["settings"]["exp_view_layout"] = "dual"
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        h.evaluate(
            """() => {
                window.__fireFilesDrag = (selector, type) => {
                    const el = document.querySelector(selector);
                    const ev = new Event(type, { bubbles: true, cancelable: true });
                    Object.defineProperty(ev, "dataTransfer", {
                        value: { types: ["Files"], getData: () => "" },
                    });
                    el.dispatchEvent(ev);
                };
            }"""
        )
        base_drops = len(h.api_calls("set_os_drop_target"))
        h.evaluate("() => window.__fireFilesDrag('#dualPaneLeft', 'dragenter')")
        assert len(h.api_calls("set_os_drop_target")) == base_drops + 1

        # Repeating dragenter on the exact same pane must still re-sync.
        h.evaluate("() => window.__fireFilesDrag('#dualPaneLeft', 'dragenter')")
        assert len(h.api_calls("set_os_drop_target")) == base_drops + 2

        # Drop clears lastOsDropTargetKey so next dragover/dragenter re-syncs.
        h.evaluate("() => window.__fireFilesDrag('#dualPaneLeft', 'drop')")
        assert h.evaluate("() => lastOsDropTargetKey") == ""
        h.evaluate("() => window.__fireFilesDrag('#dualPaneLeft', 'dragover')")
        assert len(h.api_calls("set_os_drop_target")) == base_drops + 3

        # explorer_dropped also clears lastOsDropTargetKey.
        h.emit_backend_event("explorer_dropped", {"count": 1})
        assert h.evaluate("() => lastOsDropTargetKey") == ""

        # Pane changes clear lastOsDropTargetKey.
        h.evaluate("() => window.__fireFilesDrag('#dualPaneLeft', 'dragenter')")
        assert h.evaluate("() => lastOsDropTargetKey") != ""
        h.evaluate("() => { $('dualLeftAccountSelect').value = 'bob@example.com'; $('dualLeftAccountSelect').dispatchEvent(new Event('change')); }")
        assert h.evaluate("() => lastOsDropTargetKey") == ""
        assert h.page_errors == []


@pytest.mark.browser
def test_single_pane_requests_pass_account_discard_stale_and_mark_shared_scoped() -> None:
    state = _two_account_state(active_tab="explorer")
    init_js = """
(() => {
  window.__deferred = [];
  window.__scopedCalls = [];
  window.__installDeferred = () => {
    const orig = window.pywebview.api;
    const wrapped = new Proxy(orig, {
      get(target, prop) {
        const name = String(prop);
        if (["explorer_list", "explorer_quota", "explorer_tree_children", "explorer_search_cached", "cleaner_get_cached"].includes(name)) {
          return (...args) => {
            window.__scopedCalls.push({ name, args });
            return new Promise((resolve) => {
              window.__deferred.push({ name, args, resolve });
            });
          };
        }
        return target[prop];
      },
    });
    window.pywebview.api = wrapped;
  };
})();
"""
    with PhotoDriveBrowserHarness(initial_state=state, extra_init_script=init_js) as h:
        assert h.page is not None
        h.page.wait_for_timeout(50)
        h.evaluate(
            """() => {
                window.__installDeferred();
                cleanerResult = null;
                loadExplorer("folder_a", "");
                initExplorerTreeAndQuota();
                toggleTreeFolder("folder_t");
                runExplorerSearch("cat", { forceOnline: false });
                loadCleanerCachedIfAny();
            }"""
        )
        calls = h.evaluate("() => window.__scopedCalls")
        by_name = {c["name"]: c["args"] for c in calls}
        assert by_name["explorer_list"][2] == "alice@example.com"
        assert by_name["explorer_quota"][0] == "alice@example.com"
        assert by_name["explorer_tree_children"][1] == "alice@example.com"
        assert by_name["explorer_search_cached"][1] == "alice@example.com"

        # Switch active account to Bob BEFORE Alice's responses resolve.
        h.evaluate("() => { window.__alicePending = window.__deferred.splice(0); }")
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "bob@example.com",
                "accounts": [
                    {"email": "alice@example.com", "active": False, "name": "Alice"},
                    {"email": "bob@example.com", "active": True, "name": "Bob"},
                ],
            },
        )
        h.evaluate(
            """async () => {
                for (const entry of window.__alicePending) {
                    const { name, resolve } = entry;
                    if (name === "explorer_list") {
                        resolve({ ok: true, data: { folder_id: "folder_a", folder_name: "Alice", items: [{ id: "stale1", name: "stale.jpg", is_folder: false }] } });
                    } else if (name === "explorer_quota") {
                        resolve({ ok: true, info: { user_name: "AliceStale", free_bytes: 9999999999 } });
                    } else if (name === "explorer_tree_children") {
                        resolve({ ok: true, folders: [{ id: "stale_tree", name: "StaleFolder" }] });
                    } else if (name === "explorer_search_cached") {
                        resolve({ ok: true, data: { has_cache: true, total_indexed: 1, total_matches: 1, items: [{ id: "stale_s", name: "stale_search.jpg", is_folder: false }] } });
                    } else if (name === "cleaner_get_cached") {
                        resolve({ ok: true, result: { summary: { total_files: 99 }, duplicate_groups: [], top_files: [], top_folders: [] } });
                    }
                }
                await new Promise((r) => setTimeout(r, 30));
            }"""
        )
        after = h.evaluate(
            """() => ({
                cacheIds: expItemsCache.map((x) => x.id),
                treeKeys: Object.keys(treeChildrenMap),
                freeText: expFreeBytesText,
                rootName: treeRootName,
                cleanerResult,
            })"""
        )
        assert "stale1" not in after["cacheIds"]
        assert "stale_s" not in after["cacheIds"]
        assert after["treeKeys"] == []
        assert after["freeText"] == ""
        assert "AliceStale" not in after["rootName"]
        assert after["cleanerResult"] is None

        # markItemSharedInUi must ignore mismatched account emails.
        h.evaluate(
            """() => {
                expItemsCache = [{ id: "sh1", name: "Photo.jpg", is_folder: false, shared: false }];
                rebuildExpItemsById();
                expSortedCache = [...expItemsCache];
                treeChildrenMap["root"] = [{ id: "sh1", name: "Folder", shared: false }];
                markItemSharedInUi("sh1", "alice@example.com");
            }"""
        )
        assert h.evaluate("() => expItemsCache[0].shared") is False
        assert h.evaluate("() => treeChildrenMap.root[0].shared") is False
        h.evaluate("() => markItemSharedInUi('sh1', 'bob@example.com')")
        assert h.evaluate("() => expItemsCache[0].shared") is True
        assert h.evaluate("() => treeChildrenMap.root[0].shared") is True
        assert h.page_errors == []


@pytest.mark.browser
def test_snapshots_and_thumb_error_are_account_scoped() -> None:
    state = _two_account_state(active_tab="explorer")
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        # renderThumbHtml normalizes data-account (explicit mixed case and fallback from active email).
        html_explicit = h.evaluate(
            """() => window.PhotoDriveHooks.renderThumbHtml(
                { id: "img_acc", name: "p.jpg", mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/abc=s220" },
                false,
                "Alice@Example.com"
            )"""
        )
        assert 'data-account="alice@example.com"' in html_explicit
        assert "crossorigin" not in html_explicit.lower()

        html_fallback = h.evaluate(
            """() => window.PhotoDriveHooks.renderThumbHtml(
                { id: "img_acc", name: "p.jpg", mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/abc=s220" },
                false,
                ""
            )"""
        )
        assert 'data-account="alice@example.com"' in html_fallback

        # onThumbError queries gallery_thumb_status with the normalized data-account.
        h.evaluate(
            """async () => {
                const wrap = document.createElement("div");
                wrap.innerHTML = window.PhotoDriveHooks.renderThumbHtml(
                    { id: "img_err", name: "p.jpg", mimeType: "image/jpeg", thumbnailLink: "https://lh3.googleusercontent.com/e=s220" },
                    false,
                    "Alice@Example.com"
                );
                document.body.appendChild(wrap);
                const img = wrap.querySelector("img");
                await window.PhotoDriveHooks.onThumbError(img);
                wrap.remove();
            }"""
        )
        thumb_calls = h.api_calls("gallery_thumb_status")
        assert thumb_calls[-1]["args"] == ["img_err", "alice@example.com"]

        # Seed Alice snapshot for id "same_id" and remove it.
        h.evaluate(
            """() => {
                expItemsCache = [{ id: "same_id", name: "Alice_Secret.jpg", mimeType: "image/jpeg", is_folder: false, size: 123 }];
                rebuildExpItemsById();
                expSortedCache = [...expItemsCache];
                window.PhotoDriveHooks.removeExplorerItemsInPlace(["same_id"], "Alice@Example.com");
            }"""
        )
        # Switch to Bob with empty cache and restore "same_id" for Bob: must NOT recover Alice's snapshot.
        h.emit_backend_event(
            "auth",
            {
                "connected": True,
                "email": "bob@example.com",
                "accounts": [
                    {"email": "alice@example.com", "active": False, "name": "Alice"},
                    {"email": "bob@example.com", "active": True, "name": "Bob"},
                ],
            },
        )
        h.evaluate(
            """async () => {
                const orig = window.pywebview.api;
                window.pywebview.api = new Proxy(orig, {
                    get(target, prop) {
                        if (String(prop) === "explorer_restore_many") {
                            return async (ids) => ({ ok: true, restored: ids });
                        }
                        return target[prop];
                    },
                });
                expItemsCache = [];
                rebuildExpItemsById();
                expSortedCache = [];
                window.PhotoDriveHooks.onBackendEvent("explorer_trashed", {
                    items: [{ id: "same_id", name: "Bob_Item.jpg", parent_id: "root" }],
                    account_email: "bob@example.com",
                });
                $("pdUndoBtn").click();
                await new Promise((r) => setTimeout(r, 30));
            }"""
        )
        restored_names = h.evaluate("() => expItemsCache.map((x) => x.name)")
        assert "Alice_Secret.jpg" not in restored_names
        assert "Bob_Item.jpg" in restored_names
        assert h.page_errors == []


@pytest.mark.browser
def test_clip_watch_partial_save_auto_share_optout_and_editor_chips_draft() -> None:
    state = default_initial_state()
    state["settings"]["clipboard_watch"] = False
    state["settings"]["auto_copy_share_link"] = True
    state["settings"]["local_editor_path"] = ""
    api_resp = {
        "gallery_detect_editors": {
            "ok": True,
            "editors": [{"label": "Photoshop", "path": "C:/Apps/Photoshop.exe"}],
        },
        "gallery_set_auto_share_opt_out": {"ok": True},
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_resp) as h:
        assert h.page is not None
        h.page.wait_for_selector(".pd-detected-editor-btn", state="attached")
        # User opts out of auto-copy share link for this upload session.
        h.page.uncheck("#expAutoShareCheck")
        opt_out_count_before = len(h.api_calls("gallery_set_auto_share_opt_out"))

        # Clicking #clipWatchBtn sends ONLY { clipboard_watch: true } and preserves opt-out.
        h.page.click("#clipWatchBtn")
        h.page.wait_for_timeout(30)
        save_calls = h.api_calls("save_user_settings")
        assert save_calls[-1]["args"] == [{"clipboard_watch": True}]
        assert len(h.api_calls("gallery_set_auto_share_opt_out")) == opt_out_count_before
        assert h.page.is_checked("#expAutoShareCheck") is False

        # Saving Settings without changing auto_copy_share_link must NOT sync/clobber opt-out checkboxes.
        h.page.click("#settingsBtn")
        h.page.fill("#customWorkersInput", "8")
        h.page.click("#saveSettingsBtn")
        h.page.wait_for_timeout(30)
        assert len(h.api_calls("gallery_set_auto_share_opt_out")) == opt_out_count_before
        assert h.page.is_checked("#expAutoShareCheck") is False

        # Clicking detected editor chip updates modal input only (no live mutation before Save).
        h.page.click("#settingsBtn")
        h.page.click(".pd-detected-editor-btn")
        assert h.page.input_value("#pdEditorPathInput") == "C:/Apps/Photoshop.exe"
        assert h.evaluate("() => currentSettings.local_editor_path") == ""
        h.page.click("#closeSettingsBtn")
        assert h.evaluate("() => currentSettings.local_editor_path") == ""
        h.page.click("#settingsBtn")
        assert h.page.input_value("#pdEditorPathInput") == ""
        assert h.page_errors == []


@pytest.mark.browser
def test_settings_modal_draft_error_keeps_open_and_cancel_reloads_preview() -> None:
    state = default_initial_state()
    state["settings"]["custom_workers"] = 6
    state["settings"]["pixel_cache_max_mb"] = 150
    state["settings"]["hide_legacy_cross_copy_controls"] = True
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        h.page.click("#settingsBtn")
        h.page.fill("#customWorkersInput", "9")
        h.page.fill("#pdPixelCacheMaxMbInput", "180")
        h.page.uncheck("#hideLegacyCrossCopyCheck")
        # Live preview toggled legacy controls visible while editing.
        assert not h.evaluate("() => $('dualCopyL2RBtn').classList.contains('hidden')")

        # Cancel reloads modal inputs & restores preview state without mutating live settings.
        h.page.click("#closeSettingsBtn")
        assert h.evaluate("() => currentSettings.custom_workers") == 6
        assert h.evaluate("() => currentSettings.pixel_cache_max_mb") == 150
        assert h.evaluate("() => $('dualCopyL2RBtn').classList.contains('hidden')") is True

        h.page.click("#settingsBtn")
        assert h.page.input_value("#customWorkersInput") == "6"
        assert h.page.input_value("#pdPixelCacheMaxMbInput") == "150"
        assert h.page.is_checked("#hideLegacyCrossCopyCheck") is True

        # Backend failure keeps modal open, displays error, and leaves live settings unchanged.
        h.evaluate(
            """() => {
                const orig = window.pywebview.api;
                window.__mockSaveResult = {
                    ok: false,
                    error: "Thư mục Edit Cache không hợp lệ",
                };
                window.pywebview.api = new Proxy(orig, {
                    get(target, prop) {
                        if (String(prop) === "save_user_settings") {
                            return async () => window.__mockSaveResult;
                        }
                        return target[prop];
                    },
                });
            }"""
        )
        h.page.fill("#customWorkersInput", "11")
        h.page.click("#saveSettingsBtn")
        h.page.wait_for_timeout(30)
        assert not h.evaluate("() => $('settingsModal').classList.contains('hidden')")
        assert "Thư mục Edit Cache không hợp lệ" in h.evaluate("() => $('settingsErrorText')?.textContent || ''")
        assert h.evaluate("() => currentSettings.custom_workers") == 6

        # Backend success applies draft and closes modal.
        h.evaluate("() => { window.__mockSaveResult = { ok: true }; }")
        h.page.click("#saveSettingsBtn")
        h.page.wait_for_timeout(30)
        assert h.evaluate("() => $('settingsModal').classList.contains('hidden')") is True
        assert h.evaluate("() => currentSettings.custom_workers") == 11
        assert h.page_errors == []


@pytest.mark.browser
def test_open_upload_and_cleaner_folder_routing_single_and_dual() -> None:
    state = _two_account_state(active_tab="explorer")
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        h.page.wait_for_timeout(50)

        # Single-pane, same account, expTreeLoaded already true: must explicitly load target folder.
        before = len(h.api_calls("explorer_list"))
        h.evaluate(
            """() => {
                expTreeLoaded = true;
                latestUploadJobsMap["u1"] = {
                    job_id: "u1",
                    target_folder_id: "folder_u1",
                    target_folder_name: "Upload Folder",
                    account_email: "alice@example.com",
                };
                window.openUploadDriveFolder("u1");
            }"""
        )
        h.page.wait_for_timeout(30)
        calls_u1 = h.api_calls("explorer_list")[before:]
        assert any(c["args"][0] == "folder_u1" and c["args"][2] == "alice@example.com" for c in calls_u1)

        before = len(h.api_calls("explorer_list"))
        h.evaluate("() => window.openCleanerFolderInExplorer('folder_c1', 'Clean Folder')")
        h.page.wait_for_timeout(30)
        calls_c1 = h.api_calls("explorer_list")[before:]
        assert any(c["args"][0] == "folder_c1" and c["args"][2] == "alice@example.com" for c in calls_c1)

        # Upload job on DIFFERENT account switches to Dual Explorer and routes to Bob's pane.
        before = len(h.api_calls("explorer_list"))
        h.evaluate(
            """() => {
                latestUploadJobsMap["u2"] = {
                    job_id: "u2",
                    target_folder_id: "folder_u2",
                    target_folder_name: "Bob Upload",
                    account_email: "bob@example.com",
                };
                window.openUploadDriveFolder("u2");
            }"""
        )
        h.page.wait_for_timeout(30)
        assert h.evaluate("() => expLayoutMode") == "dual"
        assert h.evaluate("() => dualState.right.email") == "bob@example.com"
        assert h.evaluate("() => dualState.right.stack.at(-1).id") == "folder_u2"
        calls_u2 = h.api_calls("explorer_list")[before:]
        assert any(c["args"][0] == "folder_u2" and c["args"][2] == "bob@example.com" for c in calls_u2)

        # Dual mode active: openCleanerFolderInExplorer routes to matching pane.
        before = len(h.api_calls("explorer_list"))
        h.evaluate("() => window.openCleanerFolderInExplorer('folder_c2', 'Bob Clean', 'bob@example.com')")
        h.page.wait_for_timeout(30)
        assert h.evaluate("() => expLayoutMode") == "dual"
        assert h.evaluate("() => dualState.right.stack.at(-1).id") == "folder_c2"
        calls_c2 = h.api_calls("explorer_list")[before:]
        assert any(c["args"][0] == "folder_c2" and c["args"][2] == "bob@example.com" for c in calls_c2)
        assert h.page_errors == []
