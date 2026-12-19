from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from ict_signal.config import Settings
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent, TradingError


def entry(contract="ETH_USDT", direction="long", leverage=10):
    return TradeIntent(is_trading=True, action="open", contract=contract, direction=direction,
                       confidence=1, price=100, sl=90 if direction == "long" else 110,
                       size=2, order_type="limit", leverage=leverage)


@pytest.fixture
def gate():
    client = AsyncMock()
    client.get_account.return_value = {"position_mode": "dual_plus", "available": "500",
                                       "total": "500", "unrealised_pnl": "0"}
    client.get_account_book.return_value = []
    client.get_personal_trades.return_value = []
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_price_orders.return_value = []
    client.get_position.return_value = []
    client.get_contract.return_value = {"quanto_multiplier": "0.01", "leverage_max": "100"}
    client.place_order.return_value = {"id": 101}
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"size": None, "position_pct": 2, "position_pct_max": 15},
    {"size": None, "position_pct_max": 2},
    {"size": 5, "position_pct": 2},
    {"sl": 0},
    {"sl": -1},
    {"price": 0, "sl": -1, "order_type": "market"},
])
async def test_unsafe_entry_parameters_do_not_mutate_account(tmp_path, gate, changes):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True)
    store = SignalStore(tmp_path / "events.sqlite3")
    try:
        executor = ManagedTradeExecutor(settings, store, gate)
        result = await executor.execute("tg:10:20", replace(entry(), **changes))
        assert result["status"] == "review"
        gate.set_leverage.assert_not_awaited()
        gate.place_order.assert_not_awaited()
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("multiplier", [None, "0", "NaN", "invalid", "-1"])
async def test_sizing_requires_a_positive_contract_multiplier(tmp_path, gate, multiplier):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True)
    gate.get_contract.return_value = {} if multiplier is None else {"quanto_multiplier": multiplier}
    store = SignalStore(tmp_path / "events.sqlite3")
    try:
        executor = ManagedTradeExecutor(settings, store, gate)
        result = await executor.execute("tg:10:20", replace(entry(), size=None))
        assert result["status"] == "review"
        gate.set_leverage.assert_not_awaited()
        gate.place_order.assert_not_awaited()
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_same_leg_cannot_be_opened_twice_after_restart(tmp_path, gate, lost_ack):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True, auto_trade_max_positions=3)
    database = tmp_path / "events.sqlite3"
    store = SignalStore(database)
    if lost_ack:
        gate.place_order.side_effect = TradingError("timeout", unknown=True)
    try:
        first = await ManagedTradeExecutor(settings, store, gate).execute("tg:10:20", entry())
        assert first["status"] == ("unknown" if lost_ack else "pending")
    finally:
        store.close()

    store = SignalStore(database)
    gate.place_order.side_effect = None
    try:
        executor = ManagedTradeExecutor(settings, store, gate)
        replay = await executor.execute("tg:10:20", entry())
        assert replay["duplicate"]
        second = await executor.execute("tg:10:21", entry())
        assert second["status"] == "review"
        gate.set_leverage.assert_awaited_once()
        gate.place_order.assert_awaited_once()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_unknown_entry_counts_toward_limit_until_resolved(tmp_path, gate):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True, auto_trade_max_positions=1)
    store = SignalStore(tmp_path / "events.sqlite3")
    executor = ManagedTradeExecutor(settings, store, gate)
    gate.place_order.side_effect = TradingError("timeout", unknown=True)
    try:
        assert (await executor.execute("tg:10:20", entry()))["status"] == "unknown"
        gate.place_order.side_effect = None
        assert (await executor.execute("tg:10:21", entry("BTC_USDT")))["status"] == "review"
        gate.place_order.assert_awaited_once()
        state = store.managed_trade_for_message("demo", 10, 20)
        state.update(status="cancelled", state="cancelled")
        store.save_managed_trade("demo", state)
        assert (await executor.execute("tg:10:22", entry("BTC_USDT")))["status"] == "pending"
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("leverage,expected", [(10, "pending"), (20, "review")])
async def test_opposite_pending_cross_leg_uses_same_leverage(tmp_path, gate, leverage, expected):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True, auto_trade_max_positions=2)
    store = SignalStore(tmp_path / "events.sqlite3")
    executor = ManagedTradeExecutor(settings, store, gate)
    try:
        assert (await executor.execute("tg:10:20", entry()))["status"] == "pending"
        result = await executor.execute("tg:10:21", entry(direction="short", leverage=leverage))
        assert result["status"] == expected
        assert gate.place_order.await_count == gate.set_leverage.await_count == (2 if expected == "pending" else 1)
    finally:
        store.close()
