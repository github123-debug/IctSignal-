from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent
from ict_signal.managed_execution import ManagedTradeExecutor


@dataclass
class Settings:
    auto_trade_enabled: bool = True
    trading_env: str = "demo"
    trading_enabled: bool = True
    auto_trade_size: float = 0
    auto_trade_size_mode: str = "message_margin"
    auto_trade_leverage: int = 3
    auto_trade_max_leverage: int = 20
    auto_trade_max_position_pct: float = 10
    auto_trade_min_confidence: float = 0.9
    auto_trade_max_positions: int = 3
    auto_trade_tp1_reduce_pct: float = 80


class FakeGate:
    """In-memory fake: tests cannot make network calls or reach a real account."""

    def __init__(self):
        self.account = {"mode": "single", "available": "1000000"}
        self.ticker = {'contract': 'ETH_USDT', 'last': '1610'}
        self.contract = {
            "name": "ETH_USDT",
            "quanto_multiplier": "1",
            "order_size_min": "1",
            "order_size_max": "10000",
        }
        self.position: dict | None = None
        self.orders: dict[str, dict] = {}
        self.price_orders: dict[str, dict] = {}
        self.writes: list[tuple] = []
        self._next = 0
        self.fail_next_place: Exception | None = None

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}{self._next}"

    async def get_account(self):
        return dict(self.account)

    async def get_ticker(self, contract: str):
        assert contract in {'ETH_USDT', 'BTC_USDT'}
        return dict(self.ticker)

    async def get_contract(self, contract: str):
        assert contract in {'ETH_USDT', 'BTC_USDT'}
        return dict(self.contract)

    async def get_position(self, contract: str):
        if self.position is None:
            return {"contract": contract, "size": 0}
        return dict(self.position)

    async def get_positions(self):
        return [dict(self.position)] if self.position else []

    async def set_leverage(self, contract: str, leverage: int):
        self.writes.append(("leverage", contract, leverage))
        return {"leverage": leverage}

    async def place_order(self, contract: str, size: int, price="0", tif="ioc", reduce_only=False, close=False, text=""):
        self.writes.append(("order", contract, size, str(price), tif, reduce_only, close, text))
        if self.fail_next_place:
            exc, self.fail_next_place = self.fail_next_place, None
            raise exc
        order_id = self._id("o")
        self.orders[order_id] = {
            "id": order_id, "contract": contract, "size": size,
            "left": abs(size), "price": str(price), "tif": tif,
            "status": "open", "reduce_only": reduce_only,
        }
        return {"id": order_id}

    async def close_position(self, contract: str, size=None, price=None):
        self.writes.append(("close", contract, size, price))
        order_id = self._id("o")
        size_now = int(self.position["size"]) if self.position else 0
        self.orders[order_id] = {
            "id": order_id, "contract": contract, "size": -size_now,
            "left": abs(size_now), "status": "open", "close_all": True,
        }
        return {"id": order_id}

    async def get_order(self, order_id: str):
        return dict(self.orders[str(order_id)])

    async def place_price_order(self, contract: str, size: int, trigger_price: float, rule: int, close=False, reduce_only=True):
        self.writes.append(("price", contract, size, trigger_price, rule, close, reduce_only))
        order_id = self._id("p")
        self.price_orders[order_id] = {
            "id": order_id, "contract": contract, "size": size,
            "trigger_price": trigger_price, "rule": rule,
            "close": close, "reduce_only": reduce_only, "status": "open",
            "finish_as": "",
        }
        return {"id": order_id}

    async def get_price_order(self, order_id: str):
        return dict(self.price_orders[str(order_id)])

    async def cancel_order(self, order_id: str):
        self.writes.append(("cancel_order", str(order_id)))
        order = self.orders[str(order_id)]
        order["status"] = "finished"
        order["left"] = 0
        return dict(order)

    async def cancel_price_order(self, order_id: str):
        self.writes.append(("cancel_price", str(order_id)))
        order = self.price_orders[str(order_id)]
        order["status"] = "cancelled"
        order["finish_as"] = "cancelled"
        return dict(order)

    async def amend_price_order(self, order_id: str, trigger_price: float):
        self.writes.append(("amend_price", str(order_id), trigger_price))
        self.price_orders[str(order_id)]["trigger_price"] = trigger_price
        return dict(self.price_orders[str(order_id)])

    def fill_order(self, order_id: str, position_size: int, entry: float, left: int = 0, status="finished"):
        order = self.orders[str(order_id)]
        order["left"] = left
        order["status"] = status
        self.position = {
            "contract": order["contract"], "size": position_size,
            "entry_price": str(entry), "mark_price": str(entry),
        }


@pytest.fixture

def harness(tmp_path: Path):
    store = SignalStore(tmp_path / "managed.db")
    client = FakeGate()
    settings = Settings()
    executor = ManagedTradeExecutor(settings, store, client)
    try:
        yield executor, store, client, settings
    finally:
        store.close()


def open_intent(**overrides) -> TradeIntent:
    values: dict[str, Any] = {
        "is_trading": True,
        "action": "open",
        "contract": "ETH_USDT",
        "direction": "long",
        "price": 1620,
        "sl": 1550,
        "take_profits": (1800,),
        "position_pct": 1,
        "position_pct_max": 5,
        "leverage": 10,
        "order_type": "limit",
        "price_tolerance": 3,
        "confidence": 0.99,
    }
    values.update(overrides)
    return TradeIntent(**values)


def test_sample_message_uses_lower_margin_percent_and_limit_is_pending(harness):
    executor, store, gate, _ = harness
    intent = TradeIntent(True, "open", "ETH_USDT", direction="long", entry_min=1600,
        entry_max=1620, sl=1550, take_profits=(1800,), position_pct=1,
        position_pct_max=5, leverage=10, confidence=.99)
    result = asyncio.run(executor.execute("tg:-10077:10", intent))
    assert result["status"] == "pending"
    row = store.managed_trades("demo", -10077)[0]
    assert row["requested_size"] == 61
    assert row["entry_min"] == 1600 and row["entry_max"] == 1620
    entry = gate.orders[row["entry_order_id"]]
    assert entry["size"] == 61
    assert entry["price"] == "1620.0"
    assert entry["tif"] == "gtc"
    assert row["status"] == "pending"
    assert not gate.price_orders


def test_reconcile_protects_only_actual_fill_and_uses_actual_average(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:11", open_intent()))
    row = store.managed_trades("demo", -10077)[0]
    gate.fill_order(row["entry_order_id"], position_size=4, entry=1622.5, left=57, status="open")
    asyncio.run(executor.reconcile())
    row = store.managed_trades("demo", -10077)[0]
    assert row["filled_size"] == 4
    assert row["entry_price"] == 1622.5
    assert row["status"] == "open"
    assert row["stop_order_id"]
    assert row["tp1_order_id"]
    stop = gate.price_orders[row["stop_order_id"]]
    tp1 = gate.price_orders[row["tp1_order_id"]]
    assert stop["close"] is True
    assert stop["trigger_price"] == 1550
    assert tp1["size"] == -3  # floor(4 * 80%), leaving one contract
    assert tp1["close"] is False
    assert tp1["reduce_only"] is True
    assert any(write[0] == "cancel_order" for write in gate.writes)


def test_tp1_trigger_alone_is_not_fill_then_confirmed_fill_moves_stop_to_actual_entry(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:12", open_intent()))
    row = store.managed_trades("demo", -10077)[0]
    gate.fill_order(row["entry_order_id"], position_size=6, entry=1622, left=55, status="open")
    asyncio.run(executor.reconcile())
    row = store.managed_trades("demo", -10077)[0]
    tp_id = row["tp1_order_id"]
    stop_id = row["stop_order_id"]

    gate.price_orders[tp_id].update(finish_as="succeeded", trade_id="tp-trade")
    gate.orders["tp-trade"] = {"id": "tp-trade", "size": -4, "left": 4, "status": "open"}
    gate.position["size"] = 6
    asyncio.run(executor.reconcile())
    row = store.managed_trades("demo", -10077)[0]
    assert row.get("tp1_filled") is not True
    assert gate.price_orders[stop_id]["trigger_price"] == 1550

    gate.orders["tp-trade"].update(left=0, status="finished")
    gate.position.update(size=2, entry_price="1624.25")
    asyncio.run(executor.reconcile())
    row = store.managed_trades("demo", -10077)[0]
    assert row["tp1_filled"] is True
    assert row["state"] == "tp1_filled_be"
    assert row["filled_size"] == 2
    assert row["stop_price"] == 1624.25
    assert gate.price_orders[row["stop_order_id"]]["trigger_price"] == 1624.25
    assert gate.price_orders[row["stop_order_id"]]["close"] is True
    assert gate.price_orders[stop_id]["finish_as"] == "cancelled"


def test_cross_channel_followup_does_not_mutate_target(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:13", open_intent()))
    original = store.managed_trades("demo", -10077)[0]
    other_channel = TradeIntent(
        is_trading=True, action="close", contract="ETH_USDT",
        target_fingerprint=original["fingerprint"], confidence=0.99,
    )
    result = asyncio.run(executor.execute("tg:-10088:50", other_channel))
    unchanged = store.managed_trades("demo", -10077)[0]
    assert result["status"] == "review"
    assert unchanged["status"] == original["status"]
    assert not any(write[0] == "close" for write in gate.writes)


def test_target_contract_mismatch_does_not_send_write(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:14", open_intent()))
    target = store.managed_trades("demo", -10077)[0]
    mismatch = TradeIntent(
        is_trading=True, action="close", contract="BTC_USDT",
        target_fingerprint=target["fingerprint"], confidence=0.99,
    )
    result = asyncio.run(executor.execute("tg:-10077:15", mismatch))
    assert result["status"] == "review"
    assert not any(write[0] == "close" for write in gate.writes)


def test_duplicate_open_fingerprint_never_submits_again(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:16", open_intent()))
    before = len([write for write in gate.writes if write[0] == "order"])
    duplicate = asyncio.run(executor.execute("tg:-10077:16", open_intent()))
    after = len([write for write in gate.writes if write[0] == "order"])
    assert duplicate["duplicate"] is True
    assert before == after == 1


def test_ambiguous_submission_is_durable_and_not_retried(harness):
    executor, store, gate, _ = harness

    class Ambiguous(RuntimeError):
        unknown = True

    gate.fail_next_place = Ambiguous("timeout")
    first = asyncio.run(executor.execute("tg:-10077:17", open_intent()))
    count = len([write for write in gate.writes if write[0] == "order"])
    second = asyncio.run(executor.execute("tg:-10077:17", open_intent()))
    assert first["status"] == "unknown"
    assert second["duplicate"] is True
    assert len([write for write in gate.writes if write[0] == "order"]) == count == 1


def test_caps_and_invalid_confidence_fail_closed(harness):
    executor, store, gate, settings = harness
    too_much = asyncio.run(executor.execute("tg:-10077:18", open_intent(position_pct=11)))
    assert too_much["status"] == "review"
    too_much_leverage = asyncio.run(executor.execute("tg:-10077:19", open_intent(leverage=21)))
    assert too_much_leverage["status"] == "review"
    low_confidence = asyncio.run(executor.execute("tg:-10077:20", open_intent(confidence=0.2)))
    assert low_confidence["status"] == "review"
    assert not [write for write in gate.writes if write[0] == "order"]


def test_followup_requires_same_environment_and_target_context(harness):
    executor, store, gate, settings = harness
    asyncio.run(executor.execute("tg:-10077:21", open_intent()))
    state = store.managed_trades("demo", -10077)[0]
    settings.trading_env = "real"
    result = asyncio.run(executor.execute(
        "tg:-10077:22",
        TradeIntent(is_trading=True, action="close", contract="ETH_USDT", target_fingerprint=state["fingerprint"]),
    ))
    assert result["status"] == "review"
    assert not any(write[0] == "close" for write in gate.writes)


def test_context_returns_only_channel_scoped_managed_trades(harness):
    executor, store, gate, _ = harness
    asyncio.run(executor.execute("tg:-10077:23", open_intent()))
    context = asyncio.run(executor.context(-10077))
    assert context["env"] == "demo"
    assert context["chat_id"] == -10077
    assert len(context["managed_trades"]) == 1
    assert context["managed_trades"][0]["live_position"]["size"] == 0
    other = asyncio.run(executor.context(-10088))
    assert other["managed_trades"] == []


def test_double_sided_account_mode_prevents_all_writes(harness):
    executor, store, gate, _ = harness
    gate.account["mode"] = "dual"
    result = asyncio.run(executor.execute("tg:-10077:24", open_intent()))
    assert result["status"] == "review"
    assert not gate.writes
