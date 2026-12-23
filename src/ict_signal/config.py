from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _optional_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _optional_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


@dataclass(frozen=True, slots=True)
class Settings:
    database_path: Path = Path("data/ict_signal.db")
    tg_listen_enabled: bool = False
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_listen_chat: str = ""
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
    trading_proxy: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: int = 30
    llm_total_budget_seconds: int = 90
    llm_proxy: str = ""
    llm_fallback_base_url: str = ""
    llm_fallback_api_key: str = ""
    llm_fallback_model: str = ""
    auto_trade_enabled: bool = False
    auto_trade_real_enabled: bool = False
    auto_trade_size: float = 0.0
    auto_trade_leverage: int = 100
    auto_trade_default_major_leverage: int = 100
    auto_trade_default_margin_usdt: float = 50.0
    auto_trade_tp_pct: float = 0.0
    auto_trade_sl_pct: float = 0.0
    auto_trade_max_positions: int = 1
    auto_trade_size_mode: str = "message_margin"
    auto_trade_fixed_margin_usdt: float = 5.0
    auto_trade_max_leverage: int = 100
    auto_trade_max_position_pct: float = 10.0
    auto_trade_max_total_risk_pct: float = 15.0
    auto_trade_max_daily_loss_pct: float = 10.0
    auto_trade_min_confidence: float = 0.9
    auto_trade_tp1_reduce_pct: float = 70.0
    auto_trade_monitor_seconds: int = 3
    auto_trade_reduce_timeout_seconds: int = 30
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        # Resolve Web K channel links once so every consumer uses the same peer ID.
        target = self.tg_listen_chat.strip()
        if "://" in target:
            match = re.fullmatch(r"https://web\.telegram\.org/k/#-([1-9][0-9]{0,11})", target)
            if not match:
                raise ValueError("TG_LISTEN_CHAT 只支持 Telegram Web K 频道链接、数字 ID 或用户名")
            from telethon import types, utils

            target = str(utils.get_peer_id(types.PeerChannel(int(match.group(1)))))
        object.__setattr__(self, "tg_listen_chat", target)

    @classmethod
    def from_env(cls, env_file: str | Path = ".env") -> "Settings":
        load_dotenv(env_file, override=False)
        settings = cls(
            database_path=Path(os.getenv("DATABASE_PATH", "data/ict_signal.db")),
            tg_listen_enabled=_bool("TG_LISTEN_ENABLED", False),
            tg_api_id=_optional_int("TG_API_ID", 0),
            tg_api_hash=os.getenv("TG_API_HASH", "").strip(),
            tg_listen_chat=os.getenv("TG_LISTEN_CHAT", "").strip(),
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
            trading_proxy=os.getenv("TRADING_PROXY", "").strip(),
            llm_timeout_seconds=_optional_int("LLM_TIMEOUT_SECONDS", 30),
            llm_total_budget_seconds=_optional_int("LLM_TOTAL_BUDGET_SECONDS", 90),
            llm_proxy=os.getenv("LLM_PROXY", "").strip(),
            llm_fallback_base_url=os.getenv("LLM_FALLBACK_BASE_URL", "").strip().rstrip("/"),
            llm_fallback_api_key=os.getenv("LLM_FALLBACK_API_KEY", "").strip(),
            llm_fallback_model=os.getenv("LLM_FALLBACK_MODEL", "").strip(),
            auto_trade_enabled=_bool("AUTO_TRADE_ENABLED", False),
            auto_trade_real_enabled=_bool("AUTO_TRADE_REAL_ENABLED", False),
            auto_trade_size=_optional_float("AUTO_TRADE_SIZE", 0.0),
            auto_trade_leverage=_optional_int("AUTO_TRADE_LEVERAGE", 100),
            auto_trade_default_major_leverage=_optional_int("AUTO_TRADE_DEFAULT_MAJOR_LEVERAGE", 100),
            auto_trade_default_margin_usdt=_optional_float("AUTO_TRADE_DEFAULT_MARGIN_USDT", 50.0),
            auto_trade_tp_pct=_optional_float("AUTO_TRADE_TP_PCT", 0.0),
            auto_trade_sl_pct=_optional_float("AUTO_TRADE_SL_PCT", 0.0),
            auto_trade_max_positions=_optional_int("AUTO_TRADE_MAX_POSITIONS", 1),
            auto_trade_size_mode=os.getenv("AUTO_TRADE_SIZE_MODE", "message_margin").strip(),
            auto_trade_fixed_margin_usdt=_optional_float("AUTO_TRADE_FIXED_MARGIN_USDT", 5.0),
            auto_trade_max_leverage=_optional_int("AUTO_TRADE_MAX_LEVERAGE", 100),
            auto_trade_max_position_pct=_optional_float("AUTO_TRADE_MAX_POSITION_PCT", 10.0),
            auto_trade_max_total_risk_pct=_optional_float("AUTO_TRADE_MAX_TOTAL_RISK_PCT", 15.0),
            auto_trade_max_daily_loss_pct=_optional_float("AUTO_TRADE_MAX_DAILY_LOSS_PCT", 10.0),
            auto_trade_min_confidence=_optional_float("AUTO_TRADE_MIN_CONFIDENCE", 0.9),
            auto_trade_tp1_reduce_pct=_optional_float("AUTO_TRADE_TP1_REDUCE_PCT", 70.0),
            auto_trade_monitor_seconds=_optional_int("AUTO_TRADE_MONITOR_SECONDS", 3),
            auto_trade_reduce_timeout_seconds=_optional_int("AUTO_TRADE_REDUCE_TIMEOUT_SECONDS", 30),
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
    def trading_scope(self) -> str:
        return self.trading_env

    @property
    def trading_exchange(self) -> str:
        return "gate"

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
        if self.tg_api_id < 0:
            raise ValueError("TG_API_ID must be a positive integer")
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
        if not 1 <= self.llm_timeout_seconds <= 600:
            raise ValueError("LLM_TIMEOUT_SECONDS must be between 1 and 600")
        if not 1 <= self.llm_total_budget_seconds <= 90:
            raise ValueError("LLM_TOTAL_BUDGET_SECONDS must be between 1 and 90")
        fallback = (self.llm_fallback_base_url, self.llm_fallback_api_key, self.llm_fallback_model)
        if any(fallback) and not all(fallback):
            raise ValueError("LLM_FALLBACK_BASE_URL, LLM_FALLBACK_API_KEY and LLM_FALLBACK_MODEL must be configured together")
        if self.llm_proxy:
            scheme = urlparse(self.llm_proxy).scheme.lower()
            if scheme not in {"http", "https", "socks5", "socks4"}:
                raise ValueError("LLM_PROXY must use the http, https, socks5 or socks4 scheme")
        if self.trading_proxy:
            scheme = urlparse(self.trading_proxy).scheme.lower()
            if scheme not in {"http", "https", "socks5", "socks4"}:
                raise ValueError("TRADING_PROXY must use the http, https, socks5 or socks4 scheme")
        if self.trading_enabled and not (self.trading_api_key and self.trading_api_secret):
            raise ValueError(
                f"TRADING_ENABLED=true requires API key/secret for the {self.trading_env} environment"
            )
        if self.auto_trade_size_mode not in {"message_margin", "fixed", "fixed_margin"}:
            raise ValueError("AUTO_TRADE_SIZE_MODE 必须为 message_margin、fixed 或 fixed_margin")
        if not math.isfinite(self.auto_trade_fixed_margin_usdt) or self.auto_trade_fixed_margin_usdt <= 0:
            raise ValueError("AUTO_TRADE_FIXED_MARGIN_USDT 必须为大于 0 的有限数值")
        if not 1 <= self.auto_trade_default_major_leverage <= self.auto_trade_max_leverage:
            raise ValueError("AUTO_TRADE_DEFAULT_MAJOR_LEVERAGE exceeds local leverage cap")
        if not 1 <= self.auto_trade_max_leverage <= 100:
            raise ValueError("AUTO_TRADE_MAX_LEVERAGE must be between 1 and 100")
        if not 1 <= self.auto_trade_leverage <= self.auto_trade_max_leverage:
            raise ValueError("AUTO_TRADE_LEVERAGE exceeds local leverage cap")
        if not math.isfinite(self.auto_trade_default_margin_usdt) or self.auto_trade_default_margin_usdt <= 0:
            raise ValueError("AUTO_TRADE_DEFAULT_MARGIN_USDT must be a finite positive amount")
        if not 0 < self.auto_trade_max_position_pct <= 100:
            raise ValueError("AUTO_TRADE_MAX_POSITION_PCT must be in (0,100]")
        if not 0 < self.auto_trade_max_total_risk_pct <= 100:
            raise ValueError("AUTO_TRADE_MAX_TOTAL_RISK_PCT 必须在 (0, 100] 范围内")
        if not 0 < self.auto_trade_max_daily_loss_pct <= 100:
            raise ValueError("AUTO_TRADE_MAX_DAILY_LOSS_PCT 必须在 (0, 100] 范围内")
        if not 0 <= self.auto_trade_min_confidence <= 1:
            raise ValueError("AUTO_TRADE_MIN_CONFIDENCE must be between 0 and 1")
        if self.auto_trade_tp1_reduce_pct != 70:
            raise ValueError("AUTO_TRADE_TP1_REDUCE_PCT is fixed at 70 for this strategy")
        if not 1 <= self.auto_trade_monitor_seconds <= 60:
            raise ValueError("AUTO_TRADE_MONITOR_SECONDS must be between 1 and 60")
        if not 1 <= self.auto_trade_reduce_timeout_seconds <= 3600:
            raise ValueError("AUTO_TRADE_REDUCE_TIMEOUT_SECONDS must be between 1 and 3600")
        if self.auto_trade_enabled:
            if self.trading_env == "real" and not self.auto_trade_real_enabled:
                raise ValueError("Real-environment auto trading requires AUTO_TRADE_REAL_ENABLED=true")
            if not self.trading_enabled:
                raise ValueError("AUTO_TRADE_ENABLED=true requires TRADING_ENABLED=true")
            if self.auto_trade_size_mode == "fixed" and self.auto_trade_size <= 0:
                raise ValueError("AUTO_TRADE_SIZE must be greater than 0 in fixed mode")
            if self.auto_trade_tp_pct < 0 or self.auto_trade_sl_pct < 0:
                raise ValueError("AUTO_TRADE_TP_PCT/SL_PCT must be >= 0")
            if self.auto_trade_max_positions < 1:
                raise ValueError("AUTO_TRADE_MAX_POSITIONS must be >= 1")

