"""Агрегатор тиков в бары 1s с роллапом в 5s/30s (и любые кратные интервалы)."""
from __future__ import annotations

from .events import Bar

_EMPTY: tuple = ()
MAX_GAP_BARS = 600


class BarAggregator:
    def __init__(self, rollups: tuple[int, ...] = (5, 30)):
        self.rollups = rollups
        self._cur: Bar | None = None
        self._bucket = 0
        self._roll: dict[int, Bar | None] = {k: None for k in rollups}
        self._roll_ok: dict[int, bool] = {k: False for k in rollups}

    def on_trade(self, ts: int, price: float, qty: float, is_buy: bool):
        """Возвращает последовательность закрывшихся баров (обычно пустую)."""
        b = ts // 1000
        cur = self._cur
        closed = _EMPTY
        if cur is None:
            cur = self._cur = Bar(1, b * 1000, price, price, price, price)
            self._bucket = b
        elif b > self._bucket:
            closed = self._close_through(b)
            cur = self._cur
        if cur.n == 0:
            cur.open = cur.high = cur.low = price
        elif price > cur.high:
            cur.high = price
        elif price < cur.low:
            cur.low = price
        cur.close = price
        cur.volume += qty
        cur.pv += price * qty
        cur.n += 1
        if is_buy:
            cur.buy_vol += qty
        else:
            cur.sell_vol += qty
        return closed

    def advance(self, now_ms: int):
        """Закрывает бары по таймеру, даже если сделок не было."""
        if self._cur is None:
            return _EMPTY
        b = now_ms // 1000
        return self._close_through(b) if b > self._bucket else _EMPTY

    def _close_through(self, b: int) -> list[Bar]:
        out: list[Bar] = []
        cur = self._cur
        gap = b - self._bucket
        if gap > MAX_GAP_BARS:  # длинный разрыв: не плодим тысячи пустых баров
            self._emit(cur, out)
            for k in self.rollups:
                self._roll[k], self._roll_ok[k] = None, False
            self._bucket = b
            self._cur = Bar(1, b * 1000, cur.close, cur.close, cur.close, cur.close)
            return out
        while self._bucket < b:
            self._emit(cur, out)
            self._bucket += 1
            c = cur.close
            cur = Bar(1, self._bucket * 1000, c, c, c, c)
        self._cur = cur
        return out

    def _emit(self, bar: Bar, out: list[Bar]) -> None:
        out.append(bar)
        sec = bar.start // 1000
        for k in self.rollups:
            r = self._roll[k]
            if r is None:
                if sec % k == 0:
                    self._roll_ok[k] = True
                r = self._roll[k] = Bar(k, (sec - sec % k) * 1000, bar.open, bar.high, bar.low, bar.close)
            else:
                if bar.high > r.high:
                    r.high = bar.high
                if bar.low < r.low:
                    r.low = bar.low
                r.close = bar.close
            r.volume += bar.volume
            r.buy_vol += bar.buy_vol
            r.sell_vol += bar.sell_vol
            r.n += bar.n
            r.pv += bar.pv
            if (sec + 1) % k == 0:
                if self._roll_ok[k]:  # первый неполный бар отбрасывается
                    out.append(r)
                self._roll[k] = None
                self._roll_ok[k] = True
