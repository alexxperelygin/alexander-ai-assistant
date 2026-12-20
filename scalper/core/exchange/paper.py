"""Симулятор исполнения: используется и в paper-режиме на живых данных, и в бэктесте.

Модель консервативная:
  * ордер начинает работать через latency_ms после отправки;
  * Post-Only отклоняется, если пересёк бы спред;
  * лимитка исполняется, только когда сделка прошла СКВОЗЬ её цену (maker_fill_on_touch=false);
  * market/stop/trailing исполняются как taker с проскальзыванием slippage_ticks.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..events import BUY, SELL, Fill
from .base import Broker, Instrument, OrderRejected


@dataclass(slots=True)
class _Order:
    cid: str
    side: str
    type: str            # LIMIT | MARKET | STOP | TRAIL
    qty: float
    price: float
    active_from: int
    post_only: bool = False
    reduce_only: bool = False
    checked: bool = False
    activated: bool = False
    peak: float = 0.0
    cb: float = 0.0


_KIND = {"STOP": "sl", "TRAIL": "trail"}


class PaperBroker(Broker):
    def __init__(self, instruments: dict[str, Instrument], clock, *, maker_fee: float, taker_fee: float,
                 start_equity: float, latency_ms: int = 60, slippage_ticks: int = 1, fill_on_touch: bool = False):
        super().__init__()
        self.inst, self.clock = instruments, clock
        self.maker_fee, self.taker_fee = maker_fee, taker_fee
        self.balance = start_equity
        self.latency, self.slip_ticks, self.touch = latency_ms, slippage_ticks, fill_on_touch
        self.orders: dict[str, list[_Order]] = {s: [] for s in instruments}
        self.pos: dict[str, list[float]] = {s: [0.0, 0.0] for s in instruments}   # [qty со знаком, средняя цена]
        self.top: dict[str, tuple[float, float]] = {s: (0.0, 0.0) for s in instruments}
        self.fees_paid = 0.0

    # --- интерфейс Broker ---
    def _add(self, symbol: str, o: _Order) -> None:
        self.orders[symbol].append(o)

    async def place_limit(self, symbol, side, qty, price, cid, post_only=True, reduce_only=False):
        self._add(symbol, _Order(cid, side, "LIMIT", qty, price, self.clock() + self.latency, post_only, reduce_only))

    async def place_market(self, symbol, side, qty, cid, reduce_only=False):
        self._add(symbol, _Order(cid, side, "MARKET", qty, 0.0, self.clock() + self.latency, reduce_only=reduce_only))

    async def place_stop(self, symbol, side, stop_price, cid):
        bid, ask = self.top[symbol]
        if (side == SELL and bid and stop_price >= bid) or (side == BUY and ask and stop_price <= ask):
            raise OrderRejected("stop would trigger immediately")
        self._add(symbol, _Order(cid, side, "STOP", 0.0, stop_price, self.clock() + self.latency, reduce_only=True))

    async def place_trailing(self, symbol, side, qty, activation, callback_pct, cid):
        self._add(symbol, _Order(cid, side, "TRAIL", qty, activation, self.clock() + self.latency,
                                 reduce_only=True, cb=callback_pct / 100.0))

    async def cancel(self, symbol, cid):
        for o in self.orders[symbol]:
            if o.cid == cid:
                self.orders[symbol].remove(o)
                await self._end(symbol, cid, "CANCELED")
                return

    async def cancel_all(self, symbol):
        self.orders[symbol].clear()

    async def position(self, symbol):
        return self.pos[symbol][0]

    async def equity(self):
        eq = self.balance
        for s, (q, avg) in self.pos.items():
            bid, ask = self.top[s]
            if q and bid and ask:
                eq += q * ((bid + ask) / 2 - avg)
        return eq

    # --- рыночные события ---
    def has_orders(self, symbol: str) -> bool:
        return bool(self.orders[symbol])

    def set_top(self, symbol: str, bid: float, ask: float) -> None:
        self.top[symbol] = (bid, ask)

    async def on_top(self, symbol: str, ts: int) -> None:
        if self.orders[symbol]:
            await self._process(symbol, ts, None, False)

    async def on_trade(self, symbol: str, ts: int, price: float, is_buy: bool) -> None:
        if self.orders[symbol]:
            await self._process(symbol, ts, price, is_buy)

    async def _end(self, symbol: str, cid: str, status: str) -> None:
        h = self._end_h.get(symbol)
        if h:
            await h(cid, status)

    async def _process(self, symbol: str, ts: int, tp: float | None, is_buy: bool) -> None:
        book = self.orders[symbol]
        bid, ask = self.top[symbol]
        if not bid or not ask:
            return
        slip = self.slip_ticks * self.inst[symbol].tick
        for o in list(book):
            if ts < o.active_from or o not in book:
                continue
            buy = o.side == BUY
            if o.type == "MARKET":
                await self._fill(symbol, o, ask + slip if buy else bid - slip, False, ts)
            elif o.type == "LIMIT":
                if not o.checked:
                    o.checked = True
                    crosses = o.price >= ask if buy else o.price <= bid
                    if crosses:
                        if o.post_only:
                            book.remove(o)
                            await self._end(symbol, o.cid, "EXPIRED")
                        else:
                            await self._fill(symbol, o, ask if buy else bid, False, ts)
                        continue
                if tp is None:
                    continue
                if buy:
                    hit = tp < o.price or (self.touch and tp == o.price and not is_buy)
                else:
                    hit = tp > o.price or (self.touch and tp == o.price and is_buy)
                if hit:
                    await self._fill(symbol, o, o.price, True, ts)
            elif tp is None:
                continue
            elif o.type == "STOP":
                if (tp <= o.price) if not buy else (tp >= o.price):
                    px = min(o.price, tp, bid) - slip if not buy else max(o.price, tp, ask) + slip
                    o.qty = abs(self.pos[symbol][0])
                    await self._fill(symbol, o, px, False, ts)
            elif o.type == "TRAIL":
                if not o.activated:
                    if (tp >= o.price) if not buy else (tp <= o.price):
                        o.activated, o.peak = True, tp
                    continue
                if not buy:
                    o.peak = max(o.peak, tp)
                    if tp <= o.peak * (1 - o.cb):
                        await self._fill(symbol, o, min(tp, bid) - slip, False, ts)
                else:
                    o.peak = min(o.peak, tp)
                    if tp >= o.peak * (1 + o.cb):
                        await self._fill(symbol, o, max(tp, ask) + slip, False, ts)

    async def _fill(self, symbol: str, o: _Order, price: float, maker: bool, ts: int) -> None:
        self.orders[symbol].remove(o)
        p = self.pos[symbol]
        sign = 1.0 if o.side == BUY else -1.0
        qty = o.qty
        if o.reduce_only:
            if p[0] * sign >= 0:          # нет позиции для сокращения
                await self._end(symbol, o.cid, "EXPIRED")
                return
            qty = min(qty, abs(p[0]))
        if qty <= 0:
            await self._end(symbol, o.cid, "EXPIRED")
            return
        price = round(price, 10)
        fee = qty * price * (self.maker_fee if maker else self.taker_fee)
        self.balance -= fee
        self.fees_paid += fee
        if p[0] * sign >= 0:              # открытие / наращивание
            p[1] = (abs(p[0]) * p[1] + qty * price) / (abs(p[0]) + qty)
            p[0] += sign * qty
        else:                             # сокращение
            closed = min(qty, abs(p[0]))
            self.balance += closed * (price - p[1]) * (1.0 if p[0] > 0 else -1.0)
            p[0] += sign * qty
            if abs(p[0]) < 1e-12:
                p[0], p[1] = 0.0, 0.0
        kind = _KIND.get(o.type) or {"e": "entry", "t": "tp", "x": "close"}.get(o.cid[:1], "other")
        h = self._fill_h.get(symbol)
        if h:
            await h(Fill(symbol, o.cid, o.side, qty, price, fee, maker, ts, kind, True))
