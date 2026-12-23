from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from app.clock import now_ist

ClockFn = Callable[[], float]
AsyncSleepFn = Callable[[float], Awaitable[None]]
SyncSleepFn = Callable[[float], None]

SLOW_RATE_PER_MIN = 20.0
SLOW_DURATION_SECONDS = 300.0  # 5 minutes


def _default_clock() -> float:
    return now_ist().timestamp()


class TokenBucket:
    """Rate limiter with capacity 1 (no burst), shrinking to 20/min for 5 min on 429."""

    def __init__(
        self,
        rate_per_min: float = 28.0,
        *,
        clock: ClockFn = _default_clock,
        async_sleep: AsyncSleepFn = asyncio.sleep,
        sync_sleep: SyncSleepFn = time.sleep,
    ) -> None:
        if rate_per_min <= 0:
            raise ValueError("rate_per_min must be positive")
        self.base_rate_per_min = float(rate_per_min)
        self._clock = clock
        self._async_sleep = async_sleep
        self._sync_sleep = sync_sleep
        self._lock = threading.Lock()
        self._next_available: float | None = None
        self._paused_until: float = 0.0
        self._slow_until: float = 0.0

    def current_rate_per_min(self, now: float | None = None) -> float:
        ts = self._clock() if now is None else now
        if ts < self._slow_until:
            return min(self.base_rate_per_min, SLOW_RATE_PER_MIN)
        return self.base_rate_per_min

    def on_429(self, retry_after: float = 0.0) -> None:
        """Pause for retry_after seconds and shrink rate to 20/min for 5 minutes."""
        now = self._clock()
        wait = max(0.0, float(retry_after))
        with self._lock:
            self._paused_until = max(self._paused_until, now + wait)
            self._slow_until = max(self._slow_until, now + SLOW_DURATION_SECONDS)
            if self._next_available is None or self._next_available < self._paused_until:
                self._next_available = self._paused_until

    def _reserve_wait(self) -> float:
        with self._lock:
            now = self._clock()
            rate = self.current_rate_per_min(now)
            interval = 60.0 / rate

            earliest = max(now, self._paused_until)
            if self._next_available is None or self._next_available <= earliest:
                wait = max(0.0, earliest - now)
                slot_time = earliest
            else:
                wait = max(0.0, self._next_available - now)
                slot_time = self._next_available

            # Capacity 1 (no burst): next caller must wait a full interval after this slot.
            self._next_available = slot_time + interval
            return wait

    async def acquire(self) -> None:
        """Wait until one request token is available (async)."""
        wait = self._reserve_wait()
        if wait > 0:
            await self._async_sleep(wait)

    def acquire_sync(self) -> None:
        """Wait until one request token is available (blocking, thread-safe)."""
        wait = self._reserve_wait()
        if wait > 0:
            self._sync_sleep(wait)


class WindowBucket(TokenBucket):
    """Up to `rate_per_min` calls in any 60 seconds, without spacing them out.

    A test customer waits for each reply, so a chat must not queue behind an unused allowance.
    """

    def __init__(self, rate_per_min: float = 28.0, **kwargs: Any) -> None:
        super().__init__(rate_per_min, **kwargs)
        self._slots: deque[float] = deque(maxlen=max(1, int(rate_per_min)))

    def _reserve_wait(self) -> float:
        with self._lock:
            now = self._clock()
            limit = max(1, int(self.current_rate_per_min(now)))
            slot = max(now, self._paused_until, self._slots[-1] if self._slots else 0.0)
            if len(self._slots) >= limit:
                slot = max(slot, self._slots[-limit] + 60.0)
            self._slots.append(slot)
            return slot - now
