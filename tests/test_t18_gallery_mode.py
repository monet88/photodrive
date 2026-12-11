"""Seam 3 Playwright tests for Ticket #18: Gallery Mode, Canonical Media Taxonomy, and Viewport Budget."""

from __future__ import annotations

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

pytestmark = pytest.mark.browser


def test_canonical_media_taxonomy_exports_and_classification():
    with PhotoDriveBrowserHarness() as h:
        res = h.evaluate(
            """() => {
              const hooks = window.PhotoDriveHooks;
              const gal = window.PhotoDriveGallery;
              const expectedRaw = [
                ".cr3", ".cr2", ".arw", ".nef", ".nrw", ".dng", ".psd",
                ".psb", ".raf", ".orf", ".rw2", ".pef", ".srw", ".3fr", ".iiq"
              ];
              return {
                sameRaw: JSON.stringify(hooks.RAW_EXTS) === JSON.stringify(expectedRaw)
                  && JSON.stringify(gal.RAW_EXTS) === JSON.stringify(expectedRaw),
                hasPhotos: Array.isArray(hooks.PHOTOS_EXTS) && hooks.PHOTOS_EXTS.includes(".jpg") && hooks.PHOTOS_EXTS.includes(".avif"),
                hasVideo: Array.isArray(hooks.VIDEO_EXTS) && hooks.VIDEO_EXTS.includes(".mp4") && hooks.VIDEO_EXTS.includes(".mxf"),
                folder: hooks.classifyMedia({ id: "f1", name: "RAW", is_folder: true }),
                jpg: hooks.classifyMedia({ id: "p1", name: "IMG_001.JPG", is_folder: false, mimeType: "image/jpeg" }),
                heicNoMime: hooks.classifyMedia({ id: "p2", name: "IMG_002.heic", is_folder: false }),
                mimeOnlyPhoto: hooks.classifyMedia({ id: "p3", name: "preview", is_folder: false, mimeType: "image/png" }),
                rawCr3: hooks.classifyMedia({ id: "r1", name: "DSC_001.CR3", is_folder: false, mimeType: "image/x-canon-cr3" }),
                rawDng: hooks.classifyMedia({ id: "r2", name: "edit.dng", is_folder: false, mimeType: "image/x-adobe-dng" }),
                rawPsd: hooks.classifyMedia({ id: "r3", name: "retouch.PSB", is_folder: false }),
                videoMp4: hooks.classifyMedia({ id: "v1", name: "clip.mp4", is_folder: false, mimeType: "video/mp4" }),
                videoMime: hooks.classifyMedia({ id: "v2", name: "stream", is_folder: false, mimeType: "video/quicktime" }),
                otherPdf: hooks.classifyMedia({ id: "o1", name: "contract.pdf", is_folder: false, mimeType: "application/pdf" }),
                badges: {
                  folder: hooks.getFormatBadge({ id: "f1", name: "RAW", is_folder: true }),
                  cr3: hooks.getFormatBadge({ id: "r1", name: "DSC_001.cr3", is_folder: false }),
                  jpg: hooks.getFormatBadge({ id: "p1", name: "IMG_001.jpeg", is_folder: false }),
                  mp4: hooks.getFormatBadge({ id: "v1", name: "clip.Mp4", is_folder: false }),
                  none: hooks.getFormatBadge({ id: "o2", name: "README", is_folder: false }),
                },
                inspectable: {
                  folder: hooks.isLightboxInspectable({ id: "f1", name: "Photos", is_folder: true }),
                  jpg: hooks.isLightboxInspectable({ id: "p1", name: "a.jpg", is_folder: false, thumbnailLink: "https://t/1" }),
                  rawNoThumb: hooks.isLightboxInspectable({ id: "r1", name: "a.CR3", is_folder: false, thumbnailLink: "" }),
                  video: hooks.isLightboxInspectable({ id: "v1", name: "a.mp4", is_folder: false, thumbnailLink: "https://t/2" }),
                  pdf: hooks.isLightboxInspectable({ id: "o1", name: "a.pdf", is_folder: false }),
                },
              };
            }"""
        )
        assert res["sameRaw"] is True
        assert res["hasPhotos"] is True
        assert res["hasVideo"] is True
        assert res["folder"] == "folder"
        assert res["jpg"] == "photos"
        assert res["heicNoMime"] == "photos"
        assert res["mimeOnlyPhoto"] == "photos"
        assert res["rawCr3"] == "raw"
        assert res["rawDng"] == "raw"
        assert res["rawPsd"] == "raw"
        assert res["videoMp4"] == "video"
        assert res["videoMime"] == "video"
        assert res["otherPdf"] == "other"
        assert res["badges"] == {
            "folder": "",
            "cr3": "CR3",
            "jpg": "JPEG",
            "mp4": "MP4",
            "none": "",
        }
        assert res["inspectable"] == {
            "folder": False,
            "jpg": True,
            "rawNoThumb": True,
            "video": False,
            "pdf": False,
        }


def test_gallery_mode_toggle_hotkey_and_persistence():
    with PhotoDriveBrowserHarness() as h:
        # 1. Input focus guard: G while search input focused must NOT toggle
        h.page.focus("#expSearchInput")
        h.page.keyboard.press("g")
        assert h.evaluate("() => document.body.classList.contains('pd-gallery-active')") is False

        # 2. Modal guard: G while settingsModal is open must NOT toggle
        h.page.click("#settingsBtn")
        h.page.keyboard.press("g")
        assert h.evaluate("() => document.body.classList.contains('pd-gallery-active')") is False
        h.page.click("#closeSettingsBtn")

        # 3. Non-explorer tab guard: G on Download tab must NOT toggle
        h.page.click('.mode-tab[data-tab="download"]')
        h.page.keyboard.press("g")
        assert h.evaluate("() => document.body.classList.contains('pd-gallery-active')") is False
        h.page.click('.mode-tab[data-tab="explorer"]')

        # 4. Pressing G in Explorer toggles Gallery Mode ON
        h.page.evaluate("() => document.activeElement?.blur()")
        h.page.keyboard.press("g")
        assert h.evaluate("() => document.body.classList.contains('pd-gallery-active')") is True
        assert h.evaluate("() => document.getElementById('pdGalleryToggleBtn').getAttribute('aria-pressed')") == "true"

        # 5. Adjust thumb size, fit mode, and media filter
        h.evaluate(
            """() => {
              const slider = document.getElementById('pdGallerySizeSlider');
              slider.value = '260';
              slider.dispatchEvent(new Event('input', { bubbles: true }));
              slider.dispatchEvent(new Event('change', { bubbles: true }));
            }"""
        )
        h.page.click("#pdGalleryFitBtn")
        h.page.click('#pdGalleryFilterPills button[data-filter="raw"]')

        ui_patches = [c["args"][0] for c in h.api_calls("save_ui_state")]
        merged = {}
        for p in ui_patches:
            merged.update(p)
        assert merged.get("gallery_mode") is True
        assert merged.get("gallery_thumb_size") == 260
        assert merged.get("gallery_fit_mode") == "cover"
        assert merged.get("gallery_media_filter") == "raw"
        assert h.evaluate("() => window.PhotoDriveGallery.getSettings().gallery_mode") is True
        assert h.evaluate("() => getComputedStyle(document.getElementById('explorerList')).getPropertyValue('--pd-thumb-size').trim()") == "260px"
        assert h.evaluate("() => document.getElementById('explorerList').classList.contains('pd-fit-cover')") is True

    # 6. Restart with persisted settings restores exact Gallery Mode layout
    state = default_initial_state()
    state["settings"].update(
        {
            "gallery_mode": True,
            "gallery_thumb_size": 260,
            "gallery_fit_mode": "cover",
            "gallery_media_filter": "raw",
        }
    )
    with PhotoDriveBrowserHarness(initial_state=state) as h2:
        assert h2.evaluate("() => document.body.classList.contains('pd-gallery-active')") is True
        assert h2.evaluate("() => document.getElementById('pdGallerySizeSlider').value") == "260"
        assert h2.evaluate("() => document.getElementById('explorerList').classList.contains('pd-fit-cover')") is True
        assert h2.evaluate("() => document.querySelector('#pdGalleryFilterPills button[data-filter=\"raw\"]').classList.contains('active')") is True


def test_gallery_mode_single_level_grouping():
    items = [
        {"id": "img1", "name": "B_shot.jpg", "is_folder": False, "mimeType": "image/jpeg", "size": 1000, "thumbnailLink": "https://t/1"},
        {"id": "dir1", "name": "RAW", "is_folder": True, "mimeType": "application/vnd.google-apps.folder", "size": 0},
        {"id": "raw1", "name": "A_shot.CR3", "is_folder": False, "mimeType": "image/x-canon-cr3", "size": 25000000, "thumbnailLink": ""},
        {"id": "dir2", "name": "JPG", "is_folder": True, "mimeType": "application/vnd.google-apps.folder", "size": 0},
    ]
    state = default_initial_state()
    state["settings"]["gallery_mode"] = True
    api_res = {
        "explorer_quota": {"ok": True, "info": {"user_name": "Studio", "free_bytes": 107374182400}},
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "shoot1", "folder_name": "Shoot 1", "parents": ["root"], "is_trash": False, "items": items},
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_res) as h:
        h.page.wait_for_selector("#explorerList .exp-item")
        dom_order = h.evaluate(
            """() => Array.from(document.querySelectorAll('#explorerList .exp-item')).map(el => ({
              id: el.dataset.id,
              isFolder: el.classList.contains('pd-folder-tile'),
            }))"""
        )
        # Direct folders grouped at the top, followed by files (sorted by name asc)
        assert [d["id"] for d in dom_order] == ["dir2", "dir1", "raw1", "img1"]
        assert dom_order[0]["isFolder"] is True
        assert dom_order[1]["isFolder"] is True
        assert dom_order[2]["isFolder"] is False
        # Never calls explorer_list_subfolders to flatten child folders
        sub_calls = h.api_calls("explorer_list_subfolders")
        assert all(c["args"][0] not in ("dir1", "dir2") for c in sub_calls)


def test_gallery_filters_badges_raw_cards_and_zero_quota():
    items = [
        {"id": "dir1", "name": "Sub", "is_folder": True, "mimeType": "application/vnd.google-apps.folder", "size": 0},
        {"id": "p1", "name": "a.jpg", "is_folder": False, "mimeType": "image/jpeg", "size": 2048, "thumbnailLink": "https://t/p1"},
        {"id": "r1", "name": "b.CR3", "is_folder": False, "mimeType": "image/x-canon-cr3", "size": 24000000, "modifiedTime": "2026-12-01 10:00", "thumbnailLink": ""},
        {"id": "r2", "name": "c.dng", "is_folder": False, "mimeType": "image/x-adobe-dng", "size": 15000000, "thumbnailLink": "https://t/r2"},
        {"id": "v1", "name": "d.mp4", "is_folder": False, "mimeType": "video/mp4", "size": 50000000, "thumbnailLink": "https://t/v1"},
    ]
    state = default_initial_state()
    state["settings"]["gallery_mode"] = True
    api_res = {
        "explorer_quota": {"ok": True, "info": {"user_name": "Studio", "free_bytes": 107374182400}},
        "explorer_list": {
            "ok": True,
            "data": {"folder_id": "shoot1", "folder_name": "Shoot 1", "parents": ["root"], "is_trash": False, "items": items},
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_res) as h:
        h.page.wait_for_selector("#explorerList .exp-item")

        # Format badges & unthumbnailed RAW metadata card
        badges = h.evaluate(
            """() => ({
              p1: document.querySelector('#explorerList .exp-item[data-id="p1"] .pd-format-badge')?.textContent,
              r2: document.querySelector('#explorerList .exp-item[data-id="r2"] .pd-format-badge')?.textContent,
              v1: document.querySelector('#explorerList .exp-item[data-id="v1"] .pd-format-badge')?.textContent,
              rawCardExt: document.querySelector('#explorerList .exp-item[data-id="r1"] .pd-raw-meta-card .pd-raw-meta-ext')?.textContent,
              rawCardImg: document.querySelector('#explorerList .exp-item[data-id="r1"] img'),
            })"""
        )
        assert badges["p1"] == "JPG"
        assert badges["r2"] == "DNG"
        assert badges["v1"] == "MP4"
        assert badges["rawCardExt"] == "CR3"
        assert badges["rawCardImg"] is None

        # RAW metadata card is selectable
        h.page.click('#explorerList .exp-item[data-id="r1"]')
        assert h.evaluate("() => document.querySelector('#explorerList .exp-item[data-id=\"r1\"]').classList.contains('selected')") is True

        # Filter pills
        h.page.click('#pdGalleryFilterPills button[data-filter="photos"]')
        assert h.evaluate("() => Array.from(document.querySelectorAll('#explorerList .exp-item')).map(e => e.dataset.id)") == ["dir1", "p1"]
        assert h.evaluate("() => document.getElementById('expQuotaText').textContent").startswith("2 mục")

        h.page.click('#pdGalleryFilterPills button[data-filter="raw"]')
        assert h.evaluate("() => Array.from(document.querySelectorAll('#explorerList .exp-item')).map(e => e.dataset.id)") == ["dir1", "r1", "r2"]

        h.page.click('#pdGalleryFilterPills button[data-filter="video"]')
        assert h.evaluate("() => Array.from(document.querySelectorAll('#explorerList .exp-item')).map(e => e.dataset.id)") == ["dir1", "v1"]

    # 0-match filtered quota count must display "0 mục" (not unfiltered total)
    only_photo_res = {
        "explorer_quota": {"ok": True, "info": {"user_name": "Studio", "free_bytes": 107374182400}},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "shoot2",
                "folder_name": "Shoot 2",
                "parents": ["root"],
                "is_trash": False,
                "items": [{"id": "p1", "name": "only.jpg", "is_folder": False, "mimeType": "image/jpeg", "size": 1024, "thumbnailLink": "https://t/p1"}],
            },
        },
    }
    state2 = default_initial_state()
    state2["settings"].update({"gallery_mode": True, "gallery_media_filter": "video"})
    with PhotoDriveBrowserHarness(initial_state=state2, api_responses=only_photo_res) as h2:
        h2.page.wait_for_selector("#explorerList .empty-state")
        quota_text = h2.evaluate("() => document.getElementById('expQuotaText').textContent")
        assert quota_text.startswith("0 mục"), f"Expected '0 mục...', got {quota_text!r}"


def test_gallery_viewport_budget_at_1160x800_and_1280x720():
    state = default_initial_state()
    state["settings"].update({"gallery_mode": True, "upload_panel_height": 210})
    with PhotoDriveBrowserHarness(initial_state=state, viewport={"width": 1160, "height": 800}) as h:
        metrics_800 = h.evaluate(
            """() => ({
              listH: document.getElementById('explorerList').getBoundingClientRect().height,
              uploadH: document.getElementById('uploadQueueCard').getBoundingClientRect().height,
            })"""
        )
        assert metrics_800["uploadH"] == pytest.approx(110, abs=2)
        assert metrics_800["listH"] >= 200

        h.set_viewport(1280, 720)
        metrics_720 = h.evaluate(
            """() => ({
              listH: document.getElementById('explorerList').getBoundingClientRect().height,
              uploadH: document.getElementById('uploadQueueCard').getBoundingClientRect().height,
            })"""
        )
        assert metrics_720["uploadH"] == pytest.approx(110, abs=2)
        assert metrics_720["listH"] >= 200

        # Upload panel remains user-expandable
        h.page.click("#toggleExpandUploadBtn")
        assert h.evaluate("() => document.getElementById('uploadQueueCard').classList.contains('expanded')") is True


def test_special_views_and_cached_search_trash_hygiene():
    state = default_initial_state()
    state["settings"].update({"gallery_mode": True, "exp_last_stack": [{"id": "__trash__", "name": "Thùng rác"}]})
    api_res = {
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "__trash__",
                "folder_name": "Thùng rác",
                "parents": [],
                "is_trash": True,
                "items": [{"id": "t1", "name": "deleted.jpg", "is_folder": False, "mimeType": "image/jpeg", "size": 500}],
            },
        },
        "explorer_search_cached": {
            "ok": True,
            "data": {
                "has_cache": True,
                "total_indexed": 100,
                "total_matches": 1,
                "items": [{"id": "f1", "name": "found.jpg", "is_folder": False, "mimeType": "image/jpeg", "size": 1024}],
            },
        },
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_res) as h:
        h.page.wait_for_selector("#explorerList .exp-item[data-id='t1']")
        # In __trash__, Gallery and share controls are hidden/disabled
        trash_ui = h.evaluate(
            """() => ({
              galleryActive: document.body.classList.contains('pd-gallery-active'),
              toggleHidden: document.getElementById('pdGalleryToggleBtn').classList.contains('hidden'),
              toggleDisabled: document.getElementById('pdGalleryToggleBtn').disabled,
              shareHidden: document.getElementById('expShareCurrentBtn').classList.contains('hidden'),
              shareDisabled: document.getElementById('expShareCurrentBtn').disabled,
            })"""
        )
        assert trash_ui == {
            "galleryActive": False,
            "toggleHidden": True,
            "toggleDisabled": True,
            "shareHidden": True,
            "shareDisabled": True,
        }

        # Cached search from __trash__ must reset isExpTrashView = false
        h.page.fill("#expSearchInput", "found")
        h.page.press("#expSearchInput", "Enter")
        h.page.wait_for_selector("#explorerList .exp-item[data-id='f1']")
        assert h.evaluate("() => window.PhotoDriveGallery.getContext().getIsExpTrashView()") is False

        # Right-click item should show normal menu (ctxShare/ctxTrash), NOT trash menu (ctxRestore)
        h.page.click("#explorerList .exp-item[data-id='f1']", button="right")
        assert h.evaluate("() => Boolean(document.getElementById('ctxShare'))") is True
        assert h.evaluate("() => Boolean(document.getElementById('ctxRestore'))") is False

    # __drives__ view also hides/disables Gallery and share actions (use a dedicated __drives__ response)
    drives_state = default_initial_state()
    drives_state["settings"].update({"gallery_mode": True, "exp_last_stack": [{"id": "__drives__", "name": "Bộ nhớ dùng chung"}]})
    with PhotoDriveBrowserHarness(
        initial_state=drives_state,
        api_responses={
            "explorer_list": {
                "ok": True,
                "data": {
                    "folder_id": "__drives__",
                    "folder_name": "Bộ nhớ dùng chung",
                    "parents": [],
                    "is_trash": False,
                    "items": [{"id": "sd1", "name": "Team Drive", "is_folder": True, "mimeType": "application/vnd.google-apps.folder"}],
                },
            }
        },
    ) as h_drives:
        h_drives.page.wait_for_selector("#explorerList .exp-item[data-id='sd1']")
        drives_ui = h_drives.evaluate(
            """() => ({
              galleryActive: document.body.classList.contains('pd-gallery-active'),
              toggleHidden: document.getElementById('pdGalleryToggleBtn').classList.contains('hidden'),
              shareHidden: document.getElementById('expShareCurrentBtn').classList.contains('hidden'),
            })"""
        )
        assert drives_ui == {"galleryActive": False, "toggleHidden": True, "shareHidden": True}


@pytest.mark.browser
def test_account_switch_updates_proxy_thumbnail_account_key():
    state = default_initial_state()
    state["gallery_proxy"] = {"base_url": "http://127.0.0.1:45555", "token": "tok123"}
    items = [
        {
            "id": "p1",
            "name": "photo.jpg",
            "mimeType": "image/jpeg",
            "is_folder": False,
            "size": 1024,
            "modifiedTime": "2026-12-01 10:00",
            "modifiedTimeRaw": "2026-12-01T10:00:00.000Z",
            "thumbnailLink": "https://lh3.googleusercontent.com/p1",
            "hasThumbnail": True,
            "thumbnailVersion": "1",
        }
    ]
    with PhotoDriveBrowserHarness(
        initial_state=state,
        api_responses={
            "explorer_list": {
                "ok": True,
                "data": {"folder_id": "root", "folder_name": "My Drive", "parents": [], "is_trash": False, "items": items},
            }
        },
    ) as h:
        h.page.wait_for_selector("#explorerList .exp-item[data-id='p1'] img", state="attached")
        src_before = h.evaluate("() => document.querySelector('#explorerList .exp-item img').getAttribute('src')")
        assert "photodrive%40example.com" in src_before

        h.emit_backend_event("auth", {"connected": True, "email": "second@example.com"})
        h.page.wait_for_function(
            "() => document.querySelector('#explorerList .exp-item img')?.getAttribute('src')?.includes('second%40example.com')"
        )
        src_after = h.evaluate("() => document.querySelector('#explorerList .exp-item img').getAttribute('src')")
        assert "second%40example.com" in src_after
        assert "photodrive%40example.com" not in src_after
        assert h.page_errors == []


