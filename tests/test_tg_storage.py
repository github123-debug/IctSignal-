import pytest

from ict_signal.storage import SignalStore


def make_message(message_id: int, text: str = "hello", **overrides) -> dict:
    payload = {
        "chat_id": -1001234567890,
        "message_id": message_id,
        "sender_id": 42,
        "sender_name": "Alice",
        "sender_username": "alice",
        "sent_ts": 1_700_000_000_000 + message_id * 1000,
        "text": text,
        "media_type": None,
        "media_name": None,
        "reply_to_message_id": None,
        "edited_ts": None,
        "is_outgoing": False,
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def store(tmp_path):
    database = tmp_path / "tg.db"
    instance = SignalStore(database)
    try:
        yield instance
    finally:
        instance.close()


def test_insert_deduplicates(store):
    assert store.insert_tg_message(make_message(1)) is True
    assert store.insert_tg_message(make_message(1, text="duplicate")) is False
    assert store.tg_message_count() == 1


def test_pagination_and_order(store):
    for message_id in range(1, 6):
        store.insert_tg_message(make_message(message_id, text=f"m{message_id}"))
    newest = store.tg_messages(limit=2)
    assert [row["message_id"] for row in newest] == [5, 4]
    older = store.tg_messages(limit=2, before_id=5)
    assert [row["message_id"] for row in older] == [4, 3]
    assert store.tg_max_message_id(-1001234567890) == 5
    assert store.tg_max_message_id(-1) == 0


def test_media_metadata_roundtrip(store):
    store.insert_tg_message(
        make_message(
            9,
            text="caption",
            media_type="photo",
            media_name="picture.jpg",
            reply_to_message_id=7,
            sent_ts=1_700_000_009_000,
        )
    )
    row = store.tg_messages(limit=1)[0]
    assert row["media_type"] == "photo"
    assert row["media_name"] == "picture.jpg"
    assert row["reply_to_message_id"] == 7
    assert row["text"] == "caption"


def test_update_edited_message(store):
    store.insert_tg_message(make_message(1, text="before"))
    edited = make_message(1, text="after", edited_ts=1_700_000_999_000)
    assert store.update_tg_message(edited) is True
    row = store.tg_messages(limit=1)[0]
    assert row["text"] == "after"
    assert row["edited_ts"] == 1_700_000_999_000
    assert store.update_tg_message(make_message(404)) is False


def test_counts(store):
    store.insert_tg_message(make_message(1, sent_ts=1_000))
    store.insert_tg_message(make_message(2, sent_ts=2_000))
    store.insert_tg_message(make_message(3, sent_ts=3_000))
    assert store.tg_message_count(-1001234567890) == 3
    assert store.tg_today_count(2_000) == 2
    assert store.tg_last_message_at() == 3_000


def test_state_store(store):
    assert store.tg_get_state("chat_id") is None
    store.tg_set_state("chat_id", "-1001234567890")
    assert store.tg_get_state("chat_id") == "-1001234567890"
