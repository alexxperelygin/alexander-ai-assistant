"""Параметры концентрированного портфеля (секция portfolio в params.yaml)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class PortfolioCfg(BaseModel):
    universe: list[str] = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT",
                           "AVAXUSDT", "LINKUSDT", "LTCUSDT"]
    start_equity: float = 170.0          # для бэктеста и режима --paper
    gross_leverage: float = Field(2.0, gt=0, le=5)    # сумма |позиций| / капитал при полностью занятых слотах
    exchange_leverage: int = Field(5, ge=1, le=20)    # плечо, выставляемое на бирже (определяет залог)
    margin_mode: Literal["CROSSED", "ISOLATED"] = "CROSSED"
    n_trend: int = Field(4, ge=0, le=10)              # слотов тренда
    n_carry: int = Field(2, ge=0, le=5)               # слотов керри на КАЖДУЮ сторону (лонг и шорт)
    trend_min_score: float = 0.6                      # минимум |оценки| тренда (0.6 = согласны 4 правила из 5)
    trend_lookbacks: list[int] = [20, 40, 60]
    channel_lookbacks: list[int] = [20, 55]
    carry_lookbacks: list[int] = [7, 30]
    # потолок ожидаемой годовой волатильности портфеля (доля капитала); веса сжимаются, никогда не раздуваются.
    # null = выключено: слоты всегда полного размера (gross_leverage), просадки 55-80% — см. README
    target_vol: float | None = Field(0.10, gt=0, le=2)
    vol_window: int = 60                              # дней для оценки ковариации
    vol_scaling: bool = True                          # слот масштабируется обратно волатильности (0.5x..1.5x)
    max_symbol_weight: float = 0.75                   # предел |позиции| по одному инструменту, доля капитала
    rebalance_band: float = 0.25                      # не трогать позицию, если отклонение < 25% её размера
    rebalance_utc: str = "00:05"
    limit_wait_s: float = 45                          # сколько ждать лимитный ордер до замены рыночным
    check_interval_s: float = 60
    mmr: float = 0.01                                 # консервативная ставка поддерживающей маржи
    max_margin_usage_pct: float = Field(60, gt=0, le=100)   # начальная маржа / капитал, выше — веса урезаются
    max_margin_ratio: float = Field(0.5, gt=0, le=1)        # поддерж. маржа / капитал, выше — аварийное закрытие
    min_liq_distance_pct: float = 10                  # ближе к ликвидации — аварийное закрытие
    max_drawdown_pct: float = Field(25, gt=0, le=100)
    kill_from_peak: bool = True                       # просадка считается от максимума капитала
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002

    @field_validator("universe")
    @classmethod
    def _upper(cls, v: list[str]) -> list[str]:
        if not 4 <= len(v) <= 12:
            raise ValueError("universe: от 4 до 12 инструментов")
        return [s.upper() for s in v]

    @property
    def n_slots(self) -> int:
        return self.n_trend + 2 * self.n_carry

    @property
    def slot_weight(self) -> float:
        return self.gross_leverage / max(self.n_slots, 1)
