import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ict_signal.config import Settings
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import STATE_CONNECTED, STATE_UNAUTHORIZED, TelegramGroupListener


CHAT = -10042


def message(mid, text=None, **fields):
    return SimpleNamespace(
        id=mid, chat_id=CHAT, message=text or f"message {mid}",
        date=datetime.now(timezone.utc) - timedelta(seconds=30), **fields,
    )


def event(post):
    return SimpleNamespace(chat_id=CHAT, message=post, get_sender=AsyncMock(return_value=None))


@pytest.fixture
def listener(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "false")
    settings = Settings(database_path=tmp_path / "inbox.sqlite3", tg_listen_chat=str(CHAT))
    store = SignalStore(settings.database_path)
    result = TelegramGroupListener(settings, store, tmp_path)
    result._state = STATE_CONNECTED
    result._chat_id = CHAT
    yield result
    store.close()


class HistoryClient:
    def __init__(self, posts, *, latest=0, interleave=None):
        self.posts = posts
        self.interleave = interleave
        self.get_messages = AsyncMock(return_value=[message(latest)] if latest else [])
        self.calls = []
        self.scanned = asyncio.Event()

    async def iter_messages(self, entity, *, min_id, reverse):
        assert reverse is True
        self.calls.append(min_id)
        for post in self.posts:
            if self.interleave:
                await self.interleave(post)
            if post.id > min_id:
                yield post
        self.scanned.set()


async def ingest(listener, client, expected):
    listener._live_queue = asyncio.Queue()
    task = asyncio.create_task(listener._consume_updates(client, CHAT, CHAT))
    try:
        await asyncio.wait_for(client.scanned.wait(), 1)
        for _ in range(100):
            total = listener.store.connection.execute("SELECT COUNT(*) FROM channel_inbox").fetchone()[0]
            if total == expected:
                break
            await asyncio.sleep(0)
        assert total == expected
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        listener._live_queue = None


@pytest.mark.asyncio
async def test_reconnect_backfills_downtime_once_and_keeps_original_dates(listener):
    listener._advance_cursor(CHAT, 10)
    listener._started_at = datetime.now(timezone.utc)
    first = HistoryClient([message(11), message(12)])
    await ingest(listener, first, 2)
    assert first.calls == [10]
    await ingest(listener, HistoryClient([message(11), message(12), message(13)]), 3)
    assert listener._cursor(CHAT) == 13
    assert listener.store.tg_message_count(CHAT) == 3
    assert listener.store.automation.counts(listener.settings.trading_scope) == {"queued": 3}


@pytest.mark.asyncio
async def test_backfill_and_live_interleave_without_duplicates_or_gaps(listener):
    listener._advance_cursor(CHAT, 10)

    async def interleave(post):
        if post.id == 11:
            await listener._on_new_message(event(message(13)))
            await listener._on_new_message(event(message(14)))

    await ingest(listener, HistoryClient([message(11), message(12), message(13)], interleave=interleave), 4)
    rows = listener.store.connection.execute("SELECT message_id FROM channel_inbox ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [11, 12, 13, 14]
    assert listener._cursor(CHAT) == 14


@pytest.mark.asyncio
async def test_first_run_uses_latest_baseline_without_replaying_history(listener):
    client = HistoryClient([message(1), message(49), message(50)], latest=50)
    await ingest(listener, client, 0)
    client.get_messages.assert_awaited_once_with(CHAT, limit=1)
    assert client.calls == [50]
    assert listener._cursor(CHAT) == 50


@pytest.mark.asyncio
async def test_inbox_failure_does_not_acknowledge_and_retry_repairs_tg_only_row(listener, monkeypatch):
    listener._advance_cursor(CHAT, 10)
    original = listener.store.automation.enqueue

    def fail(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(listener.store.automation, "enqueue", fail)
    with pytest.raises(OSError):
        await listener._persist_message(message(11), CHAT)
    assert listener.store.tg_message(CHAT, 11) is not None
    assert listener._cursor(CHAT) == 10
    monkeypatch.setattr(listener.store.automation, "enqueue", original)
    assert await listener._persist_message(message(11), CHAT)
    assert listener._cursor(CHAT) == 11


@pytest.mark.asyncio
async def test_edit_revision_deduplicates_content_even_if_telegram_edit_timestamp_changes(listener):
    now = datetime.now(timezone.utc)
    await listener._persist_message(message(11), CHAT)
    await listener._on_edit_message(event(message(11, "changed", edit_date=now)))
    await listener._on_edit_message(event(message(11, "changed", edit_date=now + timedelta(seconds=1))))
    await listener._on_edit_message(event(message(11, "changed again", edit_date=now + timedelta(seconds=2))))
    rows = listener.store.connection.execute("SELECT kind FROM channel_inbox ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["new", "edit", "edit"]


@pytest.mark.asyncio
async def test_edit_seen_before_backfill_original_does_not_queue_executable_original(listener):
    await listener._persist_message(message(11, "edited content", edit_date=datetime.now(timezone.utc)), CHAT)
    queued = await listener._persist_message(message(11, "original signal"), CHAT)
    rows = listener.store.connection.execute("SELECT kind,payload FROM channel_inbox ORDER BY id").fetchall()
    assert queued is False
    assert [row["kind"] for row in rows] == ["edit"]
    assert '"text": "edited content"' in rows[0]["payload"]


@pytest.mark.asyncio
async def test_revoked_session_stops_instead_of_reconnecting(listener):
    class SessionRevokedError(Exception):
        pass

    listener._connect_and_listen = AsyncMock(side_effect=SessionRevokedError())
    await listener._run()
    listener._connect_and_listen.assert_awaited_once()
    assert listener._state == STATE_UNAUTHORIZED
    assert "tg-login" in listener._last_error


@pytest.mark.asyncio
async def test_successful_connection_resets_reconnect_delay(listener):
    async def empty_history(*args, **kwargs):
        if False:
            yield

    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(),
        is_user_authorized=AsyncMock(return_value=True),
        get_messages=AsyncMock(return_value=[]), add_event_handler=Mock(),
        iter_messages=empty_history, run_until_disconnected=AsyncMock(),
    )
    listener._client_factory = lambda _: client
    listener._resolve_entity = AsyncMock(return_value=SimpleNamespace(id=42))
    listener._peer_id = lambda _: CHAT
    connect = listener._connect_and_listen
    attempts = 0
    delays = []

    async def scripted_connect():
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OSError("network unavailable")
        await connect()

    async def wait(seconds):
        delays.append(seconds)
        if len(delays) == 4:
            listener._stop_event.set()

    listener._connect_and_listen = scripted_connect
    listener._wait_reconnect = wait
    await listener._run()
    assert delays == [5, 10, 5, 5]


@pytest.mark.asyncio
async def test_flood_wait_obeys_server_delay(listener):
    class FloodWaitError(Exception):
        seconds = 120

    class SessionRevokedError(Exception):
        pass

    listener._connect_and_listen = AsyncMock(side_effect=[FloodWaitError(), SessionRevokedError()])
    listener._wait_reconnect = AsyncMock()
    await listener._run()
    listener._wait_reconnect.assert_awaited_once_with(121)


@pytest.mark.asyncio
async def test_archive_cannot_claim_a_downtime_message_before_cursor_scan(listener):
    listener._advance_cursor(CHAT, 10)
    edited = message(11, "修订", edit_date=datetime.now(timezone.utc))

    async def history(*args, **kwargs):
        yield edited

    client = SimpleNamespace(iter_messages=history)
    await listener._recover_history(client, CHAT, CHAT, 0, datetime.now(timezone.utc))
    assert listener.store.automation.counts("demo") == {}
    assert listener._cursor(CHAT) == 10
    await ingest(listener, HistoryClient([message(11, "obsolete")]), 1)
    item = listener.store.automation.next_message("demo")
    assert item["kind"] == "edit"
    assert item["payload"]["text"] == "修订"
    assert listener._cursor(CHAT) == 11


@pytest.mark.asyncio
async def test_live_push_during_first_baseline_lookup_is_still_recoverable(listener):
    client = HistoryClient([message(49), message(50)])

    async def latest(*args, **kwargs):
        await listener._on_new_message(event(message(50)))
        return [message(50)]

    client.get_messages = latest
    await ingest(listener, client, 1)
    assert client.calls == [49]
    assert listener._cursor(CHAT) == 50
    assert listener.store.automation.next_message("demo")["message_id"] == 50


@pytest.mark.asyncio
async def test_live_edit_does_not_acknowledge_unseen_new_messages(listener):
    listener._advance_cursor(CHAT, 10)
    now = datetime.now(timezone.utc)
    await listener._on_edit_message(event(message(13, "newest", edit_date=now)))
    await listener._on_edit_message(event(message(13, "stale", edit_date=now - timedelta(seconds=3))))
    assert listener._cursor(CHAT) == 10
    assert listener.store.tg_message(CHAT, 13)["text"] == "newest"
    await ingest(listener, HistoryClient([message(11), message(12), message(13)]), 3)
    assert listener._cursor(CHAT) == 13
    assert listener.store.automation.counts("demo") == {"queued": 3}


@pytest.mark.asyncio
async def test_edit_during_cursor_scan_supersedes_stale_template(listener):
    listener._advance_cursor(CHAT, 10)

    async def interleave(_):
        await listener._on_edit_message(event(message(11, "取消", edit_date=datetime.now(timezone.utc))))

    await ingest(listener, HistoryClient([message(11, "开仓")], interleave=interleave), 1)
    item = listener.store.automation.next_message("demo")
    assert item["kind"] == "edit"
    assert item["payload"]["text"] == "取消"
    assert listener._cursor(CHAT) == 11


@pytest.mark.asyncio
async def test_live_replay_below_baseline_does_not_reopen_preexisting_history(listener):
    listener._advance_cursor(CHAT, 10)

    async def interleave(_):
        await listener._on_new_message(event(message(9)))
        await listener._on_new_message(event(message(12)))

    await ingest(listener, HistoryClient([message(11)], interleave=interleave), 2)
    assert listener.store.tg_message(CHAT, 9) is None
    assert listener._cursor(CHAT) == 12


@pytest.mark.asyncio
async def test_delete_marks_queued_messages_before_cancellation(listener):
    cancelled = AsyncMock()
    listener.set_deleted_handler(cancelled)
    await listener._on_deleted_message(SimpleNamespace(chat_id=CHAT, deleted_ids=[11]))
    assert listener.store.tg_get_state(f"deleted:{CHAT}:11") == "1"
    await asyncio.gather(*listener._handler_tasks)
    cancelled.assert_awaited_once_with(CHAT, (11,))


@pytest.mark.asyncio
async def test_callback_compatibility_marker_is_not_persisted(listener):
    handler = AsyncMock()
    listener.set_message_handler(handler)
    await listener._on_new_message(event(message(11)))
    await asyncio.gather(*listener._handler_tasks)
    assert handler.await_args.args[0]["_legacy_callback"] is True
    assert "_legacy_callback" not in listener.store.automation.next_message("demo")["payload"]


@pytest.mark.asyncio
async def test_resolve_does_not_mask_revoked_session_as_missing_dialog(listener):
    class SessionRevokedError(Exception):
        pass

    client = SimpleNamespace(get_entity=AsyncMock(side_effect=SessionRevokedError()))
    with pytest.raises(SessionRevokedError):
        await listener._resolve_entity(client)
