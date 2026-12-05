"""Tests for AsyncTokenBucket speed limiter."""

import asyncio
import time
import pytest

from idm_clone.speed_limiter import AsyncTokenBucket


@pytest.mark.asyncio
async def test_speed_limiter_throttles_and_cancels():
    limiter = AsyncTokenBucket(rate_bps=40_000)  # 40 KB/s
    t0 = time.monotonic()
    for _ in range(4):
        assert await limiter.acquire(15_000)
    elapsed = time.monotonic() - t0
    # 60KB at 40KB/s with ~10KB initial burst should take > 0.7s
    assert elapsed >= 0.6

    # Immediate abort on cancel_event
    cancel_ev = asyncio.Event()
    async def trigger():
        await asyncio.sleep(0.05)
        cancel_ev.set()

    asyncio.create_task(trigger())
    t1 = time.monotonic()
    ok = await limiter.acquire(100_000, cancel_event=cancel_ev)
    assert ok is False
    assert (time.monotonic() - t1) < 0.4

    # Unlimited (0) returns instantly
    limiter.set_rate(0)
    assert await limiter.acquire(1_000_000) is True
