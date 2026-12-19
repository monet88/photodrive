"""Seam 3 Playwright regression tests for Issue #35:
Gallery Mode virtualization, Undo Trash scoping & toasts, F5 refresh,
preview/trash button guards, non-virtualized inline rename,
Lightbox & Edit Conflict focus traps, #lbSlideshowSec blur, and marquee window blur cleanup.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

pytestmark = pytest.mark.browser


def _make_state(**settings_overrides: Any) -> dict[str, Any]:
    st = default_initial_state()
    st["settings"].update(settings_overrides)
    return st


def _item(
    item_id: str,
    name: str,
    *,
    is_folder: bool = False,
    mime: str = "image/jpeg",
    thumb: str = "",
    size: int = 1024,
    folder_path: str = "",
    shared: bool = False,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "mimeType": "application/vnd.google-apps.folder" if is_folder else mime,
        "is_folder": is_folder,
        "size": 0 if is_folder else size,
        "modifiedTime": "2026-04-01 10:00",
        "modifiedTimeRaw": "2026-04-01T10:00:00.000Z",
        "thumbnailLink": thumb,
        "hasThumbnail": bool(thumb),
        "shared": shared,
        "folder_path": folder_path,
    }


def test_gallery_virtualization_reset_and_selection_prune():
    """AC 1: Leaving virtualized Gallery Mode or filtering to 0 clears virtual state,
    requires .pd-virtualized before ResizeObserver/scroll/lasso paint or select tiles,
    and enabling Gallery Mode with an active media filter prunes hidden selection."""
    items = [
        _item(f"p_{i}", f"Photo_{i}.jpg", thumb=f"https://lh3.googleusercontent.com/p{i}=s400")
        for i in range(12)
    ]
    state = _make_state(
        active_tab="explorer",
        gallery_mode=True,
        gallery_media_filter="all",
        gallery_thumb_size=160,
    )
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_tree_children": {"ok": True, "folders": []},
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList.pd-virtualized .exp-item")

        # Filter to RAW (0 matches): must clear .pd-virtualized and virtual items
        page.click("#pdGalleryFilterPills button[data-filter='raw']")
        page.wait_for_timeout(50)
        res_empty = page.evaluate(
            """() => {
              const listEl = document.getElementById('explorerList');
              const scrolled = window.PhotoDriveHooks.onVirtualGalleryScroll();
              const anchor = window.PhotoDriveHooks.getFirstVisibleVirtualAnchor();
              const hits = window.PhotoDriveHooks.getVirtualItemsInViewportRect(0, 0, 2000, 2000);
              return {
                hasVirtClass: listEl.classList.contains('pd-virtualized'),
                scrolled,
                anchor,
                hitsLen: hits.length,
              };
            }"""
        )
        assert res_empty == {"hasVirtClass": False, "scrolled": False, "anchor": None, "hitsLen": 0}

        # Switch back to All, verify virtualized again, select hidden jpgs, toggle Gallery off, then back on with raw filter
        page.click("#pdGalleryFilterPills button[data-filter='all']")
        page.wait_for_selector("#explorerList.pd-virtualized .exp-item")

        # Select items, leave Gallery Mode, check virtual state is cleared
        page.click("#pdGalleryToggleBtn")
        page.wait_for_timeout(50)
        assert not page.evaluate("() => document.getElementById('explorerList').classList.contains('pd-virtualized')")
        assert page.evaluate("() => window.PhotoDriveHooks.onVirtualGalleryScroll()") is False
        assert page.evaluate("() => window.PhotoDriveHooks.getVirtualItemsInViewportRect(0, 0, 2000, 2000).length") == 0

        # Also test: even if .pd-virtualized is manually stripped while gallery mode is on, scroll/lasso refuse
        page.click("#pdGalleryToggleBtn")
        page.wait_for_selector("#explorerList.pd-virtualized .exp-item")
        stripped = page.evaluate(
            """() => {
              const listEl = document.getElementById('explorerList');
              listEl.classList.remove('pd-virtualized');
              return {
                scrolled: window.PhotoDriveHooks.onVirtualGalleryScroll(),
                anchor: window.PhotoDriveHooks.getFirstVisibleVirtualAnchor(),
                hitsLen: window.PhotoDriveHooks.getVirtualItemsInViewportRect(0, 0, 2000, 2000).length,
                jumped: window.PhotoDriveHooks.scrollVirtualGalleryToIndex(0),
              };
            }"""
        )
        assert stripped == {"scrolled": False, "anchor": None, "hitsLen": 0, "jumped": False}

        # Turn off Gallery Mode, set filter to 'raw', select jpg items in non-gallery mode, then enable Gallery Mode
        page.evaluate(
            """() => {
              // Filter to raw while off via reload-like state, select hidden items, then enable Gallery Mode
              const btn = document.getElementById('pdGalleryToggleBtn');
              document.querySelector("#pdGalleryFilterPills button[data-filter='raw']").click();
            }"""
        )
        page.wait_for_timeout(50)
        page.click("#pdGalleryToggleBtn")  # off (keeps _galleryMediaFilter = 'raw')
        page.wait_for_selector("#explorerList .exp-item[data-id='p_0']")
        page.click("#explorerList .exp-item[data-id='p_0']")
        sel_before = page.evaluate("() => Array.from(window.PhotoDriveGallery.getContext().getExpSelectedIds())")
        assert "p_0" in sel_before
        page.click("#pdGalleryToggleBtn")  # back on with filter='raw'
        page.wait_for_timeout(50)
        sel_after = page.evaluate("() => Array.from(window.PhotoDriveGallery.getContext().getExpSelectedIds())")
        assert sel_after == []


def test_undo_trash_lightbox_dual_early_return_real_emails_and_folder_scope():
    """AC 2: Undo Trash while Lightbox is open returns early when dual-pane did not handle,
    never treats empty account email as wildcard, and restores only open-folder items."""
    items_f1 = [
        _item("a1", "One.jpg", thumb="https://lh3.googleusercontent.com/a1=s400"),
        _item("a2", "Two.jpg", thumb="https://lh3.googleusercontent.com/a2=s400"),
    ]
    state = default_initial_state()
    state["auth"]["accounts"] = [
        {"email": "alice@example.com", "name": "Alice", "active": True},
        {"email": "bob@example.com", "name": "Bob", "active": False},
    ]
    state["auth"]["email"] = "alice@example.com"
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "fld_1", "folder_name": "Folder 1", "parents": ["root"], "is_trash": False, "items": items_f1},
        },
        "explorer_tree_children": {"ok": True, "folders": []},
    }
    restore_script = """
    window.__restoreQueue = [];
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'explorer_restore_many') {
            return async (ids, acct = '') => {
              const r = window.__restoreQueue.shift() || { ok: true, restored: [...ids] };
              return r;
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
        page.wait_for_selector("#explorerList .exp-item[data-id='a1']")
        page.dblclick("#explorerList .exp-item[data-id='a1']")
        page.wait_for_selector("#lightboxModal:not(.hidden)")

        # 1. Mixed-folder undo on single-pane: only fld_1 item restores into Lightbox, fld_other must NOT
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'alice@example.com',
                items: [
                  { id: 'in_f1', name: 'InF1.jpg', parent_id: 'fld_1' },
                  { id: 'in_other', name: 'OtherFolder.jpg', parent_id: 'fld_other' },
                ],
              });
            }"""
        )
        page.keyboard.press("Control+z")
        page.wait_for_timeout(120)
        lb_ids = page.evaluate("() => window.PhotoDriveGallery.getContext().getLightboxState().items.map(x => x.id)")
        assert "in_f1" in lb_ids
        assert "in_other" not in lb_ids

        # 2. Empty account_email must NEVER wildcard-match an open Lightbox
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: '',
                items: [{ id: 'empty_acct', name: 'EmptyAcct.jpg', parent_id: 'fld_1' }],
              });
            }"""
        )
        page.keyboard.press("Control+z")
        page.wait_for_timeout(120)
        lb_ids_after_empty = page.evaluate("() => window.PhotoDriveGallery.getContext().getLightboxState().items.map(x => x.id)")
        assert "empty_acct" not in lb_ids_after_empty

        # 3. Dual-pane: when dual-pane did not handle the event (different folder), Lightbox must NOT get the item
        page.keyboard.press("Escape")
        page.click(".exp-layout-btn[data-layout='dual']")
        page.wait_for_selector("#dualLeftList .exp-item[data-id='a1']")
        page.dblclick("#dualLeftList .exp-item[data-id='a1']")
        page.wait_for_selector("#lightboxModal:not(.hidden)")
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'alice@example.com',
                items: [{ id: 'dual_other', name: 'DualOther.jpg', parent_id: 'fld_999' }],
              });
            }"""
        )
        page.keyboard.press("Control+z")
        page.wait_for_timeout(120)
        dual_lb_ids = page.evaluate("() => window.PhotoDriveGallery.getContext().getLightboxState().items.map(x => x.id)")
        assert "dual_other" not in dual_lb_ids


def test_post_restore_notice_preserves_newer_undo_toast():
    """AC 3: A delayed post-restore info/error notice must not wipe a newer active Undo toast."""
    items = [_item("t1", "T1.jpg", thumb="https://lh3.googleusercontent.com/t1=s400")]
    state = default_initial_state()
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_tree_children": {"ok": True, "folders": []},
    }
    slow_restore_script = """
    window.__resolveFirstRestore = null;
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'explorer_restore_many') {
            return (ids, acct = '') => new Promise((resolve) => {
              window.__resolveFirstRestore = () => resolve({ ok: false, error: 'Quota exceeded' });
            });
          }
          return t[p];
        }
      });
    });
    """
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, extra_init_script=slow_restore_script) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item")

        # Trash #1 and trigger Undo (hangs in flight)
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'photodrive@example.com',
                items: [{ id: 'old_1', name: 'OldOne.jpg', parent_id: 'other_fld' }],
              });
            }"""
        )
        page.click("#pdUndoBtn")
        page.wait_for_timeout(40)

        # Trash #2 while #1 restore is in flight -> newer active Undo toast
        page.evaluate(
            """() => {
              window.onBackendEvent('explorer_trashed', {
                account_email: 'photodrive@example.com',
                items: [{ id: 'new_2', name: 'NewTwo.jpg', parent_id: 'root' }],
              });
            }"""
        )
        assert "NewTwo.jpg" in page.locator("#pdUndoToast").inner_text()

        # Now #1 restore finishes with error
        page.evaluate("() => window.__resolveFirstRestore()")
        page.wait_for_timeout(120)

        # Newer Undo toast MUST remain intact with its Undo button visible
        undo_text = page.locator("#pdUndoToast").inner_text()
        assert "NewTwo.jpg" in undo_text
        assert page.locator("#pdUndoBtn").is_visible()
        # Error notice appears in regular toast container instead
        assert "Quota exceeded" in page.locator("#photodriveToastContainer").inner_text()


def test_f5_refreshes_download_and_cleaner_tabs_cleanly():
    """AC 4: Pressing F5 refreshes Download (st.jobs/st.upload_jobs) and Cleaner (cleaner_get_cached -> res.result)."""
    state = _make_state(active_tab="download")
    init_script = """
    window.__f5Errors = [];
    window.addEventListener('error', (e) => window.__f5Errors.push(String(e.message || e)));
    window.addEventListener('unhandledrejection', (e) => window.__f5Errors.push(String(e.reason || e)));
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'get_initial_state') {
            return async () => {
              const base = await orig.get_initial_state();
              base.jobs = [{
                job_id: 'j1', title: 'RefreshedDL', status: 'done',
                completed_files: 1, total_files: 1, downloaded_bytes: 100, total_bytes: 100,
              }];
              base.upload_jobs = [{
                job_id: 'u1', title: 'RefreshedUL', status: 'done',
                completed_files: 1, total_files: 1, uploaded_bytes: 100, total_bytes: 100,
              }];
              return base;
            };
          }
          if (p === 'cleaner_get_cached') {
            return async () => {
              window.__apiCalls.push({ method: 'cleaner_get_cached', args: [] });
              return {
                ok: true,
                result: {
                  scanned_at: '2026-04-01 12:00',
                  summary: { total_files: 2, duplicate_groups_count: 1, reclaimable_bytes: 1024, trash_count: 0, trash_bytes: 0 },
                  duplicate_groups: [{
                    hash: 'h1', size: 1024, count: 2, reclaimable_bytes: 1024, keep_id: 'c1',
                    items: [
                      { id: 'c1', name: 'CachedDupA.jpg', size: 1024, path: 'My Drive' },
                      { id: 'c2', name: 'CachedDupB.jpg', size: 1024, path: 'My Drive' },
                    ],
                  }],
                  top_files: [],
                  empty_folders: [],
                },
              };
            };
          }
          return t[p];
        }
      });
    });
    """
    with PhotoDriveBrowserHarness(initial_state=state, extra_init_script=init_script) as h:
        page = h.page
        assert page is not None

        # F5 on Download tab
        page.keyboard.press("F5")
        page.wait_for_timeout(150)
        assert "RefreshedDL" in page.locator("#jobList").inner_text()
        assert "RefreshedUL" in page.locator("#uploadJobList").inner_text()

        # Switch to Cleaner tab and press F5
        page.click(".mode-tab[data-tab='cleaner']")
        page.wait_for_timeout(100)
        calls_before = page.evaluate("() => window.__apiCalls.filter(c => c.method === 'cleaner_get_cached').length")
        page.keyboard.press("F5")
        page.wait_for_timeout(150)
        calls_after = page.evaluate("() => window.__apiCalls.filter(c => c.method === 'cleaner_get_cached').length")
        assert calls_after > calls_before
        assert "CachedDupA.jpg" in page.locator("#tabCleaner").inner_text()
        assert page.evaluate("() => window.__f5Errors") == []


def test_preview_rejection_and_inflight_double_submit_guards():
    """AC 5: preview_link rejection recovers cleanly in try/catch/finally;
    previewDownloadBtn and cleanerTrashSelBtn disable during in-flight IPC."""
    state = _make_state(active_tab="download")
    init_script = """
    window.__enqueueCount = 0;
    window.__resolveEnqueue = null;
    window.__trashCount = 0;
    window.__resolveTrash = null;
    window.__failPreview = true;
    window.confirm = () => true;
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'preview_link') {
            return async () => {
              if (window.__failPreview) throw new Error('Network boom');
              return {
                ok: true,
                preview: {
                  title: 'TestPack', url: 'https://drive.google.com/drive/folders/abc',
                  raw_text: 'https://drive.google.com/drive/folders/abc',
                  total_files: 1, total_folders: 0, total_bytes: 512,
                  extensions: { '.jpg': 1 }, ext_bytes: { '.jpg': 512 },
                  files: [{ id: 'f1', name: 'One.jpg', size: 512, ext: '.jpg', path: '' }],
                },
              };
            };
          }
          if (p === 'enqueue_filtered') {
            return () => {
              window.__enqueueCount += 1;
              return new Promise((resolve) => {
                window.__resolveEnqueue = () => resolve({ ok: true });
              });
            };
          }
          if (p === 'cleaner_get_cached') {
            return async () => ({
              ok: true,
              result: {
                scanned_at: '2026-04-01 12:00',
                summary: { total_files: 2, duplicate_groups_count: 1, reclaimable_bytes: 2048, trash_count: 0, trash_bytes: 0 },
                duplicate_groups: [{
                  hash: 'hb', size: 2048, count: 2, reclaimable_bytes: 2048, keep_id: 'keep1',
                  items: [
                    { id: 'keep1', name: 'Keep.bin', size: 2048, path: 'My Drive' },
                    { id: 'big1', name: 'Big.bin', size: 2048, path: 'My Drive' },
                  ],
                }],
                top_files: [],
                empty_folders: [],
              },
            });
          }
          if (p === 'cleaner_trash_files') {
            return () => {
              window.__trashCount += 1;
              return new Promise((resolve) => {
                window.__resolveTrash = () => resolve({ ok: true });
              });
            };
          }
          return t[p];
        }
      });
    });
    """
    with PhotoDriveBrowserHarness(initial_state=state, extra_init_script=init_script) as h:
        page = h.page
        assert page is not None

        # 1. preview_link rejection must show error and restore button text
        page.fill("#linkInput", "https://drive.google.com/drive/folders/abc")
        page.click("#addBtn")
        page.wait_for_timeout(120)
        assert "Network boom" in page.locator("#previewSummary").inner_text()
        assert page.locator("#previewDownloadBtn").inner_text() != "Đang kiểm tra..."

        # 2. Succeed preview, verify double-submit disabled during enqueue_filtered
        page.evaluate("() => { window.__failPreview = false; }")
        page.click("#closePreviewBtn")
        page.click("#addBtn")
        page.wait_for_selector("#previewDownloadBtn:not([disabled])")
        page.click("#previewDownloadBtn")
        page.wait_for_timeout(40)
        assert page.locator("#previewDownloadBtn").is_disabled()
        page.evaluate("() => document.getElementById('previewDownloadBtn').click()")
        assert page.evaluate("() => window.__enqueueCount") == 1
        page.evaluate("() => window.__resolveEnqueue()")
        page.wait_for_selector("#previewModal.hidden", state="attached")

        # 3. Cleaner trash button disabled during in-flight IPC
        page.click(".mode-tab[data-tab='cleaner']")
        page.wait_for_selector(".cleaner-chk[data-id='big1']")
        page.click(".cleaner-chk[data-id='big1']")
        page.wait_for_selector("#cleanerTrashSelBtn:not([disabled])")
        page.click("#cleanerTrashSelBtn")
        page.wait_for_timeout(40)
        assert page.locator("#cleanerTrashSelBtn").is_disabled()
        page.evaluate("() => document.getElementById('cleanerTrashSelBtn').click()")
        assert page.evaluate("() => window.__trashCount") == 1
        page.evaluate("() => window.__resolveTrash()")
        page.wait_for_timeout(80)
        assert not page.locator("#cleanerTrashSelBtn").is_disabled()


def test_non_virtualized_inline_rename_all_views_raw_tree_and_tooltip():
    """AC 6: Non-virtualized renameExplorerItemInPlace updates tile/list/details/RAW names,
    syncs #explorerTree for folder renames, and preserves multi-line tooltips."""
    items = [
        _item("fld_sub", "OldFolder", is_folder=True, folder_path="My Drive", shared=True),
        _item("raw_1", "OldRaw.cr3", mime="image/x-canon-cr3", folder_path="My Drive/Shoot", shared=True),
        _item("jpg_1", "OldPhoto.jpg", folder_path="My Drive/Shoot", shared=True),
    ]
    state = _make_state(active_tab="explorer", gallery_mode=False, exp_view_mode="list")
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_tree_children": {
            "ok": True,
            "folders": [{"id": "fld_sub", "name": "OldFolder", "shared": True}],
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item[data-id='jpg_1']")

        # List view rename + folder tree sync + multi-line tooltip preservation
        ok = page.evaluate(
            """() => {
              const r1 = window.PhotoDriveHooks.renameExplorerItemInPlace('jpg_1', 'ListRenamed.jpg', 'photodrive@example.com');
              const r2 = window.PhotoDriveHooks.renameExplorerItemInPlace('fld_sub', 'NewFolder', 'photodrive@example.com');
              return r1 && r2;
            }"""
        )
        assert ok is True
        jpg_card = page.locator("#explorerList .exp-item[data-id='jpg_1']")
        assert "ListRenamed.jpg" in jpg_card.inner_text()
        tip = jpg_card.get_attribute("title") or ""
        assert "ListRenamed.jpg" in tip
        assert "📁 My Drive/Shoot" in tip
        assert "👥 Đang chia sẻ" in tip
        # #explorerTree synced for folder rename
        assert "NewFolder" in page.locator("#explorerTree").inner_text()

        # Details view rename
        page.evaluate("() => { document.querySelector('#expViewMenu button[data-view=\"details\"]')?.click(); }")
        page.wait_for_timeout(50)
        page.evaluate(
            "() => window.PhotoDriveHooks.renameExplorerItemInPlace('jpg_1', 'DetailsRenamed.jpg', 'photodrive@example.com')"
        )
        assert "DetailsRenamed.jpg" in page.locator("#explorerList .exp-item[data-id='jpg_1']").inner_text()

        # Tiles view rename
        page.evaluate("() => { document.querySelector('#expViewMenu button[data-view=\"tiles\"]')?.click(); }")
        page.wait_for_timeout(50)
        page.evaluate(
            "() => window.PhotoDriveHooks.renameExplorerItemInPlace('jpg_1', 'TileRenamed.jpg', 'photodrive@example.com')"
        )
        assert "TileRenamed.jpg" in page.locator("#explorerList .exp-item[data-id='jpg_1']").inner_text()

        # RAW card name update (simulate non-virtualized RAW card DOM)
        page.evaluate(
            """() => {
              const card = document.querySelector("#explorerList .exp-item[data-id='raw_1']");
              card.insertAdjacentHTML('beforeend', '<div class="pd-raw-meta-card"><div class="pd-raw-meta-name">OldRaw.cr3</div></div>');
              window.PhotoDriveHooks.renameExplorerItemInPlace('raw_1', 'NewRaw.cr3', 'photodrive@example.com');
            }"""
        )
        assert page.locator("#explorerList .exp-item[data-id='raw_1'] .pd-raw-meta-name").inner_text() == "NewRaw.cr3"


def test_lightbox_and_edit_conflict_focus_traps_and_slideshow_select_blur():
    """AC 7: Lightbox & Edit Conflict modals move/trap Tab focus, and #lbSlideshowSec blurs on Escape/arrows."""
    items = [
        _item("img_1", "One.jpg", thumb="https://lh3.googleusercontent.com/1=s400"),
        _item("img_2", "Two.jpg", thumb="https://lh3.googleusercontent.com/2=s400"),
    ]
    state = _make_state(active_tab="explorer", gallery_mode=False)
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_tree_children": {"ok": True, "folders": []},
    }
    conflict_script = """
    window.addEventListener('DOMContentLoaded', () => {
      const orig = window.pywebview.api;
      window.pywebview.api = new Proxy(orig, {
        get(t, p) {
          if (p === 'gallery_open_in_editor') {
            return async () => ({
              ok: false,
              status: 'conflict',
              handoff_id: 'h1',
              conflicts: [{ file_id: 'img_1', name: 'One.jpg', local_path: '/tmp/One.jpg' }],
            });
          }
          return t[p];
        }
      });
    });
    """
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses, extra_init_script=conflict_script) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item[data-id='img_1']")
        page.dblclick("#explorerList .exp-item[data-id='img_1']")
        page.wait_for_selector("#lightboxModal:not(.hidden)")

        # Focus moved inside #lightboxModal on open
        assert page.evaluate("() => document.getElementById('lightboxModal').contains(document.activeElement)") is True

        # Tab wraps around inside #lightboxModal
        for _ in range(25):
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.getElementById('lightboxModal').contains(document.activeElement)") is True

        # Focus #lbSlideshowSec, press ArrowRight -> blurs & advances to Two.jpg
        page.evaluate("() => document.getElementById('lbSlideshowSec').focus()")
        assert page.evaluate("() => document.activeElement?.id") == "lbSlideshowSec"
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(40)
        assert page.evaluate("() => document.activeElement?.id") != "lbSlideshowSec"
        assert "Two.jpg" in page.locator("#lightboxTitle").inner_text()

        # Focus #lbSlideshowSec, press Escape -> blurs cleanly so subsequent hotkeys work
        page.evaluate("() => document.getElementById('lbSlideshowSec').focus()")
        page.keyboard.press("Escape")
        page.wait_for_timeout(40)
        assert page.evaluate("() => document.activeElement?.id") != "lbSlideshowSec"

        # Edit Conflict modal moves & traps focus
        page.click("#lbEditorBtn")
        page.wait_for_selector("#pdEditConflictModal:not(.hidden)")
        assert page.evaluate("() => document.getElementById('pdEditConflictModal').contains(document.activeElement)") is True
        for _ in range(10):
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.getElementById('pdEditConflictModal').contains(document.activeElement)") is True


def test_single_pane_marquee_cleans_up_on_window_blur():
    """AC 8: Single-pane marquee selection removes its DOM overlay and mousemove listener on window blur."""
    items = [_item("m1", "M1.jpg")]
    state = _make_state(active_tab="explorer", gallery_mode=False)
    responses = {
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
        },
        "explorer_tree_children": {"ok": True, "folders": []},
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=responses) as h:
        page = h.page
        assert page is not None
        page.wait_for_selector("#explorerList .exp-item[data-id='m1']")

        # Track document mousemove listener adds/removes
        page.evaluate(
            """() => {
              window.__mmActive = 0;
              const origAdd = document.addEventListener.bind(document);
              const origRem = document.removeEventListener.bind(document);
              document.addEventListener = (t, fn, o) => { if (t === 'mousemove') window.__mmActive++; return origAdd(t, fn, o); };
              document.removeEventListener = (t, fn, o) => { if (t === 'mousemove') window.__mmActive--; return origRem(t, fn, o); };
            }"""
        )
        box = page.locator("#explorerList").bounding_box()
        assert box is not None
        sx = box["x"] + box["width"] - 60
        sy = box["y"] + box["height"] - 60
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(sx - 100, sy - 100, steps=5)
        page.wait_for_timeout(40)
        assert page.locator(".exp-marquee").count() == 1
        assert page.evaluate("() => window.__mmActive") == 1

        # Trigger window blur without mouseup
        page.evaluate("() => window.dispatchEvent(new Event('blur'))")
        page.wait_for_timeout(40)
        assert page.locator(".exp-marquee").count() == 0
        assert page.evaluate("() => window.__mmActive") == 0
