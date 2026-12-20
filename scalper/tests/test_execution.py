"""Симулятор исполнения и полный цикл сделки через Trader."""
import asyncio

from config.settings import ExecCfg, Fees, RiskCfg
from core.events import BUY, SELL, Signal
from core.exchange.base import Instrument
from core.exchange.paper import PaperBroker
from core.orderbook import OrderBook
from core.trader import ENTERING, FLAT, OPEN, Portfolio, Trader
from risk.kill_switch import KillSwitch
from storage.trade_log import TradeLog

SOL = Instrument("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
S = "SOLUSDT"


class Env:
    def __init__(self, tmp_path, **exec_kw):
        self.now = 1_000_000
        self.broker = PaperBroker({S: SOL}, lambda: self.now, maker_fee=0.0002, taker_fee=0.0005, start_equity=170,
                                  latency_ms=50, slippage_ticks=1)
        self.book = OrderBook(S)
        self.kill = KillSwitch(None, max_drawdown_pct=25, max_consecutive_losses=3, daily_loss_limit_pct=50)
        self.kill.on_equity(170, self.now)
        self.tlog = TradeLog(tmp_path, "t")
        self.pf = Portfolio(170.0, 1)
        self.trader = Trader(S, SOL, self.broker, self.book, ExecCfg(**exec_kw), RiskCfg(), Fees(), self.kill,
                             self.tlog, lambda: self.now, self.pf)
        self.top(60.00, 60.01)

    def top(self, bid, ask):
        self.book.update_top(bid, 1, ask, 1, self.now)
        self.broker.set_top(S, bid, ask)

    async def trade(self, price, is_buy, dt=100):
        self.now += dt
        self.book.ts = self.now
        await self.broker.on_trade(S, self.now, price, is_buy)

    def sig(self, side=BUY, mode="maker", tp=0.20, sl=0.15):
        return Signal(S, side, mode, tp, sl, self.now)


def run(coro):
    asyncio.run(coro)


def test_profit_filter_blocks_entry(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig(tp=0.04))      # издержки 0.044 * 1.2 > 0.04
        assert e.trader.state == FLAT and e.trader.stats["rej_profit"] == 1 and not e.broker.orders[S]
    run(go())


def test_maker_long_take_profit_net_of_fees(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig())
        t = e.trader
        assert t.state == ENTERING
        qty = t.t.qty
        await e.trade(60.00, False)                   # касание без прохода — лимитка НЕ исполняется
        assert t.state == ENTERING
        await e.trade(59.99, False)                   # проход сквозь 60.00 -> вход
        assert t.state == OPEN and abs(e.broker.pos[S][0] - qty) < 1e-9
        types = sorted(o.type for o in e.broker.orders[S])
        assert types == ["LIMIT", "STOP"]              # биржевые TP и SL стоят
        stop = next(o for o in e.broker.orders[S] if o.type == "STOP")
        tp = next(o for o in e.broker.orders[S] if o.type == "LIMIT")
        assert stop.price == 59.85 and tp.price == 60.20 and tp.reduce_only
        await e.trade(60.00, True)                    # TP встал в стакан
        e.top(60.20, 60.21)
        await e.trade(60.21, True)                    # проход сквозь TP
        assert t.state == FLAT and e.broker.pos[S][0] == 0 and not e.broker.orders[S]
        tr = e.tlog.trades[0]
        gross = 0.20 * qty
        fees = qty * 60.00 * 0.0002 + qty * 60.20 * 0.0002
        assert tr["exit_reason"] == "tp" and abs(tr["gross_pnl"] - gross) < 1e-9 and abs(tr["fees"] - fees) < 1e-9
        assert abs(tr["net_pnl"] - (gross - fees)) < 1e-9
        assert abs(e.broker.balance - (170 + gross - fees)) < 1e-9     # учёт брокера и трейдера сходится
    run(go())


def test_stop_loss_with_slippage_and_risk_bound(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig())
        await e.trade(59.99, False)
        e.top(59.84, 59.85)
        await e.trade(59.84, False)                   # пробой стопа 59.85
        tr = e.tlog.trades[0]
        assert tr["exit_reason"] == "sl" and tr["exit_price"] == 59.83      # 59.84 минус 1 тик
        assert -170 * 0.03 < tr["net_pnl"] < 0                               # убыток в пределах лимита риска
        assert e.trader.state == FLAT and e.trader.cooldown_until > e.now
    run(go())


def test_short_side_symmetry(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig(side=SELL))
        await e.trade(60.02, True)                    # проход сквозь ask 60.01 -> шорт
        assert e.broker.pos[S][0] < 0
        stop = next(o for o in e.broker.orders[S] if o.type == "STOP")
        assert stop.side == BUY and stop.price == 60.16
        await e.trade(60.01, False)
        e.top(59.80, 59.81)
        await e.trade(59.80, False)
        assert e.tlog.trades[0]["exit_reason"] == "tp" and e.tlog.trades[0]["net_pnl"] > 0
    run(go())


def test_unfilled_entry_cancelled_after_timeout(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig())
        await e.trade(60.01, True)
        e.now += 3500
        await e.trader.on_timer(e.now)
        assert e.trader.state == FLAT and not e.broker.orders[S] and e.pf.open == 0
        assert e.trader.stats["entries_unfilled"] == 1 and not e.tlog.trades
    run(go())


def test_post_only_rejected_when_crossing(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig())
        e.top(59.98, 59.99)                           # рынок ушёл: лимитка 60.00 пересекла бы ask
        await e.trade(59.99, True)
        assert e.trader.state == FLAT and e.broker.pos[S][0] == 0
    run(go())


def test_taker_entry_and_time_stop(tmp_path):
    async def go():
        e = Env(tmp_path, max_hold_s=10)
        await e.trader.on_signal(e.sig(mode="taker"))
        await e.trade(60.01, True)
        assert e.trader.state == OPEN
        assert abs(e.broker.pos[S][1] - 60.02) < 1e-9          # ask + 1 тик проскальзывания
        e.now += 11_000
        await e.trader.on_timer(e.now)
        await e.trade(60.01, True)
        tr = e.tlog.trades[0]
        assert tr["exit_reason"] == "time" and tr["mode"] == "taker" and e.trader.state == FLAT
        assert not e.broker.orders[S]
    run(go())


def test_trailing_exit(tmp_path):
    async def go():
        e = Env(tmp_path, exit_mode="trailing", trailing_callback_pct=0.1, trailing_activation_frac=0.5)
        await e.trader.on_signal(e.sig(tp=0.20))
        await e.trade(59.99, False)
        assert sorted(o.type for o in e.broker.orders[S]) == ["STOP", "TRAIL"]
        e.top(60.29, 60.30)
        await e.trade(60.10, True)                    # активация на 60.10
        await e.trade(60.30, True)                    # пик
        e.top(60.23, 60.24)
        await e.trade(60.23, False)                   # откат 0.1% от 60.30 = 60.2397
        tr = e.tlog.trades[0]
        assert tr["exit_reason"] == "trail" and tr["net_pnl"] > 0
    run(go())


def test_kill_switch_after_loss_series_blocks_entries(tmp_path):
    async def go():
        e = Env(tmp_path, cooldown_after_loss_s=0)
        for _ in range(3):
            e.top(60.00, 60.01)
            await e.trader.on_signal(e.sig())
            await e.trade(59.99, False)
            e.top(59.84, 59.85)
            await e.trade(59.84, False)
            e.now += 1000
        assert e.kill.tripped and len(e.tlog.trades) == 3
        e.top(60.00, 60.01)
        await e.trader.on_signal(e.sig())
        assert e.trader.state == FLAT and not e.broker.orders[S]
    run(go())


def test_emergency_close_flattens(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.trader.on_signal(e.sig())
        await e.trade(59.99, False)
        await e.trader.emergency_close("kill")
        await e.trade(60.00, True)
        assert e.broker.pos[S][0] == 0 and not e.broker.orders[S] and e.trader.disabled
        assert e.tlog.trades[0]["exit_reason"] == "kill"
    run(go())


def test_stale_book_and_wide_spread_block_entry(tmp_path):
    async def go():
        e = Env(tmp_path)
        e.now += 5000                                 # стакан не обновлялся 5 секунд
        await e.trader.on_signal(e.sig())
        assert e.trader.state == FLAT
        e.top(60.00, 60.10)                           # спред 10 тиков
        await e.trader.on_signal(e.sig(tp=1.0, sl=0.5))
        assert e.trader.state == FLAT and e.trader.stats["rej_market"] == 2
    run(go())
