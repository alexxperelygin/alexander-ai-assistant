"""Исследование 2: пробой канала (Donchian) и моментум на 15m/1h/4h, 6 инструментов, 2023-2026.

Издержки: 6 б.п. на сторону (taker 5 + проскальзывание 1). Плечо 1x, позиция = весь капитал.
IS: 2023-01..2025-06, OOS: 2025-07..2026-11. Портфель — равные веса по инструментам.
"""
import numpy as np
import pandas as pd

from research.klines import load, resample

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
COST = 0.0006
SPLIT = pd.Timestamp("2025-07-01").value // 10**6


def atr(h, l, c, n):
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    tr = np.insert(tr, 0, h[0] - l[0])
    return pd.Series(tr).rolling(n).mean().to_numpy()


def donchian(df, N, k):
    """Возвращает (доходность по барам, число сделок)."""
    o, h, l, c = (df[x].to_numpy() for x in "ohlc")
    a = atr(h, l, c, 20)
    hh = pd.Series(h).rolling(N).max().shift(1).to_numpy()
    ll = pd.Series(l).rolling(N).min().shift(1).to_numpy()
    n = len(c)
    r = np.zeros(n)
    pos, stop, trades = 0, 0.0, 0
    for i in range(N + 20, n):
        if pos:
            hit = l[i] <= stop if pos > 0 else h[i] >= stop
            if hit:
                px = min(stop, o[i]) if pos > 0 else max(stop, o[i])      # гэп через стоп — по цене открытия
                r[i] += pos * (px / c[i - 1] - 1) - COST
                pos = 0
            else:
                r[i] += pos * (c[i] / c[i - 1] - 1)
                stop = max(stop, c[i] - k * a[i]) if pos > 0 else min(stop, c[i] + k * a[i])
        if not pos:
            if c[i] > hh[i]:
                pos, stop = 1, c[i] - k * a[i]
            elif c[i] < ll[i]:
                pos, stop = -1, c[i] + k * a[i]
            if pos:
                r[i] -= COST
                trades += 1
    return r, trades


def tsmom(df, L):
    c = df["c"].to_numpy()
    sig = np.sign(c / np.roll(c, L) - 1)
    sig[:L] = 0
    pos = np.roll(sig, 1); pos[0] = 0
    ret = np.diff(c, prepend=c[0]) / np.roll(c, 1)
    ret[0] = 0
    turn = np.abs(np.diff(pos, prepend=0))
    return pos * ret - turn * COST, int((turn > 0).sum())


def stats(r, t, bars_per_year):
    def one(x):
        if len(x) < 10:
            return (0, 0, 0)
        eq = np.cumprod(1 + x)
        dd = (1 - eq / np.maximum.accumulate(eq)).max()
        yrs = len(x) / bars_per_year
        sh = x.mean() / x.std() * np.sqrt(bars_per_year) if x.std() > 0 else 0
        return (eq[-1] ** (1 / yrs) - 1) * 100, sh, dd * 100
    m = t < SPLIT
    return one(r[m]), one(r[~m])


def main():
    data = {s: load(s, "15m", "2023-01", "2026-11") for s in SYMS}
    print(f"{'система':28}{'сделок/год':>11} | {'IS год%':>8}{'Sharpe':>7}{'maxDD%':>7} | {'OOS год%':>9}{'Sharpe':>7}{'maxDD%':>7} | OOS по инструментам, год%")
    for tf, k15 in (("15m", 1), ("1h", 4), ("4h", 16)):
        bpy = 365 * 24 * 4 / k15
        frames = {s: resample(d, k15) if k15 > 1 else d for s, d in data.items()}
        t = frames[SYMS[0]]["t"].to_numpy()
        systems = [(f"Donchian {tf} N={N} k={k}", lambda d, N=N, k=k: donchian(d, N, k)) for N in (20, 55, 100) for k in (2, 4)]
        systems += [(f"TSMOM {tf} L={L}", lambda d, L=L: tsmom(d, L)) for L in (24, 96, 288)]
        for name, fn in systems:
            rs, ntr = [], 0
            for s in SYMS:
                r, n = fn(frames[s])
                rs.append(r); ntr += n
            port = np.mean(rs, axis=0)
            (ia, ish, idd), (oa, osh, odd) = stats(port, t, bpy)
            per = " ".join(f"{stats(r, t, bpy)[1][0]:>6.0f}" for r in rs)
            print(f"{name:28}{ntr / len(SYMS) / (len(t) / bpy):>11.0f} | {ia:>8.1f}{ish:>7.2f}{idd:>7.1f} | {oa:>9.1f}{osh:>7.2f}{odd:>7.1f} | {per}")
    bh = np.mean([np.diff(d["c"].to_numpy(), prepend=d["c"].iloc[0]) / np.roll(d["c"].to_numpy(), 1) for d in data.values()], axis=0)
    bh[0] = 0
    (ia, ish, idd), (oa, osh, odd) = stats(bh, data[SYMS[0]]["t"].to_numpy(), 365 * 96)
    print(f"{'Buy&Hold (для сравнения)':28}{'':>11} | {ia:>8.1f}{ish:>7.2f}{idd:>7.1f} | {oa:>9.1f}{osh:>7.2f}{odd:>7.1f}")


if __name__ == "__main__":
    main()
