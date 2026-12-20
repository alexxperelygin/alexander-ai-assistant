# Scalper — микро-скальпинг бот для Binance USDT-M Futures

Асинхронный бот (Python 3.11+, asyncio, WebSocket): тики → бары 1s/5s/30s → стратегия
(Volume Delta + дисбаланс стакана + пробой микро-уровня) → фильтр рентабельности → риск-движок →
исполнение с биржевыми SL/TP.

## Статус стратегии

Бэктест на реальных тиках (10–14.12.2026, BTC/ETH/SOL, 6 наборов параметров, депозит 170 USDT,
плечо 10) убыточен во всех 18 комбинациях: от −76% до −99% депозита за 5 дней без Kill-Switch.
Валовый результат около нуля, комиссии 90–165 USDT. **Запускать на реальные деньги с текущей
стратегией нельзя** — инфраструктура рабочая, статистического преимущества у сигнала нет.
Повторить: `python -m scripts.sweep --start 2026-12-10 --days 5`.

## Запуск

```bash
pip install -r requirements.txt
cp .env.example .env
python -m pytest -q tests                                       # 29 тестов
python main.py --duration 300 --bars                            # paper: живые данные, симуляция исполнения
python -m backtest.run --symbol SOLUSDT --start 2026-12-17 --days 1
python -m scripts.exchange_check [--trade]                      # проверка счёта и типов ордеров
python main.py --mode exchange                                  # торговля (testnet или боевой — по .env)
```

Режимы (`.env`): `MODE=paper` (по умолчанию, ключи не нужны) или `MODE=exchange`; `TESTNET=True` по умолчанию.
Боевой счёт: `TESTNET=False` и `LIVE_CONFIRM=I_UNDERSTAND_THE_RISK`. Ключ API — только с правом
торговли фьючерсами, без вывода средств, с привязкой к IP сервера.

## Структура

| Путь | Назначение |
|---|---|
| `config/` | `.env` → `Settings`, `params.yaml` → все параметры стратегии, исполнения и риска |
| `core/exchange/binance_ws.py` | рыночные данные по WebSocket: стакан top-20, best bid/ask, лента; автореконнект |
| `core/exchange/binance_rest.py`, `binance_broker.py` | подписанный REST, ордера, User Data Stream |
| `core/exchange/paper.py` | симулятор исполнения (paper и бэктест): задержка, проскальзывание, консервативные maker-филлы |
| `core/aggregator.py`, `orderbook.py` | бары 1s/5s/30s (OHLCV, delta, VWAP), OBI, microprice |
| `core/trader.py` | автомат сделки: вход → SL/TP на бирже → выход → учёт |
| `core/engine.py` | сборка, таймеры, Kill-Switch, статус |
| `strategies/` | стратегия и фильтр `TP ≥ k·(комиссии туда-обратно + 2·спред)` |
| `risk/` | лотность (minQty/minNotional/плечо), Kill-Switch, rate-limiter |
| `storage/` | SQLite + CSV: сделки, комиссии, net PnL, задержки, equity (`data/`) |
| `backtest/`, `scripts/sweep.py` | бэктест на aggTrades с data.binance.vision, сравнение параметров |

## Защита

- SL — `STOP_MARKET closePosition` на бирже, ставится при первом исполнении входа; TP — reduce-only Post-Only лимитка
  (или `TRAILING_STOP_MARKET` при `exit_mode: trailing`). Оба работают без бота.
- На время ожидания входа включается биржевая автоотмена ордеров (`countdownCancelAll`).
- Kill-Switch: просадка 25% от депозита или 5 убытков подряд → закрытие всего и остановка; повторный запуск только
  с `--reset-kill`. Дневной лимит убытка 10% блокирует входы до 00:00 UTC.
- Сверка позиции с биржей каждые 10 с, тайм-стоп, запрет входа при устаревшем стакане, широком спреде или задержке потока.

## Ограничения

- Бэктест идёт по ленте сделок: стакана в истории нет, фильтр OBI там не участвует, спред принят равным 1 тику.
- Ордерные методы `BinanceBroker` проверяются скриптом `exchange_check` — до его прогона с ключами они не испытаны на бирже.
- Между исполнением входа и подтверждением SL есть окно порядка одной сетевой задержки.
- Биржи ограничивают доступ по странам: запускать нужно с сервера в разрешённой юрисдикции (низкая задержка — AWS Токио).
