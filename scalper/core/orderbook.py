"""Локальный стакан L2 (top-N снимки + best bid/ask) и производные метрики."""
from __future__ import annotations


class OrderBook:
    __slots__ = ("symbol", "bid", "bid_qty", "ask", "ask_qty", "ts", "bids", "asks",
                 "depth_ts", "obi_ema", "_alpha", "_levels")

    def __init__(self, symbol: str, obi_levels: int = 10, ema_alpha: float = 0.3):
        self.symbol = symbol
        self.bid = self.ask = 0.0
        self.bid_qty = self.ask_qty = 0.0
        self.ts = 0                       # мс, время последнего обновления best bid/ask
        self.bids: list[tuple[float, float]] = []
        self.asks: list[tuple[float, float]] = []
        self.depth_ts = 0
        self.obi_ema: float | None = None  # None = глубина стакана недоступна (бэктест по тикам)
        self._alpha = ema_alpha
        self._levels = obi_levels

    def update_top(self, bid: float, bid_qty: float, ask: float, ask_qty: float, ts: int) -> None:
        self.bid, self.bid_qty, self.ask, self.ask_qty, self.ts = bid, bid_qty, ask, ask_qty, ts

    def update_depth(self, bids: list[tuple[float, float]], asks: list[tuple[float, float]], ts: int) -> None:
        self.bids, self.asks, self.depth_ts = bids, asks, ts
        if bids and asks:
            if ts >= self.ts:
                self.bid, self.bid_qty = bids[0]
                self.ask, self.ask_qty = asks[0]
                self.ts = ts
            obi = self.imbalance(self._levels)
            self.obi_ema = obi if self.obi_ema is None else self.obi_ema + self._alpha * (obi - self.obi_ema)

    def invalidate(self) -> None:
        """Вызывается при разрыве соединения: данные считаются устаревшими."""
        self.ts = 0
        self.depth_ts = 0
        self.obi_ema = None
        self.bids, self.asks = [], []

    @property
    def valid(self) -> bool:
        return self.bid > 0 and self.ask > self.bid

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def microprice(self) -> float:
        tot = self.bid_qty + self.ask_qty
        return (self.bid * self.ask_qty + self.ask * self.bid_qty) / tot if tot else self.mid

    def imbalance(self, levels: int) -> float:
        """(Vbid - Vask) / (Vbid + Vask) по top-N уровням, диапазон [-1, 1]."""
        b = sum(q for _, q in self.bids[:levels])
        a = sum(q for _, q in self.asks[:levels])
        return (b - a) / (b + a) if (b + a) > 0 else 0.0
