from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from ict_signal.autotrade import MessageTrader
from ict_signal.llm import LLMClient
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trade_records import explicit_reentry
from ict_signal.trading import TradeIntent


class FakeExchange:
    def __init__(self, mark_price: str = "90") -> None:
        self.mark_price = mark_price
        self.last_price = "200"
        self.available = "1000"
        self.position_size = "0"
        self.position_mode = {"position_mode": "dual_plus"}
        self.orders = {"entry-1": {"id": "entry-1", "size": "5", "left": "5", "status": "open"}}
        self.cancelled: list[str] = []
        self.placed: list[dict] = []
        self.stops: dict[str, dict] = {}

    async def get_account(self):
        if isinstance(self.position_mode, dict):
            return {**self.position_mode, "available": self.available, "total": "1000", "unrealised_pnl": "0"}
        return {"mode": self.position_mode, "available": self.available, "total": "1000", "unrealised_pnl": "0"}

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

    async def get_position(self, _contract):
        return {"contract": "HYPE_USDT", "size": self.position_size, "entry_price": "100"}

    async def get_ticker(self, _contract):
        return {"last": self.last_price, "mark_price": self.mark_price}

    async def get_order(self, order_id, **_kwargs):
        return dict(self.orders[order_id])

    async def cancel_order(self, order_id, **_kwargs):
        self.cancelled.append(order_id)
        self.orders[order_id]["status"] = "cancelled"
        return {"id": order_id}

    async def get_contract(self, contract):
        return {"name": contract, "quanto_multiplier": "0.1", "order_size_min": 1,
                "order_size_max": 100000, "leverage_max": "50"}

    async def set_leverage(self, _contract, _leverage):
        return {"pos_margin_mode": "cross"}

    async def place_order(self, contract, size, **kwargs):
        self.placed.append({"contract": contract, "size": size, **kwargs})
        order_id = f"entry-{len(self.placed) + 1}"
        self.orders[order_id] = {"id": order_id, "size": str(size), "left": str(abs(size)), "status": "open"}
        return {"id": order_id}

    async def place_price_order(self, _contract, _size, trigger_price, _rule, **_kwargs):
        order_id = f"stop-{len(self.stops) + 1}"
        self.stops[order_id] = {"id": order_id, "status": "open", "reduce_only": True,
                               "trigger": {"price": str(trigger_price)}}
        return {"id": order_id}

    async def get_price_order(self, order_id):
        return self.stops[order_id]


def _settings():
    return SimpleNamespace(
        trading_env="demo", trading_scope="demo", trading_enabled=True, auto_trade_enabled=True,
        auto_trade_min_confidence=0.8, auto_trade_max_positions=1,
        auto_trade_default_margin_usdt=50, auto_trade_default_major_leverage=10,
        auto_trade_leverage=10, auto_trade_max_leverage=100,
        auto_trade_size_mode="message_margin", auto_trade_max_position_pct=10,
    )


def _missed_state():
    return {
        "fingerprint": "tg:10:100", "chat_id": 10, "message_id": 100,
        "env": "demo", "contract": "HYPE_USDT", "direction": "short",
        "status": "pending", "state": "pending_entry", "order_type": "limit",
        "entry_order_id": "entry-1", "requested_size": 5, "filled_size": 0,
        "entry_filled_size": 0, "tp1_price": 90, "stop_price": 130,
        "take_profits": [90], "entry_min": 110, "entry_max": 120,
    }


@pytest.mark.parametrize("mode,expected", [
    ("split", "dual_plus"), ("分仓", "dual_plus"), ({"in_dual_mode": True}, "dual"),
    ({"position_mode": "dual_plus", "in_dual_mode": False}, "dual_plus"),
])
def test_split_position_mode_is_distinct_from_hedge_mode(tmp_path, mode, expected):
    store = SignalStore(tmp_path / "trades.sqlite3")
    exchange = FakeExchange()
    exchange.position_mode = mode
    executor = ManagedTradeExecutor(_settings(), store, exchange)

    result = asyncio.run(executor._mode_ok())

    assert result is True
    assert executor._position_mode == expected
    store.close()


def test_mark_price_tp1_cancels_unfilled_entry_and_marks_missed(tmp_path):
    store = SignalStore(tmp_path / "trades.sqlite3")
    state = _missed_state()
    store.save_managed_trade("demo", state)
    exchange = FakeExchange(mark_price="90")
    executor = ManagedTradeExecutor(_settings(), store, exchange)

    result = asyncio.run(executor.reconcile())

    assert result == []
    assert exchange.cancelled == ["entry-1"]
    missed = store.managed_trades("demo")[0]
    assert missed["status"] == "missed"
    assert missed["state"] == "missed"
    store.close()


@pytest.mark.parametrize("action", ["move_stop", "reduce", "take_profit_step", "cancel"])
def test_missed_target_ignores_old_stop_and_reduce_notices(tmp_path, action):
    store = SignalStore(tmp_path / "trades.sqlite3")
    state = _missed_state()
    state.update(status="missed", state="missed", missed_reason="TP1 reached")
    store.save_managed_trade("demo", state)
    exchange = FakeExchange()
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    intent = TradeIntent(
        is_trading=True, action=action, contract="HYPE_USDT", confidence=1,
        target_fingerprint="tg:10:100", sl=125,
    )

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "ignored"
    assert not exchange.placed
    assert not exchange.cancelled
    store.close()


def test_explicit_reentry_creates_new_risk_sized_trade(tmp_path):
    old_fingerprint = "tg:10:100"
    context = {
        "chat_id": 10,
        "reply_to_message_id": 100,
        "reply_target_fingerprint": old_fingerprint,
        "managed_trades": [{**_missed_state(), "status": "missed", "state": "missed"}],
    }
    raw = "回到原区间仍可进空"
    assert explicit_reentry(raw)
    intent = object.__new__(LLMClient)._to_intent({
        "is_trading": True, "action": "reopen", "contract": "HYPE", "direction": "short",
        "target_fingerprint": old_fingerprint, "confidence": 0.99,
    }, raw, context)
    assert intent.action == "reopen"
    assert intent.reentry_confirmed
    assert (intent.entry_min, intent.entry_max) == (110, 120)

    store = SignalStore(tmp_path / "trades.sqlite3")
    store.save_managed_trade("demo", context["managed_trades"][0])
    exchange = FakeExchange()
    exchange.orders["entry-1"]["status"] = "cancelled"
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "pending"
    new_trade = next(row for row in store.managed_trades("demo") if row["fingerprint"] == "tg:10:101")
    assert new_trade["reentry_of"] == old_fingerprint
    assert new_trade["notify_count"] == 0
    assert new_trade["sizing_mode"] == "stop_risk"
    assert new_trade["risk_budget_usdt"] == 50
    assert new_trade["requested_size"] == 33
    assert exchange.placed[0]["size"] == -33
    assert exchange.placed[0]["pos_margin_mode"] == "cross"
    assert exchange.placed[0]["price"] == 115
    duplicate = asyncio.run(executor.execute("tg:10:101", intent))
    assert duplicate["duplicate"] is True
    assert len(exchange.placed) == 1
    assert next(row for row in store.managed_trades("demo") if row["fingerprint"] == old_fingerprint)["status"] == "missed"
    store.close()


def test_near_tp1_notice_does_not_authorize_reentry():
    assert not explicit_reentry("逼近TP1，先观察")
    assert not explicit_reentry("回到区间再看看，不建议进空")
    assert not explicit_reentry('引用旧消息：“可重新进场”')
    assert explicit_reentry("不建议现在进，回到区间仍可进空")


@pytest.mark.parametrize("direction,mark,last,missed", [
    ("long", "110", "20", True),
    ("short", "90", "200", True),
    ("long", "105", "115", False),
    ("short", "95", "85", False),
    ("short", None, "85", False),
])
def test_missed_uses_mark_price_in_both_directions(tmp_path, direction, mark, last, missed):
    store = SignalStore(tmp_path / "trades.sqlite3")
    state = _missed_state()
    state.update(direction=direction, tp1_price=110 if direction == "long" else 90)
    store.save_managed_trade("demo", state)
    exchange = FakeExchange(mark_price=mark)
    exchange.last_price = last
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    asyncio.run(executor.reconcile())

    assert (store.managed_trades("demo")[0]["status"] == "missed") == missed
    assert bool(exchange.cancelled) == missed
    store.close()


def test_early_profit_notice_leaves_unfilled_entry_pending(tmp_path):
    store = SignalStore(tmp_path / "trades.sqlite3")
    store.save_managed_trade("demo", _missed_state())
    exchange = FakeExchange(mark_price="95")
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="early_reduce", contract="HYPE_USDT",
                         confidence=1, target_fingerprint="tg:10:100")

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "pending"
    assert store.managed_trades("demo")[0]["status"] == "pending"
    assert not exchange.cancelled and not exchange.placed
    store.close()


def test_fill_during_missed_cancellation_is_preserved_and_protected(tmp_path):
    class FillingExchange(FakeExchange):
        async def cancel_order(self, order_id, **kwargs):
            result = await super().cancel_order(order_id, **kwargs)
            self.position_size = "-2"
            self.orders[order_id]["left"] = "3"
            return result

    store = SignalStore(tmp_path / "trades.sqlite3")
    store.save_managed_trade("demo", _missed_state())
    exchange = FillingExchange()
    executor = ManagedTradeExecutor(_settings(), store, exchange)

    asyncio.run(executor.reconcile())

    state = store.managed_trades("demo")[0]
    assert state["status"] == "open"
    assert state["filled_size"] == 2
    assert state["stop_order_id"] in exchange.stops
    store.close()


def test_market_reentry_uses_current_price_and_caps_quantity_by_available_margin(tmp_path):
    store = SignalStore(tmp_path / "trades.sqlite3")
    old = _missed_state()
    old.update(status="missed", state="missed", notify_count=9)
    store.save_managed_trade("demo", old)
    exchange = FakeExchange(mark_price="110")
    exchange.available = "10"
    exchange.orders["entry-1"]["status"] = "cancelled"
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="reopen", contract="HYPE_USDT", confidence=1,
                         target_fingerprint="tg:10:100", reentry_confirmed=True)

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "pending"
    assert result["state"]["price"] == 110
    assert result["state"]["requested_size"] == 9
    assert result["state"]["notify_count"] == 0
    assert exchange.placed[0]["price"] == "0"
    assert old["notify_count"] == 9
    store.close()


@pytest.mark.parametrize("text", ["可重新进场", "回到区间仍可进空", "逼近tp1，可减仓", "不要重新进场"])
def test_llm_only_confirms_reentry_for_explicit_permission(text):
    context = {"managed_trades": [{**_missed_state(), "status": "missed", "state": "missed"}]}
    data = {"is_trading": True, "action": "reopen", "contract": "HYPE_USDT",
            "target_fingerprint": "tg:10:100", "confidence": 1}

    intent = object.__new__(LLMClient)._to_intent(data, text, context)

    assert (intent.action == "reopen") == explicit_reentry(text)


def test_reply_to_old_missed_trade_cannot_be_retargeted_to_new_entry():
    context = {
        "reply_target_fingerprint": "tg:10:100",
        "managed_trades": [{**_missed_state(), "status": "missed"},
                           {**_missed_state(), "fingerprint": "tg:10:101", "message_id": 101}],
    }
    data = {"is_trading": True, "action": "move_stop", "contract": "HYPE_USDT", "sl": 120,
            "target_fingerprint": "tg:10:101", "confidence": 1}

    intent = object.__new__(LLMClient)._to_intent(data, "移动止损到120", context)

    assert intent.action == "review"
    assert "reply chain" in intent.reason


def test_reentry_reply_chain_uses_new_signal_as_original():
    messages = {
        100: {"message_id": 100, "text": "original"},
        101: {"message_id": 101, "reply_to_message_id": 100, "text": "reentry"},
    }
    trader = object.__new__(MessageTrader)
    trader.store = SimpleNamespace(tg_message=lambda _chat, msg: messages.get(msg))
    trader.enabled = True
    context = {"positions_available": True, "managed_trades": [
        {"chat_id": 10, "message_id": 100, "fingerprint": "tg:10:100", "status": "missed"},
        {"chat_id": 10, "message_id": 101, "fingerprint": "tg:10:101", "reentry_of": "tg:10:100"},
    ]}

    asyncio.run(trader._reply_context(context, 10, 101, 102))

    assert context["reply_target_fingerprint"] == "tg:10:101"
    assert context["original_signal"]["message_id"] == 101


def test_channel_reentry_is_journaled_as_independent_opening(tmp_path):
    store = SignalStore(tmp_path / "trades.sqlite3")
    old = _missed_state()
    old.update(status="missed", state="missed", notify_count=4)
    store.save_managed_trade("demo", old)
    now = int(time.time() * 1000)
    store.insert_tg_message({"chat_id": 10, "message_id": 100, "sent_ts": now - 10000,
                             "text": "HYPE空单，入场110-120，止损130，TP90"})
    exchange = FakeExchange(mark_price="115")
    exchange.orders["entry-1"]["status"] = "cancelled"
    settings = _settings()
    settings.tg_listen_chat = "10"

    class FakeClassifier:
        last_usage = {}

        async def classify(self, text, context):
            return object.__new__(LLMClient)._to_intent({
                "is_trading": True, "action": "REOPEN", "contract": "HYPE_USDT",
                "target_fingerprint": "tg:10:100", "confidence": 1,
            }, text, context)

    trader = MessageTrader(settings, store, FakeClassifier(), ManagedTradeExecutor(settings, store, exchange))
    trader._baseline_ms = now - 1
    message = {"chat_id": 10, "message_id": 101, "sent_ts": now,
               "reply_to_message_id": 100, "text": "回到原区间仍可进空"}

    result = asyncio.run(trader.handle(message))

    assert result["status"] == "pending"
    records = store.channel_trade_records("demo")
    assert len(records) == 1
    assert records[0]["message_id"] == 101
    assert records[0]["reentry_of"] == "tg:10:100"
    assert records[0]["notify_count"] == 0
    assert records[0]["requested_size"] == 33
    assert records[0]["sl"] == 130
    assert records[0]["entry_min"] == 110
    assert records[0]["execution_status"] == "pending"
    store.close()


def test_unconfirmed_reentry_and_live_old_order_cannot_open(tmp_path):
    store = SignalStore(tmp_path / "trades.sqlite3")
    old = _missed_state()
    old.update(status="missed", state="missed")
    store.save_managed_trade("demo", old)
    exchange = FakeExchange(mark_price="115")
    executor = ManagedTradeExecutor(_settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="reopen", contract="HYPE_USDT", confidence=1,
                         target_fingerprint="tg:10:100")

    assert asyncio.run(executor.execute("tg:10:101", intent))["status"] == "review"
    intent = TradeIntent(is_trading=True, action="reopen", contract="HYPE_USDT", confidence=1,
                         target_fingerprint="tg:10:100", reentry_confirmed=True)
    assert asyncio.run(executor.execute("tg:10:101", intent))["status"] == "review"
    assert exchange.placed == []
    store.close()
