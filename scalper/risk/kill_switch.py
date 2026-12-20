"""Kill-Switch: просадка, серия убытков, дневной лимит. Состояние переживает перезапуск."""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("kill")
DAY_MS = 86_400_000


class KillSwitch:
    def __init__(self, state_path: Path | None, *, max_drawdown_pct: float, max_consecutive_losses: int,
                 daily_loss_limit_pct: float, trailing: bool = False):
        self.trailing = trailing                     # True: просадка считается от максимума капитала
        self.path = state_path
        self.max_dd = max_drawdown_pct
        self.max_losses = max_consecutive_losses
        self.daily_limit = daily_loss_limit_pct
        self.reference_equity: float | None = None   # депозит, от которого считается просадка
        self.tripped = False
        self.reason = ""
        self.consecutive_losses = 0
        self.day = -1
        self.day_start_equity = 0.0
        self.day_pnl = 0.0
        self.daily_halt = False
        self._load()

    def _load(self) -> None:
        if self.path and self.path.exists():
            s = json.loads(self.path.read_text())
            self.reference_equity = s.get("reference_equity")
            self.tripped = s.get("tripped", False)
            self.reason = s.get("reason", "")
            self.consecutive_losses = s.get("consecutive_losses", 0)
            self.day, self.day_start_equity = s.get("day", -1), s.get("day_start_equity", 0.0)
            self.day_pnl, self.daily_halt = s.get("day_pnl", 0.0), s.get("daily_halt", False)

    def _save(self) -> None:
        if self.path:
            self.path.write_text(json.dumps({
                "reference_equity": self.reference_equity, "tripped": self.tripped, "reason": self.reason,
                "consecutive_losses": self.consecutive_losses, "day": self.day,
                "day_start_equity": self.day_start_equity, "day_pnl": self.day_pnl,
                "daily_halt": self.daily_halt}))

    def reset(self, equity: float | None = None) -> None:
        self.tripped, self.reason, self.consecutive_losses = False, "", 0
        self.daily_halt, self.day = False, -1
        self.reference_equity = equity
        self._save()

    def _trip(self, reason: str) -> None:
        if not self.tripped:
            self.tripped, self.reason = True, reason
            log.critical("KILL-SWITCH: %s", reason)
            self._save()

    def _roll_day(self, now_ms: int, equity: float) -> None:
        d = now_ms // DAY_MS
        if d != self.day:
            self.day, self.day_start_equity, self.day_pnl, self.daily_halt = d, equity, 0.0, False
            self._save()

    def on_equity(self, equity: float, now_ms: int) -> None:
        if self.reference_equity is None:
            self.reference_equity = equity
            self._save()
        elif self.trailing and equity > self.reference_equity:
            self.reference_equity = equity
            self._save()
        self._roll_day(now_ms, equity)
        dd = (self.reference_equity - equity) / self.reference_equity * 100.0
        if dd >= self.max_dd:
            self._trip(f"просадка {dd:.1f}% >= {self.max_dd}% (депозит {self.reference_equity:.2f}, сейчас {equity:.2f})")

    def on_trade_closed(self, net_pnl: float, now_ms: int) -> None:
        self.consecutive_losses = self.consecutive_losses + 1 if net_pnl < 0 else 0
        self.day_pnl += net_pnl
        if self.consecutive_losses >= self.max_losses:
            self._trip(f"{self.consecutive_losses} убыточных сделок подряд")
        elif self.day_start_equity > 0 and -self.day_pnl / self.day_start_equity * 100.0 >= self.daily_limit:
            if not self.daily_halt:
                log.warning("Дневной лимит убытка достигнут: новые входы запрещены до 00:00 UTC")
            self.daily_halt = True
        self._save()

    def can_trade(self, now_ms: int) -> bool:
        if self.tripped:
            return False
        if self.daily_halt and now_ms // DAY_MS != self.day:
            self.daily_halt = False
        return not self.daily_halt
