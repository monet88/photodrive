"""pywebview 5.x/6.x compatibility helpers and AppBridge gallery mixin."""

from __future__ import annotations

from typing import Any

import webview

_DIALOG_ATTRS: dict[str, tuple[str, str]] = {
    "open": ("OPEN", "OPEN_DIALOG"),
    "folder": ("FOLDER", "FOLDER_DIALOG"),
    "save": ("SAVE", "SAVE_DIALOG"),
}


def resolve_file_dialog_type(kind: str) -> Any:
    """Resolve pywebview FileDialog enum (6.x+) with 5.x constant fallback."""
    key = (kind or "").strip().lower()
    if key not in _DIALOG_ATTRS:
        raise ValueError(f"Unsupported file dialog kind: {kind!r}")
    enum_attr, legacy_attr = _DIALOG_ATTRS[key]
    file_dialog_enum = getattr(webview, "FileDialog", None)
    if file_dialog_enum is not None and hasattr(file_dialog_enum, enum_attr):
        return getattr(file_dialog_enum, enum_attr)
    return getattr(webview, legacy_attr)


def normalize_dialog_result(result: Any) -> list[str]:
    """Normalize pywebview dialog returns (str | tuple | list | None) into list[str]."""
    if not result:
        return []
    if isinstance(result, str):
        return [result]
    if isinstance(result, (list, tuple)):
        return [str(p) for p in result if p]
    return [str(result)]


def open_file_dialog(window: Any, kind: str, **kwargs: Any) -> list[str]:
    """Open a pywebview native file/folder/save dialog across 5.x and 6.x APIs."""
    if not window:
        return []
    dialog_type = resolve_file_dialog_type(kind)
    result = window.create_file_dialog(dialog_type, **kwargs)
    return normalize_dialog_result(result)


def open_single_file_dialog(window: Any, kind: str, **kwargs: Any) -> str:
    """Open a pywebview dialog and return the first selected path or empty string."""
    paths = open_file_dialog(window, kind, **kwargs)
    return paths[0] if paths else ""


class GalleryBridgeMixin:
    """Mixin composing PhotoDrive gallery_* bridge methods into AppBridge."""

    def gallery_proxy_info(self) -> dict[str, Any]:
        """Return loopback Pixel Cache base URL, port, and session token."""
        return self._pixel_cache.proxy_info()

    def gallery_thumb_status(self, file_id: str, account_email: str = "") -> dict[str, Any]:
        """Return cached/last-observed thumbnail status for a Drive file."""
        return {
            "ok": True,
            "file_id": file_id,
            "status": self._pixel_cache.get_thumb_status(file_id, account_email=account_email),
        }

    def gallery_pixel_cache_stats(self) -> dict[str, Any]:
        """Return partitioned Pixel Cache disk usage and limit."""
        return {"ok": True, **self._pixel_cache.store.stats()}

    def gallery_clear_pixel_cache(self) -> dict[str, Any]:
        """Clear all cached thumbnails and Lightbox previews from disk."""
        return {"ok": True, **self._pixel_cache.store.clear()}

    def gallery_cancel_pending(self) -> dict[str, Any]:
        """Cancel queued/waiting Pixel Cache upstream fetches."""
        self._pixel_cache.cancel_pending()
        return {"ok": True}
