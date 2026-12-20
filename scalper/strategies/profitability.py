"""Математический фильтр рентабельности. Применяется в Trader ко всем сигналам без исключений."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProfitCheck:
    ok: bool
    cost: float        # в единицах цены на 1 контракт: комиссии туда-обратно + 2*спред
    required: float
    tp_dist: float


def check_profitability(tp_dist: float, price: float, spread: float, fee_entry: float, fee_exit: float,
                        mult: float = 1.0) -> ProfitCheck:
    """Сделка разрешена, только если TP >= mult * (round-trip fee + 2 * spread). mult < 1 не допускается."""
    mult = max(mult, 1.0)
    cost = price * (fee_entry + fee_exit) + 2.0 * max(spread, 0.0)
    required = mult * cost
    return ProfitCheck(tp_dist >= required and tp_dist > 0, cost, required, tp_dist)
