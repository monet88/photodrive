"""Offline unit tests for core.public_scraper."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any
from unittest.mock import patch

import pytest
import requests

from core.config import FOLDER_MIME
from core.public_scraper import (
    PublicEntry,
    extract_filename_from_headers,
    list_public_folder,
    probe_public_item,
    resolve_public_download_response,
)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        url: str = "",
        text: str = "",
        headers: dict[str, str] | None = None,
        text_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.url = url
        self._text = text
        self._text_error = text_error
        self.headers = headers or {}
        self.closed = False

    @property
    def text(self) -> str:
        if self._text_error is not None:
            raise self._text_error
        return self._text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        return self._responses.pop(0)

    def close(self) -> None:
        self.closed = True


def test_public_entry_is_frozen() -> None:
    entry = PublicEntry(item_id="abc123", name="photo.jpg", mime_type="image/jpeg")
    with pytest.raises(FrozenInstanceError):
        entry.name = "mutated.jpg"  # type: ignore[misc]


def test_probe_public_item_detects_folder_and_keeps_caller_session_open() -> None:
    sess = _FakeSession(
        [
            _FakeResponse(
                status_code=200,
                url="https://drive.google.com/drive/folders/folder12345",
                text="<html><head><title>Wedding Album - Google Drive</title></head></html>",
            )
        ]
    )
    mime, title = probe_public_item("folder12345", session=sess)  # type: ignore[arg-type]
    assert (mime, title) == (FOLDER_MIME, "Wedding Album")
    assert sess.closed is False


def test_probe_public_item_closes_owned_session_and_raises_on_file_http_error() -> None:
    owned = _FakeSession(
        [
            _FakeResponse(status_code=404, url="https://drive.google.com/drive/folders/badid12345"),
            _FakeResponse(
                status_code=404,
                url="https://drive.google.com/file/d/badid12345/view",
                text="<title>Error 404 (Not Found)!!1</title>",
            ),
        ]
    )
    with patch("core.public_scraper.requests.Session", return_value=owned):
        with pytest.raises(requests.HTTPError, match="404"):
            probe_public_item("badid12345")
    assert owned.closed is True


def test_list_public_folder_parses_dedupes_and_closes_owned_session() -> None:
    html = """
    <div class="flip-entry" id="entry-sub1234567890">
      <a href="https://drive.google.com/drive/folders/sub1234567890"></a>
      <div class="flip-entry-title">Subfolder</div>
    </div>
    <div class="flip-entry" id="entry-file1234567890">
      <a href="https://drive.google.com/file/d/file1234567890/view"></a>
      <div class="flip-entry-title">IMG_001.JPG</div>
    </div>
    <div class="flip-entry" id="entry-file1234567890">
      <a href="https://drive.google.com/file/d/file1234567890/view"></a>
      <div class="flip-entry-title">Duplicate Ignored</div>
    </div>
    """
    owned = _FakeSession([_FakeResponse(status_code=200, text=html)])
    with patch("core.public_scraper.requests.Session", return_value=owned):
        entries = list_public_folder("root1234567890")
    assert owned.closed is True
    assert entries == [
        PublicEntry(item_id="sub1234567890", name="Subfolder", mime_type=FOLDER_MIME),
        PublicEntry(item_id="file1234567890", name="IMG_001.JPG", mime_type="application/octet-stream"),
    ]


def test_resolve_public_download_closes_response_when_html_read_fails() -> None:
    broken = _FakeResponse(
        status_code=200,
        headers={"Content-Type": "text/html; charset=utf-8"},
        text_error=requests.exceptions.ChunkedEncodingError("truncated"),
    )
    sess = _FakeSession([broken])
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        resolve_public_download_response("file123", sess)  # type: ignore[arg-type]
    assert broken.closed is True


def test_resolve_public_download_submits_virus_scan_form() -> None:
    interstitial = _FakeResponse(
        status_code=200,
        headers={"Content-Type": "text/html"},
        text=(
            '<form id="download-form" action="/download">'
            '<input name="id" value="file123">'
            '<input name="confirm" value="abc">'
            "</form>"
        ),
    )
    final_resp = _FakeResponse(status_code=200, headers={"Content-Type": "application/octet-stream"})
    sess = _FakeSession([interstitial, final_resp])

    got = resolve_public_download_response("file123", sess, timeout=15)  # type: ignore[arg-type]
    assert got is final_resp
    assert interstitial.closed is True
    assert sess.calls[1][0] == "https://drive.usercontent.google.com/download"
    assert sess.calls[1][1]["params"] == {"id": "file123", "confirm": "abc"}
    assert sess.calls[1][1]["timeout"] == 15


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Content-Disposition": 'attachment; filename="photo.jpg"'}, "photo.jpg"),
        ({"Content-disposition": "attachment; filename=plain.png"}, "plain.png"),
        ({"content-disposition": "attachment; filename*=UTF-8''%E1%BA%A3nh%20c%C6%B0%E1%BB%9Bi.jpg"}, "ảnh cưới.jpg"),
        ({"Content-Disposition": 'attachment; filename="../../evil.exe"'}, "evil.exe"),
        ({"Content-Disposition": r'attachment; filename="..\\..\\evil.exe"'}, "evil.exe"),
        ({"Content-Disposition": "attachment; filename*=UTF-8''..%2F..%2Fsecret.png"}, "secret.png"),
        ({"Content-Disposition": 'attachment; filename=""'}, "fallback.bin"),
        ({"Content-Disposition": 'attachment; filename=".."'}, "fallback.bin"),
        ({}, "fallback.bin"),
    ],
)
def test_extract_filename_from_headers(headers: dict[str, str], expected: str) -> None:
    assert extract_filename_from_headers(headers, "fallback.bin") == expected
