import asyncio
import copy
import json

import pytest

from ict_signal.agent_skill import compact_context
from ict_signal.llm import LLMClient
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradingError
from test_reply_tracking import executor, followup


@pytest.fixture
def store(tmp_path):
    with SignalStore(tmp_path / "stages.db") as value:
        yield value


def trade(store, direction="short", size=100):
    value, client, state = executor(store, active=True, direction=direction)
    client.size = size if direction == "long" else -size
    client.orders["entry"].update(size=client.size, left=0, status="finished")
    state.update(filled_size=size, entry_filled_size=size, requested_size=size,
                 initial_position_size=size, take_profits=[110, 120] if direction == "long" else [90, 80])
    value._save(state)
    return value, client, state


def assert_unlocked(state):
    assert state["pending_action"] is None
    assert state["pending_reduce_size"] == 0
    assert state["pending_order_id"] is None
    assert state["pending_reduce_stage"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("first_action", ["early_reduce", "partial_and_breakeven", "take_profit_step"])
async def test_two_rounds_use_initial_80_then_remainder_50_with_correct_stops(store, direction, first_action):
    value, client, state = trade(store, direction)
    sign = 1 if direction == "long" else -1
    result = await value.execute("tg:-200:2", followup(first_action, tp_level_reached=1, close_ratio=0.1))
    assert result["status"] == "success"
    saved = store.managed_trades("demo")[0]
    assert client.reductions == [-sign * 80]
    assert saved["initial_position_size"] == 100
    assert saved["first_reduce_done"] is True
    assert saved["second_reduce_done"] is False
    assert saved["stop_price"] == 100
    assert abs(client.size) == 20
    assert_unlocked(saved)
    assert (await value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=1)))["status"] == "ignored"
    assert (await value.execute("tg:-200:4", followup("early_reduce")))["status"] == "ignored"
    result = await value.execute("tg:-200:5", followup("take_profit_step", tp_level_reached=2))
    assert result["status"] == "success"
    saved = store.managed_trades("demo")[0]
    assert client.reductions == [-sign * 80, -sign * 10]
    assert abs(client.size) == 10
    assert saved["first_reduce_done"] is True
    assert saved["second_reduce_done"] is True
    assert saved["stop_price"] == (110 if direction == "long" else 90)
    assert_unlocked(saved)
    for level in (1, 2, 2, 3):
        await value.execute(f"tg:-200:{10 + level}", followup("take_profit_step", tp_level_reached=level))
    assert len(client.reductions) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["long", "short"])
async def test_price_triggers_share_flags_with_channel_events_and_restart(store, direction):
    value, client, state = trade(store, direction)
    await value.execute("tg:-200:2", followup("early_reduce"))
    client.price = 110 if direction == "long" else 90
    restarted = ManagedTradeExecutor(value.settings, store, client)
    await restarted.reconcile()
    assert len(client.reductions) == 1
    client.price = 120 if direction == "long" else 80
    await restarted.reconcile()
    await restarted.reconcile()
    saved = store.managed_trades("demo")[0]
    assert abs(client.size) == 10
    assert saved["second_reduce_done"] is True
    assert len(client.reductions) == 2
    assert_unlocked(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["long", "short"])
async def test_price_can_jump_directly_to_tp2_and_complete_both_stages(store, direction):
    value, client, state = trade(store, direction)
    client.price = 121 if direction == "long" else 79
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert abs(client.size) == 10
    assert saved["first_reduce_done"] is True
    assert saved["second_reduce_done"] is True
    assert len(client.reductions) == 2
    assert_unlocked(saved)


@pytest.mark.asyncio
async def test_concurrent_early_and_tp1_events_cannot_duplicate_first_round(store):
    value, client, state = trade(store)
    results = await asyncio.gather(
        value.execute("tg:-200:2", followup("early_reduce")),
        value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=1)),
        value.reconcile(),
    )
    assert results[0]["status"] == "success"
    assert client.reductions == [80]
    assert abs(client.size) == 20


@pytest.mark.asyncio
async def test_legacy_tp1_is_cancelled_and_verified_before_first_market_reduction(store):
    value, client, state = trade(store)
    legacy = await client.place_price_order(state["contract"], 80, 90, 2)
    state.update(tp1_order_id=legacy["id"], tp1_size=80)
    value._save(state)
    place = client.place_order

    async def checked(*args, **kwargs):
        assert client.stops[legacy["id"]]["status"] == "cancelled"
        return await place(*args, **kwargs)

    client.place_order = checked
    await value.execute("tg:-200:2", followup("early_reduce"))
    assert client.reductions == [80]
    assert store.managed_trades("demo")[0]["tp1_order_id"] is None


@pytest.mark.asyncio
async def test_legacy_tp1_trigger_racing_cancellation_counts_fill_without_double_exit(store):
    value, client, state = trade(store)
    legacy = await client.place_price_order(state["contract"], 80, 90, 2)
    state.update(tp1_order_id=legacy["id"], tp1_size=80)
    value._save(state)

    async def trigger_race(order_id, **_kwargs):
        client.stops[order_id].update(status="finished", finish_as="succeeded", trade_id="legacy-fill")
        client.orders["legacy-fill"] = {"id": "legacy-fill", "size": 80, "left": 0, "status": "finished"}
        client.size = -20
        return copy.deepcopy(client.stops[order_id])

    # Only the legacy cancellation triggers a fill, ordinary stop cancellation remains normal.
    cancel = client.cancel_price_order

    async def route(order_id, **kwargs):
        return await trigger_race(order_id, **kwargs) if order_id == legacy["id"] else await cancel(order_id, **kwargs)

    client.cancel_price_order = route
    await value.execute("tg:-200:2", followup("early_reduce"))
    saved = store.managed_trades("demo")[0]
    assert client.size == -20
    assert client.reductions == []
    assert saved["first_reduce_done"] is True
    assert saved["stop_price"] == 100
    assert_unlocked(saved)


@pytest.mark.asyncio
async def test_partial_first_round_retries_only_unfilled_quantity(store):
    value, client, state = trade(store)
    original = client.place_order
    once = True

    async def partial(contract, size, **kwargs):
        nonlocal once
        if once:
            once = False
            client.reductions.append(size)
            client.size += 30
            row = {"id": "partial", "size": size, "left": 50, "status": "finished"}
            client.orders["partial"] = row
            return copy.deepcopy(row)
        return await original(contract, size, **kwargs)

    client.place_order = partial
    await value.execute("tg:-200:2", followup("early_reduce"))
    saved = store.managed_trades("demo")[0]
    assert saved["first_reduce_done"] is False
    assert saved["first_reduce_filled"] == 30
    assert saved["stop_price"] == 100
    assert_unlocked(saved)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert client.reductions == [80, 50]
    assert client.size == -20
    assert saved["first_reduce_done"] is True
    assert_unlocked(saved)


@pytest.mark.asyncio
async def test_tp2_arriving_during_pending_first_round_runs_after_it_resolves(store):
    value, client, state = trade(store)
    original = client.place_order
    once = True

    async def delayed(contract, size, **kwargs):
        nonlocal once
        if once:
            once = False
            client.reductions.append(size)
            client.orders["delayed"] = {"id": "delayed", "size": size, "left": 80, "status": "open"}
            return copy.deepcopy(client.orders["delayed"])
        return await original(contract, size, **kwargs)

    client.place_order = delayed
    assert (await value.execute("tg:-200:2", followup("early_reduce")))["status"] == "pending"
    assert (await value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=2)))["status"] == "pending"
    saved = store.managed_trades("demo")[0]
    assert saved["first_reduce_done"] is False and saved["second_reduce_done"] is False
    client.size = -20
    client.orders["delayed"].update(left=0, status="finished")
    await value.reconcile()
    assert_unlocked(store.managed_trades("demo")[0])
    await value.reconcile()
    assert client.reductions == [80, 10]
    assert store.managed_trades("demo")[0]["second_reduce_done"] is True


@pytest.mark.asyncio
async def test_stop_failure_clears_action_lock_and_never_repeats_completed_round(store):
    value, client, state = trade(store)
    await value._protect_actual(state)
    client.stop_failure = TradingError("Stop rejected")
    await value.execute("tg:-200:2", followup("early_reduce"))
    saved = store.managed_trades("demo")[0]
    assert saved["first_reduce_done"] is True
    assert saved["profit_protection_stage"] == 1
    assert_unlocked(saved)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert saved["profit_protection_stage"] is None
    assert saved["stop_price"] == 100
    assert client.reductions == [80]


@pytest.mark.asyncio
async def test_unknown_first_round_write_is_not_replayed_after_restart(store):
    value, client, state = trade(store)
    original = client.place_order

    async def lost(*args, **kwargs):
        await original(*args, **kwargs)
        raise TradingError("Reply lost", unknown=True)

    client.place_order = lost
    assert (await value.execute("tg:-200:2", followup("early_reduce")))["status"] == "unknown"
    restarted = ManagedTradeExecutor(value.settings, store, client)
    await restarted.reconcile()
    await restarted.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=1))
    assert client.reductions == [80]
    assert store.managed_trades("demo")[0]["first_reduce_done"] is False


@pytest.mark.asyncio
async def test_stale_action_without_order_id_is_cleared_using_live_orders(store):
    value, client, state = trade(store)
    state.update(pending_action="reduce", pending_reduce_size=55, pending_order_id=None)
    value._save(state)
    await value.execute("tg:-200:2", followup("move_stop", sl=105))
    assert_unlocked(store.managed_trades("demo")[0])
    assert client.reductions == []


@pytest.mark.asyncio
async def test_stale_legacy_fill_already_applied_does_not_subtract_twice(store):
    value, client, state = trade(store, size=20)
    state.update(first_reduce_done=True, pending_action="reduce", pending_reduce_size=80,
                 pending_order_id="old", filled_size=20)
    client.orders["old"] = {"id": "old", "size": 80, "left": 0, "status": "finished"}
    value._save(state)
    assert (await value.execute("tg:-200:2", followup("move_stop", sl=100)))["status"] == "success"
    assert store.managed_trades("demo")[0]["filled_size"] == 20
    assert_unlocked(store.managed_trades("demo")[0])


def test_flags_are_persisted_and_migrate_legacy_tp1_without_repeating(tmp_path):
    path = tmp_path / "migration.db"
    with SignalStore(path) as store:
        value, _, state = trade(store)
        assert state["first_reduce_done"] is False and state["second_reduce_done"] is False
        state.pop("first_reduce_done")
        state.pop("second_reduce_done")
        state["tp1_filled"] = True
        store.connection.execute("UPDATE managed_trades SET state=?", (json.dumps(state),))
        store.connection.commit()
    with SignalStore(path) as store:
        saved = store.managed_trades("demo")[0]
        assert saved["first_reduce_done"] is True
        assert saved["second_reduce_done"] is False
        raw = json.loads(store.connection.execute("SELECT state FROM managed_trades").fetchone()[0])
        assert type(raw["first_reduce_done"]) is bool
        assert type(raw["second_reduce_done"]) is bool
        assert compact_context({"managed_trades": [saved]})["managed_trades"][0]["first_reduce_done"] is True


def test_llm_accepts_early_reduce_and_uses_fixed_local_stage_policy():
    model = LLMClient.__new__(LLMClient)
    result = model._to_intent({"is_trading": True, "action": "EARLY_REDUCE", "contract": "ETH",
                              "confidence": 1, "close_ratio": 0.5, "target_fingerprint": "tg:-200:1"},
                             "提前减仓推保护", {"managed_trades": [{"fingerprint": "tg:-200:1", "message_id": 1}]})
    assert result.action == "early_reduce"
    assert result.close_ratio == 0.8
    assert result.reduce_pct == 80


@pytest.mark.asyncio
async def test_old_filled_tp1_reference_is_detached_without_reapplying_fill(store):
    value, client, state = trade(store, size=20)
    legacy = await client.place_price_order(state["contract"], 80, 90, 2)
    client.stops[legacy["id"]].update(status="finished", finish_as="succeeded", trade_id="known-fill")
    state.update(first_reduce_done=True, tp1_filled=True, tp1_order_id=legacy["id"], tp1_trade_id="known-fill",
                 initial_position_size=100, entry_filled_size=100)
    value._save(state)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert saved["tp1_order_id"] is None
    assert saved["filled_size"] == 20
    assert client.reductions == []


@pytest.mark.asyncio
async def test_missing_entry_average_after_full_fill_releases_lock_before_protection_review(store):
    value, client, state = trade(store)
    original = client.place_order

    async def lose_entry(*args, **kwargs):
        result = await original(*args, **kwargs)
        client.entry = None
        return result

    client.place_order = lose_entry
    result = await value.execute("tg:-200:2", followup("early_reduce"))
    assert result["status"] == "review"
    saved = store.managed_trades("demo")[0]
    assert saved["first_reduce_done"] is True
    assert_unlocked(saved)
    client.entry = 100
    await value.reconcile()
    assert client.reductions == [80]
    assert store.managed_trades("demo")[0]["profit_protection_stage"] is None


@pytest.mark.asyncio
async def test_stage_two_partial_fill_keeps_original_half_target_until_completed(store):
    value, client, state = trade(store)
    await value.execute("tg:-200:2", followup("early_reduce"))
    original = client.place_order
    once = True

    async def partial(contract, size, **kwargs):
        nonlocal once
        if once:
            once = False
            client.reductions.append(size)
            client.size += 4
            row = {"id": "partial-second", "size": size, "left": 6, "status": "finished"}
            client.orders[row["id"]] = row
            return copy.deepcopy(row)
        return await original(contract, size, **kwargs)

    client.place_order = partial
    await value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=2))
    saved = store.managed_trades("demo")[0]
    assert saved["second_reduce_done"] is False
    assert saved["second_reduce_filled"] == 4
    assert saved["stop_price"] == 90
    assert_unlocked(saved)
    await value.reconcile()
    saved = store.managed_trades("demo")[0]
    assert saved["second_reduce_done"] is True
    assert client.reductions == [80, 10, 6]
    assert client.size == -10


@pytest.mark.asyncio
async def test_timeout_cancel_fill_race_updates_stage_without_resending_80_percent(store):
    value, client, state = trade(store)
    original = client.place_order

    async def delayed(contract, size, **kwargs):
        client.reductions.append(size)
        client.orders["timeout-stage"] = {"id": "timeout-stage", "size": size, "left": 80, "status": "open"}
        return copy.deepcopy(client.orders["timeout-stage"])

    client.place_order = delayed
    await value.execute("tg:-200:2", followup("early_reduce"))
    state = store.managed_trades("demo")[0]
    state["pending_submitted_at"] = 1
    value._save(state)

    def fill_during_cancel(exchange, order_id):
        exchange.orders[order_id]["left"] = 0
        exchange.size = -20

    client.on_cancel = fill_during_cancel
    client.place_order = original
    result = await value.execute("tg:-200:3", followup("take_profit_step", tp_level_reached=1))
    assert result["status"] == "ignored"
    saved = store.managed_trades("demo")[0]
    assert saved["first_reduce_done"] is True
    assert saved["filled_size"] == 20
    assert client.reductions == [80]
    assert_unlocked(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["submission", "old_cancel"])
async def test_unknown_stage_protection_does_not_duplicate_stops_or_reductions(store, failure):
    value, client, state = trade(store)
    await value._protect_actual(state)
    if failure == "submission":
        client.stop_failure = TradingError("Stop reply lost", unknown=True)
    else:
        async def unknown_cancel(*_args, **_kwargs):
            raise TradingError("Stop cancel reply lost", unknown=True)

        client.cancel_price_order = unknown_cancel
    await value.execute("tg:-200:2", followup("early_reduce"))
    attempts = client.stop_attempts
    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "unknown"
    assert saved["first_reduce_done"] is True
    assert_unlocked(saved)
    await value.reconcile()
    await value.reconcile()
    assert client.stop_attempts == attempts
    assert client.reductions == [80]


@pytest.mark.asyncio
async def test_residual_reduce_size_alone_does_not_lock_stop_adjustment(store):
    value, client, state = trade(store)
    state.update(pending_reduce_size=55, pending_action=None, pending_order_id=None)
    value._save(state)
    result = await value.execute("tg:-200:2", followup("move_stop", sl=105))
    assert result["status"] == "success"
    assert_unlocked(store.managed_trades("demo")[0])
