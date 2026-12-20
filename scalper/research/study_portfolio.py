"""Исследование 5: портфельные системы на 30 перпетуалах, 2020-2026, с комиссиями и реальным фандингом.

Позиция по инструменту нормируется на его волатильность (цель 50% годовых на инструмент, делится на число
активных инструментов). Издержки: 6 б.п. на оборот + фактические ставки финансирования.
IS: 2020-2023, OOS: 2024-01..2026-11.   python -m research.study_portfolio [1D|4h]
"""
import sys

import numpy as np
import pandas as pd

from research.universe import panel

COST = 0.0006
SPLIT = "2024-01-01"
TARGET = 0.50


def run(freq="1D"):
    close, fund = panel(freq)
    ppy = 365 if freq == "1D" else 365 * 6
    ret = close.pct_change()
    vol = ret.ewm(span=30 * ppy // 365, min_periods=20 * ppy // 365).std() * np.sqrt(ppy)
    active = close.notna() & vol.notna()
    n_act = active.sum(axis=1).clip(lower=1)
    scale = (TARGET / vol).clip(upper=3.0).div(n_act, axis=0)          # вес на единицу сигнала

    def evaluate(sig: pd.DataFrame):
        w = (sig * scale).where(active, 0.0).fillna(0.0)
        wl = w.shift(1).fillna(0.0)                                       # сигнал вчера -> позиция сегодня
        gross = (wl * ret.fillna(0.0)).sum(axis=1)
        fcost = (wl * fund).sum(axis=1)                                   # лонг платит положительную ставку
        tcost = (w.diff().abs().sum(axis=1) * COST).shift(1).fillna(0.0)
        return gross - fcost - tcost, gross, fcost, tcost, w

    def st(x):
        if len(x) < 30 or x.std() == 0:
            return 0, 0, 0, 0
        eq = (1 + x).cumprod()
        return ((eq.iloc[-1] ** (ppy / len(x)) - 1) * 100, x.mean() / x.std() * np.sqrt(ppy),
                x.std() * np.sqrt(ppy) * 100, (1 - eq / eq.cummax()).max() * 100)

    d = ppy // 365
    systems = {}
    for L in (5, 10, 20, 40, 60, 90, 120, 180):
        s = np.sign(close / close.shift(L * d) - 1)
        systems[f"TSMOM L={L}д лонг/шорт"] = s
        systems[f"TSMOM L={L}д только лонг"] = s.clip(lower=0)
    for N in (20, 55, 100):
        mid = (close.rolling(N * d).max() + close.rolling(N * d).min()) / 2
        systems[f"Канал N={N}д лонг/шорт"] = np.sign(close - mid)
    for L in (1, 3, 7, 14, 30, 60):
        r = (close / close.shift(L * d) - 1).where(active)
        rk = r.rank(axis=1, pct=True)
        xs = (rk > 2 / 3).astype(float) - (rk < 1 / 3).astype(float)
        systems[f"Кросс-секц. моментум L={L}д"] = xs
    for L in (3, 7, 30):
        fr = fund.rolling(L * d).mean().where(active)
        rk = fr.rank(axis=1, pct=True)
        systems[f"Керри по фандингу L={L}д"] = (rk < 1 / 3).astype(float) - (rk > 2 / 3).astype(float)
    systems["Buy&Hold (равные веса)"] = close.notna().astype(float)

    years = sorted(set(close.index.year))
    print(f"\n===== шаг {freq} | {close.shape[1]} инструментов | {close.index[0].date()} .. {close.index[-1].date()} =====")
    print(f"{'система':32}| {'IS год%':>8}{'Sharpe':>7}{'DD%':>6} | {'OOS год%':>8}{'Sharpe':>7}{'vol%':>6}{'DD%':>6} | "
          f"{'оборот/год':>10}{'фандинг%/г':>11} | Sharpe по годам " + " ".join(str(y)[2:] for y in years))
    res = {}
    for name, sig in systems.items():
        net, gross, fc, tc, w = evaluate(sig)
        net = net[close.index >= close.index[0] + pd.Timedelta(days=200)]
        i, o = net[:SPLIT], net[SPLIT:]
        ia, ish, _, idd = st(i)
        oa, osh, ov, odd = st(o)
        ys = " ".join(f"{st(net[net.index.year == y])[1]:>+5.1f}" for y in years)
        print(f"{name:32}| {ia:>8.1f}{ish:>7.2f}{idd:>6.0f} | {oa:>8.1f}{osh:>7.2f}{ov:>6.0f}{odd:>6.0f} | "
              f"{w.diff().abs().sum(axis=1).mean() * ppy:>10.0f}{fc.mean() * ppy * 100:>11.1f} | {ys}")
        res[name] = net
    return res


if __name__ == "__main__":
    for f in sys.argv[1:] or ["1D"]:
        run(f)
