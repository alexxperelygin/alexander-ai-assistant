"""Общий интерфейс брокера и параметры инструмента (лотность, шаг цены)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Awaitable, Callable

from ..events import Fill


class OrderRejected(Exception):
    """Биржа отклонила ордер (в т.ч. Post-Only, который исполнился бы как taker)."""


@dataclass(frozen=True)
class Instrument:
    symbol: str
    tick: float
    step: float
    min_qty: float
    min_notional: float

    @staticmethod
    def _q(x: float, unit: float, mode) -> float:
        u = Decimal(str(unit))
        # round(x, 9) убирает шум float (59.81 может прийти как 59.809999999999995)
        return float((Decimal(str(round(x, 9))) / u).to_integral_value(rounding=mode) * u)

    def floor_qty(self, q: float) -> float:
        return self._q(q, self.step, ROUND_FLOOR)

    def ceil_qty(self, q: float) -> float:
        return self._q(q, self.step, ROUND_CEILING)

    def floor_price(self, p: float) -> float:
        return self._q(p, self.tick, ROUND_FLOOR)

    def ceil_price(self, p: float) -> float:
        return self._q(p, self.tick, ROUND_CEILING)

    def fmt_qty(self, q: float) -> str:
        return format(Decimal(str(self.floor_qty(q))).normalize(), "f")

    def fmt_price(self, p: float) -> str:
        return format(Decimal(str(self._q(p, self.tick, ROUND_FLOOR))).normalize(), "f")

    @classmethod
    def from_exchange_info(cls, s: dict) -> "Instrument":
        f = {x["filterType"]: x for x in s["filters"]}
        return cls(symbol=s["symbol"], tick=float(f["PRICE_FILTER"]["tickSize"]),
                   step=float(f["LOT_SIZE"]["stepSize"]), min_qty=float(f["LOT_SIZE"]["minQty"]),
                   min_notional=float(f.get("MIN_NOTIONAL", {}).get("notional", 5)))


FillHandler = Callable[[Fill], Awaitable[None]]
EndHandler = Callable[[str, str], Awaitable[None]]


class Broker(ABC):
    """Исполнение ордеров. Реализации: PaperBroker (симуляция) и BinanceBroker (биржа)."""

    def __init__(self) -> None:
        self._fill_h: dict[str, FillHandler] = {}
        self._end_h: dict[str, EndHandler] = {}

    def subscribe(self, symbol: str, on_fill: FillHandler, on_order_end: EndHandler) -> None:
        self._fill_h[symbol] = on_fill
        self._end_h[symbol] = on_order_end

    @abstractmethod
    async def place_limit(self, symbol: str, side: str, qty: float, price: float, cid: str,
                          post_only: bool = True, reduce_only: bool = False) -> None: ...

    @abstractmethod
    async def place_market(self, symbol: str, side: str, qty: float, cid: str, reduce_only: bool = False) -> None: ...

    @abstractmethod
    async def place_stop(self, symbol: str, side: str, stop_price: float, cid: str) -> None:
        """Биржевой стоп на закрытие всей позиции (STOP_MARKET closePosition)."""

    @abstractmethod
    async def place_trailing(self, symbol: str, side: str, qty: float, activation: float,
                             callback_pct: float, cid: str) -> None: ...

    @abstractmethod
    async def cancel(self, symbol: str, cid: str) -> None: ...

    @abstractmethod
    async def cancel_all(self, symbol: str) -> None: ...

    @abstractmethod
    async def position(self, symbol: str) -> float:
        """Размер позиции со знаком."""

    @abstractmethod
    async def equity(self) -> float: ...

    async def deadman(self, symbol: str, ms: int) -> None:
        """Автоотмена ордеров биржей, если бот перестал выходить на связь (0 = выключить)."""
        return None
