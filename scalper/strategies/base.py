from __future__ import annotations

from abc import ABC, abstractmethod

from core.events import Bar, Signal


class Strategy(ABC):
    @abstractmethod
    def on_bar(self, bar: Bar) -> Signal | None:
        """Получает закрытые бары всех интервалов (1s/5s/30s). Возвращает сигнал или None."""
