"""Исследование 1: предсказательная сила потока ордеров и моментума цены на разных горизонтах.

Для события «|z| > порог» считается средний форвардный доход в сторону сигнала (б.п.) и t-статистика.
Сравнивать с издержками: maker/maker 4 б.п., maker/taker 7, taker/taker 10 (+ спред).
"""
import sys

import numpy as np

from research.bars import load


def rsum(x, w):
    c = np.cumsum(np.insert(x, 0, 0.0))
    out = np.zeros_like(x)
    out[w - 1:] = c[w:] - c[:-w]
    return out


def study(sym, start, days):
    b = load(sym, start, days)
    c = b["close"]
    lr = np.diff(np.log(c), prepend=np.log(c[0]))
    d = (b["bv"] - b["sv"]) * c                      # дельта в USDT
    n = len(c)
    sd1 = np.sqrt(rsum(d * d, 3600) / 3600)          # ст. отклонение 1s-дельты за час
    vol1 = np.sqrt(rsum(lr * lr, 3600) / 3600)       # 1s-волатильность за час
    print(f"\n=== {sym} {start}+{days}d | медианная волатильность: 1s {np.median(vol1)*1e4:.2f} б.п., "
          f"60s {np.median(vol1)*1e4*60**.5:.1f}, 600s {np.median(vol1)*1e4*600**.5:.1f}")
    H = [5, 30, 120, 600, 1800, 3600]
    logc = np.log(c)
    fwd = {h: np.concatenate([logc[h:] - logc[:-h], np.zeros(h)]) * 1e4 for h in H}
    valid = np.zeros(n, bool); valid[3600:n - 3600] = True
    for kind in ("flow", "mom"):
        print(f"-- {'поток (дельта объёма)' if kind == 'flow' else 'моментум цены'}: средний доход в сторону сигнала, б.п. (t-стат) | N")
        print(f"{'окно':>6}{'порог':>6}{'N/день':>8}" + "".join(f"{'h=' + str(h) + 's':>15}" for h in H))
        for w in (1, 5, 15, 60, 300, 900):
            base = sd1 if kind == "flow" else vol1
            x = rsum(d if kind == "flow" else lr, w)
            z = np.divide(x, base * np.sqrt(w), out=np.zeros(n), where=base > 0)
            for thr in (2, 3, 5):
                m = valid & (np.abs(z) > thr)
                # разрежение: одно событие на окно, чтобы не считать одно и то же движение много раз
                idx = np.flatnonzero(m)
                if len(idx) == 0:
                    continue
                keep = [idx[0]]
                for i in idx[1:]:
                    if i - keep[-1] >= w:
                        keep.append(i)
                idx = np.array(keep)
                s = np.sign(z[idx])
                row = f"{w:>6}{thr:>6}{len(idx) / days:>8.0f}"
                for h in H:
                    r = s * fwd[h][idx]
                    t = r.mean() / (r.std() / np.sqrt(len(r))) if len(r) > 30 and r.std() > 0 else 0
                    row += f"{r.mean():>8.2f}({t:>+5.1f})"
                print(row)


if __name__ == "__main__":
    for s in sys.argv[3:]:
        study(s, sys.argv[1], int(sys.argv[2]))
