import asyncio
from types import SimpleNamespace

from ict_signal.llm import LLMClient, SYSTEM_PROMPT
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent


CHAT_ID = -1005959184438
TARGET = f"tg:{CHAT_ID}:19"
REPLY = f"tg:{CHAT_ID}:20"


class UnknownCancelError(RuntimeError):
    unknown = True


class FakeExchange:
    def __init__(self, *, status="open", size=298, left=298, fail_cancel=False):
        self.order = {"id": "entry-19", "contract": "ETH_USDT", "size": size, "left": left, "status": status}
        self.fail_cancel = fail_cancel
        self.cancel_calls = 0
        self.close_calls = 0

    async def get_order(self, order_id):
        assert order_id == "entry-19"
        return dict(self.order)

    async def cancel_order(self, order_id):
        assert order_id == "entry-19"
        self.cancel_calls += 1
        if self.fail_cancel:
            raise UnknownCancelError("response lost")
        self.order["status"] = "finished"
        return {"id": order_id}

    async def get_position(self, contract):
        assert contract == "ETH_USDT"
        return None

    async def close_position(self, contract):
        self.close_calls += 1
        raise AssertionError("cancel must never close a position")


def make_manager(tmp_path, exchange, state_status="review", state_phase="review"):
    store = SignalStore(tmp_path / "signals.sqlite3")
    store.save_managed_trade("demo", {
        "fingerprint": TARGET,
        "chat_id": CHAT_ID,
        "message_id": 19,
        "env": "demo",
        "contract": "ETH_USDT",
        "direction": "long",
        "status": state_status,
        "state": state_phase,
        "requested_size": 298,
        "filled_size": 0,
        "entry_order_id": "entry-19",
        "pending_order_id": None,
        "stop_price": 1500,
        "tp1_price": 1600,
        "tp1_order_id": None,
        "stop_order_id": None,
    })
    manager = ManagedTradeExecutor(SimpleNamespace(trading_env="demo"), store, exchange)
    return manager, store


def followup(action):
    return TradeIntent(
        is_trading=True,
        action=action,
        contract="ETH_USDT",
        direction="long",
        confidence=1,
        target_fingerprint=TARGET,
        target_message_id=19,
    )


def test_explicit_cancel_cancels_only_the_referenced_unfilled_entry(tmp_path):
    exchange = FakeExchange()
    manager, store = make_manager(tmp_path, exchange)
    try:
        result = asyncio.run(manager._followup(REPLY, followup("cancel"), "cancel"))

        saved = store.managed_trades("demo")[0]
        operation = store.trade_operation("demo", f"{REPLY}:cancel-entry:{TARGET}:entry-19")
        assert result["status"] == "cancelled"
        assert exchange.cancel_calls == 1
        assert exchange.close_calls == 0
        assert saved["status"] == "closed"
        assert saved["state"] == "entry_cancelled"
        assert operation["status"] == "success"
    finally:
        store.close()


def test_legacy_close_classification_cancels_entry_instead_of_closing(tmp_path):
    exchange = FakeExchange()
    manager, store = make_manager(tmp_path, exchange)
    try:
        result = asyncio.run(manager._followup(REPLY, followup("close"), "close"))

        assert result["status"] == "cancelled"
        assert exchange.cancel_calls == 1
        assert exchange.close_calls == 0
        assert store.managed_trades("demo")[0]["state"] == "entry_cancelled"
    finally:
        store.close()


def test_fully_filled_order_is_not_cancelled_or_closed(tmp_path):
    exchange = FakeExchange(status="finished", size=298, left=0)
    manager, store = make_manager(tmp_path, exchange, state_status="open", state_phase="open")
    try:
        result = asyncio.run(manager._followup(REPLY, followup("cancel"), "cancel"))

        assert result["status"] == "review"
        assert "已全部成交" in result["reason"]
        assert exchange.cancel_calls == 0
        assert exchange.close_calls == 0
    finally:
        store.close()


def test_unknown_cancel_result_is_not_retried(tmp_path):
    exchange = FakeExchange(fail_cancel=True)
    manager, store = make_manager(tmp_path, exchange)
    try:
        first = asyncio.run(manager._followup(REPLY, followup("cancel"), "cancel"))
        retry = asyncio.run(manager._followup(f"tg:{CHAT_ID}:21", followup("cancel"), "cancel"))

        assert first["status"] == "unknown"
        assert retry["status"] == "review"
        assert exchange.cancel_calls == 1
        assert exchange.close_calls == 0
        assert store.managed_trades("demo")[0]["status"] == "unknown"
    finally:
        store.close()


def test_llm_accepts_cancel_as_a_targeted_followup():
    client = LLMClient("https://llm.invalid", "key", "model")
    intent = client._to_intent({
        "is_trading": True,
        "action": "cancel",
        "contract": "ETH_USDT",
        "direction": "long",
        "confidence": 0.99,
        "target_fingerprint": TARGET,
        "target_message_id": 19,
    }, "此单取消", {"managed_trades": [{"fingerprint": TARGET, "message_id": 19}]})

    assert intent.action == "cancel"
    assert intent.target_fingerprint == TARGET
    assert "action:open|add|reduce|close|cancel|move_stop|ignore|review" in SYSTEM_PROMPT
