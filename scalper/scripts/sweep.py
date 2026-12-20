"""Сравнение наборов параметров на нескольких инструментах и днях (параллельно).

  python -m scripts.sweep --start 2026-12-10 --days 5 --symbols BTCUSDT ETHUSDT SOLUSDT
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from backtest.data import load_day
from backtest.run import run_backtest
from config.settings import REST_MAINNET, REST_TESTNET, load_params
from core.exchange.binance_rest import fetch_instruments

CONFIGS = {
    "A_default": {},
    "B_strict": dict(s=dict(delta_z_entry=3.5, vol_spike_mult=3.0, tp_atr_mult=2.0, sl_atr_mult=1.5), e=dict(max_hold_s=180)),
    "C_taker": dict(s=dict(delta_z_entry=4.5, delta_z_strong=4.5, vol_spike_mult=3.0, tp_atr_mult=2.5, sl_atr_mult=1.5), e=dict(max_hold_s=180)),
    "D_wide": dict(s=dict(delta_z_entry=3.0, tp_atr_mult=3.0, sl_atr_mult=2.0), e=dict(max_hold_s=300)),
    "E_fade": dict(s=dict(contrarian=True, delta_z_entry=3.5, vol_spike_mult=3.0, tp_atr_mult=1.5, sl_atr_mult=1.5), e=dict(max_hold_s=180)),
    "F_fade_wide": dict(s=dict(contrarian=True, delta_z_entry=3.0, tp_atr_mult=2.5, sl_atr_mult=2.5), e=dict(max_hold_s=300)),
}


def job(args):
    symbol, inst, start, days, name, cfg = args
    p = load_params()
    for k, v in cfg.get("s", {}).items():
        setattr(p.strategy, k, v)
    for k, v in cfg.get("e", {}).items():
        setattr(p.execution, k, v)
    d0 = dt.date.fromisoformat(start)

    def ticks():
        for i in range(days):
            df = load_day(symbol, (d0 + dt.timedelta(days=i)).isoformat(), p.data_dir / "ticks")
            yield from zip(df["ts"].tolist(), df["price"].tolist(), df["qty"].tolist(), df["is_buy"].tolist())

    with tempfile.TemporaryDirectory() as tmp:
        s = asyncio.run(run_backtest(symbol, inst, ticks(), p, Path(tmp)))
    return symbol, name, s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    ap.add_argument("--configs", nargs="*", default=list(CONFIGS))
    a = ap.parse_args()
    insts, *_ = asyncio.run(fetch_instruments([REST_MAINNET, REST_TESTNET], a.symbols))
    p = load_params()
    d0 = dt.date.fromisoformat(a.start)
    for s in a.symbols:                       # загрузка данных заранее, последовательно
        for i in range(a.days):
            load_day(s, (d0 + dt.timedelta(days=i)).isoformat(), p.data_dir / "ticks")
    jobs = [(s, insts[s], a.start, a.days, n, CONFIGS[n]) for s in a.symbols for n in a.configs]
    print(f"{'symbol':9}{'config':13}{'trades':>7}{'win%':>7}{'gross':>9}{'fees':>9}{'net':>9}{'ret%':>8}{'maxDD%':>8}{'PF':>6}")
    with ProcessPoolExecutor() as ex:
        for symbol, name, s in ex.map(job, jobs):
            if not s["trades"]:
                print(f"{symbol:9}{name:13}{0:>7}")
                continue
            print(f"{symbol:9}{name:13}{s['trades']:>7}{s['win_rate_pct']:>7}{s['gross_pnl']:>9.2f}{s['fees']:>9.2f}"
                  f"{s['net_pnl']:>9.2f}{s['return_pct']:>8.1f}{s['max_drawdown_pct']:>8.1f}{str(s['profit_factor']):>6}")


if __name__ == "__main__":
    main()
