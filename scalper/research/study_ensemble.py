"""Исследование 6: устойчивость тренда и керри. Ансамбли без подбора лучшего параметра, удвоенные издержки,
случайные половины выборки инструментов, лишний день задержки исполнения, расчёт для депозита 170 USDT."""
import numpy as np
import pandas as pd

from research.universe import panel

SPLIT, TARGET, PPY = "2024-01-01", 0.50, 365
close, fund = panel("1D")
ret = close.pct_change()
vol = ret.ewm(span=30, min_periods=20).std() * np.sqrt(PPY)


def trend_sig(c):
    parts = [np.sign(c / c.shift(L) - 1) for L in (20, 40, 60)]
    parts += [np.sign(c - (c.rolling(N).max() + c.rolling(N).min()) / 2) for N in (20, 55)]
    return sum(parts) / len(parts)


def carry_sig(c, f, active):
    out = 0
    for L in (7, 30):
        rk = f.rolling(L).mean().where(active).rank(axis=1, pct=True)
        out = out + ((rk < 1 / 3).astype(float) - (rk > 2 / 3).astype(float))
    return out / 2


def pnl(sig, cols, cost=0.0006, lag=1, gross_mult=1.0):
    c, f, r, v = close[cols], fund[cols], ret[cols], vol[cols]
    active = c.notna() & v.notna()
    n = active.sum(axis=1).clip(lower=1)
    s = sig(c, f, active) if sig is carry_sig else sig(c)
    w = (s * (TARGET / v).clip(upper=3.0).div(n, axis=0)).where(active, 0.0).fillna(0.0) * gross_mult
    wl = w.shift(lag).fillna(0.0)
    net = (wl * r.fillna(0.0)).sum(axis=1) - (wl * f).sum(axis=1) - (w.diff().abs().sum(axis=1) * cost).shift(lag).fillna(0.0)
    return net[c.index >= c.index[0] + pd.Timedelta(days=200)], w


def st(x):
    eq = (1 + x).cumprod()
    return (eq.iloc[-1] ** (PPY / len(x)) - 1) * 100, x.mean() / x.std() * np.sqrt(PPY), x.std() * np.sqrt(PPY) * 100, (1 - eq / eq.cummax()).max() * 100


def line(name, x):
    i, o = st(x[:SPLIT]), st(x[SPLIT:])
    ys = " ".join(f"{st(x[x.index.year == y])[0]:>+5.0f}" for y in sorted(set(x.index.year)))
    print(f"{name:44}| {i[0]:>7.1f}{i[1]:>6.2f}{i[3]:>5.0f} | {o[0]:>7.1f}{o[1]:>6.2f}{o[2]:>5.0f}{o[3]:>5.0f} | {ys}")


cols = list(close.columns)
print(f"{'вариант':44}| {'IS г%':>7}{'Sh':>6}{'DD':>5} | {'OOS г%':>7}{'Sh':>6}{'vol':>5}{'DD':>5} | доход по годам, % " + " ".join(str(y)[2:] for y in sorted(set(close.index.year))))
t, wt = pnl(trend_sig, cols)
c, wc = pnl(carry_sig, cols)
line("ТРЕНД ансамбль (5 правил)", t)
line("КЕРРИ ансамбль (7д+30д)", c)
line("ТРЕНД, издержки x2 (12 б.п.)", pnl(trend_sig, cols, cost=0.0012)[0])
line("КЕРРИ, издержки x2 (12 б.п.)", pnl(carry_sig, cols, cost=0.0012)[0])
line("ТРЕНД, исполнение на день позже", pnl(trend_sig, cols, lag=2)[0])
line("КЕРРИ, исполнение на день позже", pnl(carry_sig, cols, lag=2)[0])
rng = np.random.default_rng(7)
for k in range(3):
    perm = rng.permutation(cols)
    a, b = list(perm[:15]), list(perm[15:])
    line(f"ТРЕНД, случайная половина {k + 1}A / B", pnl(trend_sig, a)[0]); line("", pnl(trend_sig, b)[0])
    line(f"КЕРРИ, случайная половина {k + 1}A / B", pnl(carry_sig, a)[0]); line("", pnl(carry_sig, b)[0])
old = [s for s in cols if close[s].first_valid_index() < pd.Timestamp("2020-03-01")]
line(f"ТРЕНД, только {len(old)} инстр., торговавшихся с 01.2020", pnl(trend_sig, old)[0])
line(f"КЕРРИ, только {len(old)} инстр., торговавшихся с 01.2020", pnl(carry_sig, old)[0])
kc = c * (t.std() / c.std())                       # керри, приведённый к волатильности тренда
combo = 0.5 * t + 0.5 * kc
line("КОМБО 50/50 (равный риск)", combo)
print(f"\nкорреляция тренд/керри: {t.corr(c):+.2f}; плечо керри для равного риска: x{t.std() / c.std():.1f}")
print(f"средняя валовая экспозиция: тренд {wt.abs().sum(axis=1).mean():.2f}x, керри {wc.abs().sum(axis=1).mean():.2f}x капитала; "
      f"позиций одновременно: тренд {(wt.abs() > 0).sum(axis=1).mean():.0f}, керри {(wc.abs() > 0).sum(axis=1).mean():.0f}")
# бутстрэп: доверительный интервал Sharpe за весь период (блоки по 20 дней)
for name, x in (("ТРЕНД", t), ("КЕРРИ", c), ("КОМБО", combo)):
    v = x.to_numpy(); nb = len(v) // 20
    blocks = v[:nb * 20].reshape(nb, 20)
    sh = [(lambda y: y.mean() / y.std() * np.sqrt(PPY))(blocks[rng.integers(0, nb, nb)].ravel()) for _ in range(2000)]
    print(f"{name}: Sharpe за весь период {v.mean() / v.std() * np.sqrt(PPY):.2f}, 90% интервал [{np.percentile(sh, 5):.2f}; {np.percentile(sh, 95):.2f}], P(Sharpe<=0) = {np.mean(np.array(sh) <= 0) * 100:.1f}%")
o = combo[SPLIT:]
print(f"\nДепозит 170 USDT, КОМБО без доп. плеча: ожидаемый доход ~{170 * st(combo)[0] / 100:.0f} USDT/год (за весь период), "
      f"OOS {170 * st(o)[0] / 100:.0f} USDT/год; типичная позиция {170 * wt.abs().sum(axis=1).mean() / max((wt.abs() > 0).sum(axis=1).mean(), 1):.1f} USDT")
