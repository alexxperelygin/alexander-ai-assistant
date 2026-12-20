"""Портфель Тренд+Керри: сигналы, аллокатор на 170 USDT, округление лотов, маржа, бэктест-движок."""
import math

import numpy as np
import pandas as pd
import pytest

from backtest.portfolio_bt import Market, run
from core.exchange.base import Instrument
from portfolio import signals as S
from portfolio.allocator import (cap_by_margin, cap_by_vol, min_order_notional, plan_rebalance, portfolio_vol,
                                 target_weights, to_lots)
from portfolio.config import PortfolioCfg
from portfolio.margin import liq_price_cross, liq_price_isolated, margin_alerts, margin_state
from portfolio.specs import instruments as spec_instruments
from risk.kill_switch import KillSwitch

UNI = PortfolioCfg().universe
PRICES = {"BTCUSDT": 46000.0, "ETHUSDT": 1500.0, "SOLUSDT": 60.0, "BNBUSDT": 450.0, "XRPUSDT": 0.78,
          "DOGEUSDT": 0.049, "ADAUSDT": 0.13, "AVAXUSDT": 6.0, "LINKUSDT": 7.9, "LTCUSDT": 43.8}
BINGX = spec_instruments("bingx", UNI, PRICES)
BINANCE = spec_instruments("binance", UNI, PRICES)
CFG = PortfolioCfg(target_vol=None, vol_scaling=False)       # полные слоты: 170 * 2.0 / 8 = 42.5 USDT


def frames(days=120, up=("BTCUSDT", "ETHUSDT"), down=("SOLUSDT",)):
    idx = pd.date_range("2026-01-01", periods=days, freq="1D")
    rng = np.random.default_rng(1)
    close = {}
    for s in UNI:
        drift = 0.01 if s in up else -0.01 if s in down else 0.0
        close[s] = PRICES[s] * np.exp(np.cumsum(drift + rng.normal(0, 0.005, days)))
    return pd.DataFrame(close, index=idx)


# ---------------------------------------------------------------- сигналы
def test_trend_score_sign_and_warmup():
    close = frames()
    t = S.trend_score(close)
    assert t.iloc[-1]["BTCUSDT"] == 1.0 and t.iloc[-1]["SOLUSDT"] == -1.0
    assert t.iloc[:60].isna().all().all()                    # до 60 дней истории сигнала нет
    assert set(np.unique(t.dropna().to_numpy())) <= {-1.0, -0.6, -0.2, 0.2, 0.6, 1.0}


def test_carry_score_ranks_funding():
    close = frames()
    fund = pd.DataFrame(0.0001, index=close.index, columns=UNI)
    fund["DOGEUSDT"], fund["ADAUSDT"] = 0.001, -0.0005
    c = S.carry_score(fund, close.notna()).iloc[-1]
    assert c.idxmax() == "DOGEUSDT" and c.idxmin() == "ADAUSDT"


def test_daily_funding_sums_events_of_any_interval():
    idx = pd.date_range("2026-01-01", periods=2, freq="1D")
    ev = pd.Series([0.0001] * 3 + [0.0002] * 6, index=list(pd.date_range("2026-01-01", periods=3, freq="8h"))
                   + list(pd.date_range("2026-01-02", periods=6, freq="4h")))
    assert S.daily_funding(ev, idx).tolist() == pytest.approx([0.0003, 0.0012])


# ---------------------------------------------------------------- аллокатор
def sig(trend=None, carry=None, vol=None):
    t = {s: 0.2 for s in UNI} | (trend or {})
    c = {s: 0.5 for s in UNI} | (carry or {})
    v = {s: 0.6 for s in UNI} | (vol or {})
    return t, {s: abs(x) for s, x in t.items()}, c, v


def test_slot_is_42_5_usdt_at_170_and_2x():
    assert CFG.n_slots == 8 and CFG.slot_weight * 170 == pytest.approx(42.5)


def test_selects_top4_trend_and_2x2_carry():
    t, st, c, v = sig(trend={"BTCUSDT": 1.0, "ETHUSDT": 1.0, "SOLUSDT": -1.0, "BNBUSDT": 0.6, "XRPUSDT": -0.6},
                      carry={"ADAUSDT": 0.05, "LTCUSDT": 0.1, "DOGEUSDT": 0.95, "LINKUSDT": 0.9})
    st["BNBUSDT"], st["XRPUSDT"] = 2.0, 1.0                  # при равной оценке выигрывает более сильный тренд
    w, legs = target_weights(CFG, t, st, c, v)
    assert set(legs["trend"]) == {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"}
    assert legs["trend"]["SOLUSDT"] < 0 < legs["trend"]["BTCUSDT"]
    assert {s for s, x in legs["carry"].items() if x > 0} == {"ADAUSDT", "LTCUSDT"}      # низкая ставка -> лонг
    assert {s for s, x in legs["carry"].items() if x < 0} == {"DOGEUSDT", "LINKUSDT"}    # высокая -> шорт
    assert len(w) == 8 and sum(abs(x) for x in w.values()) == pytest.approx(2.0)
    assert all(20 <= abs(x) * 170 <= 50 for x in w.values())  # каждая позиция 20-50 USDT


def test_weak_trend_leaves_slots_in_cash():
    t, st, c, v = sig(trend={"BTCUSDT": 1.0})
    w, legs = target_weights(CFG.model_copy(update={"n_carry": 0}), t, st, c, v)
    assert list(legs["trend"]) == ["BTCUSDT"] and sum(abs(x) for x in w.values()) == pytest.approx(0.5)


def test_trend_and_carry_net_on_same_symbol():
    t, st, c, v = sig(trend={"DOGEUSDT": 1.0}, carry={"DOGEUSDT": 0.99, "LINKUSDT": 0.9, "ADAUSDT": 0.1, "LTCUSDT": 0.05})
    w, _ = target_weights(CFG, t, st, c, v)
    assert "DOGEUSDT" not in w                                # лонг тренда и шорт керри взаимно гасятся


def test_incumbent_keeps_slot_on_tie():
    t, st, c, v = sig(trend={s: 1.0 for s in UNI[:6]})
    st = {s: float(i) for i, s in enumerate(UNI)}             # самые сильные — последние из шести
    cfg = CFG.model_copy(update={"n_carry": 0})
    fresh, _ = target_weights(cfg, t, st, c, v)
    assert set(fresh) == set(UNI[2:6])
    held, _ = target_weights(cfg, t, st, c, v, {"trend": {UNI[0]: 0.25, UNI[1]: 0.25}, "carry": {}})
    assert {UNI[0], UNI[1]} <= set(held)                      # действующие позиции не вытесняются при равной оценке


def test_carry_buffer_keeps_position_within_k_plus_one():
    carry = {s: i / 10 for i, s in enumerate(UNI)}            # ранги по порядку: UNI[0] самая низкая ставка
    t, st, c, v = sig(carry=carry)
    cfg = CFG.model_copy(update={"n_trend": 0})
    prev = {"trend": {}, "carry": {UNI[2]: 0.25, UNI[7]: -0.25}}
    _, legs = target_weights(cfg, t, st, c, v, prev)
    assert UNI[2] in legs["carry"] and legs["carry"][UNI[2]] > 0     # 3-й по рангу удержан
    assert UNI[7] in legs["carry"] and legs["carry"][UNI[7]] < 0
    assert sum(1 for x in legs["carry"].values() if x > 0) == 2 and sum(1 for x in legs["carry"].values() if x < 0) == 2


def test_vol_cap_shrinks_but_never_inflates():
    rets = frames().pct_change().dropna()
    w = {"BTCUSDT": 0.25, "ETHUSDT": 0.25, "SOLUSDT": -0.25}
    v = portfolio_vol(w, rets)
    assert v > 0
    capped, k = cap_by_vol(CFG.model_copy(update={"target_vol": v / 2}), w, rets)
    assert k == pytest.approx(0.5) and portfolio_vol(capped, rets) == pytest.approx(v / 2)
    same, k2 = cap_by_vol(CFG.model_copy(update={"target_vol": v * 3}), w, rets)
    assert k2 == 1.0 and same == w


def test_margin_cap_scales_weights():
    cfg = CFG.model_copy(update={"exchange_leverage": 2, "max_margin_usage_pct": 50})   # предел gross = 1.0
    w, k = cap_by_margin(cfg, {"BTCUSDT": 1.0, "ETHUSDT": -1.0})
    assert k == pytest.approx(0.5) and sum(abs(x) for x in w.values()) == pytest.approx(1.0)
    assert cap_by_margin(CFG, {"BTCUSDT": 1.0})[1] == 1.0


# ---------------------------------------------------------------- лоты
def test_lot_rounding_bingx_170():
    w = {s: 0.25 for s in UNI}
    q, skipped = to_lots(w, 170.0, PRICES, BINGX)
    assert not skipped
    assert q["BTCUSDT"] == pytest.approx(0.0009)              # 42.5 / 46000 = 0.000924 -> вниз до 0.0001
    assert q["ETHUSDT"] == pytest.approx(0.02)                # 0.0283 -> 0.02
    assert q["DOGEUSDT"] == 867 and q["XRPUSDT"] == 54 and q["AVAXUSDT"] == 7
    for s, x in q.items():
        ins = BINGX[s]
        assert x * PRICES[s] <= 42.5 + 1e-9                   # округление только вниз: маржа не превышается
        assert x >= ins.min_qty and x * PRICES[s] >= ins.min_notional
        assert math.isclose(x / ins.step, round(x / ins.step), abs_tol=1e-6)


def test_binance_btc_min_notional_blocks_small_slot():
    q, skipped = to_lots({"BTCUSDT": 0.25, "ETHUSDT": 0.25, "XRPUSDT": -0.25}, 170.0, PRICES, BINANCE)
    assert "BTCUSDT" in skipped and "минимума биржи" in skipped["BTCUSDT"]     # 42.5 < 100 USDT
    assert q["ETHUSDT"] == pytest.approx(0.028) and q["XRPUSDT"] == pytest.approx(-54.4)


def test_tiny_weight_is_skipped_not_rounded_up():
    q, skipped = to_lots({"DOGEUSDT": 0.01}, 170.0, PRICES, BINGX)   # 1.7 USDT < min 41 DOGE = 2.0 USDT
    assert q == {} and "DOGEUSDT" in skipped


def test_min_lot_hysteresis_holds_existing_position():
    ins = BINGX["DOGEUSDT"]
    assert min_order_notional(ins, PRICES["DOGEUSDT"]) == pytest.approx(41 * 0.049)
    w = {"DOGEUSDT": 0.009}                                   # цель 31 DOGE: ниже минимума 41, но выше половины
    q, skipped = to_lots(w, 170.0, PRICES, BINGX, current={"DOGEUSDT": 41.0})
    assert q == {"DOGEUSDT": 41.0} and not skipped
    q, skipped = to_lots({"DOGEUSDT": 0.003}, 170.0, PRICES, BINGX, current={"DOGEUSDT": 41.0})
    assert q == {} and "DOGEUSDT" in skipped                  # цель упала ниже половины минимума — закрываем


def test_band_keeps_position_when_target_moves_little():
    cur = {"XRPUSDT": 50.0}
    q, _ = to_lots({"XRPUSDT": 0.25}, 170.0, PRICES, BINGX, cur, band=0.25)   # цель 54.5: отклонение 8%
    assert q["XRPUSDT"] == 50.0
    q, _ = to_lots({"XRPUSDT": 0.40}, 170.0, PRICES, BINGX, cur, band=0.25)   # цель 87: отклонение 43%
    assert q["XRPUSDT"] == 87.0


# ---------------------------------------------------------------- план ребалансировки
def test_plan_reductions_first_and_flip():
    cur = {"BTCUSDT": 0.0009, "ETHUSDT": 0.02, "XRPUSDT": 54.0, "SOLUSDT": 0.7}
    tgt = {"ETHUSDT": -0.02, "XRPUSDT": 20.0, "SOLUSDT": 0.7, "DOGEUSDT": 867.0}
    plan = plan_rebalance(CFG, 170.0, cur, tgt, PRICES, BINGX)
    by = {o.symbol: o for o in plan}
    assert [o.reduce_only for o in plan] == sorted((o.reduce_only for o in plan), reverse=True)   # сокращения первыми
    assert by["BTCUSDT"].side == "SELL" and by["BTCUSDT"].reduce_only and by["BTCUSDT"].reason == "закрытие"
    assert by["XRPUSDT"].qty == 34 and by["XRPUSDT"].reduce_only
    assert by["ETHUSDT"].side == "SELL" and by["ETHUSDT"].qty == pytest.approx(0.04) and not by["ETHUSDT"].reduce_only
    assert by["DOGEUSDT"].side == "BUY" and by["DOGEUSDT"].reason == "открытие"
    assert "SOLUSDT" not in by


def test_plan_skips_small_adjustment_but_always_closes():
    plan = plan_rebalance(CFG, 170.0, {"XRPUSDT": 54.0}, {"XRPUSDT": 50.0}, PRICES, BINGX)
    assert plan == []                                         # 7% < полосы 25%
    plan = plan_rebalance(CFG, 170.0, {"XRPUSDT": 1.0}, {}, PRICES, BINGX)
    assert len(plan) == 1 and plan[0].reduce_only             # закрытие даже ниже minNotional (reduce-only)


def test_plan_never_opens_below_exchange_minimum():
    assert plan_rebalance(CFG, 170.0, {}, {"BTCUSDT": 0.0009}, PRICES, BINANCE) == []   # 41 USDT < 100 USDT
    assert plan_rebalance(CFG, 170.0, {}, {"DOGEUSDT": 30.0}, PRICES, BINGX) == []      # 30 < minQty 41


# ---------------------------------------------------------------- маржа
def test_isolated_liquidation_price():
    assert liq_price_isolated(100.0, 1.0, 5, 0.01) == pytest.approx(100 * 0.8 / 0.99)
    assert liq_price_isolated(100.0, -1.0, 5, 0.01) == pytest.approx(100 * 1.2 / 1.01)
    assert liq_price_isolated(100.0, 1.0, 2, 0.01) < liq_price_isolated(100.0, 1.0, 10, 0.01) < 100


def test_margin_state_for_170_usdt_portfolio():
    pos = {"BTCUSDT": 0.0009, "XRPUSDT": -54.0, "DOGEUSDT": 867.0}
    st = margin_state(170.0, pos, PRICES, exchange_leverage=5, mmr=0.01)
    gross = 0.0009 * 46000 + 54 * 0.78 + 867 * 0.049
    assert st.gross == pytest.approx(gross) and st.initial == pytest.approx(gross / 5)
    assert st.usage == pytest.approx(gross / 5 / 170) and st.ratio == pytest.approx(gross * 0.01 / 170)
    assert st.leverage == pytest.approx(gross / 170)
    assert st.adverse_move_to_liq == pytest.approx((170 - gross * 0.01) / gross)
    assert margin_alerts(st, max_margin_ratio=0.5, min_liq_distance_pct=10) == []
    assert margin_state(170.0, {}, PRICES, 5, 0.01).adverse_move_to_liq == float("inf")


def test_margin_alerts_fire_near_liquidation():
    pos = {"BTCUSDT": 0.02}                                   # 920 USDT номинала
    st = margin_state(30.0, pos, PRICES, 5, 0.02)             # капитал 30: поддерж. маржа 18.4 = 61%
    alerts = margin_alerts(st, max_margin_ratio=0.5, min_liq_distance_pct=10)
    assert len(alerts) == 2 and "ликвидации" in alerts[1]
    assert margin_alerts(margin_state(-1.0, pos, PRICES, 5, 0.01), max_margin_ratio=0.5, min_liq_distance_pct=10)


def test_cross_liquidation_price_consistency():
    pos = {"BTCUSDT": 0.01, "XRPUSDT": -100.0}
    liq = liq_price_cross("BTCUSDT", 170.0, pos, PRICES, 0.01)
    eq = 170.0 + 0.01 * (liq - PRICES["BTCUSDT"])
    mm = 0.01 * (0.01 * liq + 100 * PRICES["XRPUSDT"])
    assert liq < PRICES["BTCUSDT"] and eq == pytest.approx(mm)
    up = liq_price_cross("XRPUSDT", 170.0, pos, PRICES, 0.01)
    assert up > PRICES["XRPUSDT"]
    assert liq_price_cross("BTCUSDT", 1e6, pos, PRICES, 0.01) is None     # ликвидация недостижима


# ---------------------------------------------------------------- Kill-Switch
def test_kill_switch_trailing_from_peak():
    k = KillSwitch(None, max_drawdown_pct=25, max_consecutive_losses=10 ** 9, daily_loss_limit_pct=100, trailing=True)
    for eq in (170, 200, 240, 190):
        k.on_equity(eq, 0)
    assert not k.tripped and k.reference_equity == 240
    k.on_equity(179.9, 0)                                     # -25% от пика 240
    assert k.tripped and "просадка" in k.reason


def test_kill_switch_from_deposit_ignores_peak():
    k = KillSwitch(None, max_drawdown_pct=25, max_consecutive_losses=10 ** 9, daily_loss_limit_pct=100)
    for eq in (170, 240, 150):
        k.on_equity(eq, 0)
    assert not k.tripped
    k.on_equity(127.0, 0)
    assert k.tripped


# ---------------------------------------------------------------- бэктест-движок
def synth_market(days=200, crash_day=None, crash=0.5):
    syms = UNI[:6]
    idx = pd.date_range("2026-01-01", periods=days * 24, freq="1h")
    rng = np.random.default_rng(3)
    cols = []
    for j, s in enumerate(syms):
        drift = (0.008 if j < 4 else 0.0) / 24                # четыре растущих инструмента, два боковых
        p = PRICES[s] * np.exp(np.cumsum(drift + rng.normal(0, 0.002, len(idx))))
        if crash_day is not None:
            p[crash_day * 24 + 5:] *= (1 - crash)
        cols.append(p)
    c = np.column_stack(cols)
    o = np.vstack([c[:1], c[:-1]])
    f = np.zeros_like(c)
    f[idx.hour % 8 == 0] = 0.0001
    return Market(syms, idx, o, np.maximum(o, c), np.minimum(o, c), c, f)


def test_backtest_trend_profits_and_respects_lots():
    cfg = CFG.model_copy(update={"n_carry": 0, "gross_leverage": 1.0})
    r = run(synth_market(), cfg, profile="bingx", kill=False)
    assert r.liquidated is None and r.equity.iloc[-1] > 170 and r.trades >= 4
    assert r.fees > 0 and r.funding < 0                        # лонги платят положительное финансирование
    assert 0 < r.max_margin_ratio < 0.05


def test_backtest_liquidation_at_high_leverage_but_not_low():
    mkt = synth_market(crash_day=150, crash=0.5)
    hi = run(mkt, CFG.model_copy(update={"n_carry": 0, "gross_leverage": 5.0, "max_symbol_weight": 5.0,
                                         "exchange_leverage": 20, "max_margin_usage_pct": 100}), kill=False)
    assert hi.liquidated is not None and hi.equity.iloc[-1] == 0.0
    lo = run(mkt, CFG.model_copy(update={"n_carry": 0, "gross_leverage": 0.5}), kill=False)
    assert lo.liquidated is None and lo.equity.iloc[-1] > 0


def test_backtest_kill_switch_flattens_and_halts():
    mkt = synth_market(crash_day=150, crash=0.4)
    r = run(mkt, CFG.model_copy(update={"n_carry": 0, "gross_leverage": 1.0}), kill=True)
    assert r.killed is not None and r.liquidated is None
    after = r.equity[r.killed + pd.Timedelta(days=2):]
    assert after.nunique() == 1                                # после остановки капитал не меняется: позиций нет


def test_backtest_execution_lag_is_applied():
    mkt = synth_market()
    cfg = CFG.model_copy(update={"n_carry": 0, "gross_leverage": 1.0})
    a, b = run(mkt, cfg, lag_hours=1, kill=False), run(mkt, cfg, lag_hours=25, kill=False)
    first = lambda r: r.equity[r.equity != 170.0].index[0]
    assert first(b) - first(a) == pd.Timedelta(days=1)
