"""Маржа и ликвидация для USDT-перпетуалов (линейные контракты)."""
from __future__ import annotations

from dataclasses import dataclass


def initial_margin(notional: float, leverage: float) -> float:
    return abs(notional) / leverage


def maintenance_margin(notional: float, mmr: float) -> float:
    return abs(notional) * mmr


def liq_price_isolated(entry: float, qty: float, leverage: float, mmr: float) -> float:
    """Цена ликвидации изолированной позиции: залог entry/leverage, ликвидация при остатке = поддерж. марже."""
    if qty > 0:
        return entry * (1 - 1 / leverage) / (1 - mmr)
    return entry * (1 + 1 / leverage) / (1 + mmr)


def liq_price_cross(symbol: str, equity: float, positions: dict[str, float], prices: dict[str, float],
                    mmr: float) -> float | None:
    """Цена инструмента, при которой кросс-счёт ликвидируется, если остальные цены не меняются.
    None — ликвидация недостижима (цена ушла бы ниже нуля либо позиция хеджирует счёт)."""
    q, p = positions.get(symbol, 0.0), prices[symbol]
    if q == 0:
        return None
    other = sum(abs(x) * prices[s] for s, x in positions.items() if s != symbol)
    # equity + q*(P - p) = mmr * (other + |q|*P)
    denom = q - mmr * abs(q)
    liq = (mmr * other - equity + q * p) / denom
    return liq if liq > 0 else None


@dataclass(frozen=True)
class MarginState:
    equity: float
    gross: float                 # сумма |номиналов|
    net: float                   # номинал со знаком
    initial: float               # требуемая начальная маржа
    maintenance: float
    usage: float                 # initial / equity
    ratio: float                 # maintenance / equity; 1.0 = ликвидация
    adverse_move_to_liq: float   # одновременное движение против ВСЕХ позиций до ликвидации, доля цены

    @property
    def leverage(self) -> float:
        return self.gross / self.equity if self.equity > 0 else float("inf")


def margin_state(equity: float, positions: dict[str, float], prices: dict[str, float], exchange_leverage: float,
                 mmr: float) -> MarginState:
    notionals = {s: q * prices[s] for s, q in positions.items() if q}
    gross = sum(abs(x) for x in notionals.values())
    net = sum(notionals.values())
    im, mm = gross / exchange_leverage, gross * mmr
    if gross <= 0:
        return MarginState(equity, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, float("inf"))
    if equity <= 0:
        return MarginState(equity, gross, net, im, mm, float("inf"), float("inf"), 0.0)
    # equity - gross*x = mmr * gross * (1 - x)  (номинал тоже меняется; берём консервативно без (1-x))
    x = max(0.0, (equity - mm) / gross)
    return MarginState(equity, gross, net, im, mm, im / equity, mm / equity, x)


def margin_alerts(st: MarginState, *, max_margin_ratio: float, min_liq_distance_pct: float) -> list[str]:
    """Причины для аварийного закрытия (пустой список — всё в норме)."""
    out = []
    if st.gross <= 0:
        return out
    if st.equity <= 0:
        return ["капитал <= 0"]
    if st.ratio >= max_margin_ratio:
        out.append(f"поддерживающая маржа {st.ratio * 100:.0f}% капитала >= {max_margin_ratio * 100:.0f}%")
    if st.adverse_move_to_liq * 100 < min_liq_distance_pct:
        out.append(f"до ликвидации {st.adverse_move_to_liq * 100:.1f}% < {min_liq_distance_pct}%")
    return out
