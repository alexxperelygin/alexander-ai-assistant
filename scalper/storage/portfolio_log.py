"""Журнал портфельного раннера: тот же SQLite-журнал, что у скальпера (equity, events), плюс ордера,
ребалансировки, позиции и маржа. Ордера дублируются в CSV."""
from __future__ import annotations

import json
from pathlib import Path

from .trade_log import TradeLog

ORDER_COLS = ["ts", "run_id", "symbol", "side", "qty", "price", "kind", "status", "filled_qty", "avg_price",
              "reduce_only", "reason", "order_id"]


class PortfolioLog(TradeLog):
    def __init__(self, directory: Path, run_id: str, name: str = "portfolio"):
        super().__init__(directory, run_id, name, csv_cols=ORDER_COLS)
        self.db.execute(f"CREATE TABLE IF NOT EXISTS orders ({', '.join(ORDER_COLS)})")
        self.db.execute("CREATE TABLE IF NOT EXISTS rebalances (ts INTEGER, run_id, equity REAL, payload)")
        self.db.execute("CREATE TABLE IF NOT EXISTS positions (ts INTEGER, run_id, symbol, qty REAL, mark REAL, "
                        "notional REAL, liq_price REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS margin (ts INTEGER, run_id, equity REAL, gross REAL, usage REAL, "
                        "ratio REAL, liq_distance REAL)")
        self.db.commit()

    def order(self, **o) -> None:
        o["run_id"] = self.run_id
        row = [o.get(c) for c in ORDER_COLS]
        self.db.execute(f"INSERT INTO orders VALUES ({', '.join('?' * len(ORDER_COLS))})", row)
        self.db.commit()
        self._csv.writerow(row)
        self._csv_f.flush()

    def rebalance(self, ts: int, equity: float, payload: dict) -> None:
        self.db.execute("INSERT INTO rebalances VALUES (?,?,?,?)",
                        (ts, self.run_id, equity, json.dumps(payload, ensure_ascii=False, default=str)))
        self.db.commit()

    def snapshot(self, ts: int, equity: float, positions: dict, st) -> None:
        self.equity(ts, equity)
        for p in positions.values():
            self.db.execute("INSERT INTO positions VALUES (?,?,?,?,?,?,?)",
                            (ts, self.run_id, p.symbol, p.qty, p.mark_price, p.qty * p.mark_price, p.liq_price))
        liq = None if st.adverse_move_to_liq == float("inf") else st.adverse_move_to_liq
        self.db.execute("INSERT INTO margin VALUES (?,?,?,?,?,?,?)",
                        (ts, self.run_id, equity, st.gross, st.usage, st.ratio, liq))
        self.db.commit()
