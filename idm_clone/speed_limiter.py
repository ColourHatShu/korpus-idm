"""Async token-bucket speed limiter supporting real-time global and per-download throttling."""

from __future__ import annotations

import asyncio
import time


class AsyncTokenBucket:
    """Thread/task-safe async token bucket rate limiter in bytes per second."""

    def __init__(self, rate_bps: float = 0.0) -> None:
        self._rate_bps = max(0.0, float(rate_bps))
        self._tokens = 0.0
        self._capacity = self._compute_capacity(self._rate_bps)
        self._last_time = time.monotonic()
        self._lock = asyncio.Lock()
        self._wake_event = asyncio.Event()

    @staticmethod
    def _compute_capacity(rate_bps: float) -> float:
        if rate_bps <= 0:
            return 0.0
        return max(4096.0, min(131072.0, rate_bps * 0.25))

    @property
    def rate_bps(self) -> float:
        return self._rate_bps

    def set_rate(self, rate_bps: float) -> None:
        new_rate = max(0.0, float(rate_bps))
        now = time.monotonic()
        self._rate_bps = new_rate
        self._capacity = self._compute_capacity(new_rate)
        if new_rate <= 0:
            self._tokens = 0.0
        else:
            self._tokens = min(self._tokens, self._capacity)
        self._last_time = now
        self._wake_event.set()

    async def acquire(self, num_bytes: int, cancel_event: asyncio.Event | None = None) -> bool:
        """
        Waits until `num_bytes` tokens are available.
        Returns False immediately if `cancel_event` is set while waiting.
        """
        if num_bytes <= 0 or self._rate_bps <= 0:
            return not (cancel_event and cancel_event.is_set())

        remaining = float(num_bytes)
        while remaining > 0:
            if cancel_event and cancel_event.is_set():
                return False

            rate = self._rate_bps
            if rate <= 0:
                return True

            async with self._lock:
                rate = self._rate_bps
                if rate <= 0:
                    return True
                now = time.monotonic()
                elapsed = max(0.0, now - self._last_time)
                self._last_time = now
                self._tokens = min(self._capacity, self._tokens + elapsed * rate)

                take = min(remaining, self._capacity)
                if self._tokens >= take:
                    self._tokens -= take
                    remaining -= take
                    wait_seconds = 0.0
                else:
                    deficit = take - self._tokens
                    wait_seconds = min(0.05, max(0.002, deficit / rate))

            if wait_seconds > 0:
                self._wake_event.clear()
                if cancel_event is None:
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=wait_seconds)
                    except asyncio.TimeoutError:
                        pass
                else:
                    cancel_task = asyncio.create_task(cancel_event.wait())
                    wake_task = asyncio.create_task(self._wake_event.wait())
                    try:
                        done, pending = await asyncio.wait(
                            [cancel_task, wake_task],
                            timeout=wait_seconds,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if cancel_event.is_set():
                            return False
                    finally:
                        for t in (cancel_task, wake_task):
                            if not t.done():
                                t.cancel()

        return not (cancel_event and cancel_event.is_set())
