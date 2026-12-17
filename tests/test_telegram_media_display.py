from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import STATE_CONNECTED, TelegramGroupListener


class PhotoMessage:
    id = 2375
    message = ""
    raw_text = ""
    photo = object()
    video = None
    date = datetime.now(timezone.utc)
    edit_date = None
    reply_to_msg_id = None
    grouped_id = None
    sender = None
    sender_id = 7
    out = False
    action = None

    async def download_media(self, *, file: str):
        path = Path(f"{file}.jpg")
        path.write_bytes(b"fake-jpeg")
        return str(path)


class VideoMessage(PhotoMessage):
    photo = None
    video = object()


def _event(message: PhotoMessage):
    async def get_sender():
        return None

    return SimpleNamespace(message=message, chat_id=-10010, get_sender=get_sender)


def test_photo_without_caption_is_cached_and_exposed_to_dashboard(tmp_path):
    settings = Settings(
        database_path=tmp_path / "messages.sqlite3",
        tg_listen_enabled=True,
        tg_listen_chat="-10010",
    )
    store = SignalStore(settings.database_path)
    listener = TelegramGroupListener(settings, store, tmp_path)
    listener._chat_id = -10010
    listener._state = STATE_CONNECTED

    import asyncio

    asyncio.run(listener._on_new_message(_event(PhotoMessage())))

    row = store.tg_message(-10010, 2375)
    assert row is not None
    assert row["text"] == ""
    assert row["media_type"] == "photo"
    media = listener.media_file(-10010, 2375)
    assert media is not None and media.read_bytes() == b"fake-jpeg"

    dashboard = create_app(settings, tmp_path)
    with TestClient(dashboard) as client:
        messages = client.get("/api/tg/messages").json()
        assert messages[0]["media_url"] == "/api/tg/media/-10010/2375"
        response = client.get("/api/tg/media/-10010/2375")
        assert response.status_code == 200
        assert response.content == b"fake-jpeg"
        assert response.headers["content-type"].startswith("image/jpeg")

    store.close()


def test_non_image_media_is_not_downloaded_by_listener(tmp_path):
    settings = Settings(database_path=tmp_path / "messages.sqlite3")
    store = SignalStore(settings.database_path)
    listener = TelegramGroupListener(settings, store, tmp_path)

    import asyncio

    assert asyncio.run(listener._cache_media(VideoMessage(), -10010, 2376)) is None
    assert listener.media_file(-10010, 2376) is None
    store.close()
