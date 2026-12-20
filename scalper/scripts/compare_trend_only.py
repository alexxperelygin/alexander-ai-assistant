"""Сравнение: чистый Тренд (без ноги Керри) против Тренд+Керри при потолке волатильности 10/15/20%.

  python scripts/compare_trend_only.py
"""
import sys, numpy as np, pandas as pd
sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent.parent))
from backtest.portfolio_bt import *
from config.settings import load_params
cfg=load_params().portfolio
mkt=load_market(cfg.universe)
start="2020-03-31"
V={"Тренд+Керри 10%":dict(target_vol=0.10),"Тренд+Керри 15%":dict(target_vol=0.15),
   "чистый Тренд 10%":dict(target_vol=0.10,n_carry=0),"чистый Тренд 15%":dict(target_vol=0.15,n_carry=0),
   "чистый Тренд 20%":dict(target_vol=0.20,n_carry=0)}
for prof in ("bingx","binance"):
    print(f"\n=== лоты {prof} ===\n"+HEAD)
    for n,u in V.items():
        c=cfg.model_copy(update=u)
        r=run(mkt,c,start=start,profile=prof)
        print(line(n,r))
        y=by_year(r.equity)
        print(f"    по годам: "+" ".join(f"{k}:{v:+.0f}" for k,v in y.items())+f" | сделок/год {r.trades/(len(r.equity)/365):.0f}, ср. номинал {r.avg_pos_notional:.1f}, плечо {r.avg_gross/r.equity.mean():.2f}x, пропусков {sum(r.skipped.values())}")
        if prof=="bingx":
            print(line("    издержки x2",run(mkt,c,start=start,profile=prof,cost_mult=2.0)))
            print(line("    лаг 25 ч",run(mkt,c,start=start,profile=prof,lag_hours=25)))
print("\n--- Старт в каждый квартал, 12 мес, bingx ---")
print(f"{'конфигурация':34}{'стартов':>7}{'kill, %':>8}{'ликв.':>6}{'медиана $':>10}{'худший $':>9}{'лучший $':>9}{'в плюсе %':>9}{'мес до kill':>11}")
for n,u in V.items():
    print(f"{n:34}"+rolling(mkt,cfg.model_copy(update=u),"bingx"))
