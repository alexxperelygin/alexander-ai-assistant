"""Адаптеры бирж (BingX, Binance), бумажный счёт и портфельный раннер — без сети."""
import asyncio
import hashlib
import hmac
from urllib.parse import parse_qs

import pytest

from config.settings import LIVE_PHRASE, Settings
from core.exchange import bingx
from core.exchange.base import Instrument
from core.exchange.binance_client import BinanceClient
from core.exchange.binance_client import parse_order as bn_order
from core.exchange.binance_client import parse_position as bn_position
from core.exchange.bingx import BingXClient
from core.exchange.client import Candle, ExchangeClient, ExchangeError, make_client
from core.exchange.paper_client import PaperClient
from portfolio.config import PortfolioCfg
from portfolio.runner import PortfolioRunner
from risk.kill_switch import KillSwitch
from storage.portfolio_log import PortfolioLog

DAY = 86_400
NOW = 1_797_780_000.0                                         # 2026-12-20 15:20 UTC
UNI = PortfolioCfg().universe
PRICES = {"BTCUSDT": 46000.0, "ETHUSDT": 1500.0, "SOLUSDT": 60.0, "BNBUSDT": 450.0, "XRPUSDT": 0.78,
          "DOGEUSDT": 0.049, "ADAUSDT": 0.13, "AVAXUSDT": 6.0, "LINKUSDT": 7.9, "LTCUSDT": 43.8}
CONTRACT = {"symbol": "XRP-USDT", "quantityPrecision": 0, "pricePrecision": 4, "tradeMinQuantity": 3,
            "tradeMinUSDT": 2, "makerFeeRate": 0.0002, "takerFeeRate": 0.0005, "status": 1, "apiStateOpen": "true"}


# ---------------------------------------------------------------- BingX
def test_bingx_symbol_mapping():
    assert bingx.to_ex("BTCUSDT") == "BTC-USDT" and bingx.to_ex("DOGE-USDT") == "DOGE-USDT"
    assert bingx.from_ex("BTC-USDT") == "BTCUSDT"
    with pytest.raises(ValueError):
        bingx.to_ex("BTCEUR")


def test_bingx_signature_covers_exact_query():
    c = BingXClient("key", "secret")
    q = c._query({"symbol": "BTC-USDT", "side": "BUY", "skip": None}, signed=True)
    body, sig = q.rsplit("&signature=", 1)
    assert sig == hmac.new(b"secret", body.encode(), hashlib.sha256).hexdigest()
    p = parse_qs(body)
    assert p["symbol"] == ["BTC-USDT"] and "timestamp" in p and "skip" not in p
    assert "signature" not in c._query({"symbol": "BTC-USDT"}, signed=False)


def test_bingx_demo_and_live_hosts():
    assert BingXClient(demo=True).base == bingx.DEMO and BingXClient(demo=False).base == bingx.LIVE
    assert BingXClient(demo=True).data_base == bingx.LIVE     # сигналы всегда по основному рынку


def test_bingx_parse_instrument_position_order():
    ins = bingx.parse_instrument(CONTRACT)
    assert ins == Instrument("XRPUSDT", 0.0001, 1.0, 3.0, 2.0)
    long = bingx.parse_position({"symbol": "BTC-USDT", "positionAmt": "0.0009", "positionSide": "LONG",
                                 "avgPrice": "46000", "markPrice": "46100", "liquidationPrice": "0", "leverage": 5})
    short = bingx.parse_position({"symbol": "XRP-USDT", "positionAmt": "54", "positionSide": "SHORT", "avgPrice": "0.78",
                                  "markPrice": "0.77", "liquidationPrice": "1.9", "unrealizedProfit": "0.54"})
    both = bingx.parse_position({"symbol": "XRP-USDT", "positionAmt": "-54", "positionSide": "BOTH", "avgPrice": "0.78"})
    assert long.qty == 0.0009 and long.liq_price is None and long.symbol == "BTCUSDT"
    assert short.qty == -54 and short.liq_price == 1.9 and both.qty == -54 and both.mark_price == 0.78
    assert bingx.parse_position({"symbol": "XRP-USDT", "positionAmt": "0"}) is None
    o = bingx.parse_order({"orderId": 172998235239792314, "symbol": "XRP-USDT", "side": "BUY", "origQty": "9",
                           "price": "0.62", "status": "PENDING", "executedQty": "0", "avgPrice": "0"})
    assert o.order_id == "172998235239792314" and o.status == "NEW" and o.is_open
    assert bingx.parse_order({"orderId": 1, "symbol": "XRP-USDT", "status": "CANCELLED"}).status == "CANCELED"


class StubBingX(BingXClient):
    def __init__(self, replies):
        super().__init__("k", "s")
        self.calls, self.replies = [], replies

    async def _request(self, method, path, params=None, *, signed=False, data_host=False):
        self.calls.append((method, path, {k: v for k, v in (params or {}).items() if v is not None}, signed))
        r = self.replies.get((method, path), {})
        if isinstance(r, Exception):
            raise r
        return r


def test_bingx_order_params_and_rounding():
    async def go():
        c = StubBingX({("GET", "/openApi/swap/v2/quote/contracts"): [CONTRACT],
                       ("POST", "/openApi/swap/v2/trade/order"): {"order": {"orderId": 77}}})
        await c.instruments(["XRPUSDT"])
        oid = await c.place_limit("XRPUSDT", "BUY", 9.7, 0.78123, reduce_only=False)
        await c.place_limit("XRPUSDT", "SELL", 9, 0.78123, post_only=True)
        await c.place_market("XRPUSDT", "SELL", 54, reduce_only=True)
        return oid, c.calls[1:]
    oid, calls = asyncio.run(go())
    assert oid == "77"
    buy, sell, mkt = (c[2] for c in calls)
    assert buy == {"symbol": "XRP-USDT", "type": "LIMIT", "side": "BUY", "positionSide": "BOTH", "quantity": "9",
                   "price": "0.7812", "timeInForce": "GTC"}   # количество вниз до лота, цена покупки вниз до тика
    assert sell["price"] == "0.7813" and sell["timeInForce"] == "PostOnly"      # цена продажи вверх до тика
    assert mkt["type"] == "MARKET" and mkt["reduceOnly"] == "true" and "price" not in mkt
    assert all(c[3] for c in calls)                           # все торговые запросы подписаны


def test_bingx_account_positions_and_hedge_guard():
    async def go():
        c = StubBingX({("GET", "/openApi/swap/v2/user/balance"): {"balance": {"asset": "USDT", "equity": "171.5",
                                                                              "availableMargin": "150", "usedMargin": "21.5"}},
                       ("GET", "/openApi/swap/v2/user/positions"): [
                           {"symbol": "BTC-USDT", "positionAmt": "0.001", "positionSide": "LONG", "avgPrice": "46000"},
                           {"symbol": "BTC-USDT", "positionAmt": "0.001", "positionSide": "SHORT", "avgPrice": "46000"}]})
        acct = await c.account()
        with pytest.raises(ExchangeError, match="One-way"):
            await c.positions()
        return acct
    acct = asyncio.run(go())
    assert acct.equity == 171.5 and acct.available == 150 and acct.used_margin == 21.5


def test_bingx_setup_switches_hedge_to_one_way():
    async def go():
        c = StubBingX({("GET", "/openApi/swap/v1/positionSide/dual"): {"dualSidePosition": "true"},
                       ("POST", "/openApi/swap/v2/trade/leverage"): ExchangeError(80001, "busy")})
        warns = await c.setup(["XRPUSDT"], 5, "CROSSED")
        return warns, c.calls
    warns, calls = asyncio.run(go())
    assert ("POST", "/openApi/swap/v1/positionSide/dual", {"dualSidePosition": "false"}, True) in calls
    assert ("POST", "/openApi/swap/v2/trade/marginType", {"symbol": "XRP-USDT", "marginType": "CROSSED"}, True) in calls
    assert len(warns) == 1 and "leverage" in warns[0]


def test_bingx_private_call_without_keys_is_refused():
    async def go():
        await BingXClient()._request("GET", "/openApi/swap/v2/user/balance", signed=True)
    with pytest.raises(ExchangeError, match="BINGX_API_KEY"):
        asyncio.run(go())


def test_bingx_klines_sorted_oldest_first():
    async def go():
        c = StubBingX({("GET", "/openApi/swap/v3/quote/klines"): [
            {"open": "2", "close": "3", "high": "4", "low": "1", "volume": "9", "time": 2000},
            {"open": "1", "close": "2", "high": "3", "low": "1", "volume": "8", "time": 1000}],
            ("GET", "/openApi/swap/v2/quote/fundingRate"): [{"fundingRate": "0.0002", "fundingTime": 20},
                                                            {"fundingRate": "0.0001", "fundingTime": 10}]})
        return await c.klines("BTCUSDT", "1d", 2), await c.funding_history("BTCUSDT", 2)
    k, f = asyncio.run(go())
    assert [x.t for x in k] == [1000, 2000] and k[1].c == 3.0 and f == [(10, 0.0001), (20, 0.0002)]


# ---------------------------------------------------------------- Binance
def test_binance_parsers_and_hosts():
    p = bn_position({"symbol": "ETHUSDT", "positionAmt": "-0.028", "entryPrice": "1500", "markPrice": "1490",
                     "unRealizedProfit": "0.28", "liquidationPrice": "2900"})
    assert p.qty == -0.028 and p.liq_price == 2900 and bn_position({"symbol": "ETHUSDT", "positionAmt": "0"}) is None
    o = bn_order({"orderId": 5, "symbol": "ETHUSDT", "side": "BUY", "origQty": "0.028", "price": "1200",
                  "status": "NEW", "executedQty": "0", "avgPrice": "0"})
    assert o.order_id == "5" and o.is_open
    assert "testnet" in BinanceClient(demo=True).rest.base and "testnet" not in BinanceClient(demo=False).rest.base


def test_binance_order_params():
    async def go():
        c = BinanceClient("k", "s")
        c._ins["ETHUSDT"] = Instrument("ETHUSDT", 0.01, 0.001, 0.001, 20)
        sent = []

        async def fake(method, path, params=None, **kw):
            sent.append((method, path, {k: v for k, v in params.items() if v is not None}, kw))
            return {"orderId": 9}
        c.rest.request = fake
        await c.place_limit("ETHUSDT", "SELL", 0.0289, 1500.004, post_only=True)
        await c.place_market("ETHUSDT", "BUY", 0.028, reduce_only=True)
        return sent
    lim, mkt = asyncio.run(go())
    assert lim[2] == {"symbol": "ETHUSDT", "side": "SELL", "type": "LIMIT", "quantity": "0.028", "price": "1500.01",
                      "timeInForce": "GTX"}
    assert lim[3]["signed"] and lim[3]["is_order"] and mkt[2]["reduceOnly"] == "true" and mkt[2]["type"] == "MARKET"


def test_factory_and_live_guard():
    s = Settings(_env_file=None, bingx_api_key="k", bingx_api_secret="s")
    assert make_client(s, "bingx").name == "bingx" and make_client(s, "binance").name == "binance"
    assert s.demo_mode is True and make_client(s).demo            # по умолчанию демо
    s.validate_portfolio("bingx", paper=False)
    with pytest.raises(SystemExit, match="BINANCE_API_KEY"):
        s.validate_portfolio("binance", paper=False)
    s.validate_portfolio("binance", paper=True)                   # бумажный режим ключей не требует
    live = Settings(_env_file=None, bingx_api_key="k", bingx_api_secret="s", demo_mode=False)
    with pytest.raises(SystemExit, match="LIVE_CONFIRM"):
        live.validate_portfolio("bingx", paper=False)
    Settings(_env_file=None, bingx_api_key="k", bingx_api_secret="s", demo_mode=False,
             live_confirm=LIVE_PHRASE).validate_portfolio("bingx", paper=False)


def test_scalper_live_launch_is_disabled():
    s = Settings(_env_file=None, binance_api_key="k", binance_api_secret="s", mode="exchange", testnet=False,
                 live_confirm=LIVE_PHRASE)
    with pytest.raises(SystemExit, match="отключён"):
        s.validate_mode()
    Settings(_env_file=None, binance_api_key="k", binance_api_secret="s", mode="exchange", testnet=True).validate_mode()


# ---------------------------------------------------------------- бумажный счёт и раннер
class FakeData(ExchangeClient):
    """Синтетический рынок: первые четыре инструмента растут, пятый падает; ставки финансирования различаются."""
    name, has_keys = "fake", False

    def __init__(self, clock, spread=0.0005):
        self.clock, self.spread = clock, spread
        self.prices = dict(PRICES)
        self.stale_days = 0

    async def start(self): ...
    async def close(self): ...

    async def server_time(self):
        return int(self.clock() * 1000)

    async def instruments(self, symbols):
        from portfolio.specs import instruments
        return instruments("bingx", symbols, PRICES)

    async def klines(self, symbol, interval, limit):
        j = UNI.index(symbol)
        drift = 0.01 if j < 4 else -0.01 if j == 4 else 0.0
        today = int(self.clock()) // DAY * DAY
        out = []
        for i in range(limit):                                # последняя свеча — незакрытая сегодняшняя
            t = today - (limit - 1 - i + self.stale_days) * DAY
            c = PRICES[symbol] * (1 + drift) ** (i - limit) * (1 + 0.004 * ((i * (j + 3)) % 5 - 2))
            out.append(Candle(t * 1000, c, c, c, c, 1.0))
        return out

    async def funding_history(self, symbol, limit):
        j = UNI.index(symbol)
        rate = (j - 4.5) * 0.00005                            # BTC самая низкая ставка, LTC самая высокая
        t0 = int(self.clock()) // (8 * 3600) * 8 * 3600
        return [((t0 - k * 8 * 3600) * 1000, rate) for k in range(120)][::-1]

    async def top(self, symbol):
        p = self.prices[symbol]
        return p * (1 - self.spread / 2), p * (1 + self.spread / 2)

    async def account(self): raise NotImplementedError
    async def positions(self): raise NotImplementedError
    async def setup(self, symbols, leverage, margin_mode): return []
    async def place_limit(self, *a, **k): raise NotImplementedError
    async def place_market(self, *a, **k): raise NotImplementedError
    async def order(self, *a): raise NotImplementedError
    async def cancel(self, *a): raise NotImplementedError
    async def cancel_all(self, *a): raise NotImplementedError
    async def open_orders(self, *a): raise NotImplementedError


class Env:
    def __init__(self, tmp_path, **cfg_kw):
        self.t = NOW
        self.data = FakeData(lambda: self.t)
        self.cfg = PortfolioCfg(**{"target_vol": None, "vol_scaling": False, "limit_wait_s": 2, **cfg_kw})
        self.client = PaperClient(self.data, 170.0, tmp_path / "paper.json", self.cfg.exchange_leverage, self.cfg.mmr)
        self.kill = KillSwitch(tmp_path / "kill.json", max_drawdown_pct=self.cfg.max_drawdown_pct,
                               max_consecutive_losses=10 ** 9, daily_loss_limit_pct=100, trailing=True)
        self.plog = PortfolioLog(tmp_path, "t")

        async def nosleep(_):
            return None
        self.runner = PortfolioRunner(self.client, self.cfg, self.plog, self.kill, tmp_path / "state.json",
                                      clock=lambda: self.t, sleep=nosleep, poll_s=1.0)

    def rows(self, table):
        return self.plog.db.execute(f"SELECT * FROM {table}").fetchall()


def test_paper_client_accounting():
    async def go():
        t = [NOW]
        data = FakeData(lambda: t[0], spread=0.0)
        c = PaperClient(data, 170.0)
        await c.instruments(UNI)
        await c.place_market("XRPUSDT", "BUY", 50)
        data.prices["XRPUSDT"] = 0.80
        a1 = await c.account()
        await c.place_market("XRPUSDT", "SELL", 80)                    # разворот: 50 закрыто, 30 в шорт
        pos = await c.positions()
        with pytest.raises(ExchangeError, match="reduceOnly"):
            await c.place_market("XRPUSDT", "SELL", 5, reduce_only=True)
        with pytest.raises(ExchangeError, match="минимума"):
            await c.place_market("XRPUSDT", "BUY", 1)                  # 0.8 USDT < minNotional
        await c.place_market("XRPUSDT", "BUY", 999, reduce_only=True)  # reduce-only обрезается до размера позиции
        return a1, pos, await c.positions(), c
    a1, pos, flat, c = asyncio.run(go())
    fee_in = 50 * 0.78 * 0.0005
    assert a1.equity == pytest.approx(170 + 50 * 0.02 - fee_in)
    assert pos["XRPUSDT"].qty == -30 and pos["XRPUSDT"].entry_price == 0.80
    assert flat == {} and c.balance == pytest.approx(170 + 1.0 - c.fees_paid)


def test_paper_limit_waits_for_market_to_cross():
    async def go():
        data = FakeData(lambda: NOW)
        c = PaperClient(data, 170.0)
        await c.instruments(UNI)
        bid, _ = await data.top("XRPUSDT")
        oid = await c.place_limit("XRPUSDT", "BUY", 50, bid)
        first = await c.order("XRPUSDT", oid)
        data.prices["XRPUSDT"] *= 0.99
        return first, await c.order("XRPUSDT", oid), bid
    first, second, bid = asyncio.run(go())
    assert first.status == "NEW" and second.status == "FILLED" and second.avg_price == bid


def test_runner_rebalance_170_usdt(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.runner.init()
        assert e.runner.rebalance_due()
        stop = asyncio.Event()
        await e.runner.run(stop, once=True)
        return e, await e.client.positions(), await e.client.account()
    e, pos, acct = asyncio.run(go())
    legs = e.runner.state["legs"]
    assert set(legs["trend"]) == set(UNI[:4]) and all(x > 0 for x in legs["trend"].values())
    assert legs["carry"]["BTCUSDT"] > 0 and legs["carry"]["LTCUSDT"] < 0          # низкая ставка лонг, высокая шорт
    assert pos and all(abs(p.qty * p.mark_price) <= 2 * 42.5 * 1.01 for p in pos.values())
    gross = sum(abs(p.qty * p.mark_price) for p in pos.values())
    assert 170 * 1.2 < gross <= 170 * 2.0                                         # плечо не выше заданного
    assert acct.equity == pytest.approx(170, abs=1.0)                             # потрачены только комиссии
    assert {s: p.qty for s, p in pos.items()} == pytest.approx(e.runner.state["targets"])
    assert e.runner.state["last_rebalance_day"] == "2026-12-20" and not e.runner.rebalance_due()
    kinds = [r[6] for r in e.rows("orders")]
    assert "LIMIT" in kinds and "MARKET" in kinds                                 # лимитка, затем фолбэк по рынку
    assert len(e.rows("rebalances")) == 1 and len(e.rows("equity")) == 2 and e.rows("margin")


def test_runner_no_second_rebalance_same_day_and_restart_keeps_state(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.runner.init()
        await e.runner.run(asyncio.Event(), once=True)
        n = len(e.rows("orders"))
        e.t += 3600
        await e.runner.run(asyncio.Event(), once=True)
        e2 = Env(tmp_path)                                    # перезапуск процесса: состояние читается с диска
        e2.t = e.t
        await e2.runner.init()
        return n, len(e.rows("orders")), e2.runner.rebalance_due(), await e2.client.positions()
    n1, n2, due, pos = asyncio.run(go())
    assert n1 == n2 and not due and pos


def test_runner_waits_for_scheduled_time(tmp_path):
    e = Env(tmp_path)
    e.t = NOW // DAY * DAY + 120                              # 00:02 UTC — раньше 00:05
    assert not e.runner.rebalance_due()
    e.t += 240
    assert e.runner.rebalance_due()


def test_runner_skips_rebalance_on_stale_data(tmp_path):
    async def go():
        e = Env(tmp_path)
        e.data.stale_days = 2                                 # биржа ещё не отдала вчерашнюю свечу
        await e.runner.init()
        return e, await e.runner.rebalance()
    e, out = asyncio.run(go())
    assert out is None and e.runner.state["last_rebalance_day"] is None
    assert any("данные не готовы" in r[3] for r in e.rows("events"))


def test_runner_kill_switch_flattens_and_blocks_restart(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.runner.init()
        await e.runner.run(asyncio.Event(), once=True)
        for s in UNI[:4]:
            e.data.prices[s] *= 0.55                          # обвал по всем лонгам тренда
        alive = await e.runner.check()
        pos = await e.client.positions()
        e2 = Env(tmp_path)
        await e2.runner.init()
        await e2.runner.run(asyncio.Event(), once=True, force_rebalance=True)
        return e, alive, pos, e2
    e, alive, pos, e2 = asyncio.run(go())
    assert not alive and pos == {} and e.kill.tripped and "просадка" in e.kill.reason
    assert e2.runner.stopped_reason and await_positions(e2) == {}                 # после перезапуска не торгует
    assert any("АВАРИЙНАЯ ОСТАНОВКА" in r[3] for r in e.rows("events"))


def await_positions(env):
    return asyncio.run(env.client.positions())


def test_runner_margin_alert_triggers_emergency(tmp_path):
    async def go():
        e = Env(tmp_path, max_margin_ratio=0.01)              # порог заведомо ниже фактической маржи
        await e.runner.init()
        await e.runner.rebalance()
        return await e.runner.check(), await e.client.positions(), e
    alive, pos, e = asyncio.run(go())
    assert not alive and pos == {} and e.kill.reason.startswith("маржа")


def test_runner_vol_target_shrinks_positions(tmp_path):
    async def go():
        e = Env(tmp_path, target_vol=0.05)
        await e.runner.init()
        out = await e.runner.rebalance()
        return out, await e.client.positions()
    out, pos = asyncio.run(go())
    assert out["k_vol"] < 1
    assert sum(abs(p.qty * p.mark_price) for p in pos.values()) < 170 * 2.0 * out["k_vol"] * 1.05


def test_runner_flatten_closes_everything(tmp_path):
    async def go():
        e = Env(tmp_path)
        await e.runner.init()
        await e.runner.rebalance()
        await e.runner.flatten("тест")
        return await e.client.positions(), e.runner.state
    pos, state = asyncio.run(go())
    assert pos == {} and state["targets"] == {}
