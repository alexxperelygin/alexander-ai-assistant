"""Исследование 3: (а) опережение BTC -> альты на секундах; (б) глубокие лимитки на «проколы» (возврат к среднему)."""
import numpy as np

from research.bars import load

START, DAYS = "2026-11-20", 20


def trail_ms(x, w):
    """Скользящее среднее квадратов по ПРОШЛОМУ окну (без заглядывания вперёд)."""
    cs = np.cumsum(np.insert(x * x, 0, 0.0))
    out = np.zeros_like(x)
    out[w:] = (cs[w:-1] - cs[:-w - 1]) / w
    return out


def lr(c):
    return np.diff(np.log(c), prepend=np.log(c[0])) * 1e4


def leadlag():
    btc = lr(load("BTCUSDT", START, DAYS)["close"])
    sd = np.sqrt(trail_ms(btc, 3600))
    print("(а) BTC сдвинулся за 1с на > k сигм -> доход альта за следующие h секунд в ту же сторону, б.п. (t)")
    for sym in ("ETHUSDT", "SOLUSDT"):
        a = lr(load(sym, START, DAYS)["close"])
        ca = np.cumsum(a)
        for k in (3, 5, 8):
            idx = np.flatnonzero((np.abs(btc) > k * sd) & (sd > 0))
            idx = idx[(idx > 3600) & (idx < len(a) - 100)]
            s = np.sign(btc[idx])
            row = f"  {sym} k={k} N/день={len(idx) / DAYS:>5.0f}"
            for h in (1, 3, 10, 30):
                r = s * (ca[idx + h] - ca[idx])
                row += f"  h={h}s {r.mean():+.2f}({r.mean() / r.std() * len(r) ** .5:+.1f})"
            print(row)


def deep_limits():
    print("(б) каждые 60с лимитка на X сигм(60с) от цены, живёт 60с; исполнение только при проходе сквозь; "
          "выход по рынку через h секунд. Чистый доход, б.п. (maker 2 + taker 5 + 1 проскальзывание учтены)")
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        b = load(sym, START, DAYS)
        c, lo, hi = b["close"], b["low"], b["high"]
        r = lr(c)
        sd60 = np.sqrt(trail_ms(r, 3600) * 60) / 1e4
        n = len(c)
        for x in (2.5, 4.0):
            for h in (300, 900):
                out = []
                for t in range(3600, n - 1000, 60):
                    for side in (1, -1):
                        px = c[t] * (1 - side * x * sd60[t])
                        w_lo, w_hi = lo[t + 1:t + 61], hi[t + 1:t + 61]
                        hit = np.flatnonzero(w_lo < px) if side > 0 else np.flatnonzero(w_hi > px)
                        if len(hit):
                            e = t + 1 + hit[0]
                            out.append(side * (c[e + h] / px - 1) * 1e4 - 8)
                o = np.array(out)
                print(f"  {sym} X={x} h={h:>3}s  N/день={len(o) / DAYS:>5.0f}  средний {o.mean():+6.2f} б.п. "
                      f"(t={o.mean() / o.std() * len(o) ** .5:+.1f})  до издержек {o.mean() + 8:+.2f}")


if __name__ == "__main__":
    leadlag()
    deep_limits()
