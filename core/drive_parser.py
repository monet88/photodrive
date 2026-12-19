"""Parse Google Drive / Docs / Sheets / Slides URLs and raw IDs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse


@dataclass(frozen=True)
class DriveTarget:
    item_id: str
    kind_hint: str  # "folder" | "file" | "unknown"
    original_url: str


_ALLOWED_DRIVE_HOSTS = frozenset({"drive.google.com", "docs.google.com"})

_FOLDER_PATTERNS = [
    re.compile(r"/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)"),
]

_FILE_PATTERNS = [
    re.compile(r"/file/d/([A-Za-z0-9_-]+)"),
    re.compile(r"/(?:document|spreadsheets|presentation|drawings)/d/([A-Za-z0-9_-]+)"),
]

_DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,80}")
_RAW_ID_RE = re.compile(r"[A-Za-z0-9_-]{15,80}")
_RESOURCE_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def is_valid_drive_id(value: str, *, allow_root: bool = False) -> bool:
    """Return True if value is a valid Google Drive item ID (optionally 'root')."""
    if not isinstance(value, str):
        return False
    if allow_root and value == "root":
        return True
    return _DRIVE_ID_RE.fullmatch(value) is not None


def is_valid_resource_key(value: str) -> bool:
    """Return True if value is a safe Google Drive resourceKey (no delimiters/controls)."""
    if not isinstance(value, str):
        return False
    return _RESOURCE_KEY_RE.fullmatch(value) is not None


def parse_single_link(raw: str) -> DriveTarget | None:
    """Extract a Drive item ID and type hint from a single URL or ID string."""
    text = raw.strip().strip("<>\"'")
    if not text:
        return None

    if _RAW_ID_RE.fullmatch(text):
        return DriveTarget(item_id=text, kind_hint="unknown", original_url=text)

    if not _SCHEME_RE.match(text):
        if "://" not in text and text.lower().startswith(("drive.google.com", "docs.google.com")):
            text = "https://" + text
        else:
            return None

    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if (parsed.hostname or "").lower() not in _ALLOWED_DRIVE_HOSTS:
        return None

    for pattern in _FOLDER_PATTERNS:
        m = pattern.search(parsed.path)
        if m:
            item_id = m.group(1)
            return DriveTarget(item_id=item_id, kind_hint="folder", original_url=text) if is_valid_drive_id(item_id) else None

    qs = parse_qs(parsed.query)
    if "/folderview" in parsed.path and "id" in qs and qs["id"]:
        item_id = qs["id"][0].strip()
        return DriveTarget(item_id=item_id, kind_hint="folder", original_url=text) if is_valid_drive_id(item_id) else None

    for pattern in _FILE_PATTERNS:
        m = pattern.search(parsed.path)
        if m:
            item_id = m.group(1)
            return DriveTarget(item_id=item_id, kind_hint="file", original_url=text) if is_valid_drive_id(item_id) else None

    if "id" in qs and qs["id"]:
        item_id = qs["id"][0].strip()
        if is_valid_drive_id(item_id):
            return DriveTarget(item_id=item_id, kind_hint="unknown", original_url=text)

    return None


def parse_links(text: str) -> list[DriveTarget]:
    """Parse one or multiple Google Drive links separated by whitespace, commas, or newlines."""
    tokens = re.split(r"[\s,;]+", text.strip())
    results: list[DriveTarget] = []
    seen: set[str] = set()
    for token in tokens:
        if not token:
            continue
        target = parse_single_link(token)
        if target and target.item_id not in seen:
            seen.add(target.item_id)
            results.append(target)
    return results
