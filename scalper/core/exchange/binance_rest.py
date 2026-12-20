"""Binance USDT-M Futures REST: подпись HMAC, rate-limit, синхронизация времени."""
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

log = logging.getLogger("rest")


class BinanceError(Exception):
    def __init__(self, status: int, code: int, msg: str):
        super().__init__(f"HTTP {status} code {code}: {msg}")
        self.status, self.code, self.msg = status, code, msg


class BinanceRest:
    def __init__(self, base: str, key: str = "", secret: str = "", *, weight_limiter: RateLimiter | None = None,
                 order_limiter: RateLimiter | None = None):
        self.base, self.key, self._secret = base, key, secret.encode()
        self.weight = weight_limiter or RateLimiter(1000, 60)
        self.orders = order_limiter or RateLimiter(50, 10)
        self.offset_ms = 0.0
        self.banned = False
        self._s: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        self._s = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=10),
                                        connector=aiohttp.TCPConnector(limit=20, keepalive_timeout=60))

    async def close(self) -> None:
        if self._s:
            await self._s.close()

    def now_ms(self) -> int:
        return int(time.time() * 1000 + self.offset_ms)

    async def sync_time(self) -> float:
        t0 = time.time() * 1000
        srv = (await self.request("GET", "/fapi/v1/time"))["serverTime"]
        t1 = time.time() * 1000
        self.offset_ms = srv - (t0 + t1) / 2
        return t1 - t0

    async def request(self, method: str, path: str, params: dict | None = None, *, signed: bool = False,
                      weight: int = 1, is_order: bool = False):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        await self.weight.acquire(weight)
        if is_order:
            await self.orders.acquire(1)
        headers = {}
        if signed or self.key:
            headers["X-MBX-APIKEY"] = self.key
        if signed:
            params["timestamp"] = self.now_ms()
            params["recvWindow"] = 5000
            q = urlencode(params)
            q += "&signature=" + hmac.new(self._secret, q.encode(), hashlib.sha256).hexdigest()
        else:
            q = urlencode(params)
        url = f"{self.base}{path}" + (f"?{q}" if q else "")
        async with self._s.request(method, url, headers=headers) as r:
            body = await r.read()
            if r.status in (429, 418):
                retry = float(r.headers.get("Retry-After", 30))
                self.weight.block_for(retry)
                self.banned = r.status == 418
                log.error("Лимит API (%s): пауза %.0fs", r.status, retry)
            try:
                data = orjson.loads(body) if body else {}
            except orjson.JSONDecodeError:
                raise BinanceError(r.status, 0, body[:200].decode(errors="replace"))
            if r.status >= 400 or (isinstance(data, dict) and data.get("code", 0) < 0):
                raise BinanceError(r.status, data.get("code", 0) if isinstance(data, dict) else 0,
                                   str(data.get("msg", data)) if isinstance(data, dict) else str(data))
            return data

    async def exchange_info(self) -> dict:
        return await self.request("GET", "/fapi/v1/exchangeInfo")


async def fetch_instruments(bases: list[str], symbols: list[str]):
    """Параметры инструментов. Перебирает базы по очереди (публичный запрос, ключи не нужны)."""
    from .base import Instrument
    last: Exception | None = None
    for base in bases:
        rest = BinanceRest(base)
        await rest.start()
        try:
            info = await rest.exchange_info()
            rtt = await rest.sync_time()
            out = {s["symbol"]: Instrument.from_exchange_info(s) for s in info["symbols"] if s["symbol"] in symbols}
            missing = set(symbols) - set(out)
            if missing:
                raise SystemExit(f"Инструменты не найдены на бирже: {missing}")
            return out, rest.offset_ms, rtt, base
        except (BinanceError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            last = e
            log.warning("exchangeInfo недоступен на %s: %s", base, e)
        finally:
            await rest.close()
    raise SystemExit(f"Не удалось получить параметры инструментов: {last}")
