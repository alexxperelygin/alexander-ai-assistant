"""Сборка системы: данные -> агрегатор -> стратегия -> Trader -> брокер. Таймеры, kill-switch, статистика."""
from __future__ import annotations

import asyncio
import logging
import time

from config.settings import REST_MAINNET, REST_TESTNET, WS_MAINNET, WS_TESTNET, Params, Settings
from risk.kill_switch import KillSwitch
from risk.rate_limiter import RateLimiter
from storage.trade_log import TradeLog, summarize
from strategies.obi_delta import ObiDeltaStrategy

from .aggregator import BarAggregator
from .exchange.binance_broker import BinanceBroker
from .exchange.binance_rest import BinanceRest, fetch_instruments
from .exchange.binance_ws import MarketStream
from .exchange.paper import PaperBroker
from .metrics import LatencyStats
from .orderbook import OrderBook
from .trader import FLAT, Portfolio, Trader

log = logging.getLogger("engine")


class Engine:
    def __init__(self, settings: Settings, params: Params, *, reset_kill: bool = False, verbose_bars: bool = False):
        self.s, self.p = settings, params
        self.reset_kill, self.verbose_bars = reset_kill, verbose_bars
        self.run_id = time.strftime("%Y%m%d-%H%M%S")
        self.lat = LatencyStats()
        self.offset = 0.0
        self.stop_event = asyncio.Event()
        self.traders: dict[str, Trader] = {}

    def clock(self) -> int:
        return int(time.time() * 1000 + self.offset)

    async def run(self, duration: float | None = None) -> dict:
        s, p = self.s, self.p
        s.validate_mode()
        live = s.mode == "exchange"
        if live:
            rest_bases, ws_base = [s.rest_base], s.ws_base
        elif p.paper.data_source == "mainnet":
            rest_bases, ws_base = [REST_MAINNET, REST_TESTNET], WS_MAINNET
        else:
            rest_bases, ws_base = [REST_TESTNET], WS_TESTNET
        label = ("БОЕВОЙ СЧЁТ" if not s.testnet else "TESTNET") if live else f"PAPER (данные: {p.paper.data_source})"
        log.info("Режим: %s | инструменты: %s", label, p.symbols)

        instruments, self.offset, rtt, used = await fetch_instruments(rest_bases, p.symbols)
        log.info("Параметры инструментов с %s, REST RTT %.0f мс, сдвиг часов %.0f мс", used, rtt, self.offset)
        for i in instruments.values():
            log.info("  %s tick=%s step=%s minQty=%s minNotional=%s", i.symbol, i.tick, i.step, i.min_qty, i.min_notional)

        data_dir = p.data_dir
        name = ("live" if not s.testnet else "testnet") if live else "paper"
        tlog = TradeLog(data_dir, self.run_id, name)
        kill = KillSwitch(data_dir / f"kill_{name}.json", max_drawdown_pct=p.risk.max_drawdown_pct,
                          max_consecutive_losses=p.risk.max_consecutive_losses,
                          daily_loss_limit_pct=p.risk.daily_loss_limit_pct)
        fees = p.fees.model_copy()
        rest = None
        if live:
            rest = BinanceRest(s.rest_base, s.binance_api_key, s.binance_api_secret,
                               weight_limiter=RateLimiter(p.rate_limits.weight_per_min, 60),
                               order_limiter=RateLimiter(p.rate_limits.orders_per_10s, 10))
            await rest.start()
            broker = BinanceBroker(rest, s.ws_base, instruments, leverage=p.risk.leverage, margin_mode=p.risk.margin_mode)
            await broker.start()
            if broker.maker_fee is not None:
                fees.maker, fees.taker = broker.maker_fee, broker.taker_fee
            for sym in p.symbols:      # чистый старт: никаких чужих ордеров и позиций
                await broker.cancel_all(sym)
                pos = await broker.position(sym)
                if abs(pos) > 0:
                    log.warning("%s: на старте найдена позиция %s — закрываю", sym, pos)
                    await broker.place_market(sym, "SELL" if pos > 0 else "BUY", abs(pos), f"x{self.run_id[-6:]}-0",
                                              reduce_only=True)
            equity = await broker.equity()
        else:
            broker = PaperBroker(instruments, self.clock, maker_fee=fees.maker, taker_fee=fees.taker,
                                 start_equity=p.paper.start_equity, latency_ms=p.paper.latency_ms,
                                 slippage_ticks=p.paper.slippage_ticks, fill_on_touch=p.paper.maker_fill_on_touch)
            equity = p.paper.start_equity
            if kill.reference_equity is None or self.reset_kill:
                kill.reset(equity)
        if self.reset_kill:
            kill.reset(equity)
            log.warning("Kill-Switch сброшен, депозит-ориентир %.2f", equity)
        if kill.tripped:
            raise SystemExit(f"Kill-Switch активен: {kill.reason}. Запуск возможен только с --reset-kill")
        log.info("Equity: %.2f USDT | maker %.4f%% taker %.4f%%", equity, fees.maker * 100, fees.taker * 100)
        if equity <= 0:
            raise SystemExit("На фьючерсном счёте нет средств")
        pf = Portfolio(equity, p.execution.max_open_positions)
        kill.on_equity(equity, self.clock())

        books = {x: OrderBook(x, p.strategy.obi_levels) for x in p.symbols}
        aggs = {x: BarAggregator((5, 30)) for x in p.symbols}
        strats = {x: ObiDeltaStrategy(x, p.strategy, books[x]) for x in p.symbols}
        for x in p.symbols:
            self.traders[x] = Trader(x, instruments[x], broker, books[x], p.execution, p.risk, fees, kill, tlog,
                                     self.clock, pf, self.lat, live, p.paper.slippage_ticks, self.run_id)
        paper = None if live else broker
        last_bar = {}

        async def handle_bars(sym, bars):
            for bar in bars:
                if bar.interval == 1:
                    last_bar[sym] = bar
                elif self.verbose_bars:
                    log.info("%s %2ds O=%.6g H=%.6g L=%.6g C=%.6g V=%.4g Δ=%+.4g n=%d vwap=%.6g", sym, bar.interval,
                             bar.open, bar.high, bar.low, bar.close, bar.volume, bar.delta, bar.n, bar.vwap)
                sig = strats[sym].on_bar(bar)
                if sig is not None:
                    await self.traders[sym].on_signal(sig)

        async def on_trade(sym, ts, price, qty, is_buy):
            if paper is not None:
                await paper.on_trade(sym, ts, price, is_buy)
            bars = aggs[sym].on_trade(ts, price, qty, is_buy)
            if bars:
                await handle_bars(sym, bars)

        async def on_top(sym, bid, bq, ask, aq, ts):
            books[sym].update_top(bid, bq, ask, aq, ts)
            if paper is not None:
                paper.set_top(sym, bid, ask)
                await paper.on_top(sym, ts)

        async def on_depth(sym, bids, asks, ts):
            books[sym].update_depth(bids, asks, ts)

        async def on_disconnect():
            for b in books.values():
                b.invalidate()

        stream = MarketStream(ws_base, p.symbols, on_trade=on_trade, on_top=on_top, on_depth=on_depth,
                              on_disconnect=on_disconnect, latency=self.lat, offset_ms=self.offset)

        async def timer():
            n = 0
            while not self.stop_event.is_set():
                await asyncio.sleep(1.0)
                n += 1
                now = self.clock()
                for sym in p.symbols:
                    bars = aggs[sym].advance(now - 250)     # 250 мс на опоздавшие сделки
                    if bars:
                        await handle_bars(sym, bars)
                    await self.traders[sym].on_timer(now)
                try:
                    if live:
                        if n % 10 == 0 and all(t.state == FLAT for t in self.traders.values()):
                            pf.equity = await broker.equity()
                        if rest.banned:
                            kill._trip("IP заблокирован биржей (HTTP 418)")
                    else:
                        pf.equity = await broker.equity()
                except Exception as e:
                    log.warning("equity: %s", e)
                kill.on_equity(pf.equity, now)
                if kill.tripped:
                    await self._kill_flatten(broker, live)
                    self.stop_event.set()
                    return
                if n % 30 == 0:
                    tlog.equity(now, pf.equity)
                    self._status(books, last_bar, pf, stream)

        tasks = [asyncio.create_task(stream.run()), asyncio.create_task(timer())]
        try:
            if duration:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), duration)
                except asyncio.TimeoutError:
                    pass
            else:
                await self.stop_event.wait()
        finally:
            log.info("Остановка: закрываю позиции и отменяю ордера")
            stream.stop()
            if not kill.tripped:
                for t in self.traders.values():
                    await t.emergency_close("shutdown")
                await asyncio.sleep(1.5 if live else 0.2)
                if not live:   # в paper закрытие исполняется на следующем рыночном событии
                    for sym in p.symbols:
                        await broker.on_top(sym, self.clock() + 10_000)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if live:
                for sym in p.symbols:
                    try:
                        await broker.cancel_all(sym)
                    except Exception as e:
                        log.error("%s cancel_all при остановке: %s", sym, e)
                await broker.stop()
                await rest.close()
            self._status(books, last_bar, pf, stream)
            summary = summarize(tlog.trades, equity)
            summary["stats"] = {x: t.stats for x, t in self.traders.items()}
            summary["latency"] = self.lat.summary()
            summary["ws_reconnects"] = stream.reconnects
            summary["kill"] = kill.reason if kill.tripped else None
            for k, v in self.lat.summary().items():
                tlog.latency(self.clock(), f"{k}_p50", v["p50"])
                tlog.latency(self.clock(), f"{k}_p99", v["p99"])
            tlog.close()
        return summary

    async def _kill_flatten(self, broker, live: bool) -> None:
        for t in self.traders.values():
            await t.emergency_close("kill")
        if not live:
            for sym in self.p.symbols:
                await broker.on_top(sym, self.clock() + 10_000)
            return
        for attempt in range(5):          # убеждаемся, что на бирже действительно пусто
            await asyncio.sleep(1.0)
            clean = True
            for sym in self.p.symbols:
                try:
                    await broker.cancel_all(sym)
                    pos = await broker.position(sym)
                    if abs(pos) > 0:
                        clean = False
                        await broker.place_market(sym, "SELL" if pos > 0 else "BUY", abs(pos),
                                                  f"x{self.run_id[-6:]}-k{attempt}", reduce_only=True)
                except Exception as e:
                    clean = False
                    log.error("Kill-Switch %s: %s", sym, e)
            if clean:
                log.critical("Kill-Switch: позиции закрыты, ордера отменены, бот остановлен")
                return
        log.critical("Kill-Switch: НЕ УДАЛОСЬ подтвердить закрытие позиций — проверьте счёт вручную")

    def _status(self, books, last_bar, pf, stream) -> None:
        lat = self.lat.summary().get("feed")
        ls = f"feed p50={lat['p50']:.0f} p95={lat['p95']:.0f} p99={lat['p99']:.0f} мс" if lat else "feed n/a"
        for sym, b in books.items():
            t = self.traders[sym]
            bar = last_bar.get(sym)
            log.info("%s bid=%.6g ask=%.6g спред=%.4g OBI=%s | 1s Δ=%s | %s | сигналов=%d сделок=%d отказ(профит/лот/рынок)=%d/%d/%d | equity=%.2f | %s | reconnects=%d",
                     sym, b.bid, b.ask, b.spread, "n/a" if b.obi_ema is None else f"{b.obi_ema:+.2f}",
                     f"{bar.delta:+.4g}" if bar else "n/a", t.state, t.stats["signals"], t.stats["trades"],
                     t.stats["rej_profit"], t.stats["rej_size"], t.stats["rej_market"], pf.equity, ls, stream.reconnects)
