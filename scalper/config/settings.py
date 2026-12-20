"""Конфигурация: секреты из .env, параметры из params.yaml."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from portfolio.config import PortfolioCfg

ROOT = Path(__file__).resolve().parent.parent

REST_MAINNET = "https://fapi.binance.com"
REST_TESTNET = "https://testnet.binancefuture.com"
WS_MAINNET = "wss://fstream.binance.com"
WS_TESTNET = "wss://fstream.binancefuture.com"
LIVE_PHRASE = "I_UNDERSTAND_THE_RISK"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(ROOT / ".env"), extra="ignore")

    binance_api_key: str = ""
    binance_api_secret: str = ""
    bingx_api_key: str = ""
    bingx_api_secret: str = ""
    exchange: Literal["bingx", "binance"] = "bingx"   # биржа портфельного раннера по умолчанию
    demo_mode: bool = True      # портфель: True -> BingX VST / Binance Testnet, реальные деньги не затрагиваются
    testnet: bool = True        # 1s-скальпер (main.py): только тестнет или paper
    mode: Literal["paper", "exchange"] = "paper"
    live_confirm: str = ""

    def validate_mode(self) -> None:
        if self.mode == "exchange":
            if not self.binance_api_key or not self.binance_api_secret:
                raise SystemExit("MODE=exchange требует BINANCE_API_KEY и BINANCE_API_SECRET в .env")
            if not self.testnet:
                raise SystemExit(
                    "Боевой запуск 1s-скальпера отключён: на розничных комиссиях стратегия убыточна "
                    "(docs/audit_2026-12-20.md). Доступны MODE=paper и TESTNET=True. "
                    "Для реальной торговли используйте портфель: python run_portfolio.py")

    def keys_for(self, exchange: str) -> tuple[str, str]:
        return (self.bingx_api_key, self.bingx_api_secret) if exchange == "bingx" else \
               (self.binance_api_key, self.binance_api_secret)

    def validate_portfolio(self, exchange: str, paper: bool) -> None:
        """Портфельный раннер: бумажный режим не требует ключей; боевой — только с явным подтверждением."""
        if paper:
            return
        key, secret = self.keys_for(exchange)
        if not key or not secret:
            raise SystemExit(f"Нужны {exchange.upper()}_API_KEY и {exchange.upper()}_API_SECRET в .env "
                             "(или запустите с --paper: симуляция без ключей)")
        if not self.demo_mode and self.live_confirm != LIVE_PHRASE:
            raise SystemExit(f"Боевой режим заблокирован: DEMO_MODE=False требует LIVE_CONFIRM={LIVE_PHRASE} в .env")

    @property
    def rest_base(self) -> str:
        return REST_TESTNET if self.testnet else REST_MAINNET

    @property
    def ws_base(self) -> str:
        return WS_TESTNET if self.testnet else WS_MAINNET


class Fees(BaseModel):
    maker: float = 0.0002
    taker: float = 0.0005


class PaperCfg(BaseModel):
    data_source: Literal["mainnet", "testnet"] = "mainnet"
    start_equity: float = 170.0
    latency_ms: int = 60
    slippage_ticks: int = 1
    maker_fill_on_touch: bool = False


class StrategyCfg(BaseModel):
    lookback_s: int = 300
    flow_window_s: int = 5
    delta_z_entry: float = 2.5
    delta_z_strong: float = 4.5
    vol_spike_mult: float = 2.0
    breakout_window_s: int = 30
    require_breakout: bool = True
    obi_levels: int = 10
    obi_threshold: float = 0.15
    atr_bars: int = 10
    tp_atr_mult: float = 1.2
    sl_atr_mult: float = 0.8
    contrarian: bool = False   # true = торговать против импульса (возврат к среднему), только лимитками


class ExecCfg(BaseModel):
    entry_timeout_s: float = 3
    max_hold_s: float = 90
    exit_mode: Literal["tp_limit", "trailing"] = "tp_limit"
    trailing_callback_pct: float = 0.1
    trailing_activation_frac: float = 0.5
    cooldown_s: float = 5
    cooldown_after_loss_s: float = 30
    max_spread_ticks: float = 3
    max_book_age_ms: int = 1500
    max_feed_latency_ms: int = 300
    min_profit_mult: float = Field(1.2, ge=1.0)
    max_open_positions: int = 1


class RiskCfg(BaseModel):
    leverage: int = Field(10, ge=1, le=50)
    margin_mode: Literal["ISOLATED", "CROSSED"] = "ISOLATED"
    risk_per_trade_pct: float = Field(2.0, gt=0, le=10)
    max_risk_per_trade_pct: float = 3.0
    max_margin_usage_pct: float = Field(50, gt=0, le=100)
    max_drawdown_pct: float = Field(25, gt=0, le=100)
    max_consecutive_losses: int = Field(5, ge=1)
    daily_loss_limit_pct: float = Field(10, gt=0, le=100)


class RateCfg(BaseModel):
    orders_per_10s: int = 50
    weight_per_min: int = 1000


class StorageCfg(BaseModel):
    dir: str = "data"


class Params(BaseModel):
    symbols: list[str] = ["SOLUSDT"]
    fees: Fees = Fees()
    paper: PaperCfg = PaperCfg()
    strategy: StrategyCfg = StrategyCfg()
    execution: ExecCfg = ExecCfg()
    risk: RiskCfg = RiskCfg()
    rate_limits: RateCfg = RateCfg()
    storage: StorageCfg = StorageCfg()
    portfolio: PortfolioCfg = PortfolioCfg()

    @field_validator("symbols")
    @classmethod
    def _upper(cls, v: list[str]) -> list[str]:
        return [s.upper() for s in v]

    @property
    def data_dir(self) -> Path:
        p = Path(self.storage.dir)
        p = p if p.is_absolute() else ROOT / p
        p.mkdir(parents=True, exist_ok=True)
        return p


def load_params(path: str | Path | None = None) -> Params:
    path = Path(path) if path else ROOT / "config" / "params.yaml"
    return Params(**(yaml.safe_load(path.read_text()) or {}))
