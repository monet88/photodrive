"""Zero-dependency AIMD rate pacer with Retry-After cooldown and cancellation support."""

from __future__ import annotations

import threading
import time
from typing import Protocol


class Pacer(Protocol):
    """Protocol for rate pacers."""

    @property
    def rate(self) -> float: ...

    def acquire(self, tokens: float = 1.0, stop_event: threading.Event | None = None) -> bool: ...

    def record_success(self) -> float: ...

    def record_throttle(self, retry_after: float | None = None) -> float: ...


def _interruptible_sleep(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep up to ``seconds``; return False if ``stop_event`` is set."""
    if seconds <= 0:
        return not (stop_event is not None and stop_event.is_set())
    if stop_event is None:
        time.sleep(seconds)
        return True
    if stop_event.is_set():
        return False
    return not stop_event.wait(timeout=seconds)


class TokenBucket:
    """Thread-safe token bucket rate limiter with cancellation support."""

    def __init__(self, rate: float, capacity: float | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self._rate = float(rate)
        self._has_custom_capacity = capacity is not None
        self._capacity = float(capacity) if capacity is not None else max(1.0, float(rate))
        self._tokens = self._capacity
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    @property
    def rate(self) -> float:
        with self._lock:
            return self._rate

    def set_rate(self, rate: float) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        with self._lock:
            self._refill_locked(time.monotonic())
            self._rate = float(rate)
            if not self._has_custom_capacity:
                self._capacity = max(1.0, self._rate)
                if self._tokens > self._capacity:
                    self._tokens = self._capacity

    def drain(self, refill_from: float | None = None) -> None:
        """Drop accumulated tokens and prevent refill until ``refill_from``."""
        with self._lock:
            self._tokens = 0.0
            target = time.monotonic() if refill_from is None else refill_from
            self._last_refill = max(self._last_refill, target)

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last_refill = now

    def acquire(self, tokens: float = 1.0, stop_event: threading.Event | None = None) -> bool:
        """Wait for ``tokens`` to become available, or return False on cancellation."""
        needed = max(0.0, float(tokens))
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            with self._lock:
                if needed > self._capacity:
                    raise ValueError(f"Requested {needed} tokens exceeds bucket capacity {self._capacity}")
                now = time.monotonic()
                self._refill_locked(now)
                if self._tokens >= needed:
                    self._tokens -= needed
                    return True
                deficit = needed - self._tokens
                wait_sec = deficit / self._rate
                if self._last_refill > now:
                    wait_sec += self._last_refill - now
            if not _interruptible_sleep(wait_sec, stop_event):
                return False


class AdaptivePacer:
    """AIMD rate pacer with global Retry-After cooldown across all worker threads."""

    def __init__(
        self,
        max_rate: float = 16.0,
        min_rate: float = 2.0,
        initial_rate: float | None = None,
        backoff: float = 0.5,
        recover_step: float = 1.0,
        recover_after: int = 25,
        max_cooldown: float = 60.0,
    ) -> None:
        if min_rate <= 0 or max_rate < min_rate:
            raise ValueError("Require 0 < min_rate <= max_rate")
        if not (0.0 < backoff < 1.0):
            raise ValueError("backoff must be in (0, 1)")
        self.max_rate = float(max_rate)
        self.min_rate = float(min_rate)
        self.backoff = float(backoff)
        self.recover_step = float(recover_step)
        self.recover_after = max(1, int(recover_after))
        self.max_cooldown = max(0.0, float(max_cooldown))

        start_rate = float(initial_rate) if initial_rate is not None else self.max_rate
        start_rate = max(self.min_rate, min(self.max_rate, start_rate))
        self._current_rate = start_rate
        self._bucket = TokenBucket(rate=start_rate)
        self._state_lock = threading.Lock()
        self._success_streak = 0
        self._cooldown_until = 0.0

    @property
    def rate(self) -> float:
        with self._state_lock:
            return self._current_rate

    def acquire(self, tokens: float = 1.0, stop_event: threading.Event | None = None) -> bool:
        """Honor any active global cooldown and acquire a token, aborting on stop_event."""
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            with self._state_lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining > 0:
                if not _interruptible_sleep(remaining, stop_event):
                    return False
                continue
            if not self._bucket.acquire(tokens=tokens, stop_event=stop_event):
                return False
            break

        # Token already charged; wait out any cooldown triggered during acquire without re-charging.
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            with self._state_lock:
                post_remaining = self._cooldown_until - time.monotonic()
            if post_remaining <= 0:
                return True
            if not _interruptible_sleep(post_remaining, stop_event):
                return False

    def record_success(self) -> float:
        """Record a clean upstream request; recover rate after ``recover_after`` successes."""
        with self._state_lock:
            self._success_streak += 1
            if self._success_streak >= self.recover_after:
                self._success_streak = 0
                new_rate = min(self.max_rate, self._current_rate + self.recover_step)
                if new_rate != self._current_rate:
                    self._current_rate = new_rate
                    self._bucket.set_rate(new_rate)
            return self._current_rate

    def record_throttle(self, retry_after: float | None = None) -> float:
        """Multiplicatively back off rate and apply global Retry-After cooldown."""
        with self._state_lock:
            self._success_streak = 0
            new_rate = max(self.min_rate, self._current_rate * self.backoff)
            if new_rate != self._current_rate:
                self._current_rate = new_rate
                self._bucket.set_rate(new_rate)
            if retry_after is not None and retry_after > 0:
                capped = min(float(retry_after), self.max_cooldown)
                self._cooldown_until = max(self._cooldown_until, time.monotonic() + capped)
            refill_from = max(time.monotonic(), self._cooldown_until)
            self._bucket.drain(refill_from=refill_from)
            return self._current_rate


class NullPacer:
    """No-op pacer respecting cancellation."""

    @property
    def rate(self) -> float:
        return 0.0

    def acquire(self, tokens: float = 1.0, stop_event: threading.Event | None = None) -> bool:
        return not (stop_event is not None and stop_event.is_set())

    def record_success(self) -> float:
        return 0.0

    def record_throttle(self, retry_after: float | None = None) -> float:
        return 0.0


def make_pacer(enabled: bool = True, **kwargs: float | int) -> AdaptivePacer | NullPacer:
    """Factory returning AdaptivePacer when enabled or NullPacer otherwise."""
    if not enabled:
        return NullPacer()
    return AdaptivePacer(**kwargs)  # type: ignore[arg-type]
