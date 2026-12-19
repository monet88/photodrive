"""Unauthenticated public Google Drive folder & file resolver (fallback when OAuth/API key is not set)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from core.config import FOLDER_MIME, sanitize_filename
from core.drive_parser import is_valid_drive_id

_MAX_HTML_BYTES = 4 * 1024 * 1024
_MAX_REDIRECTS = 5
_TRUSTED_GOOGLE_DOMAINS = ("google.com", "googleusercontent.com")


def _validate_public_id(item_id: str) -> str:
    if not is_valid_drive_id(item_id):
        raise ValueError(f"Invalid Google Drive ID: {item_id!r}")
    return item_id


def _is_trusted_google_https_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        return False
    if parsed.port is not None and parsed.port != 443:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in _TRUSTED_GOOGLE_DOMAINS)


def _read_capped_html(resp: requests.Response, max_bytes: int = _MAX_HTML_BYTES) -> str:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"HTML response exceeded {max_bytes} bytes limit")
        chunks.append(chunk)
    return b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")


def _get_trusted_google(
    session: requests.Session,
    url: str,
    *,
    timeout: int,
    stream: bool = False,
    params: Mapping[str, str] | None = None,
    max_redirects: int = _MAX_REDIRECTS,
) -> requests.Response:
    current_url = url
    current_params = params
    for _ in range(max_redirects + 1):
        if not _is_trusted_google_https_url(current_url):
            raise ValueError(f"Refusing untrusted URL: {current_url}")
        req_kwargs: dict[str, Any] = {
            "headers": _HEADERS,
            "stream": stream,
            "timeout": timeout,
            "allow_redirects": False,
        }
        if current_params is not None:
            req_kwargs["params"] = current_params
        resp = session.get(current_url, **req_kwargs)
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = next((v for k, v in resp.headers.items() if k.lower() == "location"), "")
            resp.close()
            if not location:
                raise ValueError(f"Redirect response ({resp.status_code}) missing Location header")
            next_url = urljoin(current_url, location)
            if not _is_trusted_google_https_url(next_url):
                raise ValueError(f"Refusing untrusted redirect URL: {next_url}")
            current_url = next_url
            current_params = None
            continue
        return resp
    raise ValueError("Too many redirects while fetching public Google Drive resource")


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
    _validate_public_id(item_id)
    with (nullcontext(session) if session is not None else requests.Session()) as sess:
        url = f"https://drive.google.com/drive/folders/{item_id}"
        resp = _get_trusted_google(sess, url, timeout=20, stream=True)
        try:
            if resp.status_code == 200 and "/folders/" in resp.url:
                html = _read_capped_html(resp)
                soup = BeautifulSoup(html, "html.parser")
                title = soup.title.string.strip() if soup.title and soup.title.string else f"Drive_Folder_{item_id[:8]}"
                title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"Drive_Folder_{item_id[:8]}"
                return FOLDER_MIME, title
        finally:
            resp.close()

        # Try file view page
        file_url = f"https://drive.google.com/file/d/{item_id}/view"
        f_resp = _get_trusted_google(sess, file_url, timeout=20, stream=True)
        try:
            f_resp.raise_for_status()
            f_html = _read_capped_html(f_resp)
        finally:
            f_resp.close()
        soup = BeautifulSoup(f_html, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else f"file_{item_id[:8]}"
        title = re.sub(r"\s*-\s*Google Drive\s*$", "", title).strip() or f"file_{item_id[:8]}"
        return "application/octet-stream", title


def list_public_folder(folder_id: str, session: requests.Session | None = None) -> list[PublicEntry]:
    """List items in a public Google Drive folder using embeddedfolderview."""
    _validate_public_id(folder_id)
    with (nullcontext(session) if session is not None else requests.Session()) as sess:
        url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
        resp = _get_trusted_google(sess, url, timeout=25, stream=True)
        try:
            resp.raise_for_status()
            html = _read_capped_html(resp)
        finally:
            resp.close()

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
            m = re.search(r"/folders/([A-Za-z0-9_-]+)", href) or re.search(
                r"/file/d/([A-Za-z0-9_-]+)", href
            )
            if m:
                entry_id = m.group(1)

        if not is_valid_drive_id(entry_id) or entry_id in seen_ids:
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
    _validate_public_id(file_id)
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    resp = _get_trusted_google(session, url, timeout=timeout, stream=True)
    content_type = resp.headers.get("Content-Type", "").lower()

    if "text/html" in content_type and not any(
        k.lower() == "content-disposition" for k in resp.headers
    ):
        try:
            html = _read_capped_html(resp)
        finally:
            resp.close()
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="download-form")
        form_action = _attr_str(form, "action") if form else ""
        if form and form_action:
            action = urljoin(resp.url or url, form_action)
            if not _is_trusted_google_https_url(action):
                raise ValueError(f"Refusing untrusted download form action: {action}")
            params: dict[str, str] = {}
            for inp in form.find_all("input"):
                name = _attr_str(inp, "name")
                if name:
                    params[name] = _attr_str(inp, "value")
            return _get_trusted_google(
                session, action, params=params, timeout=timeout, stream=True
            )
        # Fallback to uc?export=download
        fallback_url = f"https://drive.google.com/uc?export=download&confirm=t&id={file_id}"
        return _get_trusted_google(session, fallback_url, timeout=timeout, stream=True)

    return resp


def extract_filename_from_headers(headers: Mapping[str, str], default_name: str) -> str:
    """Extract and sanitize filename from Content-Disposition if available."""
    cd = next((v for k, v in headers.items() if k.lower() == "content-disposition"), "")
    if not cd:
        return default_name
    msg = Message()
    msg["Content-Disposition"] = re.sub(r"[\r\n]+", " ", cd)
    raw = ""
    # Prefer RFC 5987 filename* when parsed as a real parameter (not embedded inside quotes).
    for key, value in msg.get_params(header="content-disposition", unquote=True) or []:
        if key.lower() == "filename" and isinstance(value, tuple):
            raw = collapse_rfc2231_value(value).strip().strip('"')
            break
    if not raw:
        val = msg.get_filename()
        if isinstance(val, str):
            raw = val.strip()
    if not raw:
        return default_name
    # Strip both POSIX and Windows path components across platforms.
    leaf = re.split(r"[/\\]", raw)[-1].strip()
    if not leaf or leaf in {".", ".."}:
        return default_name
    return sanitize_filename(leaf, fallback=default_name)
