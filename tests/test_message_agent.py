import asyncio
import json
from dataclasses import replace

import pytest

from ict_signal.autotrade import MessageTrader, STALE_MESSAGE_WINDOW_MS
from ict_signal.config import Settings
from ict_signal.llm import LLMError
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent

CHAT_ID = -100123
NOW_MS = 1_800_000_000_000


class FakeLLM:
    def __init__(self, intent=None, error=None):
        self.intent = intent or TradeIntent(True, "open", "ETH_USDT", "long", confidence=0.95)
        self.error = error
        self.calls = []

    async def classify(self, text, context=None):
        self.calls.append((text, context))
        if self.error:
            raise self.error
        return self.intent


class FakeExecutor:
    def __init__(self, store, env="demo", result=None, error=None):
        self.store, self.env = store, env
        self.result = result or {"status": "success", "order_id": "fake-order"}
        self.error = error
        self.reconcile_calls = 0
        self.context_calls = []
        self.execute_calls = []
        self.monitor_called = asyncio.Event()
        self.reconcile_error = None

    async def reconcile(self):
        self.reconcile_calls += 1
        self.monitor_called.set()
        if self.reconcile_error:
            raise self.reconcile_error

    async def context(self, chat_id):
        self.context_calls.append(chat_id)
        return {
            "managed_trades": self.store.managed_trades(self.env, chat_id),
            "live_positions": [{"contract": "ETH_USDT", "size": 10}],
        }

    async def execute(self, fingerprint, intent):
        self.execute_calls.append((fingerprint, intent))
        if self.error:
            raise self.error
        return dict(self.result)


@pytest.fixture
def store(tmp_path):
    instance = SignalStore(tmp_path / "agent.sqlite")
    yield instance
    instance.close()


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr("ict_signal.autotrade.time.time", lambda: NOW_MS / 1000)
    return Settings(
        trading_enabled=True, auto_trade_enabled=True, trading_env="demo",
        tg_listen_chat=str(CHAT_ID), auto_trade_min_confidence=0.9,
        auto_trade_monitor_seconds=3,
    )


def message(message_id=20, **overrides):
    value = {
        "chat_id": CHAT_ID, "message_id": message_id,
        "sent_ts": NOW_MS + 10, "text": "ETH long now",
    }
    value.update(overrides)
    return value


def make_agent(settings, store, intent=None, result=None, error=None):
    llm = FakeLLM(intent)
    executor = FakeExecutor(store, settings.trading_env, result, error)
    return MessageTrader(settings, store, llm, executor), llm, executor


def decision(store):
    rows = store.recent_agent_decisions("demo")
    assert len(rows) == 1
    return rows[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["auto_trade_enabled", "trading_enabled"])
async def test_disabled_makes_no_model_or_executor_calls(settings, store, field):
    agent, llm, executor = make_agent(replace(settings, **{field: False}), store)
    assert await agent.handle(message()) == {"status": "disabled"}
    await agent.start()
    assert agent._monitor_task is None
    assert llm.calls == executor.context_calls == executor.execute_calls == []
    assert executor.reconcile_calls == 0
    assert store.recent_agent_decisions("demo") == []


@pytest.mark.asyncio
async def test_startup_historical_message_never_executes(settings, store):
    agent, llm, executor = make_agent(settings, store)
    result = await agent.handle(message(sent_ts=NOW_MS - 1))
    assert result == {"status": "skipped", "reason": "historical_or_stale"}
    assert llm.calls == executor.execute_calls == []
    assert store.recent_agent_decisions("demo") == []


@pytest.mark.asyncio
async def test_message_stales_after_agent_start(settings, store, monkeypatch):
    agent, llm, executor = make_agent(settings, store)
    monkeypatch.setattr("ict_signal.autotrade.time.time", lambda: (NOW_MS + STALE_MESSAGE_WINDOW_MS + 100) / 1000)
    result = await agent.handle(message())
    assert result == {"status": "skipped", "reason": "historical_or_stale"}
    assert llm.calls == executor.execute_calls == []


@pytest.mark.asyncio
async def test_same_channel_prior_history_reply_and_active_trade_context(settings, store):
    store.insert_tg_message(message(10, text="original ETH long", sent_ts=NOW_MS - 100))
    store.insert_tg_message(message(11, text="SL1590", sent_ts=NOW_MS - 90))
    store.insert_tg_message(message(21, text="future channel message"))
    store.insert_tg_message(message(9, chat_id=CHAT_ID - 1, text="other channel signal"))
    store.save_managed_trade("demo", {
        "fingerprint": f"tg:{CHAT_ID}:10", "chat_id": CHAT_ID, "message_id": 10,
        "contract": "ETH_USDT", "direction": "long", "status": "open",
    })
    store.save_managed_trade("real", {
        "fingerprint": "real-trade", "chat_id": CHAT_ID, "message_id": 10,
        "contract": "BTC_USDT", "direction": "short", "status": "open",
    })
    agent, llm, executor = make_agent(settings, store)
    current = message(reply_to_message_id=10, text="Reduce ETH80%, BE remainder")
    store.insert_tg_message(current)
    result = await agent.handle(current)
    assert result["status"] == "success"
    text, context = llm.calls[0]
    assert text == current["text"]
    assert [row["message_id"] for row in context["history"]] == [10, 11]
    assert all(row["chat_id"] == CHAT_ID for row in context["history"])
    assert context["reply"]["message_id"] == 10
    assert context["reply_to_message_id"] == 10
    assert context["managed_trades"][0]["fingerprint"] == f"tg:{CHAT_ID}:10"
    assert len(context["managed_trades"]) == 1
    assert context["live_positions"] == [{"contract": "ETH_USDT", "size": 10}]
    assert executor.context_calls == [CHAT_ID]
    assert executor.reconcile_calls == 1
    assert executor.execute_calls[0][0] == f"tg:{CHAT_ID}:20"


@pytest.mark.asyncio
async def test_duplicate_survives_sqlite_reopen_and_agent_restart(settings, tmp_path):
    path = tmp_path / "restart.sqlite"
    first_store = SignalStore(path)
    try:
        first, first_llm, first_executor = make_agent(settings, first_store)
        assert (await first.handle(message()))["status"] == "success"
        assert len(first_llm.calls) == len(first_executor.execute_calls) == 1
    finally:
        first_store.close()
    restarted_store = SignalStore(path)
    try:
        restarted, llm, executor = make_agent(settings, restarted_store)
        assert await restarted.handle(message()) == {"status": "duplicate"}
        assert llm.calls == executor.execute_calls == []
        assert executor.reconcile_calls == 0
        assert decision(restarted_store)["status"] == "success"
    finally:
        restarted_store.close()


@pytest.mark.asyncio
async def test_inflight_claim_is_not_replayed_after_crash(settings, store):
    assert store.claim_agent_message("demo", CHAT_ID, 20)
    agent, llm, executor = make_agent(settings, store)
    assert await agent.handle(message()) == {"status": "duplicate"}
    assert llm.calls == executor.execute_calls == []
    assert decision(store)["status"] == "processing"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"confidence": 0.89}, {"requires_review": True, "reason": "Ambiguous reference"},
])
async def test_low_confidence_or_review_never_reaches_executor(settings, store, changes):
    intent = replace(TradeIntent(True, "open", "ETH_USDT", "long", confidence=0.95), **changes)
    agent, llm, executor = make_agent(settings, store, intent=intent)
    result = await agent.handle(message())
    assert result["status"] == "review"
    assert len(llm.calls) == 1
    assert executor.execute_calls == []
    assert decision(store)["status"] == "review"
    assert agent.status()["traded"] == 0
    assert agent.status()["last_error"]


@pytest.mark.asyncio
async def test_history_supplies_context_not_automatic_execution(settings, store):
    store.insert_tg_message(message(10, text="BUY ETH now", sent_ts=NOW_MS - 1000))
    intent = TradeIntent(False, "ignore", "", confidence=0.95)
    agent, llm, executor = make_agent(settings, store, intent=intent)
    assert await agent.handle(message(text="Good evening")) == {"status": "ignored"}
    assert llm.calls[0][0] == "Good evening"
    assert llm.calls[0][1]["history"][0]["text"] == "BUY ETH now"
    assert executor.execute_calls == []
    assert decision(store)["message_id"] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides,reason", [
    ({"chat_id": CHAT_ID - 1}, "other_channel"),
    ({"edited_ts": NOW_MS}, "edited"),
    ({"text": ""}, "invalid_message"),
    ({"chat_id": str(CHAT_ID)}, "invalid_message"),
    ({"chat_id": True}, "invalid_message"),
    ({"message_id": True}, "invalid_message"),
    ({"sent_ts": NOW_MS + 60_001}, "historical_or_stale"),
])
async def test_only_current_numeric_channel_messages_are_automatic(settings, store, overrides, reason):
    agent, llm, executor = make_agent(settings, store)
    assert await agent.handle(message(**overrides)) == {"status": "skipped", "reason": reason}
    assert llm.calls == executor.execute_calls == []
    assert store.recent_agent_decisions("demo") == []


@pytest.mark.asyncio
async def test_unknown_result_persists_and_cannot_be_retried(settings, store):
    result = {"status": "unknown", "error": "Submission timed out; reconcile first"}
    agent, llm, executor = make_agent(settings, store, result=result)
    assert await agent.handle(message()) == result
    row = decision(store)
    assert row["status"] == "unknown"
    assert json.loads(row["result"]) == result
    assert json.loads(row["intent"])["action"] == "open"
    assert agent.status()["last_error"] == result["error"]
    assert agent.status()["traded"] == 0
    restarted, new_llm, new_executor = make_agent(settings, store)
    assert await restarted.handle(message()) == {"status": "duplicate"}
    assert new_llm.calls == new_executor.execute_calls == []
    log = store.recent_trade_log(1)[0]
    assert log["status"] == "unknown"
    assert log["action"] == "agent_decision"


@pytest.mark.asyncio
async def test_llm_error_is_persisted_and_visible(settings, store):
    agent, llm, executor = make_agent(settings, store)
    llm.error = LLMError("Invalid structured model output")
    result = await agent.handle(message())
    assert result == {"status": "error", "error": "Invalid structured model output"}
    assert executor.execute_calls == []
    assert json.loads(decision(store)["intent"]) is None
    assert agent.status()["last_error"] == result["error"]


@pytest.mark.asyncio
async def test_unexpected_execution_error_does_not_echo_details(settings, store):
    agent, llm, executor = make_agent(settings, store, error=RuntimeError("sensitive request details"))
    result = await agent.handle(message())
    assert result == {"status": "error", "error": "RuntimeError"}
    assert decision(store)["status"] == "error"
    assert "sensitive" not in json.loads(decision(store)["result"])["error"]


@pytest.mark.asyncio
async def test_monitor_error_surfaces_and_stop_joins_task(settings, store):
    agent, llm, executor = make_agent(settings, store)
    executor.reconcile_error = RuntimeError("private detail")
    await agent.start()
    try:
        await asyncio.wait_for(executor.monitor_called.wait(), timeout=1)
        assert agent.status()["last_error"] == "Trade monitor: RuntimeError"
        assert llm.calls == executor.execute_calls == []
    finally:
        await agent.stop()
    assert agent._monitor_task is None


@pytest.mark.asyncio
async def test_skill_metadata_and_full_original_message_remain_in_history(settings, store):
    agent, llm, executor = make_agent(settings, store)
    llm.last_usage = {'skill_version': 'abc123', 'prompt_tokens': 120, 'cached_tokens': 80}
    original = message(text='ETH long ' + '原文完整保留' * 200)
    store.insert_tg_message(original)
    await agent.handle(original)
    assert store.tg_message(CHAT_ID, original['message_id'])['text'] == original['text']
    assert json.loads(decision(store)['llm_metadata']) == llm.last_usage
    assert agent.status()['llm_usage']['prompt_tokens'] == 120


@pytest.mark.asyncio
async def test_old_reply_resolved_without_sending_all_intervening_history(settings, store):
    store.insert_tg_message(message(1, text='old ETH signal', sent_ts=NOW_MS - 1000))
    for index in range(2, 30):
        store.insert_tg_message(message(index, text='intervening notification'))
    agent, llm, executor = make_agent(settings, store)
    await agent.handle(message(40, reply_to_message_id=1, text='平仓原单'))
    context = llm.calls[0][1]
    assert context['reply']['message_id'] == 1
    assert context['reply']['text'] == 'old ETH signal'
    assert len(context['history']) == 20
    assert all(row['message_id'] != 1 for row in context['history'])
