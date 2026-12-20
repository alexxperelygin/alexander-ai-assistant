"""Бэктест концентрированного портфеля Тренд + Керри на часовых свечах.

Моделируется то, что упрощённое исследование не учитывало:
  * дискретные лоты, minQty и minNotional биржи при депозите 170 USDT;
  * комиссия taker + проскальзывание на каждый ордер, фактические ставки финансирования по событиям;
  * задержка исполнения относительно расчёта сигнала (часы);
  * кросс-маржа: начальная и поддерживающая маржа, проверка ликвидации по худшим ценам часа
    (лонги по low, шорты по high одновременно — заведомо пессимистично);
  * Kill-Switch по просадке, как в боевом раннере.
Сигналы, аллокатор и план ребалансировки — те же функции, что исполняет run_portfolio.py.

  python -m backtest.portfolio_bt                 # базовый расчёт + проверки устойчивости
  python -m backtest.portfolio_bt --exchange binance --leverage 2.5 --quick
"""
from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio import signals as S
from portfolio.allocator import cap_by_margin, cap_by_vol, plan_rebalance, target_weights, to_lots
from portfolio.config import PortfolioCfg
from portfolio.specs import instruments as spec_instruments

SPLIT = "2024-01-01"
HOUR = pd.Timedelta(hours=1)


@dataclass
class Market:
    """Часовые данные: массивы [час, инструмент]."""
    symbols: list[str]
    index: pd.DatetimeIndex
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    f: np.ndarray            # ставка финансирования, начисляемая в начале часа (0, если события нет)

    def daily(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        close = pd.DataFrame(self.c, index=self.index, columns=self.symbols).resample("1D").last()
        fund = pd.DataFrame(self.f, index=self.index, columns=self.symbols).resample("1D").sum()
        return close, fund.where(close.notna(), 0.0)


def load_market(symbols: list[str], start: str = "2020-01", end: str = "2026-11") -> Market:
    from research.klines import load
    from research.universe import funding
    ks, fs = {}, {}
    for s in symbols:
        k = load(s, "1h", start, end)
        ks[s] = k.set_index(pd.to_datetime(k["t"], unit="ms"))[["o", "h", "l", "c"]]
        ev = funding(s)
        fs[s] = ev.groupby(level=0).sum()
    idx = pd.date_range(min(k.index[0] for k in ks.values()), max(k.index[-1] for k in ks.values()), freq="1h")
    arr = {x: np.column_stack([ks[s][x].reindex(idx).to_numpy() for s in symbols]) for x in "ohlc"}
    f = np.column_stack([fs[s].reindex(idx).fillna(0.0).to_numpy() for s in symbols])
    return Market(symbols, idx, arr["o"], arr["h"], arr["l"], arr["c"], f)


@dataclass
class Result:
    equity: pd.Series                 # дневной капитал
    trades: int = 0
    fees: float = 0.0
    funding: float = 0.0              # получено (+) / уплачено (-)
    turnover: float = 0.0
    liquidated: pd.Timestamp | None = None
    killed: pd.Timestamp | None = None
    max_margin_ratio: float = 0.0     # максимум поддерж. маржа / капитал по худшим ценам часа
    min_liq_distance: float = float("inf")
    avg_positions: float = 0.0
    avg_pos_notional: float = 0.0
    avg_gross: float = 0.0
    skipped: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, int] = field(default_factory=dict)


def run(mkt: Market, cfg: PortfolioCfg, *, profile: str = "bingx", lag_hours: int = 1, cost_mult: float = 1.0,
        slippage: float = 0.0003, kill: bool = True, start: str | None = None, end: str | None = None) -> Result:
    syms = mkt.symbols
    n = len(syms)
    cfg = cfg.model_copy(update={"universe": syms})
    close_d, fund_d = mkt.daily()
    vol = S.realized_vol(close_d)
    active = close_d.notna() & vol.notna()
    trend = S.trend_score(close_d, cfg.trend_lookbacks, cfg.channel_lookbacks)
    strength = S.trend_strength(close_d, vol, max(cfg.trend_lookbacks))
    carry = S.carry_score(fund_d, active, cfg.carry_lookbacks)
    rets_d = close_d.pct_change(fill_method=None)
    day_pos = {d: i for i, d in enumerate(close_d.index)}
    T, ST, CA, VO = trend.to_numpy(), strength.to_numpy(), carry.to_numpy(), vol.to_numpy()
    ref = {s: float(np.nanmedian(mkt.c[:, j])) for j, s in enumerate(syms)}
    ins = spec_instruments(profile, syms, ref)

    cost = (cfg.taker_fee + slippage) * cost_mult
    equity = cfg.start_equity
    peak = equity
    q = np.zeros(n)
    last = np.full(n, np.nan)
    res = Result(equity=pd.Series(dtype=float))
    days, eqs = [], []
    halted = False
    flatten_next = False
    prev_legs: dict | None = None
    npos_sum = gross_sum = samples = 0
    i0 = mkt.index.searchsorted(pd.Timestamp(start)) if start else 0
    i1 = mkt.index.searchsorted(pd.Timestamp(end)) if end else len(mkt.index)
    exec_hour, extra_days = lag_hours % 24, lag_hours // 24

    for i in range(i0, i1):
        t = mkt.index[i]
        o, hi, lo, c = mkt.o[i], mkt.h[i], mkt.l[i], mkt.c[i]
        held = q != 0
        if held.any():
            px = np.where(np.isnan(o), last, o)
            equity += float(np.nansum(q * (px - last)))
            last = np.where(held, px, last)
            fr = mkt.f[i]
            if fr.any():                                   # лонг платит при положительной ставке
                pay = float(np.nansum(q * px * fr))
                equity -= pay
                res.funding -= pay

        def trade(j: int, dq: float, price: float) -> None:
            nonlocal equity
            notional = abs(dq) * price
            fee = notional * cost
            equity -= fee
            res.fees += fee
            res.turnover += notional
            res.trades += 1
            q[j] += dq
            if abs(q[j]) < 1e-12:
                q[j] = 0.0
            last[j] = price

        if flatten_next:
            for j in np.nonzero(q)[0]:
                trade(j, -q[j], last[j] if np.isnan(o[j]) else o[j])
            flatten_next, halted = False, True

        if not halted and t.hour == exec_hour:
            di = day_pos.get(t.normalize() - pd.Timedelta(days=1 + extra_days))
            if di is not None and equity > 0:
                row = lambda a: {s: float(a[di, j]) for j, s in enumerate(syms) if not np.isnan(o[j])}
                w, prev_legs = target_weights(cfg, row(T), row(ST), row(CA), row(VO), prev_legs)
                w, _ = cap_by_vol(cfg, w, rets_d.iloc[max(0, di + 1 - cfg.vol_window):di + 1])
                w, _ = cap_by_margin(cfg, w)
                prices = {s: float(o[j]) for j, s in enumerate(syms) if not np.isnan(o[j])}
                cur = {s: float(q[j]) for j, s in enumerate(syms) if q[j]}
                tgt, skipped = to_lots(w, equity, prices, ins, cur, cfg.rebalance_band)
                for s in skipped:
                    res.skipped[s] = res.skipped.get(s, 0) + 1
                for od in plan_rebalance(cfg, equity, cur, tgt, prices, ins):
                    res.reasons[od.reason] = res.reasons.get(od.reason, 0) + 1
                    trade(syms.index(od.symbol), od.qty if od.side == "BUY" else -od.qty, prices[od.symbol])

        held = q != 0
        if held.any():
            worst = np.where(q > 0, lo, hi)
            worst = np.where(np.isnan(worst), last, worst)
            eq_w = equity + float(np.sum(np.where(held, q * (worst - last), 0.0)))
            gross_w = float(np.sum(np.where(held, np.abs(q) * worst, 0.0)))
            mm = gross_w * cfg.mmr
            ratio = mm / eq_w if eq_w > 0 else float("inf")
            res.max_margin_ratio = max(res.max_margin_ratio, ratio)
            res.min_liq_distance = min(res.min_liq_distance, max(0.0, (eq_w - mm) / gross_w))
            if eq_w <= mm:
                res.liquidated, equity = t, 0.0
                q[:] = 0.0
                halted = True
            else:
                px = np.where(np.isnan(c), last, c)
                equity += float(np.sum(np.where(held, q * (px - last), 0.0)))
                last = np.where(held, px, last)
                gross = float(np.sum(np.abs(q[held]) * last[held]))
                npos_sum += int(held.sum()); gross_sum += gross; samples += 1
                if kill and not halted:
                    peak = max(peak, equity) if cfg.kill_from_peak else peak
                    if equity <= peak * (1 - cfg.max_drawdown_pct / 100):
                        res.killed, flatten_next = t, True
        if t.hour == 23:
            days.append(t.normalize()); eqs.append(equity)
    res.equity = pd.Series(eqs, index=pd.DatetimeIndex(days))
    if samples:
        res.avg_positions = npos_sum / samples
        res.avg_gross = gross_sum / samples
        res.avg_pos_notional = gross_sum / max(npos_sum, 1)
    return res


def stats(eq: pd.Series) -> dict:
    """Годовая доходность %, Sharpe, волатильность %, максимальная просадка %."""
    if len(eq) < 30 or eq.iloc[0] <= 0:
        return {"cagr": float("nan"), "sharpe": float("nan"), "vol": float("nan"), "dd": float("nan")}
    r = eq.pct_change().dropna()
    years = len(eq) / 365
    cagr = ((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1) * 100 if eq.iloc[-1] > 0 else -100.0
    sd = r.std()
    return {"cagr": cagr, "sharpe": r.mean() / sd * math.sqrt(365) if sd > 0 else 0.0, "vol": sd * math.sqrt(365) * 100,
            "dd": float((1 - eq / eq.cummax()).max() * 100)}


def by_year(eq: pd.Series) -> dict[int, float]:
    out, prev = {}, eq.iloc[0]
    for y, g in eq.groupby(eq.index.year):
        out[int(y)] = (g.iloc[-1] / prev - 1) * 100 if prev > 0 else float("nan")
        prev = g.iloc[-1]
    return out


def line(name: str, r: Result) -> str:
    eq = r.equity
    a, i, o = stats(eq), stats(eq[:SPLIT]), stats(eq[SPLIT:])
    stop = f"ЛИКВИДАЦИЯ {r.liquidated:%Y-%m-%d}" if r.liquidated is not None else \
           f"kill {r.killed:%Y-%m-%d}" if r.killed is not None else "-"
    return (f"{name:38}|{eq.iloc[-1]:>8.0f}|{a['cagr']:>+7.1f}{a['sharpe']:>6.2f}{a['dd']:>5.0f} |{i['sharpe']:>6.2f}"
            f"{o['cagr']:>+7.1f}{o['sharpe']:>6.2f}{o['dd']:>5.0f} |{r.trades:>6}{r.fees:>7.0f}{r.funding:>+7.0f} |"
            f"{r.max_margin_ratio * 100:>5.1f}{r.min_liq_distance * 100:>6.0f} | {stop}")


HEAD = (f"{'вариант':38}|{'итог $':>8}|{'год %':>7}{'Sh':>6}{'DD':>5} |{'Sh IS':>6}{'OOS %':>7}{'Sh':>6}{'DD':>5} |"
        f"{'сделок':>6}{'комис':>7}{'фанд':>7} |{'MM%':>5}{'до лик':>6} | остановка")


def rolling(mkt: Market, cfg: PortfolioCfg, profile: str, months: int = 12) -> str:
    """Старт в каждый квартал: что происходит с депозитом за 12 месяцев."""
    starts = pd.date_range(mkt.index[0] + pd.Timedelta(days=180), mkt.index[-1] - pd.DateOffset(months=months), freq="3MS")
    fin, killed, liq = [], [], 0
    for s in starts:
        r = run(mkt, cfg, profile=profile, start=str(s.date()), end=str((s + pd.DateOffset(months=months)).date()))
        fin.append(r.equity.iloc[-1])
        liq += r.liquidated is not None
        if r.killed is not None:
            killed.append((r.killed - s).days / 30)
    e0 = cfg.start_equity
    return (f"{len(starts):>7}{len(killed) / len(starts) * 100:>8.0f}{liq:>6}{np.median(fin):>10.0f}{min(fin):>9.0f}{max(fin):>9.0f}"
            f"{np.mean([x > e0 for x in fin]) * 100:>9.0f}" + (f"{np.mean(killed):>10.1f}" if killed else f"{'-':>10}"))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exchange", choices=["bingx", "binance"], default="bingx")
    ap.add_argument("--leverage", type=float, default=None, help="потолок валового плеча (по умолчанию из params.yaml)")
    ap.add_argument("--target-vol", type=float, default=None, help="потолок годовой волатильности, доля; 0 = выключить")
    ap.add_argument("--quick", action="store_true", help="только базовый расчёт")
    a = ap.parse_args()
    from config.settings import load_params
    params = load_params()
    cfg = params.portfolio
    if a.leverage:
        cfg = cfg.model_copy(update={"gross_leverage": a.leverage})
    if a.target_vol is not None:
        cfg = cfg.model_copy(update={"target_vol": a.target_vol or None})
    mkt = load_market(cfg.universe)
    start = str((mkt.index[0] + pd.Timedelta(days=90)).date())
    tv = f"{cfg.target_vol * 100:.0f}% годовых" if cfg.target_vol else "выключен"
    print(f"Данные: {len(mkt.symbols)} инструментов, часовые свечи {mkt.index[0]:%Y-%m-%d} .. {mkt.index[-1]:%Y-%m-%d}; "
          f"расчёт с {start}; IS до {SPLIT}, OOS после.")
    print(f"Депозит {cfg.start_equity:.0f} USDT; {cfg.n_trend} слота тренда + {cfg.n_carry}L/{cfg.n_carry}S керри; потолок валового плеча "
          f"{cfg.gross_leverage}x (слот до {cfg.slot_weight * cfg.start_equity:.1f} USDT); потолок волатильности портфеля: {tv};\n"
          f"биржевое плечо {cfg.exchange_leverage}x {cfg.margin_mode}; лоты: {a.exchange}; taker {cfg.taker_fee * 1e4:.0f} б.п. + проскальзывание "
          f"3 б.п.; исполнение через 1 ч после сигнала; Kill-Switch: просадка {cfg.max_drawdown_pct:.0f}% от "
          f"{'максимума капитала' if cfg.kill_from_peak else 'депозита'}.\n")
    other = "binance" if a.exchange == "bingx" else "bingx"
    R = lambda c=cfg, **kw: run(mkt, c, **{"profile": a.exchange, "start": start, **kw})
    upd = lambda **kw: cfg.model_copy(update=kw)
    g, ns = cfg.gross_leverage, cfg.n_slots
    base = R()
    print(HEAD)
    print(line("БАЗА (как в бою, с Kill-Switch)", base))
    nokill = R(kill=False)
    print(line("БАЗА без Kill-Switch", nokill))
    print("\nДоходность по годам, %: " + "  ".join(f"{k}: {v:+.0f}" for k, v in by_year(base.equity).items()))
    print(f"Позиций одновременно в среднем {base.avg_positions:.1f}; средний номинал позиции {base.avg_pos_notional:.1f} USDT; "
          f"среднее валовое плечо {base.avg_gross / max(base.equity.mean(), 1e-9):.2f}x; сделок {base.trades} "
          f"({base.trades / (len(base.equity) / 365):.0f} в год); комиссии и проскальзывание {base.fees:.1f} USDT; "
          f"финансирование {base.funding:+.1f} USDT.")
    if base.skipped:
        print("Дней, когда позиция не открыта из-за минимального лота биржи: "
              + ", ".join(f"{s[:-4]} {k}" for s, k in sorted(base.skipped.items(), key=lambda x: -x[1])))
    first = run(mkt, cfg, profile=a.exchange, start="2025-01-01")
    print(f"Старт 2025-01-01 с {cfg.start_equity:.0f} USDT -> {first.equity.iloc[-1]:.1f} USDT к {first.equity.index[-1]:%Y-%m-%d}: "
          f"средний номинал позиции {first.avg_pos_notional:.1f} USDT, сделок {first.trades}, комиссии {first.fees:.1f} USDT, "
          f"финансирование {first.funding:+.1f} USDT, макс. просадка {stats(first.equity)['dd']:.0f}%.")
    out = Path(params.data_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"base": base.equity, "no_kill": nokill.equity}).to_csv(out / f"portfolio_equity_{a.exchange}.csv")
    if a.quick:
        return
    print("\n--- Размер риска: потолок волатильности и плечо (все с Kill-Switch) ---\n" + HEAD)
    for v in (0.10, 0.15, 0.20, 0.30):
        print(line(f"потолок волатильности {v * 100:.0f}%", R(upd(target_vol=v))))
    for lv in (1.0, 2.0, 2.5, 3.0):
        c = upd(target_vol=None, gross_leverage=lv)
        print(line(f"без потолка, плечо {lv}x, с Kill-Switch", R(c)))
        print(line(f"без потолка, плечо {lv}x, без Kill-Switch", R(c, kill=False)))
    print("\n--- Устойчивость базовой конфигурации ---\n" + HEAD)
    print(line("только ТРЕНД", R(upd(n_carry=0, gross_leverage=g * cfg.n_trend / ns))))
    print(line("только КЕРРИ", R(upd(n_trend=0, gross_leverage=g * 2 * cfg.n_carry / ns))))
    print(line("издержки x2", R(cost_mult=2.0)))
    print(line("исполнение сразу (лаг 0 ч)", R(lag_hours=0)))
    print(line("исполнение через 6 ч", R(lag_hours=6)))
    print(line("исполнение через сутки (лаг 25 ч)", R(lag_hours=25)))
    print(line("без vol-масштаба слотов", R(upd(vol_scaling=False))))
    print(line("порог тренда 1.0 (все 5 правил)", R(upd(trend_min_score=1.0))))
    print(line("порог тренда 0.2 (3 из 5)", R(upd(trend_min_score=0.2))))
    print(line("3 слота тренда + 1L/1S керри", R(upd(n_trend=3, n_carry=1))))
    print(line("полоса ребалансировки 10%", R(upd(rebalance_band=0.10))))
    print(line("полоса ребалансировки 50%", R(upd(rebalance_band=0.50))))
    print(line(f"лоты {other}", run(mkt, cfg, profile=other, start=start)))
    for drop in (["BTCUSDT", "ETHUSDT"], ["SOLUSDT", "DOGEUSDT"], ["BNBUSDT", "XRPUSDT", "AVAXUSDT"]):
        keep = [s for s in mkt.symbols if s not in drop]
        j = [mkt.symbols.index(s) for s in keep]
        sub = Market(keep, mkt.index, mkt.o[:, j], mkt.h[:, j], mkt.l[:, j], mkt.c[:, j], mkt.f[:, j])
        print(line(f"без {'/'.join(s[:-4] for s in drop)}", run(sub, cfg, profile=a.exchange, start=start)))
    old = ["BTCUSDT", "ETHUSDT", "BCHUSDT", "XRPUSDT", "EOSUSDT", "LTCUSDT", "TRXUSDT", "ETCUSDT", "LINKUSDT", "XLMUSDT"]
    try:
        m2 = load_market(old)
        print(line("10 старейших перпов (в т.ч. EOS, XLM)", run(m2, cfg, profile=a.exchange, start=start)))
    except Exception as e:                                   # нет кэша и сети
        print(f"10 старейших перпов: данные недоступны ({e})")
    print("\nMM% — максимум поддерживающей маржи к капиталу по худшим ценам часа (100 = ликвидация); "
          "«до лик» — минимальный запас хода против всех позиций сразу, % цены.")
    print("\n--- Старт в каждый квартал, горизонт 12 месяцев, депозит 170 USDT ---")
    print(f"{'конфигурация':34}{'стартов':>7}{'kill, %':>8}{'ликв.':>6}{'медиана $':>10}{'худший $':>9}{'лучший $':>9}{'в плюсе %':>9}{'мес до kill':>11}")
    for name, c in ((f"БАЗА ({a.exchange})", cfg), (f"БАЗА, лоты {other}", None), ("потолок волатильности 15%", upd(target_vol=0.15)),
                    ("потолок волатильности 20%", upd(target_vol=0.20)), ("без потолка, плечо 2x", upd(target_vol=None, gross_leverage=2.0)),
                    ("без потолка, плечо 3x", upd(target_vol=None, gross_leverage=3.0))):
        print(f"{name:34}" + (rolling(mkt, cfg, other) if c is None else rolling(mkt, c, a.exchange)))


if __name__ == "__main__":
    main()
