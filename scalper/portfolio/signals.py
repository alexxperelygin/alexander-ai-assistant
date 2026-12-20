"""Сигналы Тренд и Керри. Одни и те же функции используются бэктестом и боевым раннером.

Вход — дневные данные: close (цены закрытия) и fund (сумма ставок финансирования за день),
DataFrame'ы с одинаковым индексом дат и колонками-инструментами. Строка t использует только данные <= t.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

PPY = 365


def realized_vol(close: pd.DataFrame, span: int = 30) -> pd.DataFrame:
    """Годовая волатильность (EWMA дневных доходностей)."""
    return close.pct_change(fill_method=None).ewm(span=span, min_periods=20).std() * np.sqrt(PPY)


def trend_score(close: pd.DataFrame, lookbacks=(20, 40, 60), channels=(20, 55)) -> pd.DataFrame:
    """Ансамбль из 5 правил: знак доходности за 20/40/60 дней и положение цены относительно середины
    канала 20/55 дней. Значение в [-1, 1]; NaN, пока не хватает истории для самого длинного окна."""
    parts = [np.sign(close / close.shift(L) - 1) for L in lookbacks]
    parts += [np.sign(close - (close.rolling(N).max() + close.rolling(N).min()) / 2) for N in channels]
    return sum(parts) / len(parts)       # NaN в любом правиле -> NaN в оценке


def trend_strength(close: pd.DataFrame, vol: pd.DataFrame, lookback: int = 60) -> pd.DataFrame:
    """Непрерывная сила тренда для разрешения ничьих: |доходность за lookback| в единицах волатильности."""
    return (close / close.shift(lookback) - 1).abs() / vol.replace(0, np.nan)


def carry_score(fund: pd.DataFrame, active: pd.DataFrame, lookbacks=(7, 30)) -> pd.DataFrame:
    """Средний процентильный ранг ставки финансирования по окнам. 0 = самая низкая ставка (кандидат в лонг:
    шорты платят лонгам), 1 = самая высокая (кандидат в шорт)."""
    ranks = [fund.rolling(L, min_periods=L).mean().where(active).rank(axis=1, pct=True) for L in lookbacks]
    return sum(ranks) / len(ranks)


def daily_funding(events: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Сумма ставок финансирования по дням (события могут идти раз в 8, 4 или 1 час)."""
    if events.empty:
        return pd.Series(0.0, index=index)
    return events.groupby(events.index.floor("D")).sum().reindex(index).fillna(0.0)
