import asyncio
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ict_signal.config import Settings
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.trading import TradeIntent


class FakeAccount:
    def __init__(self, available=1000):
        self.available = str(available)
        self.calls = 0

    async def get_account(self):
        self.calls += 1
        return {"available": self.available}


def executor(client, **overrides):
    settings = SimpleNamespace(
        trading_env="demo",
        auto_trade_size_mode="message_margin",
        auto_trade_default_margin_usdt=50,
        auto_trade_size=0,
        auto_trade_leverage=100,
        auto_trade_max_leverage=100,
        auto_trade_max_position_pct=10,
        **overrides,
    )
    return ManagedTradeExecutor(settings, None, client)


def test_missing_position_pct_uses_configured_margin_and_actual_execution_price():
    client = FakeAccount(available=100)
    manager = executor(client)
    intent = TradeIntent(
        is_trading=True, action="open", contract="BTC_USDT", direction="long",
        price=51900, sl=51000,
    )

    size = asyncio.run(manager._size(
        intent, {"quanto_multiplier": "0.0001", "order_size_min": 1, "order_size_max": 10000},
        execution_price=52000,
    ))

    assert size == 961
    assert client.calls == 1


def test_explicit_margin_pct_takes_precedence_over_default_margin():
    manager = executor(FakeAccount(available=1000))
    intent = TradeIntent(
        is_trading=True, action="open", contract="BTC_USDT", direction="long",
        price=50000, sl=49000, position_pct=2,
    )

    size = asyncio.run(manager._size(
        intent, {"quanto_multiplier": "0.0001", "order_size_min": 1, "order_size_max": 10000},
    ))

    assert size == 400


def test_explicit_contract_size_takes_precedence_without_account_read():
    client = FakeAccount(available=1000)
    manager = executor(client)
    intent = TradeIntent(
        is_trading=True, action="open", contract="BTC_USDT", direction="long",
        size=7,
    )

    size = asyncio.run(manager._size(
        intent, {"quanto_multiplier": "0.0001", "order_size_min": 1, "order_size_max": 10000},
    ))

    assert size == 7
    assert client.calls == 0


def test_default_margin_exceeding_available_balance_is_rejected():
    manager = executor(FakeAccount(available=49))
    intent = TradeIntent(
        is_trading=True, action="open", contract="BTC_USDT", direction="long",
        price=50000, sl=49000,
    )

    size = asyncio.run(manager._size(
        intent, {"quanto_multiplier": "0.0001", "order_size_min": 1, "order_size_max": 10000},
    ))

    assert size is None


def test_runtime_defaults_are_100x_and_50_usdt(tmp_path):
    environment = {
        "AUTO_TRADE_LEVERAGE": "100",
        "AUTO_TRADE_DEFAULT_MARGIN_USDT": "50",
        "AUTO_TRADE_MAX_LEVERAGE": "100",
    }
    with patch.dict(os.environ, environment, clear=True):
        settings = Settings.from_env(tmp_path / "missing.env")

    assert settings.auto_trade_leverage == 100
    assert settings.auto_trade_default_margin_usdt == 50


def test_runtime_defaults_apply_without_environment_overrides(tmp_path):
    with patch.dict(os.environ, {}, clear=True):
        settings = Settings.from_env(tmp_path / "missing.env")

    assert settings.auto_trade_leverage == 100
    assert settings.auto_trade_default_margin_usdt == 50


def test_invalid_default_margin_is_rejected():
    with pytest.raises(ValueError, match="AUTO_TRADE_DEFAULT_MARGIN_USDT"):
        Settings(auto_trade_default_margin_usdt=0).validate()
