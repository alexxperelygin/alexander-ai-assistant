"""Публичный WebSocket Binance Futures: стакан top-20 (100 мс), best bid/ask (реалтайм), лента сделок.

Цены берутся только из WS. Автореконнект с экспоненциальной паузой и сторож «тишины» в потоке.
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import orjson

log = logging.getLogger("ws")


class MarketStream:
    def __init__(self, ws_base: str, symbols: list[str], *, on_trade, on_top, on_depth, on_disconnect=None,
                 latency=None, offset_ms: float = 0.0, stale_s: float = 10.0):
        def path(chs):
            return "/".join(f"{s.lower()}@{ch}" for s in symbols for ch in chs)
        book, trades = ("bookTicker", "depth20@100ms"), ("aggTrade",)
        if "binancefuture" in ws_base:      # testnet: единый поток
            self.urls = [f"{ws_base}/stream?streams={path(trades + book)}"]
        else:                               # боевой: стакан и сделки на разных маршрутах
            self.urls = [f"{ws_base}/public/stream?streams={path(book)}",
                         f"{ws_base}/market/stream?streams={path(trades)}"]
        self._up = [False] * len(self.urls)
        self.on_trade, self.on_top, self.on_depth, self.on_disconnect = on_trade, on_top, on_depth, on_disconnect
        self.lat, self.offset, self.stale_s = latency, offset_ms, stale_s
        self.reconnects = 0
        self.msgs = 0
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    @property
    def connected(self) -> bool:
        return all(self._up)

    async def run(self) -> None:
        await asyncio.gather(*(self._run_one(i, u) for i, u in enumerate(self.urls)))

    async def _run_one(self, idx: int, url: str) -> None:
        backoff = 0.5
        async with aiohttp.ClientSession(trust_env=True) as session:
            while not self._stop:
                try:
                    async with session.ws_connect(url, heartbeat=15, max_msg_size=0) as ws:
                        self._up[idx] = True
                        backoff = 0.5
                        log.info("WS подключён: %s", url.split("?")[0])
                        await self._read(ws)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("WS ошибка: %r", e)
                self._up[idx] = False
                if self._stop:
                    break
                self.reconnects += 1
                if self.on_disconnect:
                    await self.on_disconnect()
                log.warning("WS переподключение через %.1fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15)

    async def _read(self, ws) -> None:
        lat, off = self.lat, self.offset
        while not self._stop:
            try:
                msg = await ws.receive(timeout=self.stale_s)
            except asyncio.TimeoutError:
                log.warning("WS: нет данных %.0fs — переподключаюсь", self.stale_s)
                return
            if msg.type is not aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING,
                                aiohttp.WSMsgType.ERROR):
                    return
                continue
            d = orjson.loads(msg.data)["data"]
            self.msgs += 1
            e = d["e"]
            sym = d["s"]
            if lat is not None:
                lat.add("feed", time.time() * 1000 + off - d["E"])
            if e == "aggTrade":
                await self.on_trade(sym, d["T"], float(d["p"]), float(d["q"]), not d["m"])
            elif e == "bookTicker":
                await self.on_top(sym, float(d["b"]), float(d["B"]), float(d["a"]), float(d["A"]), d["E"])
            elif e == "depthUpdate":
                await self.on_depth(sym, [(float(p), float(q)) for p, q in d["b"]],
                                    [(float(p), float(q)) for p, q in d["a"]], d["E"])
