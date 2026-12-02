"""In-relay duplicate filter.

TradingView can deliver the same alert more than once (retries on timeout,
the same alert set on several charts). The deterministic ``client_order_id``
identifies such repeats; this remembers recently seen IDs so the relay drops
them itself instead of relying on every exchange to do so.

State is in memory: it resets on restart and is not shared between worker
processes, so run the relay as a single process.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class Deduper:
    """Remembers keys for ``window_seconds``. A window of 0 disables it."""

    def __init__(
        self,
        window_seconds: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window_seconds
        self._clock = clock
        self._seen: dict[str, float] = {}

    def seen_recently(self, key: str) -> bool:
        if self._window <= 0:
            return False
        now = self._clock()
        self._seen = {k: t for k, t in self._seen.items() if now - t < self._window}
        return key in self._seen

    def record(self, key: str) -> None:
        if self._window > 0:
            self._seen[key] = self._clock()
