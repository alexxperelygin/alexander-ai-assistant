"""Загрузка исторических тиков (aggTrades) Binance USDT-M с data.binance.vision."""
from __future__ import annotations

import io
import urllib.request
import zipfile
from pathlib import Path

import pandas as pd

URL = "https://data.binance.vision/data/futures/um/daily/aggTrades/{s}/{s}-aggTrades-{d}.zip"
COLS = ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"]


def load_day(symbol: str, date: str, cache: Path) -> pd.DataFrame:
    """Возвращает DataFrame [ts, price, qty, is_buy] за сутки (UTC). Кэширует в parquet-подобный pickle."""
    cache.mkdir(parents=True, exist_ok=True)
    f = cache / f"{symbol}-{date}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    with urllib.request.urlopen(URL.format(s=symbol, d=date), timeout=120) as r:
        raw = r.read()
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        with z.open(z.namelist()[0]) as fh:
            head = fh.readline().decode()
            fh.seek(0)
            df = pd.read_csv(fh, header=0 if "price" in head else None, names=None if "price" in head else COLS)
    maker = df["is_buyer_maker"]
    if maker.dtype != bool:
        maker = maker.astype(str).str.lower() == "true"
    out = pd.DataFrame({"ts": df["transact_time"].astype("int64"), "price": df["price"].astype(float),
                        "qty": df["quantity"].astype(float), "is_buy": ~maker})
    out.to_pickle(f)
    return out
