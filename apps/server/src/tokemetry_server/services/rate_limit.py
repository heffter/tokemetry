"""In-process token-bucket rate limiting (FR-INGEST-015).

A minimal, dependency-free limiter that keeps ingest and query traffic in
separate buckets so a burst of ingest never starves query reads (and vice
versa). Each caller key (token label) gets its own bucket that refills at a
steady rate up to a burst capacity. This is deliberately simple -- single
process, in memory -- and is hardened (shared store, sliding windows) in Task
70; it exists now so the two traffic classes are already distinguished.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable

#: Most callers remembered at a time. Anyone can invent new ones.
MAX_KEYS = 10_000


class RateLimiter:
    """A per-key token bucket shared by one traffic class."""

    def __init__(
        self,
        capacity: float,
        refill_per_second: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the limiter.

        Args:
            capacity: Burst size -- the most tokens a key may hold.
            refill_per_second: Steady-state token refill rate.
            clock: Monotonic time source in seconds (injected for tests).
        """
        self._capacity = capacity
        self._refill = refill_per_second
        self._clock = clock
        # Least recently seen first; keys are digests, so their size is fixed and
        # no token is kept in memory.
        self._state: dict[bytes, tuple[float, float]] = {}
        self._full_after = capacity / refill_per_second if refill_per_second > 0 else None

    def check(self, key: str, cost: float = 1.0) -> float | None:
        """Consume ``cost`` tokens for ``key``.

        Returns ``None`` when the request is allowed. When it is denied, returns
        the number of seconds until enough tokens will have refilled -- the
        ``Retry-After`` the caller should wait (matching the client backoff
        contract). A key first seen starts full; tokens accrue at the refill
        rate since the last call, capped at capacity.
        """
        now = self._clock()
        digest = hashlib.sha256(key.encode("utf-8", "surrogateescape")).digest()
        tokens, last = self._state.pop(digest, (self._capacity, now))
        tokens = min(self._capacity, tokens + (now - last) * self._refill)
        if tokens < cost:
            self._remember(digest, tokens, now)
            deficit = cost - tokens
            return deficit / self._refill if self._refill > 0 else 1.0
        self._remember(digest, tokens - cost, now)
        return None

    def _remember(self, digest: bytes, tokens: float, now: float) -> None:
        """Store a caller as the latest, and forget those that no longer matter.

        One that has been quiet long enough to be refilled is no different from
        one never seen. Beyond :data:`MAX_KEYS` the longest quiet one goes.
        """
        self._state[digest] = (tokens, now)
        while self._state:
            oldest = next(iter(self._state))
            quiet = now - self._state[oldest][1]
            refilled = self._full_after is not None and quiet > self._full_after
            if not refilled and len(self._state) <= MAX_KEYS:
                return
            del self._state[oldest]

    def allow(self, key: str, cost: float = 1.0) -> bool:
        """Consume ``cost`` tokens for ``key``; return whether it was allowed."""
        return self.check(key, cost) is None
