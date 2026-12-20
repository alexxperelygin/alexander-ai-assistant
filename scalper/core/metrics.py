"""Замер задержек: кольцевые буферы и перцентили."""
from __future__ import annotations

from collections import deque


class LatencyStats:
    def __init__(self, maxlen: int = 5000):
        self._d: dict[str, deque] = {}
        self._maxlen = maxlen

    def add(self, name: str, ms: float) -> None:
        d = self._d.get(name)
        if d is None:
            d = self._d[name] = deque(maxlen=self._maxlen)
        d.append(ms)

    def pct(self, name: str, p: float) -> float | None:
        d = self._d.get(name)
        if not d:
            return None
        s = sorted(d)
        return s[min(len(s) - 1, int(len(s) * p / 100))]

    def summary(self) -> dict[str, dict[str, float]]:
        return {k: {"n": len(v), "p50": self.pct(k, 50), "p95": self.pct(k, 95), "p99": self.pct(k, 99)}
                for k, v in self._d.items() if v}
