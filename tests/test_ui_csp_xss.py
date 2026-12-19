"""Browser & static security tests for Issue #32: CSP, XSS, inline handlers, and selector injection."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.browser_harness import PhotoDriveBrowserHarness, default_initial_state

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = REPO_ROOT / "ui" / "index.html"
APP_JS = REPO_ROOT / "ui" / "app.js"


def _find_inline_event_handlers(path: Path) -> list[tuple[int, str, str]]:
    text = path.read_text(encoding="utf-8")
    hits: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in re.finditer(r"\bon[a-z]+\s*=", line, re.IGNORECASE):
            before = line[: match.start()].rstrip()
            # Ignore JS property assignments (el.onclick =) and local declarations (const onMove =)
            if before.endswith("."):
                continue
            if re.search(r"\b(?:const|let|var)$", before):
                continue
            hits.append((lineno, match.group(0), line.strip()))
    return hits


def test_no_inline_event_handlers_in_ui_html_or_app_js() -> None:
    index_hits = _find_inline_event_handlers(INDEX_HTML)
    app_hits = _find_inline_event_handlers(APP_JS)
    assert index_hits == [], f"Inline handlers in ui/index.html: {index_hits}"
    assert app_hits == [], f"Inline handlers in ui/app.js: {app_hits[:10]} (total={len(app_hits)})"


def test_index_html_declares_restrictive_csp_without_unsafe_inline_scripts() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    m = re.search(
        r'<meta\s+[^>]*http-equiv=["\']Content-Security-Policy["\'][^>]*content="([^"]+)"',
        html,
        re.IGNORECASE,
    )
    assert m is not None, "Missing Content-Security-Policy meta tag in ui/index.html"
    csp = m.group(1)
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert "'unsafe-eval'" not in csp
    assert "http://127.0.0.1:*" in csp
    assert "frame-ancestors" not in csp
    assert "base-uri 'none'" in csp
    assert "object-src 'none'" in csp


@pytest.mark.browser
def test_csp_blocks_inline_script_and_app_boots_cleanly() -> None:
    csp_violations: list[str] = []
    with PhotoDriveBrowserHarness() as h:
        assert h.page is not None
        h.page.evaluate(
            """() => {
                window.__cspViolations = [];
                document.addEventListener("securitypolicyviolation", (e) => {
                    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
                });
            }"""
        )
        # Attempt to inject an inline script tag and inline onclick handler; CSP must block both.
        h.page.evaluate(
            """() => {
                window.__xssExecuted = false;
                const s = document.createElement("script");
                s.textContent = "window.__xssExecuted = true;";
                document.body.appendChild(s);
                const btn = document.createElement("button");
                btn.id = "__cspTestBtn";
                btn.setAttribute("onclick", "window.__xssExecuted = true;");
                document.body.appendChild(btn);
                btn.click();
                btn.remove();
                s.remove();
            }"""
        )
        xss_ran = h.page.evaluate("() => window.__xssExecuted")
        csp_violations = h.page.evaluate("() => window.__cspViolations")
        assert xss_ran is False, "CSP failed to block inline script/handler execution"
        assert any("script-src" in v for v in csp_violations), f"Expected CSP violation, got {csp_violations}"
        assert h.page_errors == []


@pytest.mark.browser
def test_escape_html_and_cleaner_delegated_open_links() -> None:
    state = default_initial_state()
    state["settings"]["active_tab"] = "cleaner"
    with PhotoDriveBrowserHarness(initial_state=state) as h:
        assert h.page is not None
        escaped = h.page.evaluate(
            """() => escapeHtml(`<img src="x" onerror='alert(1)'> & "q"`)"""
        )
        assert "&#39;" in escaped
        assert "'" not in escaped
        assert "<" not in escaped
        assert "&quot;" in escaped

        # Scheme validation on openCleanerLink
        h.page.evaluate(
            """() => {
                window.openCleanerLink("javascript:alert(1)");
                window.openCleanerLink("data:text/html,<script>alert(1)</script>");
                window.openCleanerLink("file:///C:/Windows/System32/cmd.exe");
                window.openCleanerLink("https://drive.google.com/file/d/abc123/view");
                window.openCleanerLink("http://example.com/ok");
            }"""
        )
        ext_calls = [c["args"][0] for c in h.api_calls("open_external_url")]
        assert ext_calls == [
            "https://drive.google.com/file/d/abc123/view",
            "http://example.com/ok",
        ]

        evil_id = """dup'1"2]x"""
        cleaner_result = {
            "summary": {
                "limit": 1000,
                "used_total": 500,
                "total_files": 3,
                "total_folders": 1,
                "duplicate_groups_count": 1,
                "duplicate_extra_files": 1,
                "reclaimable_bytes": 100,
                "trash_bytes": 0,
            },
            "categories": [],
            "duplicate_groups": [
                {
                    "keep_id": "keep-1",
                    "count": 2,
                    "size": 100,
                    "reclaimable_bytes": 100,
                    "items": [
                        {
                            "id": "keep-1",
                            "name": "orig.jpg",
                            "folder_path": "My Drive",
                            "modified_time": "2026-01-01",
                            "size": 100,
                            "web_link": "https://drive.google.com/file/d/keep1/view",
                        },
                        {
                            "id": evil_id,
                            "name": "copy'evil.jpg",
                            "folder_path": "My Drive",
                            "modified_time": "2026-01-02",
                            "size": 100,
                            "web_link": "javascript:alert(1)",
                        },
                    ],
                }
            ],
            "top_files": [
                {
                    "id": "top'1\"2",
                    "name": "big.raw",
                    "folder_path": "My Drive",
                    "category": "Ảnh",
                    "modified_time": "2026-01-02",
                    "size": 200,
                    "web_link": "https://drive.google.com/file/d/top1/view",
                }
            ],
            "top_folders": [],
        }
        h.emit_backend_event("cleaner_state", {"stage": "done", "mode": "full", "result": cleaner_result})

        # Verify duplicate row escaping & delegated Open click does not toggle checkbox
        dup_chks = h.page.locator("#cleanerList .cleaner-chk")
        assert dup_chks.nth(1).get_attribute("data-id") == evil_id
        assert dup_chks.nth(0).is_checked() is False
        h.page.locator("#cleanerList button:has-text('Mở')").nth(0).click()
        h.page.locator("#cleanerList button:has-text('Mở')").nth(1).click()
        assert dup_chks.nth(0).is_checked() is False
        ext_after_dup = [c["args"][0] for c in h.api_calls("open_external_url")]
        assert "https://drive.google.com/file/d/keep1/view" in ext_after_dup
        assert "javascript:alert(1)" not in ext_after_dup

        # Switch to top_files view and verify delegated Open click + data-id escaping
        h.page.locator("#cTabFiles").click()
        assert h.page.locator("#cleanerList .cleaner-chk").nth(0).get_attribute("data-id") == "top'1\"2"
        h.page.locator("#cleanerList button:has-text('Mở')").nth(0).click()
        ext_after_files = [c["args"][0] for c in h.api_calls("open_external_url")]
        assert "https://drive.google.com/file/d/top1/view" in ext_after_files
        assert h.console_errors == []
        assert h.page_errors == []


@pytest.mark.browser
def test_explorer_tree_caret_thumb_error_selector_escape_and_drive_url_id() -> None:
    evil_folder_id = """fld'1"2]x\\y"""
    evil_item_id = """itm'1"2]x"""
    api_responses = {
        "explorer_tree_children": {"ok": True, "folders": [{"id": evil_folder_id, "name": "Evil Folder", "shared": False}]},
        "explorer_list": {
            "ok": True,
            "data": {
                "folder_id": "root",
                "folder_name": "My Drive",
                "parents": [],
                "is_trash": False,
                "items": [
                    {
                        "id": evil_item_id,
                        "name": "photo.jpg",
                        "is_folder": False,
                        "size": 100,
                        "modifiedTime": "2026-01-01",
                        "thumbnailLink": "https://lh3.googleusercontent.com/fake-thumb",
                    },
                    {
                        "id": "bad-thumb",
                        "name": "bad.jpg",
                        "is_folder": False,
                        "size": 100,
                        "modifiedTime": "2026-01-01",
                        "thumbnailLink": "javascript:alert(1)",
                    },
                ],
            },
        },
    }
    # Wrap window.pywebview.api so explorer_tree_children returns the evil folder only under __shared__.
    import json as _json
    extra_js = f"""
    (() => {{
      const baseApi = window.pywebview.api;
      const evilId = {_json.dumps(evil_folder_id)};
      window.pywebview.api = new Proxy(baseApi, {{
        get(target, prop) {{
          if (prop === "explorer_tree_children") {{
            return async (folderId) => {{
              window.__apiCalls.push({{ method: "explorer_tree_children", args: [folderId] }});
              if (folderId === "__shared__") {{
                return {{ ok: true, folders: [{{ id: evilId, name: "Evil Folder", shared: false }}] }};
              }}
              return {{ ok: true, folders: [] }};
            }};
          }}
          return target[prop];
        }},
      }});
    }})();
    """
    with PhotoDriveBrowserHarness(api_responses=api_responses, extra_init_script=extra_js) as h:
        assert h.page is not None
        # Expand __shared__ tree node (not preloaded on boot), then click caret on child folder with metacharacters
        h.page.locator('.tree-node-row[data-tree-id="__shared__"] .tree-caret').click()
        h.page.wait_for_function(
            "(id) => Boolean(document.querySelector(`.tree-node-row[data-tree-id=\"${CSS.escape(id)}\"]`))",
            arg=evil_folder_id,
        )
        evil_row = h.page.locator(".tree-node-row").filter(has_text="Evil Folder")
        evil_row.locator(".tree-caret").click()
        h.page.wait_for_timeout(100)
        tree_calls = [c["args"][0] for c in h.api_calls("explorer_tree_children")]
        assert evil_folder_id in tree_calls

        # Explorer item data-id must be escaped (sorted by name: bad.jpg then photo.jpg) and ArrowDown must not throw SyntaxError
        cards = h.page.locator("#explorerList .exp-item")
        assert cards.nth(0).get_attribute("data-id") == "bad-thumb"
        assert cards.nth(1).get_attribute("data-id") == evil_item_id
        h.page.evaluate(
            """() => {
                expSelectedIds.clear();
                expSelectedIds.add("bad-thumb");
                expSelectionFocusId = "bad-thumb";
                expSelectionAnchorId = "bad-thumb";
            }"""
        )
        h.page.locator("#explorerList").focus()
        h.page.keyboard.press("ArrowDown")

        # Fallback renderThumbHtml (without gallery hook) validates scheme & hides on error without inline onerror
        fallback_result = h.page.evaluate(
            """() => {
                const origHook = window.PhotoDriveHooks.renderThumbHtml;
                window.PhotoDriveHooks.renderThumbHtml = null;
                try {
                    const badHtml = renderThumbHtml({ id: "b", name: "b.jpg", is_folder: false, thumbnailLink: "javascript:alert(1)" }, false);
                    const httpHtml = renderThumbHtml({ id: "h", name: "h.jpg", is_folder: false, thumbnailLink: "http://evil.example/a.jpg" }, false);
                    const okHtml = renderThumbHtml({ id: "g", name: "g.jpg", is_folder: false, thumbnailLink: "https://lh3.googleusercontent.com/ok" }, false);
                    const loopHtml = renderThumbHtml({ id: "l", name: "l.jpg", is_folder: false, thumbnailLink: "http://127.0.0.1:43210/v1/tok/img" }, false);
                    const box = document.createElement("div");
                    box.innerHTML = okHtml;
                    document.body.appendChild(box);
                    const img = box.querySelector("img");
                    img.dispatchEvent(new Event("error"));
                    const hiddenAfterError = img.style.display === "none";
                    box.remove();
                    return { badHtml, httpHtml, okHtml, loopHtml, hiddenAfterError };
                } finally {
                    window.PhotoDriveHooks.renderThumbHtml = origHook;
                }
            }"""
        )
        assert "<img" not in fallback_result["badHtml"].lower()
        assert "<img" not in fallback_result["httpHtml"].lower()
        assert "onerror" not in fallback_result["okHtml"].lower()
        assert "<img" in fallback_result["okHtml"].lower()
        assert "<img" in fallback_result["loopHtml"].lower()
        assert fallback_result["hiddenAfterError"] is True

        # Fallback getLightboxPreviewUrl validates URL scheme
        lb_urls = h.page.evaluate(
            """() => {
                const orig = window.PhotoDriveHooks.buildProxyImageUrl;
                window.PhotoDriveHooks.buildProxyImageUrl = null;
                try {
                    return {
                        bad: getLightboxPreviewUrl({ id: "1", thumbnailLink: "javascript:alert(1)" }, 2048),
                        http: getLightboxPreviewUrl({ id: "2", thumbnailLink: "http://evil.example/a=s220" }, 2048),
                        https: getLightboxPreviewUrl({ id: "3", thumbnailLink: "https://lh3.googleusercontent.com/a=s220" }, 2048),
                        loop: getLightboxPreviewUrl({ id: "4", thumbnailLink: "http://127.0.0.1:50000/v1/t/img" }, 2048),
                    };
                } finally {
                    window.PhotoDriveHooks.buildProxyImageUrl = orig;
                }
            }"""
        )
        assert lb_urls["bad"] == ""
        assert lb_urls["http"] == ""
        assert lb_urls["https"] == "https://lh3.googleusercontent.com/a=s2048"
        assert lb_urls["loop"] == "http://127.0.0.1:50000/v1/t/img"

        # Raw drive.google.com URL with query string is never stored as folder ID in expStack
        before_list_calls = len(h.api_calls("explorer_list"))
        h.page.evaluate(
            """async () => {
                await runExplorerSearch("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr?usp=sharing&evil=<x>");
            }"""
        )
        list_calls_after_valid = h.api_calls("explorer_list")
        assert len(list_calls_after_valid) == before_list_calls + 1
        assert list_calls_after_valid[-1]["args"][0] == "1AbCdEfGhIjKlMnOpQr"

        h.page.evaluate(
            """async () => {
                await runExplorerSearch("https://drive.google.com/evil?redirect=https://evil.test");
            }"""
        )
        assert len(h.api_calls("explorer_list")) == len(list_calls_after_valid)
        stack_after_invalid = h.page.evaluate("() => expStack")
        assert "drive.google.com" not in stack_after_invalid[0]["id"]
        assert "?" not in stack_after_invalid[0]["id"]
        assert h.page_errors == []


@pytest.mark.browser
def test_delegated_breadcrumbs_and_job_cards_download_upload_transfer() -> None:
    state = default_initial_state()
    state["settings"]["active_tab"] = "download"
    state["settings"]["hide_legacy_cross_copy_controls"] = False

    def _make_files(count: int, status: str = "done") -> dict:
        return {
            "ok": True,
            "status": "done",
            "counts": {"all": count, status: count},
            "files": [{"rel": f"file-{i}.jpg", "name": f"file-{i}.jpg", "size": 10, "status": status} for i in range(count)],
        }

    api_responses = {
        "get_job_files": _make_files(155, "downloading"),
        "upload_get_job_files": _make_files(155, "uploading"),
        "transfer_get_job_files": _make_files(155, "transferring"),
    }
    with PhotoDriveBrowserHarness(initial_state=state, api_responses=api_responses) as h:
        assert h.page is not None
        # Download jobs (running, paused, queued, done+retry)
        h.emit_backend_event(
            "jobs",
            [
                {
                    "job_id": "dl'run",
                    "title": "DL Running",
                    "status": "downloading",
                    "percent": 25,
                    "completed_files": 1,
                    "total_files": 4,
                    "downloaded_bytes": 10,
                    "total_bytes": 40,
                    "output_path": "C:/DL",
                },
                {
                    "job_id": "dl'paused",
                    "title": "DL Paused",
                    "status": "paused",
                    "percent": 50,
                    "completed_files": 2,
                    "total_files": 4,
                    "downloaded_bytes": 20,
                    "total_bytes": 40,
                    "output_path": "C:/DL2",
                },
                {
                    "job_id": "dl'err",
                    "title": "DL Err",
                    "status": "error",
                    "percent": 0,
                    "completed_files": 0,
                    "total_files": 1,
                    "failed_files": 1,
                    "can_retry_failed": True,
                    "output_path": "C:/DL3",
                },
            ],
        )
        run_card = h.page.locator('#jobList .job-item').nth(0)
        paused_card = h.page.locator('#jobList .job-item').nth(1)
        err_card = h.page.locator('#jobList .job-item').nth(2)

        run_card.locator(".btn-pause").click()
        run_card.locator(".btn-cancel").click()
        run_card.locator('button[title*="Mở thư mục"]').click()
        paused_card.locator(".btn-prioritize").nth(0).click()
        paused_card.locator(".btn-prioritize").nth(1).click()
        paused_card.locator(".btn-resume").click()
        paused_card.locator(".btn-cancel").click()
        err_card.locator(".btn-resume").click()
        err_card.locator('button[title="Xoá khỏi danh sách"]').click()
        # Expand running job drawer & click folder + load more
        run_card.locator(".job-item-head").click()
        run_card.locator(".job-drawer-tools button").click()
        run_card.locator(".job-files-scroll button:has-text('Hiện thêm')").click()

        assert h.api_calls("pause_job")[0]["args"] == ["dl'run"]
        assert h.api_calls("cancel_job")[0]["args"] == ["dl'run"]
        assert h.api_calls("prioritize_job")[0]["args"] == ["dl'paused", False]
        assert h.api_calls("prioritize_job")[1]["args"] == ["dl'paused", True]
        assert h.api_calls("resume_job")[0]["args"] == ["dl'paused"]
        assert h.api_calls("retry_failed")[0]["args"] == ["dl'err"]
        assert h.api_calls("remove_job")[0]["args"] == ["dl'err"]
        assert len(h.api_calls("open_folder")) >= 2
        assert h.page.evaluate("() => jobDrawerState[\"dl'run\"].limit") == 350

        # Upload & Transfer jobs (switch to explorer tab)
        h.page.locator('.mode-tab[data-tab="explorer"]').click()
        h.emit_backend_event(
            "upload_jobs",
            [
                {
                    "job_id": "up'run",
                    "title": "UP Running",
                    "status": "uploading",
                    "percent": 10,
                    "completed_files": 0,
                    "total_files": 2,
                    "uploaded_bytes": 10,
                    "total_bytes": 100,
                    "target_folder_id": "fld1",
                    "target_folder_name": "Dest",
                    "local_paths": ["C:/Src"],
                },
                {
                    "job_id": "up'paused",
                    "title": "UP Paused",
                    "status": "paused",
                    "percent": 30,
                    "completed_files": 1,
                    "total_files": 2,
                    "uploaded_bytes": 30,
                    "total_bytes": 100,
                    "target_folder_id": "fld2",
                    "target_folder_name": "Dest2",
                    "local_paths": ["C:/Src2"],
                },
                {
                    "job_id": "up'err",
                    "title": "UP Err",
                    "status": "error",
                    "percent": 0,
                    "failed_files": 1,
                    "can_retry_failed": True,
                    "target_folder_id": "fld3",
                    "target_folder_name": "Dest3",
                    "local_paths": ["C:/Src3"],
                },
            ],
        )
        up_run = h.page.locator("#uploadJobList .job-item").nth(0)
        up_paused = h.page.locator("#uploadJobList .job-item").nth(1)
        up_err = h.page.locator("#uploadJobList .job-item").nth(2)

        up_run.locator(".btn-pause").click()
        up_run.locator(".btn-cancel").click()
        up_run.locator(".job-dest-chip").click()
        up_run.locator(".btn-drive-open").click()
        up_run.locator('button[title*="Mở thư mục nguồn"]').click()
        up_paused.locator(".btn-prioritize").nth(0).click()
        up_paused.locator(".btn-prioritize").nth(1).click()
        up_paused.locator(".btn-resume").click()
        up_err.locator(".btn-resume").click()
        up_err.locator('button[title="Xoá khỏi danh sách"]').click()
        up_run.locator(".job-item-head").click()
        up_run.locator(".job-files-scroll button:has-text('Hiện thêm')").click()

        assert h.api_calls("upload_pause")[0]["args"] == ["up'run"]
        assert h.api_calls("upload_cancel")[0]["args"] == ["up'run"]
        assert h.api_calls("upload_prioritize")[0]["args"] == ["up'paused", False]
        assert h.api_calls("upload_prioritize")[1]["args"] == ["up'paused", True]
        assert h.api_calls("upload_resume")[0]["args"] == ["up'paused"]
        assert h.api_calls("upload_resume")[1]["args"] == ["up'err"]
        assert h.api_calls("upload_remove")[0]["args"] == ["up'err"]
        assert h.page.evaluate("() => uploadJobDrawerState[\"up'run\"].limit") == 350

        # Transfer jobs
        h.emit_backend_event(
            "transfer_jobs",
            [
                {
                    "job_id": "tr'run",
                    "title": "TR Run",
                    "status": "running",
                    "percent": 20,
                    "completed_files": 1,
                    "total_files": 5,
                    "transferred_bytes": 20,
                    "total_bytes": 100,
                    "src_email": "a@example.com",
                    "dst_email": "b@example.com",
                    "dst_folder_id": "dst1",
                    "dst_folder_name": "Dst",
                },
                {
                    "job_id": "tr'paused",
                    "title": "TR Paused",
                    "status": "paused",
                    "percent": 40,
                    "completed_files": 2,
                    "total_files": 5,
                    "transferred_bytes": 40,
                    "total_bytes": 100,
                    "src_email": "a@example.com",
                    "dst_email": "b@example.com",
                    "dst_folder_id": "dst1",
                    "dst_folder_name": "Dst",
                },
                {
                    "job_id": "tr'err",
                    "title": "TR Err",
                    "status": "done",
                    "failed_files": 1,
                    "can_retry_failed": True,
                    "src_email": "a@example.com",
                    "dst_email": "b@example.com",
                    "dst_folder_id": "dst1",
                    "dst_folder_name": "Dst",
                },
            ],
        )
        # Expand upload queue panel so all transfer job cards are unobstructed in the viewport
        h.page.locator("#toggleExpandUploadBtn").click()
        tr_run = h.page.locator("#transferJobList .job-item").nth(0)
        tr_paused = h.page.locator("#transferJobList .job-item").nth(1)
        tr_err = h.page.locator("#transferJobList .job-item").nth(2)

        tr_run.locator(".btn-pause").click()
        tr_run.locator(".btn-cancel").click()
        tr_paused.locator(".btn-prioritize").nth(0).click()
        tr_paused.locator(".btn-prioritize").nth(1).click()
        tr_paused.locator(".btn-resume").click()
        tr_err.locator(".btn-resume").click()
        tr_run.locator(".job-item-head").click()
        tr_run.locator(".job-files-scroll button:has-text('Hiện thêm')").click()

        assert h.api_calls("transfer_pause")[0]["args"] == ["tr'run"]
        assert h.api_calls("transfer_cancel")[0]["args"] == ["tr'run"]
        assert h.api_calls("transfer_prioritize")[0]["args"] == ["tr'paused", False]
        assert h.api_calls("transfer_prioritize")[1]["args"] == ["tr'paused", True]
        assert h.api_calls("transfer_resume")[0]["args"] == ["tr'paused"]
        assert h.api_calls("transfer_retry_failed")[0]["args"] == ["tr'err"]
        assert h.page.evaluate("() => transferJobDrawerState[\"tr'run\"].limit") == 350

        # Collapse upload queue panel so explorer breadcrumbs are visible again
        h.page.locator("#toggleExpandUploadBtn").click()
        # Single-pane breadcrumbs
        h.page.evaluate(
            """() => {
                expStack = [{ id: "root", name: "My Drive" }, { id: "sub1", name: "Sub 1" }];
                renderBreadcrumbs();
            }"""
        )
        h.page.locator("#expBreadcrumbs .crumb-btn").nth(0).click()
        assert h.page.evaluate("() => expStack.length") == 1

        # Dual-pane breadcrumbs
        h.page.evaluate(
            """() => {
                applyExplorerLayout("dual", false);
                dualState.left.stack = [{ id: "root", name: "My Drive" }, { id: "d1", name: "Dual 1" }];
                renderDualBreadcrumbs("left");
            }"""
        )
        h.page.locator("#dualLeftCrumbs .crumb-btn").nth(0).click()
        assert h.page.evaluate("() => dualState.left.stack.length") == 1
        assert h.console_errors == []
        assert h.page_errors == []
