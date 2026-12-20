"""BingX Perpetual Swap (USDT-M): REST-адаптер. Демо-режим = счёт VST на отдельном хосте.

Публичные данные (свечи, финансирование) всегда берутся с основной площадки: сигналы должны
считаться по настоящему рынку. Счёт и ордера — на площадке по DEMO_MODE.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import aiohttp
import orjson

from risk.rate_limiter import RateLimiter

from .base import Instrument
from .client import Account, Candle, ExchangeClient, ExchangeError, OrderInfo, Position

log = logging.getLogger("bingx")
RATE_CODES = (100410,)                              # Too many requests
LIVE = "https://open-api.bingx.com"
DEMO = "https://open-api-vst.bingx.com"
_STATUS = {"NEW": "NEW", "PENDING": "NEW", "PARTIALLY_FILLED": "PARTIALLY_FILLED", "FILLED": "FILLED",
           "CANCELLED": "CANCELED", "CANCELED": "CANCELED", "FAILED": "REJECTED", "EXPIRED": "EXPIRED"}


def to_ex(symbol: str) -> str:
    """BTCUSDT -> BTC-USDT"""
    if "-" in symbol:
        return symbol
    for quote in ("USDT", "USDC"):
        if symbol.endswith(quote):
            return f"{symbol[:-len(quote)]}-{quote}"
    raise ValueError(f"Неподдерживаемый символ: {symbol}")


def from_ex(symbol: str) -> str:
    return symbol.replace("-", "")


def sign(secret: str, query: str) -> str:
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def _f(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def parse_instrument(c: dict) -> Instrument:
    step = 10.0 ** -int(c["quantityPrecision"])
    return Instrument(symbol=from_ex(c["symbol"]), tick=10.0 ** -int(c["pricePrecision"]), step=step,
                      min_qty=max(_f(c.get("tradeMinQuantity")), step), min_notional=_f(c.get("tradeMinUSDT"), 2.0))


def parse_position(p: dict) -> Position | None:
    amt = _f(p.get("positionAmt"))
    if amt == 0:
        return None
    side = str(p.get("positionSide", "")).upper()
    qty = -abs(amt) if side == "SHORT" else abs(amt) if side == "LONG" else amt
    liq = _f(p.get("liquidationPrice"))
    return Position(symbol=from_ex(p["symbol"]), qty=qty, entry_price=_f(p.get("avgPrice")),
                    mark_price=_f(p.get("markPrice")) or _f(p.get("avgPrice")),
                    unrealized=_f(p.get("unrealizedProfit")), liq_price=liq if liq > 0 else None,
                    leverage=_f(p.get("leverage")) or None)


def parse_order(o: dict) -> OrderInfo:
    return OrderInfo(order_id=str(o.get("orderId")), symbol=from_ex(o.get("symbol", "")), side=o.get("side", ""),
                     qty=_f(o.get("origQty")), price=_f(o.get("price")),
                     status=_STATUS.get(str(o.get("status", "")).upper(), str(o.get("status", "")).upper()),
                     filled_qty=_f(o.get("executedQty")), avg_price=_f(o.get("avgPrice")))


class BingXClient(ExchangeClient):
    name = "bingx"

    def __init__(self, key: str = "", secret: str = "", *, demo: bool = True, limiter: RateLimiter | None = None):
        self.key, self._secret, self.demo = key, secret, demo
        self.has_keys = bool(key and secret)
        self.base = DEMO if demo else LIVE          # счёт и ордера
        self.data_base = LIVE                       # рыночные данные
        self.limiter = limiter or RateLimiter(4, 1)
        self.offset_ms = 0.0
        self._s: aiohttp.ClientSession | None = None
        self._ins: dict[str, Instrument] = {}

    async def start(self) -> None:
        self._s = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=15))
        t0 = time.time() * 1000
        srv = await self.server_time()
        self.offset_ms = srv - (t0 + time.time() * 1000) / 2

    async def close(self) -> None:
        if self._s:
            await self._s.close()

    def _query(self, params: dict | None, signed: bool) -> str:
        p = {k: v for k, v in (params or {}).items() if v is not None}
        if not signed:
            return urlencode(p)
        p["timestamp"] = int(time.time() * 1000 + self.offset_ms)
        p.setdefault("recvWindow", 5000)
        q = urlencode(p)
        return f"{q}&signature={sign(self._secret, q)}"

    async def _request(self, method: str, path: str, params: dict | None = None, *, signed: bool = False,
                       data_host: bool = False):
        if signed and not self.has_keys:
            raise ExchangeError("no_keys", "нужны BINGX_API_KEY и BINGX_API_SECRET в .env")
        await self.limiter.acquire(1)
        q = self._query(params, signed)
        url = f"{self.data_base if data_host else self.base}{path}" + (f"?{q}" if q else "")
        headers = {"X-BX-APIKEY": self.key} if signed else {}
        data: dict | None = None
        for attempt in range(5):
            try:
                async with self._s.request(method, url, headers=headers) as r:
                    body = await r.read()
                    status = r.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                # повтор безопасен только для чтения: POST мог дойти до биржи
                if method != "GET" or attempt == 4:
                    raise ExchangeError("network", f"{type(e).__name__}: {e}") from e
                await asyncio.sleep(1 + attempt)
                continue
            try:
                data = orjson.loads(body) if body else {}
            except orjson.JSONDecodeError:
                raise ExchangeError(status, body[:200].decode(errors="replace"))
            limited = status == 429 or (isinstance(data, dict) and data.get("code") in RATE_CODES)
            if limited and attempt < 4:                      # запрос отклонён до обработки — повтор безопасен
                self.limiter.block_for(1.5 * (attempt + 1))
                await self.limiter.acquire(1)
                if signed:                                   # подпись привязана ко времени
                    q = self._query(params, signed)
                    url = f"{self.data_base if data_host else self.base}{path}?{q}"
                continue
            break
        if not isinstance(data, dict) or data.get("code", 0) != 0:
            code = data.get("code", status) if isinstance(data, dict) else status
            raise ExchangeError(code, str(data.get("msg", data)) if isinstance(data, dict) else str(data))
        return data.get("data")

    # --- публичные данные ---
    async def server_time(self) -> int:
        return int((await self._request("GET", "/openApi/swap/v2/server/time"))["serverTime"])

    async def instruments(self, symbols: list[str]) -> dict[str, Instrument]:
        rows = await self._request("GET", "/openApi/swap/v2/quote/contracts")
        want = {to_ex(s) for s in symbols}
        out = {}
        for c in rows:
            if c.get("symbol") in want and int(c.get("status", 1)) == 1 and str(c.get("apiStateOpen", "true")) == "true":
                ins = parse_instrument(c)
                out[ins.symbol] = ins
                self.taker_fee = _f(c.get("takerFeeRate"), self.taker_fee)
                self.maker_fee = _f(c.get("makerFeeRate"), self.maker_fee)
        self._ins.update(out)
        return out

    async def klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        rows = await self._request("GET", "/openApi/swap/v3/quote/klines",
                                   {"symbol": to_ex(symbol), "interval": interval, "limit": min(limit, 1440)},
                                   data_host=True)
        out = [Candle(int(r["time"]), _f(r["open"]), _f(r["high"]), _f(r["low"]), _f(r["close"]), _f(r["volume"]))
               for r in rows]
        return sorted(out, key=lambda k: k.t)

    async def funding_history(self, symbol: str, limit: int) -> list[tuple[int, float]]:
        rows = await self._request("GET", "/openApi/swap/v2/quote/fundingRate",
                                   {"symbol": to_ex(symbol), "limit": min(limit, 1000)}, data_host=True)
        return sorted((int(r["fundingTime"]), _f(r["fundingRate"])) for r in rows)

    async def top(self, symbol: str) -> tuple[float, float]:
        d = await self._request("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": to_ex(symbol)})
        b = d.get("book_ticker", d)
        return _f(b["bid_price"]), _f(b["ask_price"])

    # --- счёт ---
    async def account(self) -> Account:
        d = await self._request("GET", "/openApi/swap/v2/user/balance", signed=True)
        b = d.get("balance", d) if isinstance(d, dict) else d
        if isinstance(b, list):
            b = next((x for x in b if x.get("asset") in ("USDT", "VST")), b[0])
        return Account(equity=_f(b.get("equity")), available=_f(b.get("availableMargin")),
                       used_margin=_f(b.get("usedMargin")))

    async def positions(self) -> dict[str, Position]:
        rows = await self._request("GET", "/openApi/swap/v2/user/positions", signed=True) or []
        out: dict[str, Position] = {}
        for r in rows:
            p = parse_position(r)
            if p is None:
                continue
            if p.symbol in out:      # режим хеджирования: лонг и шорт одновременно
                raise ExchangeError("hedge_mode", f"{p.symbol}: открыты обе стороны; закройте одну и включите One-way")
            out[p.symbol] = p
        return out

    async def position_mode(self) -> str:
        d = await self._request("GET", "/openApi/swap/v1/positionSide/dual", signed=True)
        return "hedge" if str(d.get("dualSidePosition")).lower() == "true" else "one-way"

    async def setup(self, symbols: list[str], leverage: int, margin_mode: str) -> list[str]:
        warns: list[str] = []
        if await self.position_mode() == "hedge":
            try:
                await self._request("POST", "/openApi/swap/v1/positionSide/dual", {"dualSidePosition": "false"},
                                    signed=True)
                log.info("Режим позиций переключён на односторонний (One-way)")
            except ExchangeError as e:
                raise ExchangeError(e.code, "не удалось включить односторонний режим позиций (One-way). Закройте "
                                            f"позиции и ордера на фьючерсном счёте и повторите. Ответ биржи: {e.msg}")
        for s in symbols:
            for path, p in (("/openApi/swap/v2/trade/marginType", {"symbol": to_ex(s), "marginType": margin_mode}),
                            ("/openApi/swap/v2/trade/leverage", {"symbol": to_ex(s), "side": "BOTH", "leverage": leverage})):
                try:
                    await self._request("POST", path, p, signed=True)
                except ExchangeError as e:
                    warns.append(f"{s} {path.rsplit('/', 1)[1]}: {e}")
        return warns

    # --- ордера ---
    def _qty(self, symbol: str, qty: float) -> str:
        ins = self._ins.get(symbol)
        return ins.fmt_qty(qty) if ins else repr(qty)

    def _price(self, symbol: str, side: str, price: float) -> str:
        ins = self._ins.get(symbol)
        if not ins:
            return repr(price)
        p = ins.floor_price(price) if side == "BUY" else ins.ceil_price(price)
        return ins.fmt_price(p)

    async def _place(self, params: dict) -> str:
        d = await self._request("POST", "/openApi/swap/v2/trade/order", params, signed=True)
        o = d.get("order", d)
        return str(o.get("orderId") or o.get("orderID"))

    async def place_limit(self, symbol: str, side: str, qty: float, price: float, *, reduce_only: bool = False,
                          post_only: bool = False) -> str:
        return await self._place({"symbol": to_ex(symbol), "type": "LIMIT", "side": side, "positionSide": "BOTH",
                                  "quantity": self._qty(symbol, qty), "price": self._price(symbol, side, price),
                                  "timeInForce": "PostOnly" if post_only else "GTC",
                                  "reduceOnly": "true" if reduce_only else None})

    async def place_market(self, symbol: str, side: str, qty: float, *, reduce_only: bool = False) -> str:
        return await self._place({"symbol": to_ex(symbol), "type": "MARKET", "side": side, "positionSide": "BOTH",
                                  "quantity": self._qty(symbol, qty), "reduceOnly": "true" if reduce_only else None})

    async def order(self, symbol: str, order_id: str) -> OrderInfo:
        d = await self._request("GET", "/openApi/swap/v2/trade/order", {"symbol": to_ex(symbol), "orderId": order_id},
                                signed=True)
        return parse_order(d.get("order", d))

    async def cancel(self, symbol: str, order_id: str) -> None:
        await self._request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": to_ex(symbol), "orderId": order_id},
                            signed=True)

    async def cancel_all(self, symbol: str) -> None:
        await self._request("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": to_ex(symbol)}, signed=True)

    async def open_orders(self, symbol: str | None = None) -> list[OrderInfo]:
        d = await self._request("GET", "/openApi/swap/v2/trade/openOrders",
                                {"symbol": to_ex(symbol) if symbol else None}, signed=True)
        return [parse_order(o) for o in (d.get("orders", []) if isinstance(d, dict) else d or [])]
