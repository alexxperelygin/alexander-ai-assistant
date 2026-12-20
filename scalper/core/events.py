"""Типы событий. slots-датаклассы — минимум накладных расходов на горячем пути."""
from __future__ import annotations

from dataclasses import dataclass, field

BUY = "BUY"
SELL = "SELL"


@dataclass(slots=True)
class Bar:
    interval: int          # секунды
    start: int             # мс, начало бара
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    buy_vol: float = 0.0   # объём агрессивных покупок
    sell_vol: float = 0.0
    n: int = 0
    pv: float = 0.0        # сумма price*qty для VWAP

    @property
    def delta(self) -> float:
        return self.buy_vol - self.sell_vol

    @property
    def vwap(self) -> float:
        return self.pv / self.volume if self.volume else self.close


@dataclass(slots=True)
class Fill:
    symbol: str
    cid: str
    side: str
    qty: float
    price: float
    fee: float
    is_maker: bool
    ts: int
    kind: str              # entry | tp | sl | trail | close | other
    done: bool             # ордер исполнен полностью


@dataclass(slots=True)
class Signal:
    symbol: str
    side: str
    mode: str              # maker | taker
    tp_dist: float
    sl_dist: float
    ts: int
    features: dict = field(default_factory=dict)
