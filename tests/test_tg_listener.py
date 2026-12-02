import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ict_signal.config import Settings
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import (
    STATE_CONNECTED,
    STATE_STOPPED,
    STATE_UNAUTHORIZED,
    TelegramGroupListener,
    normalize_message,
)

CHAT_ID = 123


class FakeSender:
    id = 42
    first_name = "Alice"
    last_name = "Wang"
    username = "alice"


class FakeMessage:
    def __init__(self, message_id: int, text: str = "hello", **overrides):
        self.id = message_id
        self.message = text
        self.date = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
        self.action = None
        self.file = None
        self.out = False
        self.edit_date = None
        self.reply_to_msg_id = None
        self.reply_to = None
        self.post_author = None
        self.sender = None
        for key, value in overrides.items():
            setattr(self, key, value)


class FakeEvent:
    def __init__(self, chat_id: int, message: FakeMessage, sender=None):
        self.chat_id = chat_id
        self.message = message
        self._sender = sender or FakeSender()

    async def get_sender(self):
        return self._sender


class FakeEntity:
    def __init__(self, entity_id: int = CHAT_ID, title: str = "Test Group"):
        self.id = entity_id
        self.title = title
        self.username = "testgroup"


class FakeClient:
    def __init__(self, authorized: bool = True, entity: FakeEntity | None = None):
        self.authorized = authorized
        self.entity = entity or FakeEntity()
        self.handlers: list = []
        self.connected = False
        self.closed = asyncio.Event()
        self.backfill_calls: list[dict] = []
        self.backfill_messages: list[FakeMessage] = []

    async def connect(self):
        self.connected = True

    async def is_user_authorized(self):
        return self.authorized

    async def get_entity(self, target):
        if target in {self.entity.id, self.entity.username, f"@{self.entity.username}"}:
            return self.entity
        raise ValueError("entity not found")

    def add_event_handler(self, handler, event):
        self.handlers.append(handler)

    async def get_messages(self, entity, **kwargs):
        self.backfill_calls.append(kwargs)
        return list(self.backfill_messages)

    async def run_until_disconnected(self):
        await self.closed.wait()

    async def disconnect(self):
        self.connected = False
        self.closed.set()

    def is_connected(self):
        return self.connected

    async def iter_dialogs(self, limit=300):
        return
        yield  # pragma: no cover


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "database_path": tmp_path / "db.sqlite",
        "tg_listen_enabled": True,
        "tg_api_id": 12345,
        "tg_api_hash": "0123456789abcdef",
        "tg_listen_chat": "@testgroup",
        "tg_session_path": tmp_path / "tg_listener.session",
        "tg_backfill_limit": 200,
    }
    values.update(overrides)
    return Settings(**values)


async def wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.fixture()
def store(tmp_path):
    instance = SignalStore(tmp_path / "db.sqlite")
    try:
        yield instance
    finally:
        instance.close()


def test_normalize_text_message():
    data = normalize_message(FakeMessage(7, "hello"), CHAT_ID, FakeSender())
    assert data is not None
    assert data["chat_id"] == CHAT_ID
    assert data["message_id"] == 7
    assert data["text"] == "hello"
    assert data["sender_name"] == "Alice Wang"
    assert data["sender_username"] == "alice"
    assert data["sent_ts"] == int(datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)


def test_normalize_media_without_text():
    document = object()
    message = FakeMessage(8, "", document=document)
    message.file = type("File", (), {"name": "report.pdf"})()
    data = normalize_message(message, CHAT_ID)
    assert data is not None
    assert data["text"] == ""
    assert data["media_type"] == "document"
    assert data["media_name"] == "report.pdf"


def test_normalize_skips_service_and_empty_messages():
    service = FakeMessage(9, "joined", action=object())
    assert normalize_message(service, CHAT_ID) is None
    assert normalize_message(FakeMessage(10, ""), CHAT_ID) is None


@pytest.mark.asyncio
async def test_unauthorized_session_sets_state(tmp_path, store):
    settings = make_settings(tmp_path)
    settings.tg_session_path.write_text("", encoding="utf-8")
    client = FakeClient(authorized=False)
    listener = TelegramGroupListener(
        settings, store, tmp_path, client_factory=lambda _settings: client
    )
    await listener.start()
    assert await wait_until(lambda: listener.status()["state"] == STATE_UNAUTHORIZED)
    await listener.stop()
    assert listener.status()["state"] in {STATE_STOPPED, STATE_UNAUTHORIZED}


@pytest.mark.asyncio
async def test_missing_session_is_reported_without_connecting(tmp_path, store):
    settings = make_settings(tmp_path)
    listener = TelegramGroupListener(
        settings, store, tmp_path, client_factory=lambda _settings: FakeClient()
    )
    status = await listener.start()
    assert status["state"] == "no_session"
    assert status["session_present"] is False
    assert listener.running is False


@pytest.mark.asyncio
async def test_connected_listener_stores_only_target_chat(tmp_path, store):
    settings = make_settings(tmp_path)
    settings.tg_session_path.write_text("", encoding="utf-8")
    client = FakeClient()
    listener = TelegramGroupListener(
        settings, store, tmp_path, client_factory=lambda _settings: client
    )
    await listener.start()
    assert await wait_until(lambda: listener.status()["state"] == STATE_CONNECTED)
    status = listener.status()
    assert status["connected"] is True
    assert status["chat_id"] == CHAT_ID
    assert status["chat_title"] == "Test Group"

    handler = client.handlers[0]
    await handler(FakeEvent(CHAT_ID, FakeMessage(1, "hello")))
    await handler(FakeEvent(CHAT_ID + 1, FakeMessage(2, "other chat")))
    assert store.tg_message_count() == 1
    assert listener.status()["message_count"] == 1

    await listener.stop()
    assert listener.status()["state"] == STATE_STOPPED


@pytest.mark.asyncio
async def test_backfill_uses_last_stored_message_id(tmp_path, store):
    store.insert_tg_message(
        {
            "chat_id": CHAT_ID,
            "message_id": 10,
            "sent_ts": 1_700_000_000_000,
            "text": "old",
        }
    )
    settings = make_settings(tmp_path)
    settings.tg_session_path.write_text("", encoding="utf-8")
    client = FakeClient()
    client.backfill_messages = [FakeMessage(11, "new"), FakeMessage(12, "newer")]
    listener = TelegramGroupListener(
        settings, store, tmp_path, client_factory=lambda _settings: client
    )
    await listener.start()
    assert await wait_until(lambda: listener.status()["state"] == STATE_CONNECTED)
    assert client.backfill_calls and client.backfill_calls[0]["min_id"] == 10
    assert store.tg_message_count() == 3
    await listener.stop()
