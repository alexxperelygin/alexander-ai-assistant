"""Журнал сделок, задержек и equity: SQLite + дублирование сделок в CSV."""
from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

TRADE_COLS = ["run_id", "symbol", "side", "mode", "qty", "entry_ts", "entry_price", "exit_ts", "exit_price",
              "exit_reason", "gross_pnl", "fees", "net_pnl", "hold_ms", "ack_ms", "fill_ms", "equity_after", "features"]


class TradeLog:
    def __init__(self, directory: Path, run_id: str, name: str = "trades", csv_cols: list[str] | None = None):
        directory.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.db = sqlite3.connect(directory / f"{name}.sqlite")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, {', '.join(TRADE_COLS)})")
        self.db.execute("CREATE TABLE IF NOT EXISTS latency (ts INTEGER, run_id, name, ms REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS equity (ts INTEGER, run_id, equity REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER, run_id, level, msg)")
        self.csv_path = directory / f"{name}.csv"
        new = not self.csv_path.exists()
        self._csv_f = self.csv_path.open("a", newline="")
        self._csv = csv.writer(self._csv_f)
        if new:
            self._csv.writerow(csv_cols or TRADE_COLS)
        self.trades: list[dict] = []

    def trade(self, **t) -> None:
        t["run_id"] = self.run_id
        t["features"] = json.dumps(t.get("features") or {})
        row = [t.get(c) for c in TRADE_COLS]
        self.db.execute(f"INSERT INTO trades ({', '.join(TRADE_COLS)}) VALUES ({', '.join('?' * len(TRADE_COLS))})", row)
        self.db.commit()
        self._csv.writerow(row)
        self._csv_f.flush()
        self.trades.append(t)

    def latency(self, ts: int, name: str, ms: float) -> None:
        self.db.execute("INSERT INTO latency VALUES (?,?,?,?)", (ts, self.run_id, name, ms))

    def equity(self, ts: int, equity: float) -> None:
        self.db.execute("INSERT INTO equity VALUES (?,?,?)", (ts, self.run_id, equity))
        self.db.commit()

    def event(self, ts: int, level: str, msg: str) -> None:
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (ts, self.run_id, level, msg))
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()
        self._csv_f.close()


def summarize(trades: list[dict], start_equity: float) -> dict:
    n = len(trades)
    if not n:
        return {"trades": 0}
    net = [t["net_pnl"] for t in trades]
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x <= 0]
    eq, peak, mdd = start_equity, start_equity, 0.0
    for x in net:
        eq += x
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak * 100)
    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t["exit_reason"]] = reasons.get(t["exit_reason"], 0) + 1
    return {
        "trades": n, "win_rate_pct": round(len(wins) / n * 100, 1),
        "gross_pnl": round(sum(t["gross_pnl"] for t in trades), 4), "fees": round(sum(t["fees"] for t in trades), 4),
        "net_pnl": round(sum(net), 4), "return_pct": round(sum(net) / start_equity * 100, 2),
        "avg_win": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "max_drawdown_pct": round(mdd, 2), "final_equity": round(eq, 2),
        "maker_entries": sum(1 for t in trades if t["mode"] == "maker"), "exit_reasons": reasons,
    }
