import asyncio
import copy
import json
import time

import httpx
import pytest

from ict_signal.agent_skill import compact_context
from ict_signal.autotrade import MessageTrader
from ict_signal.config import Settings
from ict_signal.llm import LLMClient, LLMError
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trade_records import extract_signal_preview, parse_entry_range, trade_record_view
from ict_signal.trading import TradeIntent, TradingError


@pytest.fixture
def store(tmp_path):
    with SignalStore(tmp_path / "signals.db") as value:
        yield value


class Exchange:
    def __init__(self):
        self.size = 0
        self.entry = 100
        self.price = 100
        self.orders = {"entry": {"id": "entry", "size": -10, "left": 10, "status": "open"}}
        self.stops = {}
        self.reductions = []
        self.cancelled = []
        self.on_cancel = None
        self.stop_failure = None
        self.stop_attempts = 0

    async def get_account(self):
        return {"mode": "single"}

    async def get_position(self, contract):
        return {"contract": contract, "size": self.size, "entry_price": self.entry, "mark_price": self.price}

    async def get_ticker(self, contract):
        return {"last": self.price}

    async def get_order(self, order_id, contract=None):
        if order_id not in self.orders:
            raise TradingError("Order not found", label="ORDER_NOT_FOUND")
        return copy.deepcopy(self.orders[order_id])

    async def get_orders(self, status="open", contract=None):
        return [copy.deepcopy(row) for row in self.orders.values() if row["status"] == status]

    async def cancel_order(self, order_id, contract=None):
        self.cancelled.append(order_id)
        if self.on_cancel:
            self.on_cancel(self, order_id)
        self.orders[order_id]["status"] = "cancelled"
        return copy.deepcopy(self.orders[order_id])

    async def place_price_order(self, contract, size, trigger_price, rule, close=False, reduce_only=True):
        self.stop_attempts += 1
        if self.stop_failure:
            error, self.stop_failure = self.stop_failure, None
            raise error
        order_id = f"protection-{len(self.stops) + 1}"
        row = {"id": order_id, "contract": contract, "size": size, "status": "open", "finish_as": "open",
               "trigger": {"price": trigger_price, "rule": rule}, "close": close, "reduce_only": reduce_only}
        self.stops[order_id] = row
        return copy.deepcopy(row)

    async def get_price_order(self, order_id, contract=None):
        if order_id not in self.stops:
            raise TradingError("Missing order", label="ORDER_NOT_FOUND")
        return copy.deepcopy(self.stops[order_id])

    async def cancel_price_order(self, order_id, contract=None):
        self.stops[order_id].update(status="cancelled", finish_as="cancelled")
        return copy.deepcopy(self.stops[order_id])

    async def place_order(self, contract, size, **kwargs):
        if not kwargs.get("reduce_only"):
            order_id = f"entry-{len(self.orders)}"
            self.orders[order_id] = {"id": order_id, "size": size, "left": abs(size), "status": "open"}
            return copy.deepcopy(self.orders[order_id])
        assert kwargs["reduce_only"] is True
        self.reductions.append(size)
        self.size += size
        order_id = f"reduction-{len(self.reductions)}"
        self.orders[order_id] = {"id": order_id, "size": size, "left": 0, "status": "finished"}
        return copy.deepcopy(self.orders[order_id])

    async def set_leverage(self, contract, leverage):
        return {"leverage": leverage}

    async def close_position(self, contract):
        return await self.place_order(contract, -self.size, reduce_only=True)


def executor(store, *, active=False, direction="short", tp=True):
    client = Exchange()
    settings = Settings(tg_listen_chat="-200", trading_enabled=True, auto_trade_enabled=True)
    value = ManagedTradeExecutor(settings, store, client)
    intent = TradeIntent(True, "open", "ETH_USDT", direction, price=100,
                         sl=110 if direction == "short" else 90, confidence=1)
    state = value._state_for("tg:-200:1", intent)
    state.update(entry_order_id="entry", requested_size=10, price=100,
                 tp1_price=(90 if direction == "short" else 110) if tp else None)
    client.orders["entry"]["size"] = -10 if direction == "short" else 10
    if active:
        client.size = -10 if direction == "short" else 10
        client.orders["entry"].update(left=0, status="finished")
        state.update(status="open", state="open", filled_size=10, entry_filled_size=10, entry_price=100)
    value._save(state)
    return value, client, state


def followup(action="partial_and_breakeven", **kwargs):
    return TradeIntent(True, action, "ETH_USDT", confidence=1, target_fingerprint="tg:-200:1",
                       target_message_id=1, **kwargs)


@pytest.mark.parametrize("text,expected", [
    ("入场位：1500±3", (1497, 1503)),
    ("入场位: 1500 ± 3", (1497, 1503)),
    ("入场位：760-770", (760, 770)),
    ("入场位：770 ~ 760", (760, 770)),
    ("入場位：760～770", (760, 770)),
    ("入场位：0.123456 ± 0.000003", (0.123453, 0.123459)),
    ("入场位：1500-3", (3, 1500)),
    ("入场位：1500", (1500, 1500)),
    ("行情复盘，没有入场位", (None, None)),
])
def test_entry_range(text, expected):
    assert parse_entry_range(text) == expected


def test_preview_accepts_space_after_hash_and_preserves_pm_range():
    result = extract_signal_preview("# ETH 空\n入场位：1500 ± 3\n止损位：1520\n目标位：1480 1440")
    assert (result["contract"], result["direction"]) == ("ETH_USDT", "short")
    assert (result["entry_min"], result["entry_max"], result["price"]) == (1497, 1503, 1500)


def test_llm_template_range_overrides_incorrect_model_arithmetic():
    client = LLMClient.__new__(LLMClient)
    result = client._to_intent({"is_trading": True, "action": "open", "contract": "ETH", "direction": "short",
                               "confidence": 1, "entry_min": 1500, "entry_max": 1500, "sl": 1520},
                              "# ETH 空\n入场位：1500 ± 3")
    assert (result.entry_min, result.entry_max, result.price) == (1497, 1503, 1500)


def test_llm_partial_defaults_and_reply_cannot_reopen():
    client = LLMClient.__new__(LLMClient)
    context = {"reply_to_message_id": 1, "managed_trades": [{"fingerprint": "tg:-200:1", "message_id": 1}]}
    result = client._to_intent({"is_trading": True, "action": "PARTIAL_AND_BREAKEVEN", "contract": "ETH",
                               "confidence": 1, "target_fingerprint": "tg:-200:1", "tp_level_reached": 1},
                              "逼近tp1，可考虑适当减仓，并将止损推至开仓价附近", context)
    assert (result.action, result.reduce_pct, result.move_sl_to_entry) == ("early_reduce", 80, True)
    result = client._to_intent({"is_trading": True, "action": "open", "contract": "ETH", "direction": "short",
                               "confidence": 1}, "引用原信号", context)
    assert result.requires_review


def test_original_context_is_not_truncated_to_history_limit():
    text = "x" * 2000
    context = compact_context({"reply": {"message_id": 2, "text": text},
                               "original_signal": {"message_id": 1, "text": text},
                               "reply_context_complete": True})
    assert context["reply"]["text"] == text
    assert context["original_signal"]["text"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize("direction,price", [("short", 89), ("long", 111)])
async def test_pending_entry_missed_at_tp1(store, direction, price):
    value, client, state = executor(store, direction=direction)
    client.price = price
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert (saved["status"], saved["lifecycle"], saved["filled_size"]) == ("missed", "MISSED", 0)
    assert client.cancelled == ["entry"]
    assert (await value.execute("tg:-200:2", followup()))["status"] == "ignored"
    assert not client.reductions


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["partial_and_breakeven", "take_profit_step"])
async def test_progress_reply_cancels_unfilled_entry(store, action):
    value, client, state = executor(store)
    result = await value.execute("tg:-200:2", followup(action, tp_level_reached=2))
    assert result["status"] == "missed"
    assert not client.reductions
    assert store.managed_trades("demo")[0]["last_processed_reply_id"] is None


@pytest.mark.asyncio
async def test_fill_during_missed_cancellation_is_protected(store):
    value, client, state = executor(store)
    client.price = 89

    def fill(exchange, order_id):
        exchange.orders[order_id]["left"] = 5
        exchange.size = -5

    client.on_cancel = fill
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert (saved["status"], saved["lifecycle"], saved["filled_size"]) == ("open", "ACTIVE_POSITION", 1)
    assert saved["initial_position_size"] == 5
    assert client.reductions == [4]
    assert client.stops[saved["stop_order_id"]]["reduce_only"] is True


@pytest.mark.asyncio
async def test_partial_fill_gets_stop_immediately(store):
    value, client, state = executor(store)
    client.size = -5
    client.orders["entry"]["left"] = 5
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["filled_size"] == 5
    assert saved["stop_order_id"]
    assert saved["lifecycle"] == "ACTIVE_POSITION"


@pytest.mark.asyncio
async def test_range_partial_fill_gets_stop_before_all_legs_finish(store):
    value, client, state = executor(store)
    state["entry_orders"] = [{"order_id": "entry", "size": 10}]
    client.size = -5
    client.orders["entry"]["left"] = 5
    value._save(state)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["state"] == "range_partial_open"
    assert saved["stop_order_id"]
    assert saved["filled_size"] == 5


@pytest.mark.asyncio
async def test_missing_and_expired_stops_are_repaired_once(store):
    value, client, state = executor(store, active=True, tp=False)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    first_stop = saved["stop_order_id"]
    assert len(client.stops) == 1
    await value.reconcile()
    assert len(client.stops) == 1
    client.stops[first_stop].update(status="expired", finish_as="expired")
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert len(client.stops) == 2
    assert saved["stop_order_id"] != first_stop
    assert saved["status"] == "open"


@pytest.mark.asyncio
async def test_definite_stop_failure_retries_but_unknown_write_does_not(store):
    value, client, state = executor(store, active=True, tp=False)
    client.stop_failure = TradingError("Rejected")
    await value.reconcile()
    assert store.managed_trades("demo")[0]["protection_retryable"] is True
    await value.reconcile()
    assert store.managed_trades("demo")[0]["status"] == "open"
    saved = store.managed_trades("demo")[0]
    client.stops[saved["stop_order_id"]].update(status="expired", finish_as="expired")
    client.stop_failure = TradingError("Response lost", unknown=True)
    await value.reconcile()
    attempts = client.stop_attempts
    await value.reconcile()
    assert client.stop_attempts == attempts
    assert store.managed_trades("demo")[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_same_reply_cannot_halve_position_twice_after_restart(store):
    value, client, state = executor(store, active=True)
    await value.reconcile()
    result = await value.execute("tg:-200:2", followup())
    assert result["status"] == "success"
    saved = store.managed_trades("demo")[0]
    assert (saved["filled_size"], saved["breakeven_done"], saved["last_processed_reply_id"]) == (2, True, 2)
    assert saved["pending_action"] is None
    assert saved["pending_reduce_size"] == 0
    restarted = ManagedTradeExecutor(value.settings, store, client)
    assert (await restarted.execute("tg:-200:2", followup(close_ratio=0.8)))["status"] == "ignored"
    assert client.reductions == [8]


@pytest.mark.asyncio
async def test_tp1_notice_submits_first_round_market_reduction(store):
    value, client, state = executor(store, active=True)
    await value.reconcile()
    assert (await value.execute("tg:-200:2", followup("take_profit_step", tp_level_reached=1)))["status"] == "success"
    assert client.reductions == [8]
    assert store.managed_trades("demo")[0]["first_reduce_done"] is True


@pytest.mark.asyncio
async def test_automatic_tp_fill_marks_breakeven_without_reply_reduction(store):
    value, client, state = executor(store, active=True)
    await value._protect_actual(state)
    tp = await client.place_price_order(state["contract"], 8, 90, 2)
    tp_id = tp["id"]
    state.update(tp1_order_id=tp_id, tp1_size=8)
    value._save(state)
    client.stops[tp_id].update(finish_as="succeeded", status="finished", trade_id="tp-fill")
    client.orders["tp-fill"] = {"id": "tp-fill", "size": 8, "left": 0, "status": "finished"}
    client.size = -2
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["breakeven_done"] is True
    assert saved["filled_size"] == 2
    assert (await value.execute("tg:-200:2", followup()))["status"] == "ignored"
    assert not client.reductions


@pytest.mark.asyncio
async def test_pending_protection_parameters_can_be_updated_without_orders(store):
    value, client, state = executor(store)
    result = await value.execute("tg:-200:2", followup("update_params", sl=108, take_profits=(88, 80)))
    assert result["status"] == "success"
    saved = store.managed_trades("demo")[0]
    assert (saved["stop_price"], saved["tp1_price"]) == (108, 88)
    assert not client.stops and not client.reductions


@pytest.mark.asyncio
async def test_full_exit_closes_actual_position(store):
    value, client, state = executor(store, active=True, tp=False)
    result = await value.execute("tg:-200:2", followup("close_all"))
    assert result["status"] == "closed"
    assert store.managed_trades("demo")[0]["status"] == "closed"
    assert client.size == 0


@pytest.mark.asyncio
async def test_message_context_contains_original_position_and_latest_reply(store):
    value, client, state = executor(store, active=True, tp=False)
    now = int(time.time() * 1000)
    store.insert_tg_message({"chat_id": -200, "message_id": 1, "sent_ts": now - 10000, "text": "original entry"})
    store.insert_tg_message({"chat_id": -200, "message_id": 2, "sent_ts": now - 5000,
                             "text": "intermediate reply", "reply_to_message_id": 1})

    class Model:
        calls = []

        async def classify(self, text, *, context):
            self.calls.append((text, context))
            return TradeIntent(False, "ignore", "", confidence=1)

    model = Model()
    trader = MessageTrader(value.settings, store, model, value)
    trader._baseline_ms = now - 1000
    message = {"chat_id": -200, "message_id": 3, "sent_ts": now, "text": "当前不建议操作", "reply_to_message_id": 2}
    assert (await trader.handle(message))["status"] == "ignored"
    text, context = model.calls[0]
    assert text == message["text"]
    assert context["original_signal"]["message_id"] == 1
    assert context["managed_trades"][0]["live_position"]["size"] == -10
    assert context["reply"]["message_id"] == 2
    assert not client.reductions


@pytest.mark.asyncio
async def test_edited_reply_is_audited_and_reduction_is_idempotent(store):
    value, client, state = executor(store, active=True, tp=False)
    now = int(time.time() * 1000)
    store.insert_tg_message({"chat_id": -200, "message_id": 1, "sent_ts": now - 10000, "text": "original entry"})

    class Model:
        async def classify(self, text, *, context):
            return followup()

    trader = MessageTrader(value.settings, store, Model(), value)
    trader._baseline_ms = now - 1000
    message = {"chat_id": -200, "message_id": 2, "sent_ts": now, "text": "减仓并推保本", "reply_to_message_id": 1}
    assert (await trader.handle(message))["status"] == "success"
    edited = {**message, "edited_ts": now + 1, "text": "减仓并推保本（修订）"}
    assert (await trader.handle(edited))["status"] == "ignored"
    assert (await trader.handle(edited))["status"] == "duplicate"
    assert client.reductions == [8]
    assert len(store.automation.revisions("demo", -200, 2)) == 2


@pytest.mark.asyncio
async def test_finished_legacy_reduce_clears_stale_fields_before_tp2(store):
    value, client, state = executor(store, active=True, tp=False)
    client.size = -45
    client.orders["old-reduce"] = {"id": "old-reduce", "size": -55, "left": 0, "status": "finished"}
    state.update(status="pending", state="pending_reduce", filled_size=100,
                 pending_order_id="old-reduce", pending_action="reduce", pending_reduce_size=55,
                 pending_previous_size=100, tp1_filled=True, breakeven_done=True, first_reduce_done=True,
                 tp1_price=90,
                 last_processed_reply_id=2, stop_order_id=None, stop_price=100)
    client.size = -45
    value._save(state)

    result = await value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=2))

    saved = store.managed_trades("demo")[0]
    assert result["status"] == "success"
    assert saved["filled_size"] == 23
    assert saved["second_reduce_done"] is True
    assert saved["pending_action"] is None
    assert saved["pending_reduce_size"] == 0
    assert saved["pending_order_id"] is None
    assert saved["tp_level_reached"] == 2


@pytest.mark.asyncio
async def test_missing_reduce_order_clears_lock_if_position_never_changed(store):
    value, client, state = executor(store, active=True, tp=False)
    state.update(status="pending", state="pending_reduce", pending_order_id="missing",
                 pending_action="reduce", pending_reduce_size=55, pending_previous_size=10,
                 tp1_filled=True, breakeven_done=True, stop_order_id=None, stop_price=110)
    value._save(state)

    result = await value.execute("tg:-200:2", followup("move_stop", sl=105))

    saved = store.managed_trades("demo")[0]
    assert result["status"] == "success"
    assert client.size == -10
    assert saved["pending_action"] is None
    assert saved["pending_reduce_size"] == 0
    assert saved["stop_price"] == 105


@pytest.mark.asyncio
async def test_timeout_reduce_is_cancelled_and_latest_stop_command_runs(store):
    value, client, state = executor(store, active=True, tp=False)
    client.orders["slow-reduce"] = {"id": "slow-reduce", "size": -5, "left": 5, "status": "open"}
    state.update(status="pending", state="pending_reduce", pending_order_id="slow-reduce",
                 pending_action="reduce", pending_reduce_size=5, pending_previous_size=10,
                 pending_submitted_at=time.time() - 100, tp1_filled=True, breakeven_done=True,
                 stop_order_id=None, stop_price=110)
    value.settings = Settings(tg_listen_chat="-200", trading_enabled=True, auto_trade_enabled=True,
                              auto_trade_reduce_timeout_seconds=1)
    value._save(state)

    result = await value.execute("tg:-200:2", followup("move_stop", sl=105))

    saved = store.managed_trades("demo")[0]
    assert result["status"] == "success"
    assert client.cancelled == ["slow-reduce"]
    assert client.size == -10
    assert client.orders["slow-reduce"]["status"] == "cancelled"
    assert saved["pending_action"] is None
    assert saved["pending_reduce_size"] == 0
    assert saved["stop_price"] == 105


@pytest.mark.asyncio
async def test_partial_reduce_cancels_remainder_then_protects_confirmed_size(store):
    value, client, state = executor(store, active=True, tp=False)
    client.orders["partial-reduce"] = {"id": "partial-reduce", "size": -5, "left": 3, "status": "open"}
    client.size = -8
    state.update(status="pending", state="pending_reduce", pending_order_id="partial-reduce",
                 pending_action="reduce", pending_reduce_size=5, pending_previous_size=10,
                 pending_submitted_at=time.time(), pending_move_sl_to_entry=True,
                 tp1_filled=False, breakeven_done=False, stop_order_id=None, stop_price=110)
    value._save(state)

    result = await value.execute("tg:-200:2", followup("move_stop", sl=99))

    saved = store.managed_trades("demo")[0]
    assert result["status"] == "success"
    assert client.cancelled == ["partial-reduce"]
    assert saved["filled_size"] == 8
    assert saved["breakeven_done"] is True
    assert saved["tp1_filled"] is True
    assert saved["pending_action"] is None
    assert saved["pending_reduce_size"] == 0
    assert client.stops[saved["stop_order_id"]]["size"] == 8


@pytest.mark.asyncio
async def test_fresh_live_reduce_stays_pending_without_replaying_new_action(store):
    value, client, state = executor(store, active=True, tp=False)
    client.orders["live-reduce"] = {"id": "live-reduce", "size": -5, "left": 5, "status": "open"}
    state.update(status="pending", state="pending_reduce", pending_order_id="live-reduce",
                 pending_action="reduce", pending_reduce_size=5, pending_previous_size=10,
                 pending_submitted_at=time.time(), tp1_filled=True, breakeven_done=True)
    value.settings = Settings(tg_listen_chat="-200", trading_enabled=True, auto_trade_enabled=True,
                              auto_trade_reduce_timeout_seconds=60)
    value._save(state)

    result = await value.execute("tg:-200:2", followup("move_stop", sl=105))

    saved = store.managed_trades("demo")[0]
    assert result["status"] == "pending"
    assert not client.cancelled
    assert saved["pending_action"] == "reduce"
    assert saved["pending_reduce_size"] == 5
    assert saved["stop_price"] == 110


@pytest.mark.asyncio
async def test_missing_original_never_calls_llm_or_exchange_mutation(store):
    value, client, state = executor(store)

    class Model:
        async def classify(self, text, *, context):
            pytest.fail("Missing context must fail before classification")

    trader = MessageTrader(value.settings, store, Model(), value)
    message = {"chat_id": -200, "message_id": 2, "sent_ts": int(time.time() * 1000),
               "reply_to_message_id": 1, "text": "tp1了"}
    assert (await trader.handle(message))["status"] == "error"
    assert not client.reductions and not client.cancelled


def test_missed_record_is_unfilled_and_explains_cancellation():
    row = {"id": 1, "env": "demo", "chat_id": -200, "message_id": 1, "raw_text": "", "payload": {},
           "recognition_status": "identified", "execution_status": "pending"}
    state = {"status": "missed", "lifecycle": "MISSED", "entry_order_id": "entry", "missed_reason": "TP1 reached"}
    view = trade_record_view(row, None, state)
    assert (view["execution_status"], view["fill_status"], view["reason"]) == ("missed", "unfilled", "TP1 reached")


@pytest.mark.asyncio
async def test_llm_payload_contains_three_required_inputs():
    original = "# ETH 空\n入场位：1500±3\n止损位：1520\n目标位：1480 1440" + "x" * 1000
    latest = "ETH目前已在1480-1440区间震荡，当前不建议在该区间内部操作"
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            {"is_trading": False, "action": "IGNORE", "confidence": 1})}}]})

    client = LLMClient("https://example.test", "test-key", "test-model")
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        intent = await client.classify(latest, {"reply_to_message_id": 1, "reply_context_complete": True,
            "original_signal": {"message_id": 1, "text": original},
            "managed_trades": [{"fingerprint": "tg:-200:1", "message_id": 1,
                                "live_position": {"size": -10, "entry_price": 1500}}]})
        assert intent.action == "ignore"
        envelope = json.loads(seen[0]["messages"][1]["content"])
        assert envelope["message"] == latest
        assert envelope["context"]["original_signal"]["text"] == original
        assert envelope["context"]["managed_trades"][0]["live_position"]["size"] == -10
        assert "PARTIAL_AND_BREAKEVEN" in seen[0]["messages"][0]["content"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_llm_rejects_incomplete_reply_before_http_request():
    client = LLMClient("https://example.test", "test-key", "test-model")
    try:
        with pytest.raises(LLMError, match="Reply requires"):
            await client.classify("tp1了", {"reply_to_message_id": 1})
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_monitor_continues_while_model_is_waiting(store):
    started, release, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Model:
        async def classify(self, text, *, context):
            started.set()
            await release.wait()
            return TradeIntent(False, "ignore", "", confidence=1)

    class Executor:
        async def reconcile(self):
            if started.is_set():
                observed.set()

        async def context(self, chat_id):
            return {}

    settings = Settings(tg_listen_chat="-200", trading_enabled=True, auto_trade_enabled=True)
    trader = MessageTrader(settings, store, Model(), Executor())
    message = {"chat_id": -200, "message_id": 2, "sent_ts": int(time.time() * 1000), "text": "current message"}
    handler = asyncio.create_task(trader.handle(message))
    monitor = None
    try:
        await asyncio.wait_for(started.wait(), 1)
        monitor = asyncio.create_task(trader._monitor())
        await asyncio.wait_for(observed.wait(), 1)
        release.set()
        assert (await handler)["status"] == "ignored"
    finally:
        release.set()
        handler.cancel()
        if monitor:
            monitor.cancel()
        await asyncio.gather(handler, *([monitor] if monitor else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_partial_fill_remains_protected_when_cancel_response_is_lost(store):
    value, client, state = executor(store)
    client.orders["entry"]["left"] = 5
    client.size = -5

    async def uncertain_cancel(*args, **kwargs):
        raise TradingError("Response lost", unknown=True)

    client.cancel_order = uncertain_cancel
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "unknown"
    assert saved["stop_order_id"]
    assert saved["filled_size"] == 5


@pytest.mark.asyncio
async def test_stop_repair_resumes_pending_entry_after_definite_failure(store):
    value, client, state = executor(store)
    client.orders["entry"]["left"] = 5
    client.size = -5
    client.stop_failure = TradingError("Rejected")
    await value.reconcile()
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["state"] == "pending_entry"
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert client.cancelled == ["entry"]


@pytest.mark.asyncio
async def test_transient_exchange_read_does_not_disable_future_sync(store):
    value, client, state = executor(store)
    ticker = client.get_ticker

    async def unavailable(*args):
        raise TradingError("Read timeout", retryable=True)

    client.get_ticker = unavailable
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "pending"
    assert saved["sync_error"]
    client.get_ticker = ticker
    client.orders["entry"].update(left=0, status="finished")
    client.size = -10
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert "sync_error" not in saved
    assert saved["stop_order_id"]


@pytest.mark.asyncio
async def test_entry_parameter_replacement_cancels_old_order_before_new_entry(store):
    value, client, state = executor(store)
    result = await value.execute("tg:-200:2", followup("update_params", price=102, sl=112, tp=89))
    assert result["status"] == "pending"
    saved = store.managed_trades("demo")[0]
    assert saved["entry_order_id"] != "entry"
    assert saved["price"] == 102
    assert saved["tp1_price"] == 89
    assert saved["take_profits"] == [89]
    assert client.cancelled == ["entry"]
    assert (await value.execute("tg:-200:2", followup("update_params", price=103)))["status"] == "ignored"


@pytest.mark.asyncio
async def test_active_target_update_rejects_wrong_side_price(store):
    value, client, state = executor(store, active=True)
    result = await value.execute("tg:-200:2", followup("update_params", tp=120))
    assert result["status"] == "review"
    assert not client.stops and not client.reductions


@pytest.mark.asyncio
async def test_range_all_filled_zero_remainder_is_not_read_as_unfilled(store):
    value, client, state = executor(store)
    state["entry_orders"] = [{"order_id": "entry", "size": 10}]
    client.orders["entry"].update(left=0, status="finished")
    client.size = -10
    value._save(state)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["filled_size"] == 10
    assert saved["status"] == "open"
    assert saved["stop_order_id"]


@pytest.mark.asyncio
async def test_unknown_reduce_result_blocks_other_replies(store):
    value, client, state = executor(store, active=True, tp=False)
    place = client.place_order

    async def lost_response(*args, **kwargs):
        await place(*args, **kwargs)
        raise TradingError("Response lost", unknown=True)

    client.place_order = lost_response
    assert (await value.execute("tg:-200:2", followup()))["status"] == "unknown"
    assert (await value.execute("tg:-200:3", followup()))["status"] == "unknown"
    assert client.reductions == [8]
    assert store.managed_trades("demo")[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_reduce_response_without_order_id_is_unknown(store):
    value, client, state = executor(store, active=True, tp=False)

    async def malformed(*args, **kwargs):
        return {}

    client.place_order = malformed
    assert (await value.execute("tg:-200:2", followup()))["status"] == "unknown"
    assert store.managed_trades("demo")[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_stop_response_without_id_is_not_retried(store):
    value, client, state = executor(store, active=True, tp=False)
    place = client.place_price_order

    async def malformed(*args, **kwargs):
        await place(*args, **kwargs)
        return {}

    client.place_price_order = malformed
    await value.reconcile()
    await value.reconcile()
    assert len(client.stops) == 1
    assert store.managed_trades("demo")[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_stop_replacement_with_uncertain_old_cancellation_is_not_repeated(store):
    value, client, state = executor(store, active=True, tp=False)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    client.stops[saved["stop_order_id"]]["reduce_only"] = False
    client.stops[saved["stop_order_id"]]["close"] = False

    async def lost_cancel(*args, **kwargs):
        raise TradingError("Response lost", unknown=True)

    client.cancel_price_order = lost_cancel
    await value.reconcile()
    await value.reconcile()
    assert len(client.stops) == 2
    assert store.managed_trades("demo")[0]["status"] == "unknown"
