import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon import types

from ict_signal.config import Settings
from ict_signal.maintenance import clear_history
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import (
    BEIJING, STATE_CONNECTED, TelegramGroupListener, beijing_day_start_ms,
)

CHAT = -1000000000042
ENTITY = types.PeerChannel(42)
START = datetime(2026, 12, 23, 9, 10, 25, tzinfo=BEIJING)
SIGNAL = "# BTC 空\n入场位：47500-48000\n止损位：50000\n目标位：46000、44500"


@pytest.fixture
def listener(tmp_path):
    settings = Settings(database_path=tmp_path / "history.db", tg_listen_chat=str(CHAT))
    store = SignalStore(settings.database_path)
    listener = TelegramGroupListener(settings, store, tmp_path)
    listener.set_message_handler(AsyncMock())
    try:
        yield listener
    finally:
        store.close()


def post(mid, date, text=SIGNAL, chat_id=CHAT, **fields):
    return SimpleNamespace(id=mid, date=date, chat_id=chat_id, message=text,
                           sender=SimpleNamespace(id=42, title="Channel"), **fields)


@pytest.mark.asyncio
async def test_recover_today_only_fills_gaps_and_never_dispatches(listener):
    midnight = START.replace(hour=0, minute=0, second=0)
    messages = [
        post(9, START),  # live boundary, even if Telegram returns it
        post(8, START - timedelta(seconds=5), chat_id=-123),
        post(7, START - timedelta(minutes=1), action=object()),
        post(6, START.replace(hour=8, minute=59), photo=object(), grouped_id=99),
        post(5, START.replace(hour=8, minute=37), "analysis", photo=object()),
        post(4, midnight, "", photo=object()),
        post(3, midnight - timedelta(seconds=1)),
    ]

    async def history(entity, *, offset_date):
        assert entity == ENTITY and offset_date == START
        for item in messages:
            yield item

    async def recover():
        client = SimpleNamespace(iter_messages=history)
        return await listener._recover_history(client, ENTITY, CHAT, beijing_day_start_ms(START), START)

    store = listener.store
    listener._state = STATE_CONNECTED
    listener._started_at = START
    listener._chat_id = CHAT
    store.insert_tg_message(dict(chat_id=CHAT, message_id=7, text="already stored",
                                 sent_ts=int(START.timestamp() * 1000) - 60000))
    assert await recover() == 3
    assert await recover() == 0
    assert store.tg_message_count() == 4
    assert store.tg_message(CHAT, 6)["grouped_id"] == 99
    assert store.tg_message(CHAT, 5)["sender_name"] == "Channel"
    assert store.tg_message(CHAT, 4)["media_type"] == "photo"
    record, = store.channel_trade_records(listener.settings.trading_scope)
    assert record["recognition_status"] == "historical_preview"
    assert record["execution_status"] == "not_submitted"
    listener._message_handler.assert_not_called()

    clear_history(store, CHAT)
    assert await recover() == 0
    assert store.tg_message_count() == 0
    event = SimpleNamespace(chat_id=CHAT, message=messages[0], get_sender=AsyncMock(return_value=None))
    await listener._on_new_message(event)
    await listener._on_new_message(event)
    await asyncio.gather(*listener._handler_tasks)
    listener._message_handler.assert_awaited_once()
    assert listener._message_handler.await_args.args[0]["message_id"] == 9


@pytest.mark.asyncio
async def test_connected_history_retries_without_interrupting_live_updates(listener, monkeypatch):
    monkeypatch.setattr("ict_signal.tg_listener.HISTORY_CHECK_SECONDS", 0)
    checking = asyncio.Event()
    stopped = asyncio.Event()
    attempts = []

    async def history(entity, *, offset_date=None, min_id=None, reverse=False):
        if min_id is not None:
            return
        assert client.add_event_handler.call_count == 3
        attempts.append(offset_date)
        if len(attempts) == 1:
            raise OSError("history unavailable")
        try:
            checking.set()
            await asyncio.Event().wait()
            yield
        finally:
            stopped.set()

    client = SimpleNamespace(
        connect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=ENTITY), add_event_handler=Mock(),
        get_messages=AsyncMock(return_value=[]),
        iter_messages=history, run_until_disconnected=checking.wait,
    )
    listener._client_factory = lambda _: client
    await asyncio.wait_for(listener._connect_and_listen(), 2)
    assert attempts == [listener._started_at, listener._started_at]
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_periodic_check_leaves_recent_pushes_to_live_handler(listener):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    started = now - timedelta(hours=1)

    async def history(entity, *, offset_date):
        yield post(12, now - timedelta(minutes=4))
        yield post(11, now - timedelta(minutes=6))
        listener._stop_event.set()

    client = SimpleNamespace(iter_messages=history)
    task = asyncio.create_task(listener._history_loop(client, ENTITY, CHAT, started))
    await asyncio.wait_for(listener._stop_event.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert listener.store.tg_message(CHAT, 12) is None
    assert listener.store.tg_message(CHAT, 11) is not None
    listener._message_handler.assert_not_called()
