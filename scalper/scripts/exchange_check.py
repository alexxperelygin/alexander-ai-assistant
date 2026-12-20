"""Проверка подключения к выбранной бирже перед запуском портфеля.

  python scripts/exchange_check.py --exchange bingx
  python scripts/exchange_check.py --exchange binance

Без ключей выполняется только публичная часть (время, инструменты, минимальные лоты под депозит).
С ключами: баланс, позиции, режим позиций, плечо и — только в DEMO_MODE — пробный лимитный ордер
далеко от рынка с немедленной отменой.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import Settings, load_params          # noqa: E402
from core.exchange.client import ExchangeError, make_client  # noqa: E402
from portfolio.allocator import min_order_notional           # noqa: E402

OK, BAD, SKIP, WARN = "[ OK ]", "[FAIL]", "[ -- ]", "[WARN]"


async def run(a) -> int:
    settings, params = Settings(), load_params(a.params)
    cfg = params.portfolio
    exchange = a.exchange or settings.exchange
    client = make_client(settings, exchange)
    deposit = a.deposit or cfg.start_equity
    failed = 0
    print(f"Биржа: {exchange} | DEMO_MODE={settings.demo_mode} "
          f"({'демо-счёт' if settings.demo_mode else 'БОЕВОЙ СЧЁТ'}) | ключи: {'есть' if client.has_keys else 'нет'}\n")
    await client.start()
    try:
        t0 = time.time()
        srv = await client.server_time()
        rtt = (time.time() - t0) * 1000
        print(f"{OK} Сервер доступен: RTT {rtt:.0f} мс, расхождение часов {srv - time.time() * 1000:+.0f} мс")

        ins = await client.instruments(cfg.universe)
        missing = [s for s in cfg.universe if s not in ins]
        print(f"{BAD if missing else OK} Инструменты портфеля: {len(ins)} из {len(cfg.universe)}"
              + (f"; нет на бирже: {', '.join(missing)}" if missing else ""))
        failed += bool(missing)

        slot = cfg.slot_weight * deposit
        print(f"\nМинимальные лоты под депозит {deposit:.0f} USDT (слот при полном плече {cfg.gross_leverage}x: {slot:.1f} USDT):")
        print(f"  {'инструмент':10}{'цена':>12}{'шаг лота':>10}{'мин. ордер, USDT':>18}{'шаг, USDT':>11}   проходит при позиции")
        too_big = []
        for s, i in ins.items():
            bid, ask = await client.top(s)
            mid = (bid + ask) / 2
            need = min_order_notional(i, mid)
            floor_lot = max(i.min_qty, i.ceil_qty(need / mid)) * mid
            if floor_lot > slot:
                too_big.append(s)
            print(f"  {s:10}{mid:>12.6g}{i.step:>10g}{floor_lot:>18.2f}{i.step * mid:>11.2f}   >= {floor_lot:.2f} USDT"
                  + ("   <-- больше слота, торговаться не будет" if floor_lot > slot else ""))
        print(f"{OK if not too_big else WARN} minNotional: " + ("все инструменты проходят в полный слот" if not too_big else
              f"не проходят даже в полный слот: {', '.join(too_big)} (бот их пропустит)"))
        if cfg.target_vol:
            print(f"       Потолок волатильности {cfg.target_vol * 100:.0f}% сжимает позиции обычно до 3-15 USDT: инструменты "
                  "с минимальным ордером выше этого будут пропускаться (в журнале: «ниже минимума биржи»).")

        k = await client.klines(cfg.universe[0], "1d", 5)
        f = await client.funding_history(cfg.universe[0], 5)
        print(f"{OK} Рыночные данные: дневных свечей {len(k)}, записей финансирования {len(f)} "
              f"(последняя ставка {f[-1][1] * 100:+.4f}%)")

        if not client.has_keys:
            print(f"\n{SKIP} Ключей нет: проверка счёта и ордеров пропущена. Заполните .env и повторите.")
            return failed
        acct = await client.account()
        print(f"\n{OK} Баланс: капитал {acct.equity:.2f} USDT, свободно {acct.available:.2f}, в марже {acct.used_margin:.2f}")
        if acct.equity < deposit * 0.5:
            print(f"{BAD} Капитал меньше половины расчётного депозита {deposit:.0f} USDT — пополните счёт или измените "
                  "portfolio.start_equity")
            failed += 1
        pos = await client.positions()
        print(f"{OK} Открытых позиций: {len(pos)}" + "".join(
            f"\n       {p.symbol} {p.qty:+g} @ {p.entry_price:g}, ликвидация {p.liq_price or '—'}" for p in pos.values()))
        warns = await client.setup(list(ins), cfg.exchange_leverage, cfg.margin_mode)
        print(f"{OK if not warns else BAD} Режим One-way, маржа {cfg.margin_mode}, плечо {cfg.exchange_leverage}x"
              + "".join(f"\n       {w}" for w in warns))
        failed += bool(warns)

        if not (settings.demo_mode or a.order_test):
            print(f"{SKIP} Пробный ордер на боевом счёте не выставляется (принудительно: --order-test)")
            return failed
        sym = a.symbol or next(s for s in ("XRPUSDT", "DOGEUSDT", "ADAUSDT", *ins) if s in ins)
        i = ins[sym]
        bid, _ = await client.top(sym)
        price = i.floor_price(bid * 0.8)                         # на 20% ниже рынка: не исполнится
        qty = max(i.min_qty, i.ceil_qty(max(i.min_notional, 5.0) * 1.2 / price))
        print(f"\nПробный ордер: BUY {sym} x {i.fmt_qty(qty)} лимит @ {i.fmt_price(price)} "
              f"(рынок {bid:g}, номинал {qty * price:.2f} USDT)")
        oid = await client.place_limit(sym, "BUY", qty, price)
        print(f"{OK} Ордер принят, id {oid}")
        info = await client.order(sym, oid)
        print(f"{OK if info.is_open else BAD} Статус {info.status}, исполнено {info.filled_qty:g}")
        opened = [o.order_id for o in await client.open_orders(sym)]
        print(f"{OK if oid in opened else BAD} Ордер виден в списке открытых")
        await client.cancel(sym, oid)
        info = await client.order(sym, oid)
        print(f"{OK if info.status == 'CANCELED' else BAD} Отмена: статус {info.status}")
        failed += info.status != "CANCELED" or info.filled_qty > 0
        return failed
    except ExchangeError as e:
        print(f"{BAD} Ошибка биржи: {e}")
        return failed + 1
    finally:
        await client.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exchange", choices=["bingx", "binance"], default=None)
    ap.add_argument("--deposit", type=float, default=None, help="депозит для проверки лотов (по умолчанию из params.yaml)")
    ap.add_argument("--symbol", default=None, help="инструмент для пробного ордера")
    ap.add_argument("--order-test", action="store_true", help="выставить пробный ордер и на боевом счёте")
    ap.add_argument("--params", default=None)
    failed = asyncio.run(run(ap.parse_args()))
    print("\nИТОГ: " + ("всё в порядке" if not failed else f"проблем: {failed}"))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
