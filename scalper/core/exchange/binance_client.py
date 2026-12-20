"""Binance USDT-M Futures: адаптер под ExchangeClient. Демо-режим = Futures Testnet.

Рыночные данные для сигналов берутся с основной площадки; если она недоступна (HTTP 451 из
ограниченной юрисдикции) — с тестнета, цены которого следуют за основным рынком.
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from config.settings import REST_MAINNET, REST_TESTNET

from .base import Instrument
from .binance_rest import BinanceError, BinanceRest
from .client import Account, Candle, ExchangeClient, ExchangeError, OrderInfo, Position

log = logging.getLogger("binance")


def parse_position(p: dict) -> Position | None:
    amt = float(p.get("positionAmt", 0))
    if amt == 0:
        return None
    liq = float(p.get("liquidationPrice", 0) or 0)
    return Position(symbol=p["symbol"], qty=amt, entry_price=float(p.get("entryPrice", 0)),
                    mark_price=float(p.get("markPrice", 0)) or float(p.get("entryPrice", 0)),
                    unrealized=float(p.get("unRealizedProfit", 0)), liq_price=liq if liq > 0 else None,
                    leverage=float(p["leverage"]) if p.get("leverage") else None)


def parse_order(o: dict) -> OrderInfo:
    return OrderInfo(order_id=str(o["orderId"]), symbol=o["symbol"], side=o.get("side", ""),
                     qty=float(o.get("origQty", 0)), price=float(o.get("price", 0)), status=o.get("status", ""),
                     filled_qty=float(o.get("executedQty", 0)), avg_price=float(o.get("avgPrice", 0) or 0))


class BinanceClient(ExchangeClient):
    name = "binance"
    maker_fee, taker_fee = 0.0002, 0.0005

    def __init__(self, key: str = "", secret: str = "", *, demo: bool = True):
        self.demo = demo
        self.has_keys = bool(key and secret)
        self.rest = BinanceRest(REST_TESTNET if demo else REST_MAINNET, key, secret)
        self.data = BinanceRest(REST_MAINNET) if demo else self.rest
        self._ins: dict[str, Instrument] = {}

    async def start(self) -> None:
        await self.rest.start()
        if self.data is not self.rest:
            await self.data.start()
            try:
                await self.data.request("GET", "/fapi/v1/time")
            except (BinanceError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("Основная площадка Binance недоступна (%s): рыночные данные берутся с тестнета", e)
                await self.data.close()
                self.data = self.rest
        await self._call(self.rest.sync_time())

    async def close(self) -> None:
        await self.rest.close()
        if self.data is not self.rest:
            await self.data.close()

    @staticmethod
    async def _call(coro):
        try:
            return await coro
        except BinanceError as e:
            raise ExchangeError(e.code or e.status, e.msg) from e
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise ExchangeError("network", f"{type(e).__name__}: {e}") from e

    def _signed(self, method: str, path: str, params: dict | None = None, **kw):
        if not self.has_keys:
            raise ExchangeError("no_keys", "нужны BINANCE_API_KEY и BINANCE_API_SECRET в .env")
        return self._call(self.rest.request(method, path, params, signed=True, **kw))

    # --- публичные данные ---
    async def server_time(self) -> int:
        return int((await self._call(self.rest.request("GET", "/fapi/v1/time")))["serverTime"])

    async def instruments(self, symbols: list[str]) -> dict[str, Instrument]:
        info = await self._call(self.rest.exchange_info())
        out = {s["symbol"]: Instrument.from_exchange_info(s) for s in info["symbols"]
               if s["symbol"] in symbols and s.get("status", "TRADING") == "TRADING"}
        self._ins.update(out)
        return out

    async def klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        rows = await self._call(self.data.request("GET", "/fapi/v1/klines",
                                                  {"symbol": symbol, "interval": interval, "limit": min(limit, 1500)},
                                                  weight=5))
        return [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows]

    async def funding_history(self, symbol: str, limit: int) -> list[tuple[int, float]]:
        rows = await self._call(self.data.request("GET", "/fapi/v1/fundingRate",
                                                  {"symbol": symbol, "limit": min(limit, 1000)}))
        return sorted((int(r["fundingTime"]), float(r["fundingRate"])) for r in rows)

    async def top(self, symbol: str) -> tuple[float, float]:
        d = await self._call(self.rest.request("GET", "/fapi/v1/ticker/bookTicker", {"symbol": symbol}, weight=2))
        return float(d["bidPrice"]), float(d["askPrice"])

    # --- счёт ---
    async def account(self) -> Account:
        d = await self._signed("GET", "/fapi/v3/account", weight=5)
        return Account(equity=float(d["totalMarginBalance"]), available=float(d["availableBalance"]),
                       used_margin=float(d.get("totalInitialMargin", 0)), maint_margin=float(d.get("totalMaintMargin", 0)))

    async def positions(self) -> dict[str, Position]:
        rows = await self._signed("GET", "/fapi/v3/positionRisk", weight=5)
        out: dict[str, Position] = {}
        for r in rows:
            p = parse_position(r)
            if p is None:
                continue
            if p.symbol in out:
                raise ExchangeError("hedge_mode", f"{p.symbol}: открыты обе стороны; закройте одну и включите One-way")
            out[p.symbol] = p
        return out

    async def setup(self, symbols: list[str], leverage: int, margin_mode: str) -> list[str]:
        warns: list[str] = []
        d = await self._signed("GET", "/fapi/v1/positionSide/dual")
        if d.get("dualSidePosition") in (True, "true"):
            try:
                await self._signed("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "false"})
            except ExchangeError as e:
                raise ExchangeError(e.code, "не удалось включить односторонний режим позиций (One-way). Закройте "
                                            f"позиции и ордера и повторите. Ответ биржи: {e.msg}")
        for s in symbols:
            try:
                await self._signed("POST", "/fapi/v1/marginType", {"symbol": s, "marginType": margin_mode})
            except ExchangeError as e:
                if e.code != -4046:                      # -4046: тип маржи уже такой
                    warns.append(f"{s} marginType: {e}")
            try:
                await self._signed("POST", "/fapi/v1/leverage", {"symbol": s, "leverage": leverage})
            except ExchangeError as e:
                warns.append(f"{s} leverage: {e}")
        return warns

    # --- ордера ---
    def _qty(self, symbol: str, qty: float) -> str:
        ins = self._ins.get(symbol)
        return ins.fmt_qty(qty) if ins else repr(qty)

    def _price(self, symbol: str, side: str, price: float) -> str:
        ins = self._ins.get(symbol)
        if not ins:
            return repr(price)
        return ins.fmt_price(ins.floor_price(price) if side == "BUY" else ins.ceil_price(price))

    async def place_limit(self, symbol: str, side: str, qty: float, price: float, *, reduce_only: bool = False,
                          post_only: bool = False) -> str:
        d = await self._signed("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": "LIMIT", "quantity": self._qty(symbol, qty),
            "price": self._price(symbol, side, price), "timeInForce": "GTX" if post_only else "GTC",
            "reduceOnly": "true" if reduce_only else None}, is_order=True)
        return str(d["orderId"])

    async def place_market(self, symbol: str, side: str, qty: float, *, reduce_only: bool = False) -> str:
        d = await self._signed("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": self._qty(symbol, qty),
            "reduceOnly": "true" if reduce_only else None}, is_order=True)
        return str(d["orderId"])

    async def order(self, symbol: str, order_id: str) -> OrderInfo:
        return parse_order(await self._signed("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id}))

    async def cancel(self, symbol: str, order_id: str) -> None:
        await self._signed("DELETE", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id})

    async def cancel_all(self, symbol: str) -> None:
        await self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})

    async def open_orders(self, symbol: str | None = None) -> list[OrderInfo]:
        rows = await self._signed("GET", "/fapi/v1/openOrders", {"symbol": symbol}, weight=1 if symbol else 40)
        return [parse_order(o) for o in rows]
