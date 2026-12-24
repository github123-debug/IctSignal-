import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ict_signal.autotrade import MessageTrader
from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.llm import LLMError
from ict_signal.storage import SignalStore
from ict_signal.trading import GateFuturesClient, TradeIntent


SIGNAL = "# ZEC 空单\n入场位：100\n止损位：110\n目标位：80/70"
HYPE = ("⭐️1224-01\n# HYPE   多📈\n📍入场位:  68.2-67.2\n❌ 止损位: 65\n"
        "🎯目标位: 72、77\n⚙️杠杆+仓位：50X+3%\n（短线盈利自行减仓或推保护）")


def post(mid, text, age=0, **kwargs):
    return dict(chat_id=10, message_id=mid, sent_ts=int((time.time()-age)*1000), text=text, **kwargs)


def trader_for(store, model=None):
    settings = Settings(trading_enabled=True, auto_trade_enabled=True, tg_listen_chat="10")
    executor = AsyncMock(spec=["context", "reconcile", "execute", "check_open_stops"])
    for name in ("context", "reconcile", "execute", "check_open_stops"):
        setattr(executor, name, AsyncMock())
    executor.context.return_value = {"managed_trades": [
        dict(fingerprint="tg:10:1", message_id=1, chat_id=10, status="open", contract="ZEC_USDT",
             source_text=SIGNAL, live_position={"size": -10}, direction="short")
    ]}
    executor.execute.return_value = {"status": "success"}
    return MessageTrader(settings, store, model, executor)


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [None, "频道公告", "⭐1223-01\n" + SIGNAL])
async def test_new_numbered_reply_uses_its_own_message_and_prices(tmp_path, parent):
    with SignalStore(tmp_path / "queue.db") as store:
        trader = trader_for(store, AsyncMock())
        if parent:
            store.insert_tg_message(post(2437, parent))
        message = post(2468, HYPE, reply_to_message_id=2437)
        assert (await trader.handle(message))["status"] == "success"
        fingerprint, intent = trader.executor.execute.await_args.args
        assert fingerprint == "tg:10:2468"
        assert (intent.action, intent.contract, intent.direction) == ("open", "HYPE_USDT", "long")
        assert (intent.entry_min, intent.entry_max, intent.price) == (67.2, 68.2, 67.7)
        assert (intent.sl, intent.take_profits, intent.leverage, intent.position_pct) == (65, (72, 77), 50, 3)
        assert intent.target_fingerprint is intent.reply_target_fingerprint is intent.target_message_id is None
        trader.llm.classify.assert_not_awaited()
        assert (await trader.handle(message))["status"] == "duplicate"
        trader.executor.execute.assert_awaited_once()
        record, = store.automation.records_page("demo", 1, 5)["items"]
        assert record["reply_to_message_id"] == 2437 and record["recognition_source"] == "rule"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same_parent", "same_ancestor", "same_trade", "edited", "invalid_reply"])
async def test_reply_card_cannot_replay_an_old_or_edited_signal(tmp_path, case):
    with SignalStore(tmp_path / "queue.db") as store:
        trader = trader_for(store)
        message = post(2468, HYPE, reply_to_message_id=2437)
        if case == "same_parent":
            store.insert_tg_message(post(2437, HYPE))
        elif case == "same_ancestor":
            store.insert_tg_message(post(2437, "更新", reply_to_message_id=2000))
            store.insert_tg_message(post(2000, HYPE))
        elif case == "same_trade":
            trader.executor.context.return_value["managed_trades"][0].update(signal_code="1224-01", status="missed")
        elif case == "edited":
            message["edited_ts"] = message["sent_ts"]
        else:
            message["reply_to_message_id"] = 2468
        assert (await trader.handle(message))["status"] == "review"
        trader.executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_cannot_turn_a_resolved_followup_into_an_opening(tmp_path):
    with SignalStore(tmp_path / "queue.db") as store:
        model = AsyncMock(spec=["classify"])
        model.last_usage = {}
        model.classify = AsyncMock(return_value=TradeIntent(
            True, "open", "ZEC_USDT", "short", price=100, sl=110, confidence=1, target_fingerprint="tg:10:1"))
        trader = trader_for(store, model)
        assert (await trader.handle(post(2, "保护位调整", reply_to_message_id=1)))["status"] == "review"
        model.classify.assert_awaited_once()
        trader.executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_failed_model_does_not_block_later_rule_close_or_duplicate(tmp_path):
    ready, release = asyncio.Event(), asyncio.Event()

    async def slow(text, context):
        ready.set()
        await release.wait()
        raise LLMError("LLM HTTP 502")

    with SignalStore(tmp_path / "queue.db") as store:
        model = AsyncMock(spec=["classify"])
        model.classify = AsyncMock(side_effect=slow)
        model.last_usage = {"attempts": 3, "elapsed_ms": 42, "source": "fallback_llm"}
        trader = trader_for(store, model)
        await trader.start()
        try:
            store.automation.enqueue("demo", post(2, "新的保护参考位"))
            await asyncio.wait_for(ready.wait(), 3)
            await trader.start()
            close = post(3, "全平", reply_to_message_id=1)
            assert store.automation.enqueue("demo", close)
            assert not store.automation.enqueue("demo", close)
            await wait_until(lambda: trader.executor.execute.await_count)
            assert trader.executor.execute.await_args.args[1].action == "close_all"
            release.set()
            await wait_until(lambda: store.automation.counts("demo") == {"failed": 1, "done": 1})
            assert model.classify.await_count == 1
            page = store.automation.records_page("demo", 1, 5, status="failed")
            failed, = page["items"]
            assert failed["recognition_source"] == "fallback_llm" and failed["llm_attempts"] == 3
            assert failed["llm_elapsed_ms"] == 42 and "502" in failed["reason"]
            executed, = store.automation.records_page("demo", 1, 5, "全平", "executed")["items"]
            assert executed["action"] == "close_all" and executed["recognition_source"] == "rule"
            assert executed["message_type"] == "reply" and executed["reply_to_message_id"] == 1
        finally:
            release.set()
            await trader.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [SIGNAL, "加仓", "全平", "减仓", "止损推至保本", "tp1了", "普通消息"])
async def test_stale_including_recent_edit_never_touches_executor(tmp_path, text):
    with SignalStore(tmp_path / "queue.db") as store:
        trader = trader_for(store)
        result = await trader.handle(post(2, text, age=301, edited_ts=int(time.time()*1000)))
        assert result["status"] == "expired"
        assert not trader.executor.mock_calls
        record, = store.automation.records_page("demo", 1, 10, status="expired")["items"]
        assert record["raw_text"] == text and record["message_type"] == "edit"
        if text in {"全平", "减仓", "止损推至保本", "tp1了"}:
            assert "需人工核对持仓" in record["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text,reply_id", [(SIGNAL, None), (HYPE, 1)])
async def test_manual_classification_preserves_audit_without_executor_calls(tmp_path, text, reply_id):
    with SignalStore(tmp_path / "queue.db") as store:
        trader = trader_for(store)
        await trader.handle(post(3, text, reply_to_message_id=reply_id))
        trader.executor.execute.assert_awaited_once()
        trader.executor.reset_mock()
        item = store.automation.revisions("demo", 10, 3)[0]
        assert (await trader.reclassify(item["id"]))["status"] == "identified"
        assert not trader.executor.mock_calls
        view, = store.automation.records_page("demo", 1, 5)["items"]
        assert view["processing_result"]["status"] == "success"
        assert view["reclassification"]["intent"]["action"] == "open"
        assert not store.delete_unsubmitted_channel_trade_record("demo", view["id"])


@pytest.mark.asyncio
async def test_start_quarantines_interrupted_work_without_replay(tmp_path):
    path = tmp_path / "queue.db"
    with SignalStore(path) as store:
        store.automation.enqueue("demo", post(2, SIGNAL))
        store.automation.next_message("demo")
    with SignalStore(path) as store:
        trader = trader_for(store)
        await trader.start()
        try:
            assert store.automation.counts("demo") == {"uncertain": 1}
            assert store.automation.next_message("demo") is None
            assert (await trader.handle(post(2, SIGNAL)))["status"] == "duplicate"
            item, = store.automation.records_page("demo", 1, 5, status="review")["items"]
            await trader.reclassify(item["inbox_id"])
            assert not store.delete_unsubmitted_channel_trade_record("demo", item["id"])
            assert store.automation.counts("demo") == {"uncertain": 1}
            trader.executor.execute.assert_not_called()
        finally:
            await trader.stop()


@pytest.mark.asyncio
async def test_no_open_after_withdrawal_during_inference(tmp_path):
    with SignalStore(tmp_path / "queue.db") as store:
        model = AsyncMock(spec=["classify"])

        async def deleted(*args, **kwargs):
            store.tg_set_state("deleted:10:2", "1")
            return TradeIntent(True, "open", "ZEC_USDT", "short", price=100, sl=110, confidence=1)

        model.classify = AsyncMock(side_effect=deleted)
        trader = trader_for(store, model)
        assert (await trader.handle(post(2, "新指令")))["status"] == "review"
        trader.executor.execute.assert_not_called()


def test_records_api_without_llm_and_reclassification(tmp_path):
    path = tmp_path / "queue.db"
    with SignalStore(path) as store:
        store.automation.enqueue("demo", post(2, "难以确定"))
        store.automation.enqueue("demo", post(3, "先观望"))
        store.automation.enqueue("demo", post(4, SIGNAL, age=301))
    with TestClient(create_app(Settings(database_path=path), tmp_path)) as client:
        for _ in range(100):
            page = client.get("/api/trade/records/page").json()
            if not any(r["record_status"] == "processing" for r in page["items"]):
                break
            time.sleep(.02)
        assert page["total"] == 3 and page["alerts"]
        failed, = client.get("/api/trade/records/page?status=failed").json()["items"]
        assert "未配置" in failed["reason"]
        item, = client.get("/api/trade/records/page?status=expired").json()["items"]
        res = client.post(f"/api/trade/records/{item['id']}/recognize")
        assert res.json()["status"] == "expired"
        assert client.get("/api/trade/records/page?status=ignored").json()["total"] == 1
        assert client.get("/api/trade/records/page?search=ZEC&page_size=1").json()["total"] == 1


def test_edited_versions_remain_visible_in_record_details(tmp_path):
    with SignalStore(tmp_path / "queue.db") as store:
        original = post(7, "原文")
        edited = {**original, "text": "编辑后的全平", "edited_ts": int(time.time()*1000)}
        store.automation.enqueue("demo", original)
        store.automation.enqueue("demo", edited)
        rows = store.automation.revisions("demo", 10, 7)
        assert len(rows) == 2
        for row in rows:
            store.automation.db.execute("UPDATE channel_inbox SET status='done',result=? WHERE id=?",
                ('{"status":"ignored"}', row["id"]))
        store.automation.db.commit()
        record, = store.automation.records_page("demo", 1, 10)["items"]
        assert [item["text"] for item in record["revisions"]] == ["编辑后的全平", "原文"]


@pytest.mark.asyncio
async def test_expiry_during_executor_checks_stops_gate_submission(tmp_path, monkeypatch):
    from ict_signal import trading
    from types import SimpleNamespace

    gate = object.__new__(GateFuturesClient)
    gate.read_only = False
    gate.client = AsyncMock()
    with SignalStore(tmp_path / "queue.db") as store:
        trader = trader_for(store)

        async def slow_preflight(*args):
            monkeypatch.setattr(trading, "time", SimpleNamespace(time=lambda: time.time() + 400))
            return await gate._request("POST", "/futures/usdt/orders")

        trader.executor.execute.side_effect = slow_preflight
        assert (await trader.handle(post(2, SIGNAL)))["status"] == "expired"
        gate.client.request.assert_not_called()
        assert trading.signal_deadline.get() is None
