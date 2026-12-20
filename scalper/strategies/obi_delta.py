"""Микро-скальпинг: всплеск Volume Delta + дисбаланс стакана + пробой микро-уровня.

Вход в сторону импульса, когда одновременно:
  1) дельта агрессивного объёма за flow_window_s секунд аномальна (z-score к окну lookback_s);
  2) объём окна превышает средний в vol_spike_mult раз;
  3) цена пробила экстремум предыдущих breakout_window_s секунд (опционально);
  4) дисбаланс стакана (OBI, EMA по top-N) направлен в ту же сторону — если стакан доступен.
TP/SL задаются от ATR 30-секундных баров. При z >= delta_z_strong вход маркетом, иначе Post-Only.
"""
from __future__ import annotations

from collections import deque

import numpy as np

from config.settings import StrategyCfg
from core.events import BUY, SELL, Bar, Signal
from core.orderbook import OrderBook

from .base import Strategy


class ObiDeltaStrategy(Strategy):
    def __init__(self, symbol: str, cfg: StrategyCfg, book: OrderBook):
        self.symbol, self.cfg, self.book = symbol, cfg, book
        n = cfg.lookback_s + cfg.flow_window_s
        self._delta: deque[float] = deque(maxlen=n)
        self._vol: deque[float] = deque(maxlen=n)
        self._high: deque[float] = deque(maxlen=cfg.breakout_window_s + cfg.flow_window_s)
        self._low: deque[float] = deque(maxlen=cfg.breakout_window_s + cfg.flow_window_s)
        self._ranges: deque[float] = deque(maxlen=cfg.atr_bars)
        self._kernel = np.ones(cfg.flow_window_s)
        self.atr = 0.0

    def on_bar(self, bar: Bar) -> Signal | None:
        if bar.interval == 30:
            self._ranges.append(bar.high - bar.low)
            if len(self._ranges) == self._ranges.maxlen:
                self.atr = sum(self._ranges) / len(self._ranges)
            return None
        if bar.interval != 1:
            return None
        c = self.cfg
        self._delta.append(bar.buy_vol - bar.sell_vol)
        self._vol.append(bar.volume)
        self._high.append(bar.high)
        self._low.append(bar.low)
        w = c.flow_window_s
        if len(self._vol) < self._vol.maxlen or self.atr <= 0:
            return None
        vol_w = 0.0
        for i in range(1, w + 1):
            vol_w += self._vol[-i]
        if vol_w <= 0:
            return None
        vol = np.fromiter(self._vol, float)
        base_vol = np.convolve(vol[:-w], self._kernel, "valid").mean()
        if base_vol <= 0 or vol_w < c.vol_spike_mult * base_vol:   # дешёвая проверка до тяжёлых
            return None
        delta = np.fromiter(self._delta, float)
        sigma = np.convolve(delta[:-w], self._kernel, "valid").std()
        if sigma <= 0:
            return None
        z = float(delta[-w:].sum() / sigma)
        if abs(z) < c.delta_z_entry:
            return None
        long = z > 0
        prior_high = max(list(self._high)[:-w])
        prior_low = min(list(self._low)[:-w])
        breakout = bar.close > prior_high if long else bar.close < prior_low
        if c.require_breakout and not breakout:
            return None
        obi = self.book.obi_ema
        if c.contrarian:
            long, mode = not long, "maker"
        else:
            if obi is not None and (obi if long else -obi) < c.obi_threshold:
                return None
            mode = "taker" if abs(z) >= c.delta_z_strong and breakout else "maker"
        return Signal(self.symbol, BUY if long else SELL, mode, c.tp_atr_mult * self.atr, c.sl_atr_mult * self.atr,
                      bar.start + 1000,
                      {"z": round(z, 2), "vol_x": round(vol_w / base_vol, 2), "obi": None if obi is None else round(obi, 3),
                       "atr": self.atr, "breakout": bool(breakout)})
