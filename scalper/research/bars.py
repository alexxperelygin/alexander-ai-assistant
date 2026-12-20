"""Кэш 1-секундных баров из aggTrades для исследований (numpy, сетка 86400 секунд на день)."""
from __future__ import annotations

import datetime as dt
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from backtest.data import load_day

ROOT = Path(__file__).resolve().parent.parent / "data"


def day_bars(symbol: str, date: str) -> dict[str, np.ndarray]:
    f = ROOT / "bars1s" / f"{symbol}-{date}.npz"
    if f.exists():
        return dict(np.load(f))
    f.parent.mkdir(parents=True, exist_ok=True)
    df = load_day(symbol, date, ROOT / "ticks")
    t0 = int(dt.datetime.fromisoformat(date).replace(tzinfo=dt.timezone.utc).timestamp())
    sec = (df["ts"].to_numpy() // 1000 - t0).clip(0, 86399)
    px, q, buy = df["price"].to_numpy(), df["qty"].to_numpy(), df["is_buy"].to_numpy()
    n = 86400
    bv = np.bincount(sec, q * buy, n)
    sv = np.bincount(sec, q * ~buy, n)
    cnt = np.bincount(sec, minlength=n)
    last = np.full(n, np.nan); last[sec] = px                      # последний тик секунды (данные отсортированы)
    hi = np.full(n, -np.inf); np.maximum.at(hi, sec, px)
    lo = np.full(n, np.inf); np.minimum.at(lo, sec, px)
    first = np.full(n, np.nan); first[sec[::-1]] = px[::-1]
    idx = np.where(np.isnan(last), 0, np.arange(n)); np.maximum.accumulate(idx, out=idx)
    close = last[idx]
    if np.isnan(close[0]):
        close[np.isnan(close)] = px[0]
    empty = cnt == 0
    hi[empty], lo[empty], first[empty] = close[empty], close[empty], close[empty]
    out = dict(close=close, open=first, high=hi, low=lo, bv=bv, sv=sv, n=cnt.astype(np.int32), t0=np.array([t0]))
    np.savez_compressed(f, **out)
    return out


def load(symbol: str, start: str, days: int) -> dict[str, np.ndarray]:
    d0 = dt.date.fromisoformat(start)
    parts = [day_bars(symbol, (d0 + dt.timedelta(days=i)).isoformat()) for i in range(days)]
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0] if k != "t0"}


if __name__ == "__main__":
    start, days, *syms = sys.argv[1:]
    d0 = dt.date.fromisoformat(start)
    jobs = [(s, (d0 + dt.timedelta(days=i)).isoformat()) for s in syms for i in range(int(days))]
    with ThreadPoolExecutor(6) as ex:
        for (s, d), b in zip(jobs, ex.map(lambda a: day_bars(*a), jobs)):
            pass
    print("ok", len(jobs))
