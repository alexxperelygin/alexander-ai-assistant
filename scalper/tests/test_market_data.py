from core.aggregator import BarAggregator
from core.orderbook import OrderBook


def test_bars_ohlcv_and_delta():
    a = BarAggregator((5,))
    assert not a.on_trade(10_000, 100.0, 1.0, True)
    assert not a.on_trade(10_400, 101.0, 2.0, False)
    assert not a.on_trade(10_900, 99.5, 0.5, True)
    closed = a.on_trade(11_050, 100.5, 1.0, True)
    b = closed[0]
    assert (b.interval, b.start, b.open, b.high, b.low, b.close) == (1, 10_000, 100.0, 101.0, 99.5, 99.5)
    assert b.volume == 3.5 and b.buy_vol == 1.5 and b.sell_vol == 2.0 and b.delta == -0.5 and b.n == 3
    assert abs(b.vwap - (100 + 202 + 49.75) / 3.5) < 1e-9


def test_empty_bars_filled_and_timer_close():
    a = BarAggregator(())
    a.on_trade(1_000, 50.0, 1.0, True)
    closed = a.on_trade(4_200, 51.0, 1.0, True)          # секунды 2 и 3 без сделок
    assert [b.start for b in closed] == [1_000, 2_000, 3_000]
    assert closed[1].volume == 0 and closed[1].open == closed[1].close == 50.0
    assert [b.start for b in a.advance(6_000)] == [4_000, 5_000]
    assert a.advance(6_500) == ()


def test_rollup_5s_drops_first_partial():
    a = BarAggregator((5,))
    out = []
    for sec in range(3, 16):                               # старт с середины 5s-окна
        out += a.on_trade(sec * 1000, 100.0 + sec, 1.0, sec % 2 == 0)
    five = [b for b in out if b.interval == 5]
    assert [b.start for b in five] == [5_000, 10_000]
    assert five[0].open == 105.0 and five[0].close == 109.0 and five[0].high == 109.0 and five[0].volume == 5.0
    assert five[0].buy_vol == 2.0 and five[0].sell_vol == 3.0


def test_orderbook_metrics():
    ob = OrderBook("X", obi_levels=2)
    ob.update_depth([(99.0, 3.0), (98.0, 1.0), (97.0, 100.0)], [(100.0, 1.0), (101.0, 1.0)], 5)
    assert ob.valid and ob.bid == 99.0 and ob.ask == 100.0 and ob.spread == 1.0 and ob.mid == 99.5
    assert abs(ob.imbalance(2) - (4 - 2) / 6) < 1e-12
    assert abs(ob.obi_ema - 1 / 3) < 1e-12
    assert abs(ob.microprice - (99 * 1 + 100 * 3) / 4) < 1e-12   # давление покупателей тянет к ask
    ob.invalidate()
    assert ob.obi_ema is None and ob.ts == 0
