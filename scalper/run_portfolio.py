"""Портфель Тренд + Керри: запуск одной командой.

  python run_portfolio.py --exchange bingx --paper      # симуляция на реальных данных, ключи не нужны
  python run_portfolio.py --exchange bingx              # счёт из .env (DEMO_MODE=True -> демо VST)
  python run_portfolio.py --exchange binance            # Binance Futures (DEMO_MODE=True -> Testnet)

Доп. флаги: --once (один цикл и выход), --rebalance-now, --flatten (закрыть всё и выйти), --reset-kill.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time

from config.settings import Settings, load_params
from core.exchange.client import ExchangeError, make_client
from core.exchange.paper_client import PaperClient
from portfolio.runner import PortfolioRunner
from risk.kill_switch import KillSwitch
from storage.portfolio_log import PortfolioLog


async def amain(a) -> int:
    settings, params = Settings(), load_params(a.params)
    cfg = params.portfolio
    if a.limit_wait is not None:
        cfg = cfg.model_copy(update={"limit_wait_s": a.limit_wait})
    exchange = a.exchange or settings.exchange
    settings.validate_portfolio(exchange, a.paper)
    client = make_client(settings, exchange)
    tag = f"{exchange}_paper" if a.paper else f"{exchange}_{'demo' if settings.demo_mode else 'live'}"
    data_dir = params.data_dir
    if a.paper:
        client = PaperClient(client, cfg.start_equity, data_dir / f"portfolio_paper_{exchange}.json",
                             cfg.exchange_leverage, cfg.mmr)
    mode = "PAPER (симуляция, ордера на биржу не отправляются)" if a.paper else \
           "DEMO (демо-счёт биржи, реальные деньги не затрагиваются)" if settings.demo_mode else "LIVE — РЕАЛЬНЫЕ ДЕНЬГИ"
    log = logging.getLogger("main")
    log.info("Портфель Тренд+Керри | биржа %s | режим %s", exchange, mode)
    kill = KillSwitch(data_dir / f"kill_portfolio_{tag}.json", max_drawdown_pct=cfg.max_drawdown_pct,
                      max_consecutive_losses=10 ** 9, daily_loss_limit_pct=100, trailing=cfg.kill_from_peak)
    if a.reset_kill:
        kill.reset()
        log.warning("Kill-Switch сброшен; точка отсчёта просадки будет взята из текущего капитала")
    plog = PortfolioLog(data_dir, run_id=f"{tag}_{int(time.time())}", name=f"portfolio_{tag}")
    runner = PortfolioRunner(client, cfg, plog, kill, data_dir / f"portfolio_state_{tag}.json")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await client.start()
    try:
        await runner.init()
        if a.flatten:
            await runner.flatten("ручное закрытие (--flatten)")
            return 0
        await runner.run(stop, once=a.once, force_rebalance=a.rebalance_now)
        return 2 if runner.stopped_reason else 0
    except ExchangeError as e:
        log.critical("Остановка: %s", e)
        return 1
    finally:
        await client.close()
        plog.close()
        log.info("Журнал: %s", data_dir / f"portfolio_{tag}.sqlite")


def main() -> None:
    ap = argparse.ArgumentParser(description="Портфель Тренд + Керри на USDT-перпетуалах")
    ap.add_argument("--exchange", choices=["bingx", "binance"], default=None, help="по умолчанию EXCHANGE из .env")
    ap.add_argument("--paper", "--dry-run", action="store_true", dest="paper",
                    help="симуляция: реальные данные биржи, исполнение локально, ключи не нужны")
    ap.add_argument("--once", action="store_true", help="один цикл проверки/ребалансировки и выход")
    ap.add_argument("--rebalance-now", action="store_true", help="ребалансировать сразу, не дожидаясь времени по расписанию")
    ap.add_argument("--flatten", action="store_true", help="отменить ордера, закрыть все позиции портфеля и выйти")
    ap.add_argument("--reset-kill", action="store_true", help="сбросить сработавший Kill-Switch")
    ap.add_argument("--limit-wait", type=float, default=None, help="секунд ждать лимитный ордер до замены рыночным")
    ap.add_argument("--params", default=None)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)-9s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", stream=sys.stdout)
    logging.Formatter.converter = time.gmtime
    sys.exit(asyncio.run(amain(a)))


if __name__ == "__main__":
    main()
