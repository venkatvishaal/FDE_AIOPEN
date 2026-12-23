from __future__ import annotations

import pytest

from app.tms.bucket import TokenBucket, WindowBucket


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    async def async_sleep(self, seconds: float) -> None:
        self.t += seconds

    def sync_sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.mark.asyncio
async def test_100_acquisitions_at_28_per_min() -> None:
    clock = FakeClock()
    start = clock.now()
    bucket = TokenBucket(
        rate_per_min=28,
        clock=clock.now,
        async_sleep=clock.async_sleep,
        sync_sleep=clock.sync_sleep,
    )
    for _ in range(100):
        await bucket.acquire()
    elapsed = clock.now() - start
    # 99 gaps of 60/28 s = 212.142857... s
    assert elapsed >= 212.0
    assert elapsed < 213.0


@pytest.mark.asyncio
async def test_429_pauses_and_shrinks_to_20_per_min_for_5_min() -> None:
    clock = FakeClock()
    bucket = TokenBucket(
        rate_per_min=28,
        clock=clock.now,
        async_sleep=clock.async_sleep,
        sync_sleep=clock.sync_sleep,
    )
    await bucket.acquire()
    bucket.on_429(retry_after=10.0)
    assert bucket.current_rate_per_min() == 20.0

    before = clock.now()
    await bucket.acquire()
    # Must wait at least retry_after=10 s
    assert clock.now() - before >= 10.0

    # Next call during the 5-min window must be spaced by 60/20 = 3.0 s
    mid = clock.now()
    await bucket.acquire()
    assert clock.now() - mid == pytest.approx(3.0, abs=0.01)

    # After 5 minutes, rate restores to 28/min
    clock.t += 301.0
    assert bucket.current_rate_per_min() == 28.0


def test_window_bucket_starts_at_once_and_never_passes_the_limit() -> None:
    now = [1000.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    bucket = WindowBucket(rate_per_min=3, clock=lambda: now[0], sync_sleep=sleep)
    times = []
    for _ in range(7):
        bucket.acquire_sync()
        times.append(now[0])
    assert times == [1000, 1000, 1000, 1060, 1060, 1060, 1120]

    bucket.on_429(retry_after=30)
    bucket.acquire_sync()
    assert now[0] == 1150
