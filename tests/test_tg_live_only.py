import asyncio
import gc
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import STATE_CONNECTED, TelegramGroupListener, normalize_message


CHAT_ID = 123


def message(message_id, date, text="hello"):
    return SimpleNamespace(id=message_id, date=date, message=text)


def event(item):
    return SimpleNamespace(
        chat_id=CHAT_ID, message=item, get_sender=AsyncMock(return_value=None)
    )


class FakeClient:
    def __init__(self):
        self.connect = AsyncMock()
        self.is_user_authorized = AsyncMock(return_value=True)
        self.get_entity = AsyncMock(
            return_value=SimpleNamespace(id=CHAT_ID, title="Test channel")
        )
        self.get_messages = AsyncMock(side_effect=AssertionError("History requested"))
        self.catch_up = AsyncMock(side_effect=AssertionError("Catch-up requested"))
        self.run_until_disconnected = AsyncMock()
        self.handlers = []

    def add_event_handler(self, handler, builder):
        self.handlers.append(handler)

    def is_connected(self):
        return True


class LiveOnlyListenerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")
        self.addCleanup(self.store.close)
        self.client = FakeClient()
        self.settings = Settings(
            tg_listen_enabled=True,
            tg_api_id=12345,
            tg_api_hash="test-hash",
            tg_listen_chat=str(CHAT_ID),
        )
        self.listener = TelegramGroupListener(
            self.settings, self.store, Path.cwd(), lambda _settings: self.client
        )
        self.handler = AsyncMock()
        self.listener.set_message_handler(self.handler)

    async def test_startup_and_reconnect_keep_local_history_without_fetching(self):
        saved = message(10, datetime.now(timezone.utc) - timedelta(days=1), "saved")
        self.store.insert_tg_message(normalize_message(saved, CHAT_ID))

        for _ in range(2):
            await self.listener._connect_and_listen()
            self.assertEqual(self.listener.status()["state"], STATE_CONNECTED)
            self.assertEqual(self.listener.status()["message_count"], 1)
            self.assertEqual(self.store.tg_messages()[0]["text"], "saved")

        self.client.get_messages.assert_not_awaited()
        self.client.catch_up.assert_not_awaited()
        self.handler.assert_not_awaited()

    async def test_old_event_is_ignored_but_new_messages_still_reach_handler_once(self):
        await self.listener._connect_and_listen()
        started_at = self.listener._started_at
        old = event(message(11, started_at - timedelta(seconds=1), "offline"))
        new = event(message(12, started_at, "live"))

        await self.listener._on_new_message(old)
        old.get_sender.assert_not_awaited()
        self.assertEqual(self.store.tg_message_count(), 0)

        await self.listener._on_new_message(new)
        await self.listener._on_new_message(new)
        await asyncio.gather(*self.listener._handler_tasks)
        self.assertEqual(self.store.tg_message_count(), 1)
        self.assertEqual(self.store.tg_message(CHAT_ID, 12)["text"], "live")
        self.handler.assert_awaited_once()

    async def test_old_edits_only_update_messages_already_saved(self):
        await self.listener._connect_and_listen()
        date = self.listener._started_at - timedelta(days=1)
        self.store.insert_tg_message(normalize_message(message(10, date), CHAT_ID))

        await self.listener._on_edit_message(event(message(10, date, "edited")))
        await self.listener._on_edit_message(event(message(11, date, "not saved")))

        self.assertEqual(self.store.tg_message_count(), 1)
        self.assertEqual(self.store.tg_message(CHAT_ID, 10)["text"], "edited")
        self.assertIsNone(self.store.tg_message(CHAT_ID, 11))
        self.handler.assert_not_awaited()

    def test_telethon_client_disables_offline_catch_up(self):
        listener = TelegramGroupListener(self.settings, self.store, Path.cwd())
        with patch("telethon.TelegramClient") as client_type, patch(
            "telethon.sessions.SQLiteSession"
        ):
            listener._make_client()
        self.assertFalse(client_type.call_args.kwargs["catch_up"])

    def test_legacy_backfill_setting_no_longer_enables_history(self):
        with patch.dict(os.environ, {"TG_BACKFILL_LIMIT": "200"}, clear=True), patch(
            "ict_signal.config.load_dotenv"
        ):
            settings = Settings.from_env()
        self.assertFalse(hasattr(settings, "tg_backfill_limit"))


class LocalHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_messages_and_pagination_remain_available_after_restart(self):
        with tempfile.TemporaryDirectory(prefix="ict-live-only-") as directory:
            database = Path(directory) / "records.db"
            with SignalStore(database) as store:
                store.tg_set_state("chat_id", str(CHAT_ID))
                date = datetime.now(timezone.utc) - timedelta(days=1)
                for message_id in (10, 11):
                    store.insert_tg_message(normalize_message(message(message_id, date), CHAT_ID))
            settings = Settings(database_path=database, tg_listen_chat=str(CHAT_ID))
            with patch.object(TelegramGroupListener, "_make_client") as make_client:
                for _ in range(2):
                    app = create_app(settings)
                    async with app.router.lifespan_context(app):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app), base_url="http://test"
                        ) as client:
                            latest = await client.get("/api/tg/messages", params={"limit": 1})
                            older = await client.get("/api/tg/messages", params={"before_id": 11})
                        self.assertEqual(latest.status_code, 200)
                        self.assertEqual(older.status_code, 200)
                        self.assertEqual([row["message_id"] for row in latest.json()], [11])
                        self.assertEqual([row["message_id"] for row in older.json()], [10])
                make_client.assert_not_called()
            gc.collect()


if __name__ == "__main__":
    unittest.main()
