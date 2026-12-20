"""Проверка счёта и всех типов ордеров на бирже (testnet или боевой — по .env).

  python -m scripts.exchange_check            только чтение + лимитка вдали от рынка с отменой
  python -m scripts.exchange_check --trade    + сделка минимальным лотом: вход, биржевой SL, TP, закрытие
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

import aiohttp

from config.settings import Settings, load_params
from core.exchange.base import Instrument
from core.exchange.binance_broker import BinanceBroker
from core.exchange.binance_rest import BinanceRest


async def main(trade: bool) -> int:
    s, p = Settings(), load_params()
    s.mode = "exchange"
    s.validate_mode()
    sym = p.symbols[0]
    print(f"Среда: {'TESTNET' if s.testnet else 'БОЕВОЙ СЧЁТ'} | {s.rest_base} | {sym}")
    rest = BinanceRest(s.rest_base, s.binance_api_key, s.binance_api_secret)
    await rest.start()
    fills, ends = [], []
    ok = True

    def step(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"[{'OK' if good else 'FAIL'}] {name} {detail}")

    try:
        info = await rest.exchange_info()
        inst = Instrument.from_exchange_info(next(x for x in info["symbols"] if x["symbol"] == sym))
        broker = BinanceBroker(rest, s.ws_base, {sym: inst}, leverage=p.risk.leverage, margin_mode=p.risk.margin_mode)

        async def on_fill(f):
            fills.append(f)

        async def on_end(cid, status):
            ends.append((cid, status))

        broker.subscribe(sym, on_fill, on_end)
        await broker.start()
        step("подпись, плечо, маржа, user stream", broker.user_connected)
        step("комиссии счёта", broker.maker_fee is not None, f"maker={broker.maker_fee} taker={broker.taker_fee}")
        eq = await broker.equity()
        step("equity", eq > 0, f"{eq:.2f} USDT")
        t = await rest.request("GET", "/fapi/v1/ticker/bookTicker", {"symbol": sym})
        bid, ask = float(t["bidPrice"]), float(t["askPrice"])
        qty = max(inst.ceil_qty(inst.min_notional / bid * 1.05), inst.min_qty)
        tag = str(int(time.time()))[-6:]

        t0 = time.time()
        await broker.place_limit(sym, "BUY", qty, inst.floor_price(bid * 0.97), f"e{tag}-1", post_only=True)
        rtt = (time.time() - t0) * 1000
        reg, _ = await broker.open_orders(sym)
        step("Post-Only лимитка принята", any(o["clientOrderId"] == f"e{tag}-1" for o in reg), f"RTT {rtt:.0f} мс")
        await broker.cancel(sym, f"e{tag}-1")
        await asyncio.sleep(1)
        step("отмена + событие в user stream", (f"e{tag}-1", "CANCELED") in ends)

        if trade:
            await broker.place_market(sym, "BUY", qty, f"e{tag}-2")
            await asyncio.sleep(1.5)
            step("market-вход, исполнение в user stream", any(f.cid == f"e{tag}-2" for f in fills),
                 f"позиция {await broker.position(sym)}")
            px = fills[-1].price if fills else ask
            await broker.place_stop(sym, "SELL", inst.floor_price(px * 0.98), f"s{tag}-3")
            reg, algo = await broker.open_orders(sym)
            step("биржевой STOP_MARKET closePosition", len(reg) + len(algo) >= 1, f"обычных={len(reg)} algo={len(algo)}")
            await broker.place_limit(sym, "SELL", qty, inst.ceil_price(px * 1.02), f"t{tag}-4", post_only=True, reduce_only=True)
            try:
                await broker.place_trailing(sym, "SELL", qty, inst.ceil_price(px * 1.01), 0.1, f"r{tag}-5")
                step("TRAILING_STOP_MARKET", True)
            except Exception as e:
                step("TRAILING_STOP_MARKET", False, str(e))
            reg, algo = await broker.open_orders(sym)
            print(f"     открытые ордера: обычных={len(reg)} algo={len(algo)}")
            await broker.cancel_all(sym)
            reg, algo = await broker.open_orders(sym)
            step("cancel_all снял все ордера", not reg and not algo)
            await broker.place_market(sym, "SELL", qty, f"x{tag}-6", reduce_only=True)
            await asyncio.sleep(1.5)
            step("позиция закрыта", abs(await broker.position(sym)) == 0,
                 f"комиссии {sum(f.fee for f in fills):.5f} USDT")
        await broker.stop()
    except (aiohttp.ClientError, Exception) as e:
        step("исключение", False, repr(e))
    finally:
        await rest.close()
    print("ИТОГ:", "все проверки пройдены" if ok else "ЕСТЬ ОШИБКИ")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--trade", action="store_true")
    logging.basicConfig(level=logging.WARNING, stream=sys.stdout)
    sys.exit(asyncio.run(main(ap.parse_args().trade)))
