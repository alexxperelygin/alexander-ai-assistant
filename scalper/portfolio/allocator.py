"""Целевые веса концентрированного портфеля и их перевод в лоты биржи."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from core.exchange.base import Instrument

from .config import PortfolioCfg


def _ok(x) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def target_weights(cfg: PortfolioCfg, trend: dict[str, float], strength: dict[str, float],
                   carry: dict[str, float], vol: dict[str, float],
                   prev_legs: dict | None = None) -> tuple[dict[str, float], dict]:
    """Возвращает (веса со знаком в долях капитала, расшифровка по ногам).

    Тренд: до n_trend инструментов с |оценкой| >= trend_min_score, по убыванию |оценки|, затем силы тренда.
    Керри: n_carry с самой низкой ставкой финансирования в лонг и n_carry с самой высокой в шорт.
    Каждый слот = gross_leverage / (n_trend + 2*n_carry) капитала; незанятые слоты остаются в кэше.

    prev_legs — состав прошлого дня. Буфер против лишнего оборота: действующая позиция тренда уступает слот
    только инструменту со строго большей |оценкой|; позиция керри держится, пока остаётся в числе
    n_carry + 1 крайних по ставке.
    """
    slot = cfg.slot_weight
    prev_t = (prev_legs or {}).get("trend", {})
    prev_c = (prev_legs or {}).get("carry", {})
    syms = [s for s in cfg.universe if _ok(vol.get(s)) and vol[s] > 0]
    vols = sorted(vol[s] for s in syms)
    med = vols[len(vols) // 2] if vols else 0.0

    def scale(s: str) -> float:
        return min(1.5, max(0.5, med / vol[s])) if cfg.vol_scaling and med > 0 else 1.0

    def incumbent(s: str) -> bool:
        return s in prev_t and prev_t[s] * trend[s] > 0

    legs: dict[str, dict[str, float]] = {"trend": {}, "carry": {}}
    cand = [s for s in syms if _ok(trend.get(s)) and abs(trend[s]) >= cfg.trend_min_score - 1e-9]
    cand.sort(key=lambda s: (-abs(trend[s]), not incumbent(s), -(strength.get(s) if _ok(strength.get(s)) else 0.0), s))
    for s in cand[:cfg.n_trend]:
        legs["trend"][s] = math.copysign(slot * scale(s), trend[s])

    ranked = sorted((s for s in syms if _ok(carry.get(s))), key=lambda s: (carry[s], s))
    k = cfg.n_carry
    if k and len(ranked) >= 2 * k + 1:                         # нужен хотя бы один инструмент «посередине»
        def pick(order: list[str], sign: int) -> list[str]:
            keep = [s for s in order[:k + 1] if prev_c.get(s, 0.0) * sign > 0][:k]
            return keep + [s for s in order if s not in keep][:k - len(keep)]
        longs = pick(ranked, 1)
        shorts = pick([s for s in reversed(ranked) if s not in longs], -1)
        for s in longs:
            legs["carry"][s] = slot * scale(s)
        for s in shorts:
            legs["carry"][s] = -slot * scale(s)

    w: dict[str, float] = {}
    for leg in legs.values():
        for s, x in leg.items():
            w[s] = w.get(s, 0.0) + x
    cap = cfg.max_symbol_weight
    w = {s: max(-cap, min(cap, x)) for s, x in w.items() if abs(x) > 1e-12}
    gross = sum(abs(x) for x in w.values())
    if gross > cfg.gross_leverage:                              # vol-масштаб не должен раздувать плечо
        w = {s: x * cfg.gross_leverage / gross for s, x in w.items()}
    return w, legs


def portfolio_vol(weights: dict[str, float], returns) -> float:
    """Ожидаемая годовая волатильность портфеля по ковариации дневных доходностей (DataFrame, последние N дней)."""
    syms = [s for s in weights if s in returns.columns]
    if not syms:
        return 0.0
    r = returns[syms].dropna()
    if len(r) < 20:
        return float("nan")
    w = np.array([weights[s] for s in syms])
    cov = np.atleast_2d(np.cov(r.to_numpy(), rowvar=False))
    return float(np.sqrt(max(w @ cov @ w, 0.0) * 365))


def cap_by_vol(cfg: PortfolioCfg, weights: dict[str, float], returns) -> tuple[dict[str, float], float]:
    """Сжимает веса так, чтобы ожидаемая волатильность портфеля не превышала target_vol. Никогда не увеличивает."""
    if not cfg.target_vol or not weights:
        return weights, 1.0
    v = portfolio_vol(weights, returns)
    if not v or math.isnan(v) or v <= cfg.target_vol:
        return weights, 1.0
    k = cfg.target_vol / v
    return {s: x * k for s, x in weights.items()}, k


def cap_by_margin(cfg: PortfolioCfg, weights: dict[str, float]) -> tuple[dict[str, float], float]:
    """Урезает веса, если начальная маржа (gross / биржевое плечо) превышает max_margin_usage_pct капитала."""
    gross = sum(abs(x) for x in weights.values())
    limit = cfg.max_margin_usage_pct / 100.0 * cfg.exchange_leverage
    if gross <= limit or gross == 0:
        return weights, 1.0
    k = limit / gross
    return {s: x * k for s, x in weights.items()}, k


def min_order_notional(ins: Instrument, price: float) -> float:
    """Минимальный номинал ордера, который примет биржа."""
    return max(ins.min_notional, ins.min_qty * price)


def to_lots(weights: dict[str, float], equity: float, prices: dict[str, float],
            instruments: dict[str, Instrument], current: dict[str, float] | None = None,
            band: float = 0.0) -> tuple[dict[str, float], dict[str, str]]:
    """Веса -> количество со знаком, округлённое вниз до шага лота. Позиция, не проходящая
    minQty/minNotional, не открывается (попадает в skipped с причиной).

    current — текущие позиции. Гистерезис против «дребезга» на границе минимального лота: уже открытая
    позиция того же знака удерживается минимальным лотом, пока цель не упала ниже половины минимума.
    band — полоса нечувствительности (доля размера позиции): пока цель до округления отличается от текущей
    позиции меньше чем на band, позиция не меняется (иначе округление до лота даёт сделки туда-обратно)."""
    out: dict[str, float] = {}
    skipped: dict[str, str] = {}
    for s, w in weights.items():
        ins, p = instruments.get(s), prices.get(s)
        if ins is None or not p or p <= 0:
            skipped[s] = "нет инструмента или цены"
            continue
        want = abs(w) * equity / p
        held = (current or {}).get(s, 0.0)
        if held * w > 0 and abs(want - abs(held)) < band * max(want, abs(held)):
            out[s] = held                      # отклонение в пределах полосы: позицию не трогаем
            continue
        q = ins.floor_qty(want)
        need = min_order_notional(ins, p)
        if q < ins.min_qty or q * p < need:
            floor_lot = max(ins.min_qty, ins.ceil_qty(need / p))
            if held * w > 0 and want >= 0.5 * floor_lot:
                out[s] = math.copysign(min(abs(held), floor_lot), w)
                continue
            skipped[s] = f"номинал {abs(w) * equity:.2f} USDT ниже минимума биржи {floor_lot * p:.2f} USDT"
            continue
        out[s] = math.copysign(q, w)
    return out, skipped


@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: str            # BUY / SELL
    qty: float
    reduce_only: bool    # ордер только уменьшает позицию
    notional: float
    reason: str


def plan_rebalance(cfg: PortfolioCfg, equity: float, current: dict[str, float], target: dict[str, float],
                   prices: dict[str, float], instruments: dict[str, Instrument]) -> list[PlannedOrder]:
    """План ордеров: сначала сокращения (освобождают маржу), затем наращивания.

    Мелкие отклонения (< rebalance_band от размера позиции) игнорируются: комиссия за подстройку дороже пользы.
    Полное закрытие и смена знака исполняются всегда. Остаток меньше шага лота не трогается.
    """
    orders: list[PlannedOrder] = []
    for s in sorted(set(current) | set(target)):
        cur, tgt = current.get(s, 0.0), target.get(s, 0.0)
        ins, p = instruments.get(s), prices.get(s)
        if ins is None or not p:
            continue
        delta = tgt - cur
        qty = ins.floor_qty(abs(delta))
        if qty <= 0:
            continue
        closing = tgt == 0.0 and cur != 0.0
        flip = cur * tgt < 0
        notional = qty * p
        opening = cur == 0.0
        if not (closing or flip or opening) and abs(delta) < cfg.rebalance_band * max(abs(cur), abs(tgt)):
            continue
        reduce_only = abs(tgt) < abs(cur) and not flip
        if not reduce_only and (qty < ins.min_qty or notional < min_order_notional(ins, p)):
            continue                                   # биржа не примет такой ордер на открытие
        reason = "закрытие" if closing else "разворот" if flip else "сокращение" if reduce_only else \
                 "открытие" if cur == 0 else "наращивание"
        orders.append(PlannedOrder(s, "BUY" if delta > 0 else "SELL", qty, reduce_only, notional, reason))
    orders.sort(key=lambda o: (not o.reduce_only, o.symbol))
    return orders
