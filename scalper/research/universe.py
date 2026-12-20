"""Расширенная выборка: часовые свечи и ставки финансирования по ликвидным USDT-перпетуалам."""
from __future__ import annotations

import io
import sys
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from research.klines import load

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT",
        "LTCUSDT", "DOTUSDT", "TRXUSDT", "BCHUSDT", "ATOMUSDT", "NEARUSDT", "UNIUSDT", "ETCUSDT", "FILUSDT",
        "XLMUSDT", "AAVEUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "SUIUSDT", "INJUSDT", "HBARUSDT", "ALGOUSDT",
        "SANDUSDT", "EOSUSDT", "XTZUSDT"]
START, END = "2020-01", "2026-11"
FROOT = Path(__file__).resolve().parent.parent / "data" / "funding"
FURL = "https://data.binance.vision/data/futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m}.zip"


def _fmonth(s: str, m: str):
    f = FROOT / f"{s}-{m}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    try:
        with urllib.request.urlopen(FURL.format(s=s, m=m), timeout=60) as r:
            raw = r.read()
    except Exception:
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as fh:
        df = pd.read_csv(fh)
    df = pd.DataFrame({"t": df.iloc[:, 0].astype("int64"), "rate": df.iloc[:, -1].astype(float)})
    FROOT.mkdir(parents=True, exist_ok=True)
    df.to_pickle(f)
    return df


def funding(s: str) -> pd.Series:
    months = [str(p) for p in pd.period_range(START, END, freq="M")]
    with ThreadPoolExecutor(8) as ex:
        parts = [p for p in ex.map(lambda m: _fmonth(s, m), months) if p is not None]
    if not parts:
        return pd.Series(dtype=float)
    df = pd.concat(parts).drop_duplicates("t").sort_values("t")
    return pd.Series(df["rate"].to_numpy(), index=pd.to_datetime(df["t"], unit="ms").dt.floor("h"))


def panel(freq: str = "1D"):
    """Возвращает (close, funding) — DataFrame'ы по инструментам с шагом freq. funding — сумма ставок за период."""
    cache = FROOT.parent / f"panel_{freq}.pkl"
    if cache.exists():
        return pd.read_pickle(cache)
    closes, funds = {}, {}
    for s in SYMS:
        try:
            k = load(s, "1h", START, END)
        except ValueError:
            continue
        idx = pd.to_datetime(k["t"], unit="ms")
        closes[s] = pd.Series(k["c"].to_numpy(), index=idx).resample(freq).last()
        f = funding(s)
        funds[s] = f.groupby(level=0).sum().resample(freq).sum() if len(f) else pd.Series(dtype=float)
        print(s, len(k), idx[0].date(), "funding:", len(f), flush=True)
    out = (pd.DataFrame(closes), pd.DataFrame(funds).reindex(pd.DataFrame(closes).index).fillna(0.0))
    pd.to_pickle(out, cache)
    return out


if __name__ == "__main__":
    for fr in sys.argv[1:] or ["1D"]:
        c, f = panel(fr)
        print(fr, c.shape, c.index[0], c.index[-1], "средняя ставка финансирования, % годовых:",
              round(float(f.sum().sum() / c.notna().sum().sum() * (365 if fr == "1D" else 365 * 6) * 100), 1))
