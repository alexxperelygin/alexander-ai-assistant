"""Загрузка месячных свечей Binance USDT-M (data.binance.vision) -> numpy."""
from __future__ import annotations

import io
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent / "data" / "klines"
URL = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/{tf}/{s}-{tf}-{m}.zip"


def _month(symbol: str, tf: str, month: str) -> pd.DataFrame | None:
    f = ROOT / f"{symbol}-{tf}-{month}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    try:
        with urllib.request.urlopen(URL.format(s=symbol, tf=tf, m=month), timeout=60) as r:
            raw = r.read()
    except Exception:
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as fh:
        df = pd.read_csv(fh, header=None)
    if not str(df.iloc[0, 0]).isdigit():
        df = df.iloc[1:]
    df = df.iloc[:, :6].astype(float)
    df.columns = ["t", "o", "h", "l", "c", "v"]
    ROOT.mkdir(parents=True, exist_ok=True)
    df.to_pickle(f)
    return df


def load(symbol: str, tf: str, start: str, end: str) -> pd.DataFrame:
    months = [str(p) for p in pd.period_range(start, end, freq="M")]
    with ThreadPoolExecutor(8) as ex:
        parts = [p for p in ex.map(lambda m: _month(symbol, tf, m), months) if p is not None]
    df = pd.concat(parts).drop_duplicates("t").sort_values("t").reset_index(drop=True)
    return df


def resample(df: pd.DataFrame, k: int) -> pd.DataFrame:
    g = (df["t"] // (k * (df["t"].iloc[1] - df["t"].iloc[0]))).astype("int64")
    return df.groupby(g).agg(t=("t", "first"), o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"),
                             v=("v", "sum")).reset_index(drop=True)
