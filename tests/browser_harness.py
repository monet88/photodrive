"""Reusable headless Chromium Playwright harness for PhotoDrive Seam 3 tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from playwright.sync_api import Page

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_URL = (REPO_ROOT / "ui" / "index.html").as_uri()


def default_initial_state() -> dict[str, Any]:
    """Return a minimal valid AppBridge.get_initial_state() payload."""
    return {
        "app_name": "DriveFlow",
        "version": "1.0.0",
        "settings": {
            "download_dir": "C:/Downloads",
            "recent_dirs": ["C:/Downloads"],
            "speed_mode": "auto",
            "custom_workers": 6,
            "upload_workers": 4,
            "upload_conflict_mode": "ask",
            "api_key": "",
            "duplicate_mode": "rename",
            "export_google_docs": True,
            "verify_md5": True,
            "max_speed_mbps": 0,
            "reserve_bandwidth_pct": 20,
            "clipboard_watch": False,
            "notify_on_done": True,
            "minimize_to_tray": True,
            "auto_start_minimized": True,
            "auto_resume_on_startup": True,
            "auto_shutdown_mode": "off",
            "active_tab": "explorer",
            "exp_view_mode": "md",
            "exp_sort_by": "name",
            "exp_sort_dir": "asc",
            "logs_expanded": False,
            "upload_panel_height": 210,
            "exp_last_stack": [{"id": "root", "name": "My Drive"}],
            "exp_last_account": "photodrive@example.com",
            "gallery_mode": False,
            "gallery_thumb_size": 200,
            "gallery_fit_mode": "contain",
            "gallery_media_filter": "all",
            "lb_slideshow_sec": 3,
            "pixel_cache_max_mb": 150,
            "edit_cache_dir": "",
            "local_editor_path": "",
            "local_editor_mode": "default",
            "auto_copy_share_link": True,
            "hide_legacy_cross_copy_controls": True,
            "drivelink_exe_path": "",
        },
        "auth": {
            "connected": True,
            "email": "photodrive@example.com",
            "accounts": [{"email": "photodrive@example.com", "active": True}],
        },
        "jobs": [],
        "upload_jobs": [],
        "transfer_jobs": [],
        "logs": [],
        "login_guide_url": "",
    }


class PhotoDriveBrowserHarness:
    """Boots real ui/index.html over file:// with a stubbed window.pywebview.api."""

    def __init__(
        self,
        *,
        initial_state: Optional[dict[str, Any]] = None,
        api_responses: Optional[dict[str, Any]] = None,
        platform_override: str = "Win32",
        viewport: Optional[dict[str, int]] = None,
        extra_init_script: str = "",
    ) -> None:
        self.initial_state = initial_state or default_initial_state()
        self.api_responses = api_responses or {}
        self.platform_override = platform_override
        self.viewport = viewport or {"width": 1160, "height": 800}
        self.extra_init_script = extra_init_script
        self._pw_cm = None
        self._pw = None
        self._browser = None
        self._context = None
        self.page: Optional[Page] = None
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []

    def __enter__(self) -> "PhotoDriveBrowserHarness":
        from playwright.sync_api import sync_playwright

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        self._browser = self._pw.chromium.launch(headless=True)
        if self.platform_override.lower().startswith("mac"):
            ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        else:
            ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        self._context = self._browser.new_context(viewport=self.viewport, user_agent=ua)
        self.page = self._context.new_page()
        self.page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        self.page.on(
            "console",
            lambda msg: self.console_errors.append(msg.text) if msg.type == "error" else None,
        )

        init_script = self._build_init_script()
        self.page.add_init_script(init_script)
        self.page.goto(INDEX_URL, wait_until="load")
        self.page.wait_for_function("() => Boolean(window.PhotoDriveGallery?.getContext?.())")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._context is not None:
            self._context.close()
        if self._browser is not None:
            self._browser.close()
        if self._pw_cm is not None:
            self._pw_cm.__exit__(exc_type, exc, tb)

    def _build_init_script(self) -> str:
        state_json = json.dumps(self.initial_state)
        resp_json = json.dumps(self.api_responses)
        plat_json = json.dumps(self.platform_override)
        return f"""
(() => {{
  const __platform = {plat_json};
  Object.defineProperty(navigator, "platform", {{
    get: () => __platform,
    configurable: true,
  }});

  const __initialState = {state_json};
  const __responses = Object.assign({{
    get_initial_state: __initialState,
    read_clipboard: "",
    explorer_quota: {{ ok: true, limit: 1099511627776, usage: 1073741824 }},
    explorer_list: {{ ok: true, data: {{ folder_id: "root", folder_name: "My Drive", parents: [], is_trash: false, items: [] }} }},
    explorer_list_subfolders: {{ ok: true, folders: [] }},
    save_ui_state: {{ ok: true }},
    save_user_settings: {{ ok: true }},
    cleaner_ensure_initial_scan: {{ ok: true }},
  }}, {resp_json});

  window.__apiCalls = [];
  window.__hookOrder = [];

  const apiProxy = new Proxy({{}}, {{
    get(_target, prop) {{
      const name = String(prop);
      return async (...args) => {{
        window.__apiCalls.push({{ method: name, args }});
        if (Object.prototype.hasOwnProperty.call(__responses, name)) {{
          const val = __responses[name];
          // api_responses values must be JSON-serializable.
          return JSON.parse(JSON.stringify(val));
        }}
        return {{ ok: true }};
      }};
    }},
  }});

  window.pywebview = {{ api: apiProxy }};
}})();
{self.extra_init_script}
"""

    def api_calls(self, method: Optional[str] = None) -> list[dict[str, Any]]:
        assert self.page is not None
        calls = self.page.evaluate("() => window.__apiCalls || []")
        if method is None:
            return calls
        return [c for c in calls if c.get("method") == method]

    def emit_backend_event(self, event_type: str, payload: Any) -> None:
        assert self.page is not None
        self.page.evaluate(
            "([t, p]) => window.onBackendEvent(t, p)",
            [event_type, payload],
        )

    def set_viewport(self, width: int, height: int) -> None:
        assert self.page is not None
        self.page.set_viewport_size({"width": width, "height": height})

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        assert self.page is not None
        if arg is None:
            return self.page.evaluate(expression)
        return self.page.evaluate(expression, arg)
