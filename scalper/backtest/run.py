"""Бэктест стратегии на исторических тиках с комиссиями, задержкой и проскальзыванием.

  python -m backtest.run --symbol SOLUSDT --start 2026-12-14 --days 3
  python -m backtest.run --symbol BTCUSDT --start 2026-12-14 --days 3 --kill   (с Kill-Switch как в бою)

Ограничение: в aggTrades нет стакана, поэтому фильтр OBI в бэктесте не участвует, а bid/ask
восстанавливаются из ленты (спред = spread_ticks). Движок исполнения и Trader — те же, что в бою.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import time
from pathlib import Path

from config.settings import REST_MAINNET, REST_TESTNET, Params, load_params
from core.aggregator import BarAggregator
from core.exchange.base import Instrument
from core.exchange.binance_rest import fetch_instruments
from core.exchange.paper import PaperBroker
from core.orderbook import OrderBook
from core.trader import Portfolio, Trader
from risk.kill_switch import KillSwitch
from storage.trade_log import TradeLog, summarize
from strategies.obi_delta import ObiDeltaStrategy

from .data import load_day


async def run_backtest(symbol: str, inst: Instrument, ticks, p: Params, out_dir: Path, *, use_kill: bool = False,
                       spread_ticks: int = 1, name: str = "backtest") -> dict:
    """ticks: итерируемое (ts, price, qty, is_buy), отсортированное по времени."""
    now = [0]
    clock = lambda: now[0]  # noqa: E731
    broker = PaperBroker({symbol: inst}, clock, maker_fee=p.fees.maker, taker_fee=p.fees.taker,
                         start_equity=p.paper.start_equity, latency_ms=p.paper.latency_ms,
                         slippage_ticks=p.paper.slippage_ticks, fill_on_touch=p.paper.maker_fill_on_touch)
    book = OrderBook(symbol)
    agg = BarAggregator((5, 30))
    strat = ObiDeltaStrategy(symbol, p.strategy, book)
    r = p.risk
    kill = KillSwitch(None, max_drawdown_pct=r.max_drawdown_pct if use_kill else 1e9,
                      max_consecutive_losses=r.max_consecutive_losses if use_kill else 10**9,
                      daily_loss_limit_pct=r.daily_loss_limit_pct if use_kill else 1e9)
    tlog = TradeLog(out_dir, time.strftime("%Y%m%d-%H%M%S"), name)
    pf = Portfolio(p.paper.start_equity, 1)
    trader = Trader(symbol, inst, broker, book, p.execution, p.risk, p.fees, kill, tlog, clock, pf,
                    slippage_ticks=p.paper.slippage_ticks)
    sp = spread_ticks * inst.tick
    orders = broker.orders[symbol]
    n = 0
    for ts, price, qty, is_buy in ticks:
        n += 1
        now[0] = ts
        if is_buy:
            bid, ask = round(price - sp, 10), price
        else:
            bid, ask = price, round(price + sp, 10)
        book.bid, book.ask, book.ts = bid, ask, ts
        broker.top[symbol] = (bid, ask)
        if orders:
            await broker._process(symbol, ts, price, is_buy)
        bars = agg.on_trade(ts, price, qty, is_buy)
        if bars:
            for bar in bars:
                sig = strat.on_bar(bar)
                if sig is not None:
                    await trader.on_signal(sig)
            await trader.on_timer(ts)
            if kill.tripped:
                await trader.emergency_close("kill")
                break
    await trader.emergency_close("end")
    if orders:
        await broker._process(symbol, now[0] + 10_000, None, False)
    s = summarize(tlog.trades, p.paper.start_equity)
    s.update(symbol=symbol, ticks=n, stats=trader.stats, kill=kill.reason if kill.tripped else None,
             broker_balance=round(broker.balance, 4))
    tlog.close()
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SOLUSDT")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD (UTC)")
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--kill", action="store_true", help="применять Kill-Switch как в бою")
    ap.add_argument("--spread-ticks", type=int, default=1)
    ap.add_argument("--params", default=None)
    ap.add_argument("--name", default=None)
    a = ap.parse_args()
    p = load_params(a.params)
    out = p.data_dir / "backtest"
    insts, *_ = asyncio.run(fetch_instruments([REST_MAINNET, REST_TESTNET], [a.symbol]))
    d0 = dt.date.fromisoformat(a.start)

    def ticks():
        for i in range(a.days):
            df = load_day(a.symbol, (d0 + dt.timedelta(days=i)).isoformat(), p.data_dir / "ticks")
            yield from zip(df["ts"].tolist(), df["price"].tolist(), df["qty"].tolist(), df["is_buy"].tolist())

    t0 = time.time()
    s = asyncio.run(run_backtest(a.symbol, insts[a.symbol], ticks(), p, out, use_kill=a.kill,
                                 spread_ticks=a.spread_ticks, name=a.name or f"bt_{a.symbol}_{a.start}_{a.days}d"))
    s["period"] = f"{a.start} +{a.days}d"
    s["elapsed_s"] = round(time.time() - t0, 1)
    print(json.dumps(s, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
