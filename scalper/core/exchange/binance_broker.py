"""Исполнение на Binance USDT-M Futures (testnet или боевой счёт).

Защитные ордера (STOP_MARKET closePosition, TRAILING_STOP_MARKET) живут на бирже и сработают
без участия бота. Исполнения приходят через User Data Stream (WebSocket).
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp
import orjson

from ..events import Fill
from .base import Broker, Instrument, OrderRejected
from .binance_rest import BinanceError, BinanceRest

log = logging.getLogger("broker")
_OT_KIND = {"STOP_MARKET": "sl", "STOP": "sl", "TRAILING_STOP_MARKET": "trail", "TAKE_PROFIT_MARKET": "tp",
            "LIQUIDATION": "liquidation"}
_REJECT_CODES = {-5022, -2021, -2022, -4164, -4003, -1111, -1013, -2019, -4131}


class BinanceBroker(Broker):
    def __init__(self, rest: BinanceRest, ws_base: str, instruments: dict[str, Instrument], *, leverage: int,
                 margin_mode: str):
        super().__init__()
        self.rest, self.ws_base, self.inst = rest, ws_base, instruments
        self.leverage, self.margin_mode = leverage, margin_mode
        self.maker_fee: float | None = None
        self.taker_fee: float | None = None
        self.user_connected = False
        self._tasks: list[asyncio.Task] = []
        self._listen_key = ""
        self._stop = False

    # ------------------------------------------------------------- запуск
    async def start(self) -> None:
        r = self.rest
        await r.sync_time()
        try:
            dual = await r.request("GET", "/fapi/v1/positionSide/dual", signed=True, weight=30)
            if dual.get("dualSidePosition"):
                await r.request("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "false"}, signed=True)
                log.info("Режим позиций переключён на One-way")
        except BinanceError as e:
            log.warning("Проверка режима позиций: %s", e)
        for s in self.inst:
            try:
                await r.request("POST", "/fapi/v1/marginType", {"symbol": s, "marginType": self.margin_mode}, signed=True)
            except BinanceError as e:
                if e.code != -4046:        # -4046: уже установлен
                    log.warning("%s marginType: %s", s, e)
            res = await r.request("POST", "/fapi/v1/leverage", {"symbol": s, "leverage": self.leverage}, signed=True)
            log.info("%s плечо x%s, маржа %s", s, res.get("leverage"), self.margin_mode)
        try:
            c = await r.request("GET", "/fapi/v1/commissionRate", {"symbol": next(iter(self.inst))}, signed=True, weight=20)
            self.maker_fee, self.taker_fee = float(c["makerCommissionRate"]), float(c["takerCommissionRate"])
            log.info("Комиссии счёта: maker %.4f%% taker %.4f%%", self.maker_fee * 100, self.taker_fee * 100)
        except BinanceError as e:
            log.warning("commissionRate недоступен (%s) — используются значения из params.yaml", e)
        self._listen_key = (await r.request("POST", "/fapi/v1/listenKey"))["listenKey"]
        self._tasks = [asyncio.create_task(self._user_stream()), asyncio.create_task(self._keepalive())]
        for _ in range(50):
            if self.user_connected:
                break
            await asyncio.sleep(0.1)

    async def stop(self) -> None:
        self._stop = True
        for t in self._tasks:
            t.cancel()

    async def _keepalive(self) -> None:
        while not self._stop:
            await asyncio.sleep(25 * 60)
            try:
                await self.rest.request("PUT", "/fapi/v1/listenKey")
            except Exception as e:
                log.warning("listenKey keepalive: %s", e)

    async def _user_stream(self) -> None:
        backoff = 0.5
        async with aiohttp.ClientSession(trust_env=True) as session:
            while not self._stop:
                try:
                    async with session.ws_connect(f"{self.ws_base}/ws/{self._listen_key}", heartbeat=15) as ws:
                        self.user_connected = True
                        backoff = 0.5
                        log.info("User Data Stream подключён")
                        async for msg in ws:
                            if msg.type is not aiohttp.WSMsgType.TEXT:
                                continue
                            d = orjson.loads(msg.data)
                            ev = d.get("e")
                            if ev == "ORDER_TRADE_UPDATE":
                                await self._on_order(d["o"])
                            elif ev == "listenKeyExpired":
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("User stream ошибка: %r", e)
                self.user_connected = False
                if self._stop:
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15)
                try:
                    self._listen_key = (await self.rest.request("POST", "/fapi/v1/listenKey"))["listenKey"]
                except Exception as e:
                    log.warning("listenKey: %s", e)

    async def _on_order(self, o: dict) -> None:
        sym, cid, status = o["s"], o["c"], o["X"]
        if o["x"] == "TRADE" and float(o["l"]) > 0:
            kind = {"e": "entry", "t": "tp", "x": "close"}.get(cid[:1]) if cid[:1] in "etx" and "-" in cid else None
            kind = kind or _OT_KIND.get(o.get("ot", ""), "other")
            fee = float(o.get("n", 0) or 0)
            if o.get("N") not in (None, "USDT", "USDC", "BNFCR"):   # комиссия в BNB — оцениваем в USDT по ставке
                fee = float(o["l"]) * float(o["L"]) * ((self.maker_fee if o["m"] else self.taker_fee) or 0.0005)
            h = self._fill_h.get(sym)
            if h:
                await h(Fill(sym, cid, o["S"], float(o["l"]), float(o["L"]), fee, bool(o["m"]), o["T"], kind,
                             status == "FILLED"))
        elif status in ("CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"):
            h = self._end_h.get(sym)
            if h:
                await h(cid, "EXPIRED" if status == "EXPIRED_IN_MATCH" else status)

    # ------------------------------------------------------------- ордера
    async def _order(self, params: dict) -> dict:
        try:
            return await self.rest.request("POST", "/fapi/v1/order", params, signed=True, is_order=True)
        except BinanceError as e:
            if e.code in _REJECT_CODES:
                raise OrderRejected(str(e)) from e
            raise

    async def place_limit(self, symbol, side, qty, price, cid, post_only=True, reduce_only=False):
        i = self.inst[symbol]
        await self._order({"symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "GTX" if post_only else "GTC",
                           "quantity": i.fmt_qty(qty), "price": i.fmt_price(price), "newClientOrderId": cid,
                           "reduceOnly": "true" if reduce_only else None, "newOrderRespType": "ACK"})

    async def place_market(self, symbol, side, qty, cid, reduce_only=False):
        await self._order({"symbol": symbol, "side": side, "type": "MARKET", "quantity": self.inst[symbol].fmt_qty(qty),
                           "newClientOrderId": cid, "reduceOnly": "true" if reduce_only else None,
                           "newOrderRespType": "ACK"})

    async def _conditional(self, algo: dict, legacy: dict) -> None:
        """Условные ордера: сначала Algo Order API, при отказе — прежний эндпоинт /order."""
        try:
            await self.rest.request("POST", "/fapi/v1/algoOrder", algo, signed=True, is_order=True)
            return
        except BinanceError as e1:
            if e1.code == -2021:
                raise OrderRejected(str(e1)) from e1
            try:
                await self._order(legacy)
            except (BinanceError, OrderRejected) as e2:
                raise BinanceError(e1.status, e1.code, f"algo: {e1.msg} | legacy: {e2}") from e2

    async def place_stop(self, symbol, side, stop_price, cid):
        px = self.inst[symbol].fmt_price(stop_price)
        common = {"symbol": symbol, "side": side, "type": "STOP_MARKET", "closePosition": "true",
                  "workingType": "CONTRACT_PRICE"}
        await self._conditional({**common, "algoType": "CONDITIONAL", "triggerPrice": px, "clientAlgoId": cid},
                                {**common, "stopPrice": px, "newClientOrderId": cid})

    async def place_trailing(self, symbol, side, qty, activation, callback_pct, cid):
        i = self.inst[symbol]
        common = {"symbol": symbol, "side": side, "type": "TRAILING_STOP_MARKET", "quantity": i.fmt_qty(qty),
                  "reduceOnly": "true", "callbackRate": max(0.1, round(callback_pct, 1)),
                  "workingType": "CONTRACT_PRICE"}
        await self._conditional({**common, "algoType": "CONDITIONAL", "activatePrice": i.fmt_price(activation),
                                 "clientAlgoId": cid},
                                {**common, "activationPrice": i.fmt_price(activation), "newClientOrderId": cid})

    async def cancel(self, symbol, cid):
        try:
            await self.rest.request("DELETE", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": cid},
                                    signed=True)
        except BinanceError as e:
            if e.code != -2011:            # -2011: ордер уже исполнен/отменён
                raise

    async def cancel_all(self, symbol):
        err = None
        for path in ("/fapi/v1/allOpenOrders", "/fapi/v1/algoOpenOrders"):
            try:
                await self.rest.request("DELETE", path, {"symbol": symbol}, signed=True)
            except BinanceError as e:
                err = e
                log.debug("%s %s: %s", symbol, path, e)
        if err and err.status >= 500:
            raise err

    async def open_orders(self, symbol) -> tuple[list, list]:
        regular = await self.rest.request("GET", "/fapi/v1/openOrders", {"symbol": symbol}, signed=True)
        try:
            algo = await self.rest.request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol}, signed=True)
        except BinanceError:
            algo = []
        return regular, algo

    async def position(self, symbol):
        rows = await self.rest.request("GET", "/fapi/v3/positionRisk", {"symbol": symbol}, signed=True, weight=5)
        return sum(float(r["positionAmt"]) for r in rows)

    async def equity(self):
        a = await self.rest.request("GET", "/fapi/v3/account", signed=True, weight=5)
        return float(a["totalMarginBalance"])

    async def deadman(self, symbol, ms):
        try:
            await self.rest.request("POST", "/fapi/v1/countdownCancelAll", {"symbol": symbol, "countdownTime": ms},
                                    signed=True, weight=10)
        except BinanceError as e:
            log.debug("countdownCancelAll: %s", e)
