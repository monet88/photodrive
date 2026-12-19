"""Shared error classification and retry policy for Google API and requests HTTP errors."""

from __future__ import annotations

import http.client
import json
import logging
import math
import random
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, TypeVar

import requests

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ErrorClass(str, Enum):
    TRANSIENT = "transient"
    FATAL_QUOTA = "fatal_quota"
    FATAL_PERMISSION = "fatal_permission"
    FATAL_OTHER = "fatal_other"


_TRANSIENT_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
    http.client.HTTPException,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

_TRANSIENT_EXCEPTION_NAMES: set[str] = {
    "ConnectionError",
    "TimeoutError",
    "ReadTimeout",
    "ConnectTimeout",
    "Timeout",
    "ChunkedEncodingError",
    "SSLError",
    "RemoteDisconnected",
    "IncompleteRead",
    "ProtocolError",
}

_TRANSIENT_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
_TRANSIENT_403_REASONS = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "backendError",
    "internalError",
}
_QUOTA_403_REASONS = {
    "storageQuotaExceeded",
    "quotaExceeded",
    "dailyLimitExceeded",
}


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay: float = 0.5
    max_delay: float = 30.0
    max_retry_after: float = 60.0
    jitter: bool = True


@dataclass(frozen=True)
class RetryEvent:
    attempt: int
    error: BaseException
    error_class: ErrorClass
    status_code: int | None
    reason: str
    delay: float
    retry_after: float | None


def _get_header_ci(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    target = name.lower()
    items_fn = getattr(headers, "items", None)
    if callable(items_fn):
        raw_items = items_fn()
        if isinstance(raw_items, Iterable):
            for k, v in raw_items:
                if str(k).lower() == target and v is not None:
                    return str(v)
    get_fn = getattr(headers, "get", None)
    if callable(get_fn):
        for key in (name, target, name.title()):
            val = get_fn(key)
            if val is not None:
                return str(val)
    return None


def parse_retry_after(source: Any, now: float | None = None) -> float | None:
    """Parse Retry-After header (delta-seconds or HTTP-date) from headers, response, or error."""
    headers: Any = None
    if isinstance(source, Mapping):
        headers = source
    else:
        resp = getattr(source, "resp", None)
        if resp is not None:
            headers = resp
        else:
            response = getattr(source, "response", None)
            if response is not None:
                headers = getattr(response, "headers", None)
            elif getattr(source, "headers", None) is not None:
                headers = getattr(source, "headers", None)
            elif callable(getattr(source, "items", None)) or callable(getattr(source, "get", None)):
                headers = source

    raw = _get_header_ci(headers, "retry-after")
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        parsed = float(val)
        return max(0.0, parsed) if math.isfinite(parsed) else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(val)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref_now = time.time() if now is None else now
        return max(0.0, dt.timestamp() - ref_now)
    except Exception:
        return None


def _extract_reason_and_message(content: Any) -> tuple[str, str]:
    if not content:
        return "", ""
    if isinstance(content, (bytes, bytearray)):
        text = content.decode("utf-8", errors="replace")
    else:
        text = str(content)
    try:
        payload = json.loads(text)
    except Exception:
        return "", text[:200]
    if not isinstance(payload, dict):
        return "", text[:200]
    err_obj = payload.get("error")
    if isinstance(err_obj, dict):
        reason = str(err_obj.get("reason") or "")
        errors = err_obj.get("errors")
        if not reason and isinstance(errors, list) and errors and isinstance(errors[0], dict):
            reason = str(errors[0].get("reason") or "")
        message = str(err_obj.get("message") or "")
        return reason, message
    return str(payload.get("reason") or ""), str(payload.get("message") or "")


def parse_http_error(error: BaseException) -> tuple[int | None, str, str, float | None]:
    """Extract (status_code, reason, message, retry_after) from HttpError or requests.HTTPError."""
    resp = getattr(error, "resp", None)
    if resp is not None:
        raw_status = getattr(resp, "status", None)
        if raw_status is None and isinstance(resp, Mapping):
            raw_status = resp.get("status")
        try:
            status = int(raw_status) if raw_status is not None else None
        except (TypeError, ValueError):
            status = None
        reason, message = _extract_reason_and_message(getattr(error, "content", None))
        retry_after = parse_retry_after(resp)
        return status, reason, message or str(error), retry_after

    response = getattr(error, "response", None)
    if response is not None:
        raw_status = getattr(response, "status_code", None)
        try:
            status = int(raw_status) if raw_status is not None else None
        except (TypeError, ValueError):
            status = None
        try:
            raw_content = getattr(response, "content", None)
        except Exception:
            raw_content = None
        reason, message = _extract_reason_and_message(raw_content)
        retry_after = parse_retry_after(response)
        return status, reason, message or str(error), retry_after

    return None, "", str(error), None


def _classify_from_parsed(error: BaseException, status: int | None, reason: str) -> ErrorClass:
    if status is not None:
        if status in _TRANSIENT_HTTP_STATUSES:
            return ErrorClass.TRANSIENT
        if status == 403:
            if reason in _TRANSIENT_403_REASONS:
                return ErrorClass.TRANSIENT
            if reason in _QUOTA_403_REASONS:
                return ErrorClass.FATAL_QUOTA
            return ErrorClass.FATAL_PERMISSION
        if status == 401:
            # HTTP 401 is handled by caller via single token refresh outside generic retry.
            return ErrorClass.FATAL_PERMISSION
        return ErrorClass.FATAL_OTHER

    if isinstance(error, _TRANSIENT_EXCEPTION_TYPES) or type(error).__name__ in _TRANSIENT_EXCEPTION_NAMES:
        return ErrorClass.TRANSIENT

    return ErrorClass.FATAL_OTHER


def classify_error(error: BaseException) -> ErrorClass:
    """Classify Google API, requests, and network exceptions into retryable vs fatal classes."""
    status, reason, _msg, _ra = parse_http_error(error)
    return _classify_from_parsed(error, status, reason)


def full_jitter_delay(attempt: int, base_delay: float = 0.5, max_delay: float = 30.0) -> float:
    """Compute AWS-style full-jitter exponential backoff delay for 1-based retry attempt."""
    cap = min(max_delay, base_delay * (2 ** max(0, attempt - 1)))
    return random.uniform(0.0, max(0.0, cap))


def execute_with_retry(
    fn: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    on_event: Callable[[RetryEvent], None] | None = None,
    stop_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> T:
    """Execute ``fn`` with exponential backoff + jitter for TRANSIENT errors."""
    pol = policy or RetryPolicy()
    max_attempts = max(1, pol.max_attempts)

    for attempt in range(1, max_attempts + 1):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Operation cancelled")
        try:
            return fn()
        except BaseException as exc:
            status_code, reason, _msg, retry_after = parse_http_error(exc)
            err_class = _classify_from_parsed(exc, status_code, reason)
            if err_class != ErrorClass.TRANSIENT or attempt >= max_attempts:
                raise

            if pol.jitter:
                backoff_delay = full_jitter_delay(attempt, pol.base_delay, pol.max_delay)
            else:
                backoff_delay = min(pol.max_delay, pol.base_delay * (2 ** max(0, attempt - 1)))

            if retry_after is not None:
                capped_ra = min(retry_after, max(0.0, pol.max_retry_after))
                delay = max(capped_ra, backoff_delay)
            else:
                delay = backoff_delay

            event = RetryEvent(
                attempt=attempt,
                error=exc,
                error_class=err_class,
                status_code=status_code,
                reason=reason,
                delay=delay,
                retry_after=retry_after,
            )
            if on_event is not None:
                try:
                    on_event(event)
                except Exception as cb_exc:
                    logger.debug("retry on_event callback failed: %s", cb_exc)

            if sleep_fn is not None:
                sleep_fn(delay)
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("Operation cancelled") from None
            elif stop_event is not None:
                if stop_event.wait(timeout=delay):
                    raise InterruptedError("Operation cancelled") from None
            else:
                time.sleep(delay)

    raise AssertionError("unreachable")
