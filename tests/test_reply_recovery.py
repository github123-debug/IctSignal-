from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ict_signal.agent_skill import compact_context
from ict_signal.autotrade import MessageTrader
from ict_signal.config import Settings
from ict_signal.llm import LLMClient
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import STATE_CONNECTED, TelegramGroupListener
from ict_signal.trading import TradingError


SIGNAL = "⭐1216-01\n# ZEC 空单\n入场位：100\n止损位：110\n目标位：80/70"
NOTICE = "仓位盈利已超 100%，可考虑适当减仓，并将止损推至开仓价附近，保护已有利润。"


class GateStub:
    def __init__(self):
        self.size = 0
        self.average = 100
        self.orders = {}
        self.stops = {}
        self.placed = []
        self.cancelled = []
        self.position_reads = []
        self.unavailable = set()

    async def get_account(self):
        return {"position_mode": "dual_plus", "available": "1000", "total": "1000", "unrealised_pnl": "0"}

    async def get_account_book(self, start, end, **kwargs):
        return []

    async def get_personal_trades(self, start, end, **kwargs):
        return []

    async def get_orders(self, **kwargs):
        return []

    async def get_positions(self):
        return []

    async def get_price_orders(self, **kwargs):
        return []

    async def get_contract(self, contract):
        return {"name": contract, "quanto_multiplier": "0.1", "order_size_min": 1,
                "order_size_max": 1000000, "leverage_max": "50"}

    async def get_position(self, contract):
        self.position_reads.append(contract)
        if contract in self.unavailable:
            raise TradingError("position temporarily unavailable", retryable=True)
        return [{"contract": contract, "size": str(self.size), "entry_price": str(self.average),
                 "mode": "dual_short" if self.size <= 0 else "dual_long",
                 "position_mode": "dual_plus", "pos_margin_mode": "cross", "mark_price": "90"}]

    async def get_ticker(self, contract):
        return {"contract": contract, "last": "90", "mark_price": "90"}

    async def set_leverage(self, contract, leverage):
        return {"cross_leverage_limit": str(leverage), "pos_margin_mode": "cross"}

    async def place_order(self, contract, size, **kwargs):
        order_id = str(len(self.orders) + 1)
        self.placed.append({"contract": contract, "size": size, **kwargs})
        if kwargs.get("reduce_only"):
            self.size += size
            self.orders[order_id] = {"id": order_id, "size": str(size), "left": "0", "status": "finished"}
        else:
            self.orders[order_id] = {"id": order_id, "size": str(size), "left": str(size), "status": "open"}
        return {"id": order_id}

    async def get_order(self, order_id, **kwargs):
        return dict(self.orders[order_id])

    async def cancel_order(self, order_id, **kwargs):
        self.cancelled.append(order_id)
        self.orders[order_id]["status"] = "cancelled"
        return dict(self.orders[order_id])

    async def place_price_order(self, contract, size, trigger_price, rule, **kwargs):
        order_id = f"stop-{len(self.stops) + 1}"
        self.stops[order_id] = {"id": order_id, "status": "open", "reduce_only": True,
                                "pos_margin_mode": "cross", "initial": {"auto_size": kwargs.get("auto_size")},
                                "trigger": {"price": str(trigger_price)}}
        return {"id": order_id}

    async def get_price_order(self, order_id, **kwargs):
        return dict(self.stops[order_id])

    async def cancel_price_order(self, order_id, **kwargs):
        self.stops[order_id]["status"] = "cancelled"
        return dict(self.stops[order_id])


class Classifier:
    last_usage = {}

    def __init__(self):
        self.contexts = []

    async def classify(self, text, context):
        self.contexts.append(context)
        target = context.get("reply_target_fingerprint")
        if target:
            trade = next(row for row in context["managed_trades"] if row["fingerprint"] == target)
            data = {"is_trading": True, "action": "EARLY_REDUCE", "confidence": 1,
                    "contract": trade["contract"], "target_fingerprint": target}
        else:
            data = {"is_trading": True, "action": "open", "confidence": 1,
                    "contract": "ZEC_USDT", "direction": "short", "price": 100,
                    "sl": 110, "take_profits": [80, 70], "size": 100, "order_type": "limit"}
        return object.__new__(LLMClient)._to_intent(data, text, compact_context(context))


class TelegramStub:
    def __init__(self):
        self.messages = {}
        self.fetches = []

    async def get_messages(self, chat, ids):
        self.fetches.append((chat, ids))
        return self.messages.get(ids)


def tg_message(message_id, text, *, reply=None, grouped=None):
    return SimpleNamespace(id=message_id, message=text, raw_text=text, photo=object(),
                           date=datetime.now(timezone.utc), grouped_id=grouped, reply_to_msg_id=reply,
                           sender=None, sender_id=7)


def event(message):
    async def sender():
        return None
    return SimpleNamespace(message=message, chat_id=-10010, get_sender=sender)


def harness(tmp_path):
    settings = Settings(database_path=tmp_path / "reply.sqlite3", trading_enabled=True, auto_trade_enabled=True,
                        tg_listen_chat="-10010", auto_trade_leverage=10)
    store = SignalStore(settings.database_path)
    gate = GateStub()
    model = Classifier()
    executor = ManagedTradeExecutor(settings, store, gate)
    trader = MessageTrader(settings, store, model, executor)
    trader._baseline_ms -= 10000
    listener = TelegramGroupListener(settings, store, tmp_path)
    listener._chat_id = -10010
    listener._state = STATE_CONNECTED
    listener._client = TelegramStub()
    listener.set_message_handler(trader.handle)
    return store, gate, model, executor, trader, listener


async def drain(listener):
    if listener._handler_tasks:
        await asyncio.gather(*list(listener._handler_tasks))


async def open_signal(listener):
    await listener._on_new_message(event(tg_message(100, SIGNAL, grouped=333)))
    await drain(listener)


@pytest.mark.asyncio
async def test_photo_signal_and_photo_reply_recover_pending_position_reduce_70_and_breakeven(tmp_path):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    old = store.managed_trades("demo")[0]
    assert old["status"] == "pending" and old["filled_size"] == 0
    gate.size = -100
    gate.orders["1"].update(left="0", status="finished")
    # Reply points to another image in the same album, with no caption.
    await listener._on_new_message(event(tg_message(101, "", grouped=333)))
    await drain(listener)
    await listener._on_new_message(event(tg_message(110, NOTICE, reply=101)))
    await drain(listener)

    state = store.managed_trades("demo")[0]
    assert state["status"] == "open"
    assert state["filled_size"] == 30
    assert gate.size == -30
    assert state["entry_price"] == 100
    assert state["stop_price"] == 100
    assert state["first_reduce_done"] and state["breakeven_done"]
    reductions = [order for order in gate.placed if order.get("reduce_only")]
    assert len(reductions) == 1 and reductions[0]["size"] == 70
    assert model.contexts[-1]["reply_target_fingerprint"] == "tg:-10010:100"
    assert model.contexts[-1]["original_signal"]["text"] == SIGNAL
    assert not trader.status()["last_error"]
    await executor.reconcile()
    assert len([order for order in gate.placed if order.get("reduce_only")]) == 1
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("code,remaining", [("1216-02", -100), ("1216-01", -30)])
async def test_numbered_reply_cannot_reduce_an_older_different_signal(tmp_path, code, remaining):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    try:
        await open_signal(listener)
        gate.size = -100
        gate.orders["1"].update(left="0", status="finished")
        await executor.reconcile()
        # A new signal was posted as a reply to an older update, but never opened.
        store.insert_tg_message(dict(chat_id=-10010, message_id=103, sent_ts=1000,
                                     text="止损调整", reply_to_message_id=100))
        store.insert_tg_message(dict(chat_id=-10010, message_id=105, sent_ts=2000,
                                     text=SIGNAL.replace("1216-01", code), reply_to_message_id=103))
        await listener._on_new_message(event(tg_message(110, NOTICE, reply=105)))
        await drain(listener)
        assert gate.size == remaining
        assert len(gate.placed) == (1 if code != "1216-01" else 2)
        if code != "1216-01":
            assert len(model.contexts) == 1
            assert store.managed_trades("demo")[0]["stop_price"] == 110
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["⭐1216-01", "ZEC空单", "ETH分析，编号1216-01"])
async def test_remote_reply_text_resolves_code_or_unique_live_symbol(tmp_path, reference):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    gate.size = -100
    gate.orders["1"].update(left="0", status="finished")
    listener._client.messages[105] = tg_message(105, reference)
    await listener._on_new_message(event(tg_message(110, NOTICE, reply=105)))
    await drain(listener)

    assert (-10010, 105) in listener._client.fetches
    assert gate.size == -30
    assert model.contexts[-1]["reply_target_fingerprint"] == "tg:-10010:100"
    assert store.tg_message(-10010, 105)["text"] == reference
    store.close()


@pytest.mark.asyncio
async def test_symbol_in_reply_body_resolves_missing_deleted_reply(tmp_path):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    gate.size = -100
    gate.orders["1"].update(left="0", status="finished")
    await listener._on_new_message(event(tg_message(110, "zec空单有利可先吃。" + NOTICE, reply=105)))
    await drain(listener)

    assert (-10010, 105) in listener._client.fetches
    assert gate.size == -30
    assert model.contexts[-1]["original_signal"]["message_id"] == 100
    store.close()


@pytest.mark.asyncio
async def test_unrelated_position_unavailable_does_not_block_resolved_target(tmp_path):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    gate.size = -100
    gate.orders["1"].update(left="0", status="finished")
    other = {**store.managed_trades("demo")[0], "fingerprint": "tg:-10010:90", "message_id": 90,
             "contract": "ETH_USDT", "source_text": "ETH", "status": "review", "state": "review"}
    store.save_managed_trade("demo", other)
    gate.unavailable.add("ETH_USDT")
    await listener._on_new_message(event(tg_message(110, NOTICE, reply=100)))
    await drain(listener)

    assert model.contexts[-1]["positions_available"] is False
    assert model.contexts[-1]["reply_context_complete"] is True
    assert gate.size == -30
    store.close()


@pytest.mark.asyncio
async def test_deleted_album_image_cancels_unfilled_entry_without_runtime_error(tmp_path):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    await listener._on_new_message(event(tg_message(101, "", grouped=333)))
    await drain(listener)
    await listener._on_deleted_message(SimpleNamespace(chat_id=-10010, deleted_ids=[101]))
    await drain(listener)

    state = store.managed_trades("demo")[0]
    assert state["status"] == "cancelled"
    assert state["lifecycle"] == "CANCELLED"
    assert state["error"] is None
    assert gate.cancelled == ["1"]
    assert gate.size == 0
    assert trader.status()["last_error"] is None
    await executor.reconcile()
    assert gate.cancelled == ["1"]
    store.close()


@pytest.mark.asyncio
async def test_deleted_post_with_actual_fill_keeps_position_and_protection(tmp_path):
    store, gate, model, executor, trader, listener = harness(tmp_path)
    await open_signal(listener)
    gate.size = -100
    gate.orders["1"].update(left="0", status="finished")
    await listener._on_deleted_message(SimpleNamespace(chat_id=-10010, deleted_ids=[100]))
    await drain(listener)

    state = store.managed_trades("demo")[0]
    assert state["status"] == "open"
    assert state["filled_size"] == 100
    assert state["stop_order_id"] in gate.stops
    assert not gate.cancelled
    store.close()


def test_config_defaults_first_reduction_to_70():
    settings = Settings()
    settings.validate()
    assert settings.auto_trade_tp1_reduce_pct == 70
    with pytest.raises(ValueError):
        replace(settings, auto_trade_tp1_reduce_pct=80).validate()
