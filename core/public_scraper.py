"""Unauthenticated public Google Drive folder & file resolver (fallback when OAuth/API key is not set)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urljoin

import requests
from bs4 import BeautifulSoup

from core.config import FOLDER_MIME


def _attr_str(tag: Any, attr: str) -> str:
    val = tag.get(attr)
    if isinstance(val, list):
        return str(val[0]) if val else ""
    return str(val) if val is not None else ""

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}


@dataclass(frozen=True)
class PublicEntry:
    item_id: str
    name: str
    mime_type: str
    size: int = 0


def probe_public_item(item_id: str, session: requests.Session | None = None) -> tuple[str, str]:
    """Detect whether a public Drive ID is a folder or file and get its title."""
    with (nullcontext(session) if session is not None else requests.Session()) as sess:
        url = f"https://drive.google.com/drive/folders/{item_id}"
        resp = sess.get(url, headers=_HEADERS, timeout=20, allow_redirects=True)
        if resp.status_code == 200 and "/folders/" in resp.url:
            soup = BeautifulSoup(resp.text, "html.parser")
            title = soup.title.string.strip() if soup.title and soup.title.string else f"Drive_Folder_{item_id[:8]}"
            title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"Drive_Folder_{item_id[:8]}"
            return FOLDER_MIME, title

        # Try file view page
        file_url = f"https://drive.google.com/file/d/{item_id}/view"
        f_resp = sess.get(file_url, headers=_HEADERS, timeout=20, allow_redirects=True)
        f_resp.raise_for_status()
        soup = BeautifulSoup(f_resp.text, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else f"file_{item_id[:8]}"
        title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"file_{item_id[:8]}"
        return "application/octet-stream", title


def list_public_folder(folder_id: str, session: requests.Session | None = None) -> list[PublicEntry]:
    """List items in a public Google Drive folder using embeddedfolderview."""
    with (nullcontext(session) if session is not None else requests.Session()) as sess:
        url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
        resp = sess.get(url, headers=_HEADERS, timeout=25)
        resp.raise_for_status()
        html = resp.text

    soup = BeautifulSoup(html, "html.parser")
    entries: list[PublicEntry] = []
    seen_ids: set[str] = set()

    for row in soup.select(".flip-entry"):
        entry_id = _attr_str(row, "id").removeprefix("entry-")
        link = row.select_one("a")
        href = _attr_str(link, "href") if link else ""
        title_el = row.select_one(".flip-entry-title")
        name = title_el.get_text(strip=True) if title_el else ""

        if not entry_id and href:
            m = re.search(r"/folders/([a-zA-Z0-9_-]{10,})", href) or re.search(
                r"/file/d/([a-zA-Z0-9_-]{10,})", href
            )
            if m:
                entry_id = m.group(1)

        if not entry_id or entry_id in seen_ids:
            continue
        seen_ids.add(entry_id)

        raw_classes = row.get("class")
        classes = raw_classes if isinstance(raw_classes, list) else ([str(raw_classes)] if raw_classes else [])
        is_folder = "/folders/" in href or "folder" in classes
        icon_img = row.select_one("img")
        if icon_img and "folder" in _attr_str(icon_img, "src").lower():
            is_folder = True

        entries.append(
            PublicEntry(
                item_id=entry_id,
                name=name or entry_id,
                mime_type=FOLDER_MIME if is_folder else "application/octet-stream",
            )
        )

    return entries


def resolve_public_download_response(
    file_id: str, session: requests.Session, timeout: int = 30
) -> requests.Response:
    """Open a streaming response for a public Drive file, bypassing large-file virus scan warning."""
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    resp = session.get(url, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True)
    content_type = resp.headers.get("Content-Type", "").lower()

    if "text/html" in content_type and not any(
        k.lower() == "content-disposition" for k in resp.headers
    ):
        try:
            html = resp.text
        finally:
            resp.close()
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="download-form")
        form_action = _attr_str(form, "action") if form else ""
        if form and form_action:
            action = urljoin(url, form_action)
            params: dict[str, str] = {}
            for inp in form.find_all("input"):
                name = _attr_str(inp, "name")
                if name:
                    params[name] = _attr_str(inp, "value")
            return session.get(
                action, params=params, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True
            )
        # Fallback to uc?export=download
        fallback_url = f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"
        return session.get(fallback_url, headers=_HEADERS, stream=True, timeout=timeout, allow_redirects=True)

    return resp


def extract_filename_from_headers(headers: Mapping[str, str], default_name: str) -> str:
    """Extract filename from Content-Disposition if available."""
    cd = next((v for k, v in headers.items() if k.lower() == "content-disposition"), "")
    if not cd:
        return default_name
    raw = ""
    m_utf8 = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m_utf8:
        raw = unquote(m_utf8.group(1)).strip().strip('"')
    else:
        m_plain = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
        if m_plain:
            raw = m_plain.group(1).strip()
    if not raw:
        return default_name
    # Strip both POSIX and Windows path components across platforms.
    leaf = re.split(r"[/\\]", raw)[-1].strip()
    if not leaf or leaf in {".", ".."}:
        return default_name
    return leaf
