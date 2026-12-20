"""Боевой цикл портфеля: суточная ребалансировка + проверка маржи, Kill-Switch и сверка позиций каждую минуту."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from core.exchange.base import Instrument
from core.exchange.client import ExchangeClient, ExchangeError, Position
from risk.kill_switch import KillSwitch
from storage.portfolio_log import PortfolioLog

from . import signals as S
from .allocator import PlannedOrder, cap_by_margin, cap_by_vol, plan_rebalance, target_weights, to_lots
from .config import PortfolioCfg
from .margin import margin_alerts, margin_state

log = logging.getLogger("portfolio")
DAY_MS = 86_400_000


class StaleData(Exception):
    pass


class PortfolioRunner:
    def __init__(self, client: ExchangeClient, cfg: PortfolioCfg, plog: PortfolioLog, kill: KillSwitch,
                 state_path: Path | None = None, *, clock=time.time, sleep=asyncio.sleep, poll_s: float = 3.0):
        self.client, self.cfg, self.plog, self.kill = client, cfg, plog, kill
        self.state_path, self.clock, self.sleep, self.poll_s = state_path, clock, sleep, poll_s
        self.ins: dict[str, Instrument] = {}
        self.universe: list[str] = list(cfg.universe)
        self.state = {"last_rebalance_day": None, "legs": None, "targets": {}}
        if state_path and state_path.exists():
            self.state.update(json.loads(state_path.read_text()))
        self._working: set[tuple[str, str]] = set()        # (symbol, order_id) ордеров бота в стакане
        self.stopped_reason: str | None = None

    # ------------------------------------------------------------------ служебное
    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _save(self) -> None:
        if self.state_path:
            self.state_path.write_text(json.dumps(self.state))

    def event(self, level: str, msg: str) -> None:
        getattr(log, level)(msg)
        self.plog.event(self.now_ms(), level.upper(), msg)

    # ------------------------------------------------------------------ запуск
    async def init(self, configure: bool = True) -> None:
        self.ins = await self.client.instruments(self.cfg.universe)
        missing = [s for s in self.cfg.universe if s not in self.ins]
        if missing:
            self.event("warning", f"Нет на бирже или закрыты для API: {', '.join(missing)} — исключены из портфеля")
        self.universe = [s for s in self.cfg.universe if s in self.ins]
        if len(self.universe) < max(4, 2 * self.cfg.n_carry + 1):
            raise SystemExit(f"Доступно только {len(self.universe)} инструментов — портфель собрать нельзя")
        self.cfg = self.cfg.model_copy(update={"universe": self.universe})
        if configure:
            for w in await self.client.setup(self.universe, self.cfg.exchange_leverage, self.cfg.margin_mode):
                self.event("warning", f"Настройка счёта: {w}")
        self.event("info", f"Биржа {self.client.name}, инструментов {len(self.universe)}, "
                           f"плечо на бирже {self.cfg.exchange_leverage}x {self.cfg.margin_mode}")

    # ------------------------------------------------------------------ данные и сигналы
    async def market_frames(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Дневные закрытия и суммы финансирования по завершённым суткам UTC."""
        today_ms = self.now_ms() // DAY_MS * DAY_MS
        need = max(max(self.cfg.trend_lookbacks), max(self.cfg.channel_lookbacks), self.cfg.vol_window) + 30
        ks = await asyncio.gather(*(self.client.klines(s, "1d", need + 2) for s in self.universe))
        fs = await asyncio.gather(*(self.client.funding_history(s, 1000) for s in self.universe))
        close, fund = {}, {}
        for s, k, f in zip(self.universe, ks, fs):
            done = [c for c in k if c.t < today_ms]
            close[s] = pd.Series([c.c for c in done], index=pd.to_datetime([c.t for c in done], unit="ms"))
            ev = [(t, r) for t, r in f if t < today_ms]
            fund[s] = pd.Series([r for _, r in ev], index=pd.to_datetime([t for t, _ in ev], unit="ms"), dtype=float)
        cdf = pd.DataFrame(close).sort_index()
        last = pd.Timestamp(today_ms - DAY_MS, unit="ms")
        if cdf.empty or cdf.index[-1] != last:
            raise StaleData(f"последняя закрытая дневная свеча {cdf.index[-1] if len(cdf) else '—'}, ожидалась {last}")
        fdf = pd.DataFrame({s: S.daily_funding(fund[s], cdf.index) for s in self.universe})
        return cdf, fdf

    async def compute_targets(self) -> dict:
        close, fund = await self.market_frames()
        vol = S.realized_vol(close)
        active = close.notna() & vol.notna()
        last = lambda df: {s: float(v) for s, v in df.iloc[-1].items() if pd.notna(v)}
        trend = last(S.trend_score(close, self.cfg.trend_lookbacks, self.cfg.channel_lookbacks))
        strength = last(S.trend_strength(close, vol, max(self.cfg.trend_lookbacks)))
        carry = last(S.carry_score(fund, active, self.cfg.carry_lookbacks))
        vols = last(vol)
        w, legs = target_weights(self.cfg, trend, strength, carry, vols, self.state.get("legs"))
        rets = close.pct_change(fill_method=None).iloc[-self.cfg.vol_window:]
        w, k_vol = cap_by_vol(self.cfg, w, rets)
        w, k_margin = cap_by_margin(self.cfg, w)
        fund7 = {s: float(fund[s].iloc[-7:].mean() * 365 * 100) for s in self.universe}
        return {"asof": str(close.index[-1].date()), "weights": w, "legs": legs, "k_vol": k_vol, "k_margin": k_margin,
                "trend": trend, "carry": carry, "vol": vols, "funding_7d_apr_pct": fund7}

    async def mids(self, symbols) -> dict[str, float]:
        tops = await asyncio.gather(*(self.client.top(s) for s in symbols))
        return {s: (b + a) / 2 for s, (b, a) in zip(symbols, tops)}

    # ------------------------------------------------------------------ исполнение
    async def execute(self, od: PlannedOrder) -> float:
        """Лимитный ордер по лучшей цене своей стороны; не исполнился за limit_wait_s — остаток по рынку.
        Возвращает исполненное количество."""
        ins = self.ins[od.symbol]
        filled, ts = 0.0, self.now_ms()

        def record(kind: str, price: float, info, oid: str, status: str | None = None) -> None:
            self.plog.order(ts=self.now_ms(), symbol=od.symbol, side=od.side, qty=od.qty, price=price, kind=kind,
                            status=status or (info.status if info else "?"), filled_qty=info.filled_qty if info else 0.0,
                            avg_price=info.avg_price if info else 0.0, reduce_only=int(od.reduce_only),
                            reason=od.reason, order_id=oid)

        try:
            bid, ask = await self.client.top(od.symbol)
            price = bid if od.side == "BUY" else ask
            oid = await self.client.place_limit(od.symbol, od.side, od.qty, price, reduce_only=od.reduce_only)
            self._working.add((od.symbol, oid))
            info, waited = None, 0.0
            while waited < self.cfg.limit_wait_s:
                await self.sleep(self.poll_s)
                waited += self.poll_s
                info = await self.client.order(od.symbol, oid)
                if not info.is_open:
                    break
            if info is None or info.is_open:
                try:
                    await self.client.cancel(od.symbol, oid)
                except ExchangeError:
                    pass                                   # мог исполниться между опросом и отменой
                info = await self.client.order(od.symbol, oid)
            self._working.discard((od.symbol, oid))
            filled = info.filled_qty
            record("LIMIT", price, info, oid)
            log.info("  %s %s %s x %s лимит @ %s: %s, исполнено %s", od.reason, od.side, od.symbol,
                     ins.fmt_qty(od.qty), ins.fmt_price(price), info.status, ins.fmt_qty(filled) if filled else "0")
            rest = ins.floor_qty(od.qty - filled)
            if rest > 0 and (od.reduce_only or (rest >= ins.min_qty and rest * price >= ins.min_notional)):
                oid = await self.client.place_market(od.symbol, od.side, rest, reduce_only=od.reduce_only)
                await self.sleep(min(self.poll_s, 1.0))
                info = await self.client.order(od.symbol, oid)
                filled += info.filled_qty
                record("MARKET", info.avg_price or price, info, oid)
                log.info("  %s %s %s x %s по рынку: %s @ %s", od.reason, od.side, od.symbol, ins.fmt_qty(rest),
                         info.status, info.avg_price)
        except ExchangeError as e:
            self.event("error", f"Ордер {od.side} {od.symbol} x {od.qty} ({od.reason}) не выполнен: {e}")
            record("ERROR", 0.0, None, "", status=f"ERROR {e.code}")
        return filled

    async def rebalance(self) -> dict | None:
        try:
            sig = await self.compute_targets()
        except StaleData as e:
            self.event("warning", f"Ребалансировка отложена: данные не готовы ({e})")
            return None
        acct = await self.client.account()
        pos = await self.client.positions()
        cur = {s: p.qty for s, p in pos.items() if s in self.ins}
        symbols = sorted(set(sig["weights"]) | set(cur))
        prices = await self.mids(symbols) if symbols else {}
        tgt, skipped = to_lots(sig["weights"], acct.equity, prices, self.ins, cur, self.cfg.rebalance_band)
        plan = plan_rebalance(self.cfg, acct.equity, cur, tgt, prices, self.ins)

        log.info("=== Ребалансировка по закрытию %s | капитал %.2f USDT ===", sig["asof"], acct.equity)
        for leg, name in (("trend", "Тренд"), ("carry", "Керри")):
            items = ", ".join(f"{s[:-4]} {'L' if x > 0 else 'S'}" for s, x in sig["legs"][leg].items()) or "нет сигналов"
            log.info("%s: %s", name, items)
        if sig["k_vol"] < 1 or sig["k_margin"] < 1:
            log.info("Веса сжаты: контроль волатильности x%.2f, лимит маржи x%.2f", sig["k_vol"], sig["k_margin"])
        for s in symbols:
            w = sig["weights"].get(s, 0.0)
            log.info("  %-9s вес %+6.1f%%  цель %+.6g (%.2f USDT)  сейчас %+.6g%s", s, w * 100, tgt.get(s, 0.0),
                     abs(tgt.get(s, 0.0)) * prices[s], cur.get(s, 0.0), f"  [{skipped[s]}]" if s in skipped else "")
        if not plan:
            log.info("Изменений нет: все позиции в пределах полосы ребалансировки")
        payload = {**sig, "equity": acct.equity, "prices": prices, "targets": tgt, "skipped": skipped,
                   "current": cur, "plan": [od.__dict__ for od in plan]}
        self.plog.rebalance(self.now_ms(), acct.equity, payload)
        # сначала сокращения (освобождают маржу), затем наращивания
        for group in ([o for o in plan if o.reduce_only], [o for o in plan if not o.reduce_only]):
            if group:
                await asyncio.gather(*(self.execute(o) for o in group))
        self.state.update(last_rebalance_day=self.today(), legs=sig["legs"], targets=tgt)
        self._save()
        return payload

    # ------------------------------------------------------------------ контроль
    def today(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y-%m-%d")

    def rebalance_due(self) -> bool:
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        hh, mm = map(int, self.cfg.rebalance_utc.split(":"))
        return self.state.get("last_rebalance_day") != self.today() and (now.hour, now.minute) >= (hh, mm)

    async def check(self) -> bool:
        """Маржа, расстояние до ликвидации, Kill-Switch, сверка позиций. False — торговля остановлена."""
        acct = await self.client.account()
        pos = await self.client.positions()
        now = self.now_ms()
        own = {s: p for s, p in pos.items() if s in self.ins}
        foreign = sorted(set(pos) - set(own))
        qty = {s: p.qty for s, p in own.items()}
        marks = {s: p.mark_price for s, p in own.items()}
        st = margin_state(acct.equity, qty, marks, self.cfg.exchange_leverage, self.cfg.mmr)
        self.plog.snapshot(now, acct.equity, own, st)
        self.kill.on_equity(acct.equity, now)
        alerts = margin_alerts(st, max_margin_ratio=self.cfg.max_margin_ratio,
                               min_liq_distance_pct=self.cfg.min_liq_distance_pct)
        if acct.maint_margin and acct.equity > 0 and acct.maint_margin / acct.equity >= self.cfg.max_margin_ratio:
            alerts.append(f"поддерживающая маржа по данным биржи {acct.maint_margin / acct.equity * 100:.0f}% капитала")
        for p in own.values():
            if p.liq_price and p.mark_price > 0:
                d = abs(p.mark_price - p.liq_price) / p.mark_price * 100
                if d < self.cfg.min_liq_distance_pct:
                    alerts.append(f"{p.symbol}: до цены ликвидации {d:.1f}%")
        if foreign:
            log.warning("На счёте есть позиции вне портфеля (бот их не трогает): %s", ", ".join(foreign))
        tgt = self.state.get("targets") or {}
        drift = [f"{s} факт {qty.get(s, 0.0):+g} / цель {tgt.get(s, 0.0):+g}" for s in sorted(set(qty) | set(tgt))
                 if abs(qty.get(s, 0.0) - tgt.get(s, 0.0)) > max(self.ins[s].step if s in self.ins else 0, 1e-12) * 0.5]
        if drift and self.state.get("last_rebalance_day"):
            log.warning("Сверка: позиции расходятся с целью (выровняются на ребалансировке): %s", "; ".join(drift))
        dd = (1 - acct.equity / self.kill.reference_equity) * 100 if self.kill.reference_equity else 0.0
        log.info("Капитал %.2f USDT | позиций %d | валовое плечо %.2fx | маржа %.0f%% капитала | до ликвидации %s | "
                 "просадка %.1f%% из %.0f%%", acct.equity, len(own), st.leverage, st.usage * 100,
                 "—" if st.gross == 0 else f"{st.adverse_move_to_liq * 100:.0f}%", max(dd, 0.0), self.cfg.max_drawdown_pct)
        if alerts and not self.kill.tripped:
            self.kill._trip("маржа: " + "; ".join(alerts))
        if self.kill.tripped:
            await self.emergency(self.kill.reason)
            return False
        return True

    async def cancel_working(self) -> None:
        for sym, oid in list(self._working):
            try:
                await self.client.cancel(sym, oid)
            except ExchangeError:
                pass
            self._working.discard((sym, oid))

    async def flatten(self, reason: str) -> None:
        """Отмена ордеров и закрытие всех позиций портфеля рыночными reduce-only ордерами."""
        await self.cancel_working()
        pos = await self.client.positions()
        for s, p in pos.items():
            if s not in self.ins:
                continue
            try:
                await self.client.cancel_all(s)
                side = "SELL" if p.qty > 0 else "BUY"
                oid = await self.client.place_market(s, side, abs(p.qty), reduce_only=True)
                self.plog.order(ts=self.now_ms(), symbol=s, side=side, qty=abs(p.qty), price=p.mark_price, kind="MARKET",
                                status="SENT", filled_qty=None, avg_price=None, reduce_only=1, reason=reason, order_id=oid)
                log.warning("  закрытие %s %s x %g по рынку", side, s, abs(p.qty))
            except ExchangeError as e:
                self.event("error", f"Не удалось закрыть {s}: {e} — ЗАКРОЙТЕ ПОЗИЦИЮ ВРУЧНУЮ")
        self.state.update(targets={}, legs=None)
        self._save()

    async def emergency(self, reason: str) -> None:
        self.stopped_reason = reason
        self.event("critical", f"АВАРИЙНАЯ ОСТАНОВКА: {reason}. Закрываю все позиции портфеля.")
        await self.flatten(f"kill: {reason}"[:120])
        self.event("critical", "Торговля остановлена. Возобновление: python run_portfolio.py --reset-kill")

    # ------------------------------------------------------------------ основной цикл
    async def run(self, stop: asyncio.Event, *, once: bool = False, force_rebalance: bool = False) -> None:
        if self.kill.tripped:
            self.event("critical", f"Kill-Switch активен ({self.kill.reason}). Сброс: --reset-kill")
            await self.flatten("kill-switch активен при запуске")
            self.stopped_reason = self.kill.reason
            return
        try:
            while not stop.is_set():
                try:
                    if not await self.check():
                        return
                    if force_rebalance or self.rebalance_due():
                        force_rebalance = False
                        if await self.rebalance() is not None:
                            await self.check()
                except ExchangeError as e:
                    self.event("error", f"Ошибка биржи, повтор через {self.cfg.check_interval_s:.0f} с: {e}")
                if once:
                    return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.cfg.check_interval_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.cancel_working()
            if stop.is_set():
                self.event("info", "Остановка по сигналу: рабочие ордера отменены, позиции оставлены на бирже "
                                   "(закрыть всё: python run_portfolio.py --flatten)")
