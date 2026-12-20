"""Асинхронный rate-limiter (скользящее окно) для лимитов API."""
from __future__ import annotations

import asyncio
import time
from collections import deque


class RateLimiter:
    def __init__(self, capacity: int, window_s: float, clock=time.monotonic, sleep=asyncio.sleep):
        self.capacity, self.window = capacity, window_s
        self._ev: deque[tuple[float, int]] = deque()
        self._used = 0
        self._clock, self._sleep = clock, sleep
        self._lock = asyncio.Lock()
        self._blocked_until = 0.0

    def _expire(self, now: float) -> None:
        while self._ev and now - self._ev[0][0] >= self.window:
            self._used -= self._ev.popleft()[1]

    @property
    def used(self) -> int:
        self._expire(self._clock())
        return self._used

    def block_for(self, seconds: float) -> None:
        """Пауза после 429/418 от биржи."""
        self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    async def acquire(self, weight: int = 1) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                if now < self._blocked_until:
                    await self._sleep(self._blocked_until - now)
                    continue
                self._expire(now)
                if self._used + weight <= self.capacity or not self._ev:
                    self._ev.append((now, weight))
                    self._used += weight
                    return
                await self._sleep(max(self.window - (now - self._ev[0][0]), 0.001))
