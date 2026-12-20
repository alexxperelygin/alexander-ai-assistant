"""Торговый автомат одного инструмента: сигнал -> фильтры -> вход -> биржевые SL/TP -> выход -> учёт.

Состояния: FLAT -> ENTERING -> OPEN -> (CLOSING) -> FLAT.
Один и тот же код работает с PaperBroker (paper/бэктест) и BinanceBroker (testnet/боевой).
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field

from config.settings import ExecCfg, Fees, RiskCfg
from risk.kill_switch import KillSwitch
from risk.sizing import compute_position
from storage.trade_log import TradeLog
from strategies.profitability import check_profitability

from .events import BUY, SELL, Fill, Signal
from .exchange.base import Broker, Instrument, OrderRejected
from .metrics import LatencyStats
from .orderbook import OrderBook

log = logging.getLogger("trader")
FLAT, ENTERING, OPEN, CLOSING = "FLAT", "ENTERING", "OPEN", "CLOSING"
_seq = itertools.count(1)


@dataclass
class Portfolio:
    equity: float
    max_open: int = 1
    open: int = 0


@dataclass
class _Ctx:
    side: str
    dir: int
    mode: str
    qty: float
    tp_dist: float
    sl_dist: float
    entry_cid: str
    tp_cid: str
    sl_cid: str
    signal_ts: int
    sent_ts: int = 0
    ack_ms: float | None = None
    fill_ms: float | None = None
    first_fill_ts: int | None = None
    open_ts: int = 0
    entry_qty: float = 0.0
    entry_val: float = 0.0
    exit_qty: float = 0.0
    exit_val: float = 0.0
    fees: float = 0.0
    pos: float = 0.0
    sl_placed: bool = False
    cancel_sent: int = 0
    close_sent: int = 0
    exit_reason: str = ""
    last_exit_ts: int = 0
    features: dict = field(default_factory=dict)


class _RLock:
    """Реентерабельный asyncio-замок: брокер может вызвать обработчик из-под того же таска."""

    def __init__(self) -> None:
        self._lock, self._owner, self._depth = asyncio.Lock(), None, 0

    async def __aenter__(self):
        me = asyncio.current_task()
        if self._owner is not me:
            await self._lock.acquire()
            self._owner = me
        self._depth += 1

    async def __aexit__(self, *exc):
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


class Trader:
    def __init__(self, symbol: str, inst: Instrument, broker: Broker, book: OrderBook, exec_cfg: ExecCfg,
                 risk_cfg: RiskCfg, fees: Fees, kill: KillSwitch, tlog: TradeLog, clock, portfolio: Portfolio,
                 lat: LatencyStats | None = None, live: bool = False, slippage_ticks: int = 1, run_id: str = "r"):
        self.symbol, self.inst, self.broker, self.book = symbol, inst, broker, book
        self.cfg, self.risk, self.fees, self.kill, self.tlog = exec_cfg, risk_cfg, fees, kill, tlog
        self.clock, self.pf, self.lat, self.live = clock, portfolio, lat, live
        self.slip = slippage_ticks * inst.tick
        self.run_id = run_id[-8:]
        self.state = FLAT
        self.t: _Ctx | None = None
        self.disabled = False
        self.cooldown_until = 0
        self.lock = _RLock()
        self._last_recon = 0
        self.stats = {"signals": 0, "rej_profit": 0, "rej_size": 0, "rej_market": 0, "rej_order": 0,
                      "entries_unfilled": 0, "trades": 0}
        broker.subscribe(symbol, self.on_fill, self.on_order_end)

    def _cid(self, prefix: str) -> str:
        return f"{prefix}{self.run_id}-{next(_seq)}"

    # ------------------------------------------------------------------ вход
    async def on_signal(self, sig: Signal) -> None:
        if self.state != FLAT or self.disabled:
            return
        self.stats["signals"] += 1
        now = self.clock()
        c, b, inst = self.cfg, self.book, self.inst
        if now < self.cooldown_until or not self.kill.can_trade(now) or self.pf.open >= self.pf.max_open:
            return
        spread = b.ask - b.bid
        if (not b.valid or now - b.ts > c.max_book_age_ms or spread > c.max_spread_ticks * inst.tick + inst.tick * 1e-6):
            self.stats["rej_market"] += 1
            return
        if self.lat is not None:
            p50 = self.lat.pct("feed", 50)
            if p50 is not None and p50 > c.max_feed_latency_ms:
                self.stats["rej_market"] += 1
                return
        long = sig.side == BUY
        maker = sig.mode == "maker"
        price = (b.bid if long else b.ask) if maker else (b.ask if long else b.bid)
        fee_in = self.fees.maker if maker else self.fees.taker
        fee_out = self.fees.maker if c.exit_mode == "tp_limit" else self.fees.taker
        chk = check_profitability(sig.tp_dist, price, spread, fee_in, fee_out, c.min_profit_mult)
        if not chk.ok:
            self.stats["rej_profit"] += 1
            return
        size = compute_position(self.pf.equity, price, sig.sl_dist, inst, risk_pct=self.risk.risk_per_trade_pct,
                                max_risk_pct=self.risk.max_risk_per_trade_pct, leverage=self.risk.leverage,
                                max_margin_usage_pct=self.risk.max_margin_usage_pct, fee_entry=fee_in,
                                fee_exit=self.fees.taker, slippage=self.slip)
        if not size.ok:
            self.stats["rej_size"] += 1
            return
        async with self.lock:
            if self.state != FLAT or self.pf.open >= self.pf.max_open:
                return
            t = self.t = _Ctx(sig.side, 1 if long else -1, sig.mode, size.qty, sig.tp_dist, sig.sl_dist,
                              self._cid("e"), self._cid("t"), self._cid("s"), sig.ts, features=dict(sig.features))
            t.features.update(cost=round(chk.cost, 8), risk_usdt=round(size.risk_usdt, 4), bumped=size.bumped_to_min)
            self.state = ENTERING
            self.pf.open += 1
            t.sent_ts = self.clock()
            try:
                if maker:
                    await self.broker.deadman(self.symbol, int((c.entry_timeout_s + 7) * 1000))
                    await self.broker.place_limit(self.symbol, sig.side, size.qty, price, t.entry_cid, post_only=True)
                else:
                    await self.broker.place_market(self.symbol, sig.side, size.qty, t.entry_cid)
                t.ack_ms = self.clock() - t.sent_ts
                if self.live:
                    self.tlog.latency(t.sent_ts, "order_ack", t.ack_ms)
                    if self.lat:
                        self.lat.add("order_ack", t.ack_ms)
            except OrderRejected as e:
                log.info("%s вход отклонён биржей: %s", self.symbol, e)
                self.stats["rej_order"] += 1
                if t.entry_qty == 0:
                    self._reset()
            except Exception:
                log.exception("%s ошибка отправки входа — отменяю", self.symbol)
                self.stats["rej_order"] += 1
                t.cancel_sent = self.clock()   # исход выяснит on_timer через сверку позиции
                try:
                    await self.broker.cancel(self.symbol, t.entry_cid)
                except Exception:
                    pass

    def _reset(self) -> None:
        self.t = None
        self.state = FLAT
        self.pf.open = max(0, self.pf.open - 1)

    # ------------------------------------------------------------ исполнения
    async def on_fill(self, f: Fill) -> None:
        async with self.lock:
            t = self.t
            if t is None:
                log.warning("%s исполнение без активной сделки: %s", self.symbol, f)
                self._last_recon = 0     # форсировать сверку позиции
                return
            if f.cid == t.entry_cid:
                t.entry_qty += f.qty
                t.entry_val += f.qty * f.price
                t.fees += f.fee
                t.pos += t.dir * f.qty
                if t.first_fill_ts is None:
                    t.first_fill_ts = f.ts
                    t.fill_ms = self.clock() - t.sent_ts
                    if not f.is_maker:
                        t.mode = "taker"
                if not t.sl_placed:
                    await self._place_sl(f.price)
                if f.done and self.state == ENTERING:
                    await self._entry_done()
            else:
                t.exit_qty += f.qty
                t.exit_val += f.qty * f.price
                t.fees += f.fee
                t.pos -= t.dir * f.qty
                t.last_exit_ts = f.ts
                if not t.exit_reason:
                    t.exit_reason = f.kind
                if abs(t.pos) < self.inst.step / 2:
                    await self._finalize()

    async def on_order_end(self, cid: str, status: str) -> None:
        async with self.lock:
            t = self.t
            if t is None:
                return
            if cid == t.entry_cid and self.state == ENTERING:
                if t.entry_qty > 0:
                    await self._entry_done()
                else:
                    self.stats["entries_unfilled"] += 1
                    await self._deadman_off()
                    self._reset()
            elif cid == t.tp_cid and self.state == OPEN and status in ("EXPIRED", "REJECTED"):
                await self._close("tp_mkt")

    async def _place_sl(self, fill_price: float) -> None:
        t, inst = self.t, self.inst
        px = inst.floor_price(fill_price - t.sl_dist) if t.dir > 0 else inst.ceil_price(fill_price + t.sl_dist)
        try:
            await self.broker.place_stop(self.symbol, SELL if t.dir > 0 else BUY, px, t.sl_cid)
            t.sl_placed = True
        except Exception as e:
            log.error("%s не удалось поставить биржевой SL (%s) — закрываю позицию", self.symbol, e)
            await self._close("sl_fail")

    async def _deadman_off(self) -> None:
        try:
            await self.broker.deadman(self.symbol, 0)
        except Exception:
            pass

    async def _entry_done(self) -> None:
        t, inst = self.t, self.inst
        if self.state != ENTERING:
            return
        self.state = OPEN
        t.open_ts = self.clock()
        await self._deadman_off()
        avg = t.entry_val / t.entry_qty
        exit_side = SELL if t.dir > 0 else BUY
        if self.cfg.exit_mode == "trailing":
            act = avg + t.dir * t.tp_dist * self.cfg.trailing_activation_frac
            act = inst.ceil_price(act) if t.dir > 0 else inst.floor_price(act)
            try:
                await self.broker.place_trailing(self.symbol, exit_side, t.entry_qty, act,
                                                 self.cfg.trailing_callback_pct, t.tp_cid)
                return
            except Exception as e:
                log.warning("%s trailing не принят (%s) — ставлю лимитный TP", self.symbol, e)
        tp = inst.ceil_price(avg + t.tp_dist) if t.dir > 0 else inst.floor_price(avg - t.tp_dist)
        try:
            await self.broker.place_limit(self.symbol, exit_side, t.entry_qty, tp, t.tp_cid,
                                          post_only=True, reduce_only=True)
        except OrderRejected:
            await self._close("tp_mkt")     # цена уже за уровнем TP — фиксируем маркетом
        except Exception as e:
            log.error("%s TP не поставлен (%s); позиция под защитой SL и тайм-стопа", self.symbol, e)

    # ----------------------------------------------------------------- выход
    async def _close(self, reason: str) -> None:
        t = self.t
        if t is None:
            return
        self.state = CLOSING
        if not t.exit_reason:
            t.exit_reason = reason
        t.close_sent = self.clock()
        for cid in (t.entry_cid, t.tp_cid):   # SL остаётся на бирже до фактического закрытия
            try:
                await self.broker.cancel(self.symbol, cid)
            except Exception:
                pass
        if self.t is not t:
            return
        qty = abs(t.pos)
        if qty < self.inst.step / 2:
            if t.entry_qty > 0:
                await self._finalize()
            else:
                self._reset()
            return
        try:
            await self.broker.place_market(self.symbol, SELL if t.dir > 0 else BUY, qty, self._cid("x"),
                                           reduce_only=True)
        except Exception as e:
            log.error("%s закрытие маркетом не прошло (%s) — повтор по таймеру", self.symbol, e)

    async def _finalize(self) -> None:
        t = self.t
        try:
            await self.broker.cancel_all(self.symbol)
        except Exception as e:
            log.warning("%s cancel_all после закрытия: %s", self.symbol, e)
        now = self.clock()
        qty = min(t.entry_qty, t.exit_qty) or t.entry_qty
        entry = t.entry_val / t.entry_qty
        exit_ = t.exit_val / t.exit_qty if t.exit_qty else entry
        gross = t.dir * (exit_ - entry) * qty
        net = gross - t.fees
        self.pf.equity += net
        self.stats["trades"] += 1
        self.tlog.trade(symbol=self.symbol, side=t.side, mode=t.mode, qty=qty, entry_ts=t.first_fill_ts,
                        entry_price=round(entry, 10), exit_ts=t.last_exit_ts or now, exit_price=round(exit_, 10),
                        exit_reason=t.exit_reason or "unknown", gross_pnl=gross, fees=t.fees, net_pnl=net,
                        hold_ms=(t.last_exit_ts or now) - (t.first_fill_ts or now), ack_ms=t.ack_ms,
                        fill_ms=t.fill_ms, equity_after=self.pf.equity, features=t.features)
        log.info("%s %s %s qty=%s вход=%.6g выход=%.6g [%s] net=%+.4f (комиссии %.4f) equity=%.2f",
                 self.symbol, t.side, t.mode, qty, entry, exit_, t.exit_reason, net, t.fees, self.pf.equity)
        self.kill.on_trade_closed(net, now)
        self.kill.on_equity(self.pf.equity, now)
        cd = self.cfg.cooldown_after_loss_s if net < 0 else self.cfg.cooldown_s
        self.cooldown_until = now + int(cd * 1000)
        self._reset()

    async def emergency_close(self, reason: str = "kill") -> None:
        """Kill-Switch: отменить всё и закрыть позицию. Новые входы запрещены."""
        self.disabled = True
        async with self.lock:
            if self.t is not None:
                await self._close(reason)

    # ---------------------------------------------------------------- таймер
    async def on_timer(self, now: int) -> None:
        async with self.lock:
            t, c = self.t, self.cfg
            if self.state == ENTERING:
                if not t.cancel_sent and now - t.sent_ts > c.entry_timeout_s * 1000:
                    t.cancel_sent = now
                    try:
                        await self.broker.cancel(self.symbol, t.entry_cid)
                    except Exception as e:
                        log.debug("%s отмена входа: %s", self.symbol, e)
                elif t.cancel_sent and now - t.cancel_sent > 5000:
                    # терминальное событие по ордеру не пришло — выясняем по факту позиции
                    pos = await self._safe_position()
                    if pos is not None:
                        if abs(pos) < self.inst.step / 2 and t.entry_qty == 0:
                            self.stats["entries_unfilled"] += 1
                            await self._deadman_off()
                            self._reset()
                        elif t.entry_qty > 0:
                            await self._entry_done()
                        else:
                            t.pos = pos
                            t.entry_qty, t.entry_val = abs(pos), abs(pos) * self.book.mid
                            await self._close("recon")
            elif self.state == OPEN:
                if now - t.open_ts > c.max_hold_s * 1000:
                    await self._close("time")
            elif self.state == CLOSING:
                if now - t.close_sent > 3000:
                    pos = await self._safe_position()
                    if pos is not None:
                        t.pos = pos
                    await self._close(t.exit_reason)
            if self.live and now - self._last_recon > 10_000:
                self._last_recon = now
                await self._reconcile()

    async def _safe_position(self) -> float | None:
        try:
            return await self.broker.position(self.symbol)
        except Exception as e:
            log.warning("%s не удалось получить позицию: %s", self.symbol, e)
            return None

    async def _reconcile(self) -> None:
        """Сверка с биржей: позиция без сделки закрывается, сделка без позиции завершается."""
        pos = await self._safe_position()
        if pos is None:
            return
        flat = abs(pos) < self.inst.step / 2
        if self.state == FLAT and not flat:
            log.error("%s обнаружена позиция %s без сделки — закрываю", self.symbol, pos)
            try:
                await self.broker.cancel_all(self.symbol)
                await self.broker.place_market(self.symbol, SELL if pos > 0 else BUY, abs(pos), self._cid("x"),
                                               reduce_only=True)
            except Exception:
                log.exception("%s аварийное закрытие не прошло", self.symbol)
        elif self.state == OPEN and flat and self.clock() - self.t.open_ts > 5000:
            t = self.t
            log.warning("%s позиция закрыта на бирже, событие не получено — фиксирую по рынку", self.symbol)
            rest = t.entry_qty - t.exit_qty
            t.exit_qty += rest
            t.exit_val += rest * self.book.mid
            t.exit_reason = t.exit_reason or "recon"
            t.pos = 0.0
            await self._finalize()
