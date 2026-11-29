"""Rate limiting for the two endpoints that are expensive to call.

Most routes here only read the database and need no limit. Two do not:

- `POST /api/endpoints/{id}/check` makes an outbound HTTP request, so an
  unbounded caller turns APIWatch into a way to direct traffic at a third
  party. The URL policy decides *where* a request may go; this decides *how
  often*.
- `POST /api/incidents/{id}/diagnose` spends money on a provider call. Reuse
  of an existing answer already prevents accidental repeat charges, but
  `?force=true` bypasses that by design, and nothing stopped it being pressed
  in a loop.

**This is a single-process limiter and that is a real limitation, not an
oversight to be discovered later.** The counters live in memory, so each worker
process would enforce its own allowance and a restart clears them. For the
single-process deployment this project targets, that is sufficient and costs
no dependency. Behind several workers, or anywhere the limit needs to be
enforced for real, this belongs in a shared store such as Redis. The module
docstring says so because a limiter that looks authoritative and is not is
worse than an obvious one.

A fixed window is used rather than a sliding one or a token bucket. It permits
a burst at a window boundary - up to twice the nominal rate across two
adjacent windows - which for protecting a provider bill and a third party's
server is an acceptable imprecision in exchange for an implementation that can
be read in one sitting and has no background cleanup.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)


@dataclass
class _Window:
    """One caller's allowance within the current window."""

    started_at: float
    count: int


@dataclass
class FixedWindowLimiter:
    """Counts calls per key within a fixed window.

    Guarded by a lock because FastAPI serves requests from a thread pool for
    synchronous routes, so two requests can land in this code at once. Without
    the lock the read-modify-write of a counter would lose increments, and a
    limiter that undercounts under concurrency fails exactly when it matters.
    """

    limit: int
    window_seconds: float
    name: str = "requests"

    _windows: dict[str, _Window] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def check(self, key: str) -> tuple[bool, int]:
        """Record a call and report whether it is allowed.

        Returns whether to permit it, and how many seconds until the window
        resets, so the caller can send a `Retry-After` the client can act on
        rather than an opaque refusal.

        Uses a monotonic clock: a wall-clock adjustment, from NTP or a
        daylight-saving change, would otherwise either extend a window
        indefinitely or reset every allowance at once.
        """
        now = time.monotonic()

        with self._lock:
            window = self._windows.get(key)

            if window is None or now - window.started_at >= self.window_seconds:
                # A fresh window also replaces any expired one for this key,
                # which is what keeps the dictionary from growing without
                # bound for a single-user instance. A multi-tenant version
                # would need periodic eviction for keys that stop appearing.
                self._windows[key] = _Window(started_at=now, count=1)
                return True, 0

            retry_after = int(self.window_seconds - (now - window.started_at)) + 1

            if window.count >= self.limit:
                return False, retry_after

            window.count += 1
            return True, retry_after

    def reset(self) -> None:
        """Clear all counters.

        Exists for tests, so each one starts from a known state rather than
        inheriting another test's consumed allowance.
        """
        with self._lock:
            self._windows.clear()


def enforce(limiter: FixedWindowLimiter, key: str) -> None:
    """Apply a limiter, raising 429 when the allowance is spent.

    The message states the actual limit rather than saying "too many
    requests", so an operator hitting it can tell whether to wait or to raise
    the configured value.
    """
    allowed, retry_after = limiter.check(key)
    if allowed:
        return

    logger.warning(
        "Rate limit reached for %s (%s): %d per %.0fs",
        key,
        limiter.name,
        limiter.limit,
        limiter.window_seconds,
    )

    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            f"Rate limit reached: {limiter.limit} {limiter.name} per "
            f"{limiter.window_seconds:.0f} seconds. Try again in "
            f"{retry_after} seconds."
        ),
        headers={"Retry-After": str(retry_after)},
    )


__all__ = ["FixedWindowLimiter", "enforce"]
