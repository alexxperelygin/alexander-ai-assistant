"""Запуск бота.  python main.py [--duration СЕК] [--bars] [--reset-kill] [--mode paper|exchange]"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys

from config.settings import Settings, load_params
from core.engine import Engine


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=None, help="остановиться через N секунд")
    ap.add_argument("--bars", action="store_true", help="печатать бары 5s/30s")
    ap.add_argument("--reset-kill", action="store_true", help="сбросить сработавший Kill-Switch")
    ap.add_argument("--mode", choices=["paper", "exchange"], default=None, help="переопределить MODE из .env")
    ap.add_argument("--params", default=None)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(levelname)-7s %(name)-7s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    settings = Settings()
    if a.mode:
        settings.mode = a.mode
    engine = Engine(settings, load_params(a.params), reset_kill=a.reset_kill, verbose_bars=a.bars)

    async def runner():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, engine.stop_event.set)
            except NotImplementedError:
                pass
        return await engine.run(a.duration)

    try:
        import uvloop
        uvloop.install()
    except ImportError:
        pass
    summary = asyncio.run(runner())
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
