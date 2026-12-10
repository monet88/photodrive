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


_FOLDER_PATTERNS = [
    re.compile(r"/drive/(?:u/\d+/)?folders/([a-zA-Z0-9_-]{10,})"),
    re.compile(r"/folderview\?.*?\bid=([a-zA-Z0-9_-]{10,})"),
]

_FILE_PATTERNS = [
    re.compile(r"/file/d/([a-zA-Z0-9_-]{10,})"),
    re.compile(r"/(?:document|spreadsheets|presentation|drawings)/d/([a-zA-Z0-9_-]{10,})"),
]

_RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{15,80}$")


def parse_single_link(raw: str) -> DriveTarget | None:
    """Extract a Drive item ID and type hint from a single URL or ID string."""
    text = raw.strip().strip("<>\"'")
    if not text:
        return None

    if _RAW_ID_RE.match(text):
        return DriveTarget(item_id=text, kind_hint="unknown", original_url=text)

    if not text.startswith(("http://", "https://")):
        if "drive.google.com" in text or "docs.google.com" in text:
            text = "https://" + text
        else:
            return None

    for pattern in _FOLDER_PATTERNS:
        m = pattern.search(text)
        if m:
            return DriveTarget(item_id=m.group(1), kind_hint="folder", original_url=text)

    for pattern in _FILE_PATTERNS:
        m = pattern.search(text)
        if m:
            return DriveTarget(item_id=m.group(1), kind_hint="file", original_url=text)

    parsed = urlparse(text)
    qs = parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        item_id = qs["id"][0].strip()
        if _RAW_ID_RE.match(item_id):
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
