from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _optional_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _optional_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


@dataclass(frozen=True, slots=True)
class Settings:
    market_data_source: str = "binance"
    binance_base_url: str = "https://fapi.binance.com"
    gate_base_url: str = "https://api.gateio.ws"
    symbols: tuple[str, ...] = ()
    top_n: int = 50
    min_quote_volume_usdt: float = 10_000_000
    max_concurrency: int = 8
    poll_seconds: int = 60

    fvg_definition: str = "document"
    fvg_max_age_hours: int = 24
    mitigation_use_close: bool = True
    liquidity_tolerance_pct: float = 0.0005
    bos_swing_window: int = 2
    bos_atr_period: int = 14
    bos_min_atr_mult: float = 1.0
    bos_timeout_bars_15m: int = 16
    entry_timeout_bars_15m: int = 8
    cooldown_bars_15m: int = 5

    database_path: Path = Path("data/ict_signal.db")
    stale_signal_minutes: int = 5
    telegram_enabled: bool = False
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    tg_listen_enabled: bool = False
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_listen_chat: str = ""
    tg_backfill_limit: int = 200
    tg_session_path: Path = Path("data/tg_listener.session")
    tg_proxy: str = ""
    trading_enabled: bool = False
    trading_env: str = "demo"
    gate_demo_api_key: str = ""
    gate_demo_api_secret: str = ""
    gate_real_api_key: str = ""
    gate_real_api_secret: str = ""
    gate_demo_base_url: str = "https://fx-api-testnet.gateio.ws/api/v4"
    gate_real_base_url: str = "https://api.gateio.ws/api/v4"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    auto_trade_enabled: bool = False
    auto_trade_real_enabled: bool = False
    auto_trade_size: float = 0.0
    auto_trade_leverage: int = 3
    auto_trade_default_major_leverage: int = 100
    auto_trade_default_major_position_pct: float = 5.0
    auto_trade_tp_pct: float = 0.0
    auto_trade_sl_pct: float = 0.0
    auto_trade_sl_pct: float = 0.0
    auto_trade_max_positions: int = 1
    auto_trade_size_mode: str = "message_margin"
    auto_trade_range_mode: str = "first"  # first | midpoint | split_ends
    auto_trade_max_leverage: int = 100
    auto_trade_max_position_pct: float = 10.0
    auto_trade_min_confidence: float = 0.9
    auto_trade_tp1_reduce_pct: float = 80.0
    auto_trade_monitor_seconds: int = 3
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env_file: str | Path = ".env") -> "Settings":
        load_dotenv(env_file, override=False)
        raw_symbols = os.getenv("SYMBOLS", "")
        settings = cls(
            market_data_source=os.getenv("MARKET_DATA_SOURCE", "binance").lower(),
            binance_base_url=os.getenv(
                "BINANCE_BASE_URL", "https://fapi.binance.com"
            ).rstrip("/"),
            gate_base_url=os.getenv(
                "GATE_BASE_URL", "https://api.gateio.ws"
            ).rstrip("/"),
            symbols=tuple(
                item.strip().upper() for item in raw_symbols.split(",") if item.strip()
            ),
            top_n=_int("TOP_N", 50),
            min_quote_volume_usdt=_float(
                "MIN_QUOTE_VOLUME_USDT", 10_000_000
            ),
            max_concurrency=_int("MAX_CONCURRENCY", 8),
            poll_seconds=_int("POLL_SECONDS", 60),
            fvg_definition=os.getenv("FVG_DEFINITION", "document").lower(),
            fvg_max_age_hours=_int("FVG_MAX_AGE_HOURS", 24),
            mitigation_use_close=_bool("MITIGATION_USE_CLOSE", True),
            liquidity_tolerance_pct=_float(
                "LIQUIDITY_TOLERANCE_PCT", 0.0005
            ),
            bos_swing_window=_int("BOS_SWING_WINDOW", 2),
            bos_atr_period=_int("BOS_ATR_PERIOD", 14),
            bos_min_atr_mult=_float("BOS_MIN_ATR_MULT", 1.0),
            bos_timeout_bars_15m=_int("BOS_TIMEOUT_BARS_15M", 16),
            entry_timeout_bars_15m=_int("ENTRY_TIMEOUT_BARS_15M", 8),
            cooldown_bars_15m=_int("COOLDOWN_BARS_15M", 5),
            database_path=Path(os.getenv("DATABASE_PATH", "data/ict_signal.db")),
            stale_signal_minutes=_int("STALE_SIGNAL_MINUTES", 5),
            telegram_enabled=_bool("TELEGRAM_ENABLED", False),
            tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
            tg_chat_id=os.getenv("TG_CHAT_ID", "").strip(),
            tg_listen_enabled=_bool("TG_LISTEN_ENABLED", False),
            tg_api_id=_optional_int("TG_API_ID", 0),
            tg_api_hash=os.getenv("TG_API_HASH", "").strip(),
            tg_listen_chat=os.getenv("TG_LISTEN_CHAT", "").strip(),
            tg_backfill_limit=_optional_int("TG_BACKFILL_LIMIT", 200),
            tg_session_path=Path(
                os.getenv("TG_SESSION_PATH", "data/tg_listener.session")
            ),
            tg_proxy=os.getenv("TG_PROXY", "").strip(),
            trading_enabled=_bool("TRADING_ENABLED", False),
            trading_env=os.getenv("TRADING_ENV", "demo").strip().lower(),
            gate_demo_api_key=os.getenv("GATE_DEMO_API_KEY", "").strip(),
            gate_demo_api_secret=os.getenv("GATE_DEMO_API_SECRET", "").strip(),
            gate_real_api_key=os.getenv("GATE_REAL_API_KEY", "").strip(),
            gate_real_api_secret=os.getenv("GATE_REAL_API_SECRET", "").strip(),
            gate_demo_base_url=os.getenv(
                "GATE_DEMO_BASE_URL", "https://fx-api-testnet.gateio.ws/api/v4"
            ).rstrip("/"),
            gate_real_base_url=os.getenv(
                "GATE_REAL_BASE_URL", "https://api.gateio.ws/api/v4"
            ).rstrip("/"),
            llm_base_url=os.getenv("LLM_BASE_URL", "").strip().rstrip("/"),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=os.getenv("LLM_MODEL", "").strip(),
            auto_trade_enabled=_bool("AUTO_TRADE_ENABLED", False),
            auto_trade_real_enabled=_bool("AUTO_TRADE_REAL_ENABLED", False),
            auto_trade_size=_optional_float("AUTO_TRADE_SIZE", 0.0),
            auto_trade_leverage=_optional_int("AUTO_TRADE_LEVERAGE", 3),
            auto_trade_default_major_leverage=_optional_int("AUTO_TRADE_DEFAULT_MAJOR_LEVERAGE", 100),
            auto_trade_default_major_position_pct=_optional_float("AUTO_TRADE_DEFAULT_MAJOR_POSITION_PCT", 5.0),
            auto_trade_tp_pct=_optional_float("AUTO_TRADE_TP_PCT", 0.0),
            auto_trade_sl_pct=_optional_float("AUTO_TRADE_SL_PCT", 0.0),
            auto_trade_max_positions=_optional_int("AUTO_TRADE_MAX_POSITIONS", 1),
            auto_trade_size_mode=os.getenv("AUTO_TRADE_SIZE_MODE", "message_margin").strip(),
            auto_trade_range_mode=os.getenv("AUTO_TRADE_RANGE_MODE", "first").strip().lower(),
            auto_trade_max_leverage=_optional_int("AUTO_TRADE_MAX_LEVERAGE", 100),
            auto_trade_max_position_pct=_optional_float("AUTO_TRADE_MAX_POSITION_PCT", 10.0),
            auto_trade_min_confidence=_optional_float("AUTO_TRADE_MIN_CONFIDENCE", 0.9),
            auto_trade_tp1_reduce_pct=_optional_float("AUTO_TRADE_TP1_REDUCE_PCT", 80.0),
            auto_trade_monitor_seconds=_optional_int("AUTO_TRADE_MONITOR_SECONDS", 3),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
        settings.validate()
        return settings

    @property
    def trading_base_url(self) -> str:
        return (
            self.gate_demo_base_url
            if self.trading_env == "demo"
            else self.gate_real_base_url
        )

    @property
    def trading_api_key(self) -> str:
        return (
            self.gate_demo_api_key
            if self.trading_env == "demo"
            else self.gate_real_api_key
        )

    @property
    def trading_api_secret(self) -> str:
        return (
            self.gate_demo_api_secret
            if self.trading_env == "demo"
            else self.gate_real_api_secret
        )

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    def validate(self) -> None:
        ranges = {
            "fvg_max_age_hours": (self.fvg_max_age_hours, 6, 48),
            "liquidity_tolerance_pct": (
                self.liquidity_tolerance_pct,
                0.0001,
                0.002,
            ),
            "bos_swing_window": (self.bos_swing_window, 1, 3),
            "bos_min_atr_mult": (self.bos_min_atr_mult, 0.5, 2.0),
            "bos_timeout_bars_15m": (self.bos_timeout_bars_15m, 8, 32),
            "entry_timeout_bars_15m": (self.entry_timeout_bars_15m, 4, 16),
            "cooldown_bars_15m": (self.cooldown_bars_15m, 3, 20),
        }
        for name, (value, minimum, maximum) in ranges.items():
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
        if self.fvg_definition not in {"document", "classic"}:
            raise ValueError("FVG_DEFINITION must be 'document' or 'classic'")
        if self.market_data_source not in {"binance", "gate"}:
            raise ValueError("MARKET_DATA_SOURCE must be 'binance' or 'gate'")
        if self.bos_atr_period != 14:
            raise ValueError("BOS_ATR_PERIOD is fixed at 14 by the specification")
        if self.top_n < 1 or self.max_concurrency < 1 or self.poll_seconds < 5:
            raise ValueError("TOP_N/MAX_CONCURRENCY must be positive; POLL_SECONDS >= 5")
        if self.telegram_enabled and not (self.tg_bot_token and self.tg_chat_id):
            raise ValueError(
                "TELEGRAM_ENABLED=true requires TG_BOT_TOKEN and TG_CHAT_ID"
            )
        if self.tg_api_id < 0:
            raise ValueError("TG_API_ID must be a positive integer")
        if not 0 <= self.tg_backfill_limit <= 500:
            raise ValueError("TG_BACKFILL_LIMIT must be between 0 and 500")
        if self.tg_proxy:
            scheme = urlparse(self.tg_proxy).scheme.lower()
            if scheme not in {"http", "socks5", "socks4"}:
                raise ValueError(
                    "TG_PROXY must use the http, socks5 or socks4 scheme"
                )
        if self.tg_listen_enabled and not (
            self.tg_api_id and self.tg_api_hash and self.tg_listen_chat
        ):
            raise ValueError(
                "TG_LISTEN_ENABLED=true requires TG_API_ID, TG_API_HASH and TG_LISTEN_CHAT"
            )
        if self.trading_env not in {"demo", "real"}:
            raise ValueError("TRADING_ENV must be 'demo' or 'real'")
        if self.gate_demo_base_url not in {
            "https://fx-api-testnet.gateio.ws/api/v4",
            "https://api-testnet.gateapi.io/api/v4",
        }:
            raise ValueError("GATE_DEMO_BASE_URL must use Gate TestNet")
        if self.gate_real_base_url != "https://api.gateio.ws/api/v4":
            raise ValueError("GATE_REAL_BASE_URL must use Gate production")
        if self.trading_enabled and not (self.trading_api_key and self.trading_api_secret):
            raise ValueError(
                f"TRADING_ENABLED=true requires API key/secret for the {self.trading_env} environment"
            )
        if self.auto_trade_size_mode not in {"message_margin", "fixed"}:
            raise ValueError("AUTO_TRADE_SIZE_MODE must be message_margin or fixed")
        if self.auto_trade_range_mode not in {"first", "midpoint", "split_ends"}:
            raise ValueError("AUTO_TRADE_RANGE_MODE must be first, midpoint or split_ends")
        if not 1 <= self.auto_trade_default_major_leverage <= self.auto_trade_max_leverage:
            raise ValueError("AUTO_TRADE_DEFAULT_MAJOR_LEVERAGE exceeds local leverage cap")
        if not 0 < self.auto_trade_default_major_position_pct <= self.auto_trade_max_position_pct:
            raise ValueError("AUTO_TRADE_DEFAULT_MAJOR_POSITION_PCT exceeds local margin cap")
        if not 1 <= self.auto_trade_max_leverage <= 100:
            raise ValueError("AUTO_TRADE_MAX_LEVERAGE must be between 1 and 100")
        if not 0 < self.auto_trade_max_position_pct <= 100:
            raise ValueError("AUTO_TRADE_MAX_POSITION_PCT must be in (0,100]")
        if not 0 <= self.auto_trade_min_confidence <= 1:
            raise ValueError("AUTO_TRADE_MIN_CONFIDENCE must be between 0 and 1")
        if self.auto_trade_tp1_reduce_pct != 80:
            raise ValueError("AUTO_TRADE_TP1_REDUCE_PCT is fixed at 80 for this strategy")
        if not 1 <= self.auto_trade_monitor_seconds <= 60:
            raise ValueError("AUTO_TRADE_MONITOR_SECONDS must be between 1 and 60")
        if self.auto_trade_enabled:
            if self.trading_env == "real" and not self.auto_trade_real_enabled:
                raise ValueError("Real-environment auto trading requires AUTO_TRADE_REAL_ENABLED=true")
            if not self.trading_enabled:
                raise ValueError("AUTO_TRADE_ENABLED=true requires TRADING_ENABLED=true")
            if not self.llm_configured:
                raise ValueError(
                    "AUTO_TRADE_ENABLED=true requires LLM_BASE_URL, LLM_API_KEY and LLM_MODEL"
                )
            if self.auto_trade_size_mode == "fixed" and self.auto_trade_size <= 0:
                raise ValueError("AUTO_TRADE_SIZE must be greater than 0 in fixed mode")
            if self.auto_trade_leverage < 1:
                raise ValueError("AUTO_TRADE_LEVERAGE must be >= 1")
            if self.auto_trade_tp_pct < 0 or self.auto_trade_sl_pct < 0:
                raise ValueError("AUTO_TRADE_TP_PCT/SL_PCT must be >= 0")
            if self.auto_trade_max_positions < 1:
                raise ValueError("AUTO_TRADE_MAX_POSITIONS must be >= 1")

