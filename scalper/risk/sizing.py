"""Расчёт размера позиции от риска с учётом minQty / minNotional / плеча."""
from __future__ import annotations

from dataclasses import dataclass

from core.exchange.base import Instrument


@dataclass(frozen=True)
class SizeResult:
    ok: bool
    qty: float = 0.0
    notional: float = 0.0
    risk_usdt: float = 0.0
    bumped_to_min: bool = False
    reason: str = ""


def compute_position(equity: float, price: float, sl_dist: float, inst: Instrument, *,
                     risk_pct: float, max_risk_pct: float, leverage: int, max_margin_usage_pct: float,
                     fee_entry: float, fee_exit: float, slippage: float = 0.0) -> SizeResult:
    """qty = риск$ / убыток на единицу, где убыток = стоп + комиссии входа/выхода + проскальзывание.

    Если расчётный лот меньше биржевого минимума, лот поднимается до минимума только тогда,
    когда риск при этом не превышает max_risk_pct. Иначе сделка отклоняется.
    """
    if equity <= 0 or price <= 0 or sl_dist <= 0:
        return SizeResult(False, reason="bad_input")
    loss_per_unit = sl_dist + price * (fee_entry + fee_exit) + slippage
    max_notional = equity * leverage * max_margin_usage_pct / 100.0
    qty = inst.floor_qty(min(equity * risk_pct / 100.0 / loss_per_unit, max_notional / price))
    bumped = False
    if qty < inst.min_qty or qty * price < inst.min_notional:
        qty = max(inst.ceil_qty(inst.min_notional / price), inst.ceil_qty(inst.min_qty))
        if qty * price < inst.min_notional:  # защита от погрешности округления
            qty = inst.ceil_qty(qty + inst.step)
        bumped = True
        if qty * price > max_notional:
            return SizeResult(False, reason="min_lot_exceeds_margin")
        if qty * loss_per_unit > equity * max_risk_pct / 100.0:
            return SizeResult(False, reason="min_lot_exceeds_risk")
    return SizeResult(True, qty, qty * price, qty * loss_per_unit, bumped)
