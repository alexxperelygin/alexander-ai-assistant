"""Исследование 4: лимитки на «проколы» на 1m-свечах, 2023-01..2026-11, 6 инструментов.

Каждую минуту стоят лимитки buy на c*(1 - X*sigma) и sell на c*(1 + X*sigma), sigma — ст. отклонение
минутных доходностей за W минут. Исполнение — только если следующая свеча прошла СКВОЗЬ цену.
Выход по рынку через h минут. Издержки 8 б.п. (maker 2 + taker 5 + 1 проскальзывание).
"""
import sys

import numpy as np
import pandas as pd

from research.klines import load

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
COST = 8.0


def events(df, X, W=120):
    c, h, l = (df[k].to_numpy() for k in "chl")
    r = np.diff(np.log(c), prepend=np.log(c[0]))
    sig = pd.Series(r).rolling(W).std().to_numpy()
    buy_px = c * (1 - X * sig)
    sell_px = c * (1 + X * sig)
    i = np.arange(W, len(c) - 1)
    fb = i[l[i + 1] < buy_px[i]]
    fs = i[h[i + 1] > sell_px[i]]
    return c, df["t"].to_numpy(), fb, buy_px[fb], fs, sell_px[fs], sig


def main(tf="1m"):
    data = {s: load(s, tf, "2023-01", "2026-11") for s in SYMS}
    years = [2023, 2024, 2025, 2026]
    print(f"{'X':>4}{'h,мин':>6}{'сделок/день':>12}{'до издержек':>12}{'чистый б.п.':>12}{'t':>7}{'win%':>6}{'худш.1%':>9} | чистый б.п. по годам {years} | по инструментам")
    for X in (3, 4, 5, 6, 8):
        ev = {s: events(d, X) for s, d in data.items()}
        for h in (5, 15, 60, 240):
            allr, per_sym, yr = [], [], {y: [] for y in years}
            days = 0
            for s, (c, t, fb, pb, fs, ps, sig) in ev.items():
                n = len(c)
                fb_, pb_ = fb[fb + 1 + h < n], pb[fb + 1 + h < n]
                fs_, ps_ = fs[fs + 1 + h < n], ps[fs + 1 + h < n]
                rb = (c[fb_ + 1 + h] / pb_ - 1) * 1e4 - COST
                rs = -(c[fs_ + 1 + h] / ps_ - 1) * 1e4 - COST
                r = np.concatenate([rb, rs])
                ty = pd.to_datetime(np.concatenate([t[fb_], t[fs_]]), unit="ms").year
                for y in years:
                    yr[y].append(r[ty == y])
                allr.append(r); per_sym.append(r.mean() if len(r) else 0)
                days = n / 1440
            r = np.concatenate(allr)
            ys = " ".join(f"{np.concatenate(yr[y]).mean():>+7.1f}" for y in years)
            ps_ = " ".join(f"{x:>+6.1f}" for x in per_sym)
            print(f"{X:>4}{h:>6}{len(r) / days / len(SYMS):>12.1f}{r.mean() + COST:>+12.2f}{r.mean():>+12.2f}"
                  f"{r.mean() / r.std() * len(r) ** .5:>+7.1f}{(r > 0).mean() * 100:>6.0f}{np.percentile(r, 1):>+9.0f} | {ys} | {ps_}")


if __name__ == "__main__":
    main(*sys.argv[1:])
