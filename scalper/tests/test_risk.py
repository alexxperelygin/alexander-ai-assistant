import asyncio

import pytest

from core.exchange.base import Instrument
from risk.kill_switch import DAY_MS, KillSwitch
from risk.rate_limiter import RateLimiter
from risk.sizing import compute_position
from strategies.profitability import check_profitability

SOL = Instrument("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
BTC = Instrument("BTCUSDT", 0.1, 0.001, 0.001, 100.0)
KW = dict(risk_pct=2.0, max_risk_pct=3.0, leverage=10, max_margin_usage_pct=50, fee_entry=0.0002, fee_exit=0.0005)


# ---------------------------------------------------------------- лотность на $170
def test_170usdt_risk_based_size():
    # риск 2% от 170 = 3.40; убыток на 1 SOL = 0.30 стоп + 60*0.0007 комиссии = 0.342 -> 9.94 SOL
    r = compute_position(170, 60.0, 0.30, SOL, **KW)
    assert r.ok and r.qty == 9.94 and not r.bumped_to_min
    assert r.risk_usdt <= 3.40 + 1e-9 and abs(r.notional - 596.4) < 1e-6


def test_170usdt_capped_by_leverage():
    # узкий стоп даёт огромный лот -> ограничение 170 * 10 * 50% = 850 USDT
    r = compute_position(170, 60.0, 0.03, SOL, **KW)
    assert r.ok and r.notional <= 850 + 1e-9 and r.qty == 14.16


def test_170usdt_btc_min_notional_respected():
    # BTC: шаг 0.001 (=46 USDT), minNotional 100. Расчётный лот ниже минимума -> отказ, а не тихое завышение риска
    r = compute_position(170, 46_000.0, 2_000.0, BTC, **KW)       # риск 3.4 / 2032 = 0.0016 -> 0.001 = 46 USDT < 100
    assert not r.ok and r.reason == "min_lot_exceeds_risk"
    # при стопе 1000 минимальный лот 0.003 (138 USDT) рискует 3.10 USDT = 1.8% -> допустимо
    r = compute_position(170, 46_000.0, 1_000.0, BTC, **KW)
    assert r.ok and r.qty == 0.003 and r.notional >= BTC.min_notional


def test_min_lot_bump_within_hard_cap():
    r = compute_position(170, 46_000.0, 1_600.0, BTC, **KW)       # 3.4/1632.2 = 0.002 -> 92 USDT < 100 -> 0.003
    assert r.ok and r.bumped_to_min and r.qty == 0.003
    assert r.risk_usdt <= 170 * 0.03


def test_min_lot_exceeds_margin():
    r = compute_position(10, 46_000.0, 50.0, BTC, **{**KW, "leverage": 1})
    assert not r.ok and r.reason == "min_lot_exceeds_margin"


def test_qty_is_multiple_of_step_and_bad_input():
    r = compute_position(170, 61.37, 0.123, SOL, **KW)
    assert abs(r.qty / SOL.step - round(r.qty / SOL.step)) < 1e-9
    assert not compute_position(0, 60, 0.3, SOL, **KW).ok
    assert not compute_position(170, 60, 0, SOL, **KW).ok


def test_instrument_rounding():
    assert SOL.floor_qty(9.949999) == 9.94 and SOL.ceil_qty(9.941) == 9.95
    assert SOL.floor_price(59.999) == 59.99 and SOL.ceil_price(59.991) == 60.0
    assert SOL.floor_price(60.01 - 0.20) == 59.81 and SOL.ceil_price(60.00 + 0.20) == 60.2   # шум float
    assert BTC.fmt_qty(0.0030000001) == "0.003" and BTC.fmt_price(46000.19) == "46000.1"


# ---------------------------------------------------------------- фильтр рентабельности
def test_profit_filter_blocks_tp_below_costs():
    # maker/maker: 60 * 0.0004 = 0.024 + 2 * 0.01 спред = 0.044
    assert not check_profitability(0.04, 60.0, 0.01, 0.0002, 0.0002).ok
    assert check_profitability(0.044, 60.0, 0.01, 0.0002, 0.0002).ok
    c = check_profitability(0.05, 60.0, 0.01, 0.0002, 0.0002, mult=1.2)
    assert not c.ok and abs(c.required - 0.0528) < 1e-12
    # taker-вход дороже: 60 * 0.0007 + 0.02 = 0.062
    assert not check_profitability(0.06, 60.0, 0.01, 0.0005, 0.0002).ok


def test_profit_filter_mult_cannot_go_below_one():
    assert not check_profitability(0.03, 60.0, 0.01, 0.0002, 0.0002, mult=0.1).ok


# ---------------------------------------------------------------- kill-switch
def _ks(tmp_path=None):
    return KillSwitch(tmp_path / "k.json" if tmp_path else None, max_drawdown_pct=25, max_consecutive_losses=3,
                      daily_loss_limit_pct=10)


def test_kill_on_drawdown_25pct():
    k = _ks()
    k.on_equity(170, 0)
    k.on_equity(128, 1)            # -24.7%
    assert not k.tripped
    k.on_equity(127.5, 2)          # -25%
    assert k.tripped and not k.can_trade(3)


def test_kill_on_consecutive_losses_and_reset_by_win():
    k = _ks()
    k.on_equity(170, 0)
    k.on_trade_closed(-1, 1); k.on_trade_closed(-1, 2); k.on_trade_closed(+1, 3)
    k.on_trade_closed(-1, 4); k.on_trade_closed(-1, 5)
    assert not k.tripped
    k.on_trade_closed(-0.01, 6)
    assert k.tripped and "подряд" in k.reason


def test_daily_loss_halts_until_next_day():
    k = KillSwitch(None, max_drawdown_pct=25, max_consecutive_losses=99, daily_loss_limit_pct=10)
    k.on_equity(170, 1000)
    k.on_trade_closed(-17.5, 2000)
    assert not k.tripped and not k.can_trade(3000)
    assert k.can_trade(DAY_MS + 1)


def test_kill_state_survives_restart(tmp_path):
    k = _ks(tmp_path)
    k.on_equity(170, 0)
    k.on_equity(100, 1)
    assert k.tripped
    k2 = _ks(tmp_path)
    assert k2.tripped and k2.reference_equity == 170
    k2.reset(100)
    assert not _ks(tmp_path).tripped


# ---------------------------------------------------------------- rate limiter
def test_rate_limiter_waits_for_window():
    now = [0.0]
    slept = []

    async def sleep(s):
        slept.append(s)
        now[0] += s

    async def go():
        rl = RateLimiter(3, 10, clock=lambda: now[0], sleep=sleep)
        for _ in range(3):
            await rl.acquire()
        assert not slept and rl.used == 3
        await rl.acquire()
        assert slept and now[0] >= 10 and rl.used == 1
        rl.block_for(30)
        await rl.acquire()
        assert now[0] >= 40

    asyncio.run(go())
