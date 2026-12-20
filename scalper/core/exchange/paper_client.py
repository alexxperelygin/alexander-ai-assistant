"""Бумажный счёт для портфельного раннера: настоящие рыночные данные выбранной биржи, исполнение
симулируется локально. Ключи не нужны. Состояние (баланс, позиции) сохраняется в JSON между запусками."""
from __future__ import annotations

import itertools
import json
from pathlib import Path

from .base import Instrument
from .client import Account, Candle, ExchangeClient, ExchangeError, OrderInfo, Position


class PaperClient(ExchangeClient):
    demo = True
    has_keys = True

    def __init__(self, data: ExchangeClient, start_equity: float, state_path: Path | None = None,
                 leverage: int = 5, mmr: float = 0.01):
        self.data, self.name = data, f"paper:{data.name}"
        self.path = state_path
        self.balance = start_equity
        self.pos: dict[str, list[float]] = {}        # symbol -> [qty, entry]
        self.orders: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self.leverage, self.mmr = leverage, mmr
        self.fees_paid = 0.0
        self._ins: dict[str, Instrument] = {}
        if state_path and state_path.exists():
            s = json.loads(state_path.read_text())
            self.balance, self.pos, self.fees_paid = s["balance"], s["pos"], s.get("fees_paid", 0.0)

    def _save(self) -> None:
        if self.path:
            self.path.write_text(json.dumps({"balance": self.balance, "pos": self.pos, "fees_paid": self.fees_paid}))

    async def start(self) -> None:
        await self.data.start()
        self.taker_fee, self.maker_fee = self.data.taker_fee, self.data.maker_fee

    async def close(self) -> None:
        await self.data.close()

    async def server_time(self) -> int:
        return await self.data.server_time()

    async def instruments(self, symbols: list[str]) -> dict[str, Instrument]:
        self._ins.update(await self.data.instruments(symbols))
        self.taker_fee, self.maker_fee = self.data.taker_fee, self.data.maker_fee
        return {s: self._ins[s] for s in symbols if s in self._ins}

    async def klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        return await self.data.klines(symbol, interval, limit)

    async def funding_history(self, symbol: str, limit: int) -> list[tuple[int, float]]:
        return await self.data.funding_history(symbol, limit)

    async def top(self, symbol: str) -> tuple[float, float]:
        return await self.data.top(symbol)

    async def _marks(self) -> dict[str, float]:
        out = {}
        for s in self.pos:
            b, a = await self.data.top(s)
            out[s] = (b + a) / 2
        return out

    async def account(self) -> Account:
        m = await self._marks()
        upnl = sum(q * (m[s] - e) for s, (q, e) in self.pos.items())
        gross = sum(abs(q) * m[s] for s, (q, _) in self.pos.items())
        eq = self.balance + upnl
        used = gross / self.leverage
        return Account(equity=eq, available=eq - used, used_margin=used, maint_margin=gross * self.mmr)

    async def positions(self) -> dict[str, Position]:
        m = await self._marks()
        return {s: Position(s, q, e, m[s], q * (m[s] - e), None, self.leverage) for s, (q, e) in self.pos.items()}

    async def setup(self, symbols: list[str], leverage: int, margin_mode: str) -> list[str]:
        self.leverage = leverage
        return []

    def _fill(self, o: dict, price: float, fee_rate: float) -> None:
        dq = o["qty"] if o["side"] == "BUY" else -o["qty"]
        q, e = self.pos.get(o["symbol"], [0.0, 0.0])
        if q * dq >= 0:                                   # наращивание: средняя цена входа
            nq = q + dq
            e = (abs(q) * e + abs(dq) * price) / abs(nq)
        else:
            closed = min(abs(q), abs(dq))
            self.balance += closed * (price - e) * (1 if q > 0 else -1)
            nq = q + dq
            if q * nq < 0:                                # разворот: остаток открыт по цене сделки
                e = price
        fee = abs(dq) * price * fee_rate
        self.balance -= fee
        self.fees_paid += fee
        if abs(nq) < 1e-12:
            self.pos.pop(o["symbol"], None)
        else:
            self.pos[o["symbol"]] = [nq, e]
        o.update(status="FILLED", filled=o["qty"], avg=price)
        self._save()

    def _new(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> dict:
        ins = self._ins.get(symbol)
        cur = self.pos.get(symbol, [0.0, 0.0])[0]
        if reduce_only:
            if cur == 0 or (cur > 0) == (side == "BUY"):
                raise ExchangeError("reduce_only", f"{symbol}: reduceOnly-ордер не уменьшает позицию")
            qty = min(qty, abs(cur))
        elif ins and (qty < ins.min_qty or qty * price < ins.min_notional):
            raise ExchangeError("min_notional", f"{symbol}: ордер {qty} x {price} меньше минимума биржи")
        o = {"id": str(next(self._ids)), "symbol": symbol, "side": side, "qty": qty, "price": price,
             "status": "NEW", "filled": 0.0, "avg": 0.0}
        self.orders[o["id"]] = o
        return o

    async def place_limit(self, symbol: str, side: str, qty: float, price: float, *, reduce_only: bool = False,
                          post_only: bool = False) -> str:
        bid, ask = await self.data.top(symbol)
        marketable = price >= ask if side == "BUY" else price <= bid
        if post_only and marketable:
            raise ExchangeError("post_only", f"{symbol}: Post-Only ордер исполнился бы немедленно")
        o = self._new(symbol, side, qty, price, reduce_only)
        if marketable:
            self._fill(o, ask if side == "BUY" else bid, self.taker_fee)
        return o["id"]

    async def place_market(self, symbol: str, side: str, qty: float, *, reduce_only: bool = False) -> str:
        bid, ask = await self.data.top(symbol)
        px = ask if side == "BUY" else bid
        o = self._new(symbol, side, qty, px, reduce_only)
        self._fill(o, px, self.taker_fee)
        return o["id"]

    async def order(self, symbol: str, order_id: str) -> OrderInfo:
        o = self.orders[order_id]
        if o["status"] == "NEW":                          # лимитка исполняется, когда рынок прошёл сквозь цену
            bid, ask = await self.data.top(symbol)
            if (o["side"] == "BUY" and ask <= o["price"]) or (o["side"] == "SELL" and bid >= o["price"]):
                self._fill(o, o["price"], self.maker_fee)
        return OrderInfo(o["id"], o["symbol"], o["side"], o["qty"], o["price"], o["status"], o["filled"], o["avg"])

    async def cancel(self, symbol: str, order_id: str) -> None:
        o = self.orders.get(order_id)
        if o and o["status"] == "NEW":
            o["status"] = "CANCELED"

    async def cancel_all(self, symbol: str) -> None:
        for o in self.orders.values():
            if o["symbol"] == symbol and o["status"] == "NEW":
                o["status"] = "CANCELED"

    async def open_orders(self, symbol: str | None = None) -> list[OrderInfo]:
        return [OrderInfo(o["id"], o["symbol"], o["side"], o["qty"], o["price"], o["status"], o["filled"], o["avg"])
                for o in self.orders.values() if o["status"] == "NEW" and symbol in (None, o["symbol"])]
