"""Единый интерфейс биржи для портфельного раннера: BingX и Binance взаимозаменяемы.

Символы везде в формате Binance ("BTCUSDT"); адаптер сам переводит их в формат биржи.
Позиции — одностороний режим (one-way): количество со знаком.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from .base import Instrument

OPEN_STATUSES = {"NEW", "PARTIALLY_FILLED"}


class ExchangeError(Exception):
    def __init__(self, code: int | str, msg: str):
        super().__init__(f"code {code}: {msg}")
        self.code, self.msg = code, msg


@dataclass(frozen=True)
class Account:
    equity: float            # баланс + нереализованный результат
    available: float         # свободная маржа
    used_margin: float
    maint_margin: float | None = None   # None, если биржа не сообщает


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: float               # со знаком: >0 лонг, <0 шорт
    entry_price: float
    mark_price: float
    unrealized: float = 0.0
    liq_price: float | None = None
    leverage: float | None = None


@dataclass(frozen=True)
class OrderInfo:
    order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    status: str              # NEW / PARTIALLY_FILLED / FILLED / CANCELED / REJECTED / EXPIRED
    filled_qty: float = 0.0
    avg_price: float = 0.0

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES


@dataclass(frozen=True)
class Candle:
    t: int                   # время открытия, мс
    o: float
    h: float
    l: float
    c: float
    v: float


class ExchangeClient(ABC):
    name: str = ""
    demo: bool = True
    has_keys: bool = False
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    # --- публичные данные ---
    @abstractmethod
    async def server_time(self) -> int: ...

    @abstractmethod
    async def instruments(self, symbols: list[str]) -> dict[str, Instrument]:
        """Параметры лотов. Инструменты, которых нет на бирже или которые закрыты для API, пропускаются."""

    @abstractmethod
    async def klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        """Свечи от старых к новым; последняя может быть незакрытой."""

    @abstractmethod
    async def funding_history(self, symbol: str, limit: int) -> list[tuple[int, float]]:
        """(время мс, ставка) от старых к новым."""

    @abstractmethod
    async def top(self, symbol: str) -> tuple[float, float]:
        """(лучший bid, лучший ask)."""

    # --- счёт ---
    @abstractmethod
    async def account(self) -> Account: ...

    @abstractmethod
    async def positions(self) -> dict[str, Position]:
        """Только ненулевые позиции."""

    @abstractmethod
    async def setup(self, symbols: list[str], leverage: int, margin_mode: str) -> list[str]:
        """Односторонний режим, тип маржи и плечо. Возвращает список предупреждений."""

    # --- ордера ---
    @abstractmethod
    async def place_limit(self, symbol: str, side: str, qty: float, price: float, *, reduce_only: bool = False,
                          post_only: bool = False) -> str: ...

    @abstractmethod
    async def place_market(self, symbol: str, side: str, qty: float, *, reduce_only: bool = False) -> str: ...

    @abstractmethod
    async def order(self, symbol: str, order_id: str) -> OrderInfo: ...

    @abstractmethod
    async def cancel(self, symbol: str, order_id: str) -> None: ...

    @abstractmethod
    async def cancel_all(self, symbol: str) -> None: ...

    @abstractmethod
    async def open_orders(self, symbol: str | None = None) -> list[OrderInfo]: ...


def make_client(settings, exchange: str | None = None) -> ExchangeClient:
    """Фабрика: --exchange bingx | binance. Демо-режим берётся из DEMO_MODE."""
    name = (exchange or settings.exchange).lower()
    if name == "bingx":
        from .bingx import BingXClient
        return BingXClient(settings.bingx_api_key, settings.bingx_api_secret, demo=settings.demo_mode)
    if name == "binance":
        from .binance_client import BinanceClient
        return BinanceClient(settings.binance_api_key, settings.binance_api_secret, demo=settings.demo_mode)
    raise SystemExit(f"Неизвестная биржа: {name} (доступны bingx, binance)")
