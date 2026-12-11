import json
import time
from types import SimpleNamespace

import pytest

from ict_signal.autotrade import MessageTrader
from ict_signal.config import Settings
from ict_signal.dashboard import DashboardData
from ict_signal.storage import SignalStore
from ict_signal.trade_records import trade_record_view
from ict_signal.trading import TradeIntent, TradingError, explain_trading_error


@pytest.fixture
def store(tmp_path):
    with SignalStore(tmp_path / "test.db") as value:
        yield value


def save_decision(store, chat_id, message_id, status, reason=""):
    assert store.claim_agent_message("demo", chat_id, message_id)
    store.finish_agent_message(
        "demo", chat_id, message_id, status,
        {"action": "open", "contract": "SOL_USDT"},
        {"status": status, "reason": reason},
    )


def dashboard(store, tmp_path):
    data = DashboardData(Settings(tg_listen_chat="-200"), tmp_path)
    data.store = store
    data.trader = SimpleNamespace(status=lambda: {"last_error": None})
    return data


def test_agent_status_excludes_other_channels_and_environments(store, tmp_path):
    save_decision(store, -100, 2340, "review", "Old channel contract error")
    save_decision(store, -200, 38, "pending")
    assert store.claim_agent_message("real", -200, 39)
    data = dashboard(store, tmp_path).trade_auto()
    assert [row["message_id"] for row in data["decisions"]] == [38]
    assert data["trader"]["last_error"] is None
    assert data["trading_exchange"] == "gate"


def test_agent_status_uses_current_managed_state_without_changing_audit(store, tmp_path):
    save_decision(store, -200, 38, "pending")
    store.save_managed_trade("demo", {
        "fingerprint": "tg:-200:38", "chat_id": -200, "message_id": 38,
        "contract": "SOL_USDT", "direction": "short", "status": "review",
        "entry_order_id": "test-order", "filled_size": 22,
        "error": "Live position disappeared",
    })
    data = dashboard(store, tmp_path).trade_auto()
    decision = data["decisions"][0]
    assert decision["status"] == "review"
    assert decision["initial_status"] == "pending"
    assert json.loads(decision["result"])["reason"] == "Live position disappeared"
    assert data["trader"]["last_error"] == "#38 · Live position disappeared"
    assert store.recent_agent_decisions("demo", chat_id=-200)[0]["status"] == "pending"


def test_latest_success_does_not_resurrect_old_error(store, tmp_path):
    save_decision(store, -200, 37, "review", "Earlier rejected signal")
    save_decision(store, -200, 38, "pending")
    assert dashboard(store, tmp_path).trade_auto()["trader"]["last_error"] is None


def test_username_channel_uses_listener_resolved_chat_id(store, tmp_path):
    save_decision(store, -100, 2340, "review", "Other channel")
    save_decision(store, -200, 38, "pending")
    data = dashboard(store, tmp_path)
    data.settings = Settings(tg_listen_chat="@current_channel")
    data.listener = SimpleNamespace(status=lambda: {"chat_id": -200})
    assert [row["message_id"] for row in data.trade_auto()["decisions"]] == [38]


def test_contract_error_preserves_exchange_contract_and_submission_context():
    message = "Gate demo ZEC_USDT: not submitted (CONTRACT_NOT_FOUND)"
    assert explain_trading_error(message) == message
    during_reconcile = "reconcile: Gate CONTRACT_NOT_FOUND"
    assert explain_trading_error(during_reconcile) == during_reconcile
    error = TradingError("Gate cannot query ZEC_USDT", label="CONTRACT_NOT_FOUND")
    assert "Gate" in explain_trading_error(error)
    assert "未提交" not in explain_trading_error(error)


def test_trade_record_keeps_contract_failure_reason():
    reason = "Gate demo ZEC_USDT: not submitted (CONTRACT_NOT_FOUND)"
    row = {"id": 1, "env": "demo", "chat_id": -200, "message_id": 1,
           "raw_text": "", "payload": {}, "recognition_status": "identified",
           "execution_status": "review", "reason": reason}
    assert trade_record_view(row, None, None)["reason"] == reason


@pytest.mark.asyncio
async def test_successful_submission_clears_previous_runtime_error(store):
    settings = Settings(tg_listen_chat="-200", trading_enabled=True, auto_trade_enabled=True)
    intent = TradeIntent(is_trading=True, action="open", contract="SOL_USDT", confidence=1)

    class LLM:
        async def classify(self, text, *, context):
            return intent

    class Executor:
        async def reconcile(self):
            return []

        async def context(self, chat_id):
            return {}

        async def execute(self, fingerprint, proposal):
            return {"status": "pending"}

    trader = MessageTrader(settings, store, LLM(), Executor())
    trader._last_error = "Old contract rejection"
    result = await trader.handle({
        "text": "new signal", "chat_id": -200, "message_id": 38,
        "sent_ts": int(time.time() * 1000),
    })
    assert result["status"] == "pending"
    assert trader.status()["last_error"] is None
