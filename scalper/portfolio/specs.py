"""Справочные параметры лотов для бэктеста (снимок 2026-12; боевой код всегда берёт их с биржи)."""
from __future__ import annotations

import math

from core.exchange.base import Instrument

# symbol: (tick, step, min_qty, min_notional)
BINGX = {
    "BTCUSDT": (0.1, 0.0001, 0.0001, 2), "ETHUSDT": (0.01, 0.01, 0.01, 2), "SOLUSDT": (0.001, 0.01, 0.04, 2),
    "BNBUSDT": (0.01, 0.01, 0.01, 2), "XRPUSDT": (0.0001, 1, 3, 2), "DOGEUSDT": (0.00001, 1, 41, 2),
    "ADAUSDT": (0.0001, 1, 16, 2), "AVAXUSDT": (0.001, 1, 1, 2), "LINKUSDT": (0.001, 0.1, 0.3, 2),
    "LTCUSDT": (0.01, 0.1, 0.1, 2),
}
BINANCE = {   # BTC: на основной площадке минимальный номинал 100 USDT (на тестнете 50)
    "BTCUSDT": (0.1, 0.0001, 0.0001, 100), "ETHUSDT": (0.01, 0.001, 0.001, 20), "SOLUSDT": (0.01, 0.01, 0.01, 5),
    "BNBUSDT": (0.01, 0.01, 0.01, 5), "XRPUSDT": (0.0001, 0.1, 0.1, 5), "DOGEUSDT": (0.00001, 1, 1, 5),
    "ADAUSDT": (0.0001, 1, 1, 5), "AVAXUSDT": (0.001, 1, 1, 5), "LINKUSDT": (0.001, 0.01, 0.01, 5),
    "LTCUSDT": (0.01, 0.001, 0.001, 5),
}
PROFILES = {"bingx": BINGX, "binance": BINANCE}


def generic(symbol: str, ref_price: float, min_notional: float = 5.0) -> Instrument:
    """Инструмент без справочных данных: шаг лота не дороже ~1 USDT по опорной цене."""
    step = 10.0 ** math.floor(math.log10(1.0 / ref_price))
    return Instrument(symbol, tick=ref_price * 1e-4, step=step, min_qty=step, min_notional=min_notional)


def instruments(profile: str, symbols: list[str], ref_prices: dict[str, float]) -> dict[str, Instrument]:
    table = PROFILES[profile]
    out = {}
    for s in symbols:
        if s in table:
            tick, step, mq, mn = table[s]
            out[s] = Instrument(s, tick, step, mq, mn)
        else:
            out[s] = generic(s, ref_prices[s], 2.0 if profile == "bingx" else 5.0)
    return out
