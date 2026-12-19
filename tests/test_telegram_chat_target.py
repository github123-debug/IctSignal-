from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types, utils

from ict_signal.config import Settings
from ict_signal.tg_listener import TelegramGroupListener

CHANNEL = types.PeerChannel(3456789012)
CHAT_ID = -1003456789012
LINK = "https://web.telegram.org/k/#-3456789012"


def test_web_channel_id_is_normalized_for_all_consumers(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_LISTEN_CHAT", LINK)
    settings = Settings.from_env(tmp_path / "unused.env")
    assert int(settings.tg_listen_chat) == utils.get_peer_id(CHANNEL) == CHAT_ID
    assert utils.resolve_id(-3456789012)[1] == types.PeerChat


@pytest.mark.parametrize("target", ["@publicchat", "-3456789012", str(CHAT_ID), "123"])
def test_plain_targets_are_preserved(target):
    assert Settings(tg_listen_chat=target).tg_listen_chat == target


@pytest.mark.parametrize("target", [LINK + "_123", LINK + "?x", LINK.replace("/k/", "/a/"),
                                    LINK.replace(".org", ".org.example"), LINK.replace("https:", "http:")])
def test_unsupported_link_cannot_silently_select_a_dialog(target):
    with pytest.raises(ValueError, match="TG_LISTEN_CHAT"):
        Settings(tg_listen_chat=target)


@pytest.mark.asyncio
@pytest.mark.parametrize("exists", [False, True])
async def test_dialog_fallback_checks_the_marked_id_and_peer_kind(tmp_path, exists):
    listener = TelegramGroupListener(Settings(tg_listen_chat=LINK), None, tmp_path)
    wrong_peer = types.PeerChat(3456789012)

    async def dialogs(limit):
        yield SimpleNamespace(id=utils.get_peer_id(wrong_peer), entity=wrong_peer)
        if exists:
            yield SimpleNamespace(id=CHAT_ID, entity=CHANNEL)

    client = SimpleNamespace(get_entity=AsyncMock(return_value=wrong_peer), iter_dialogs=dialogs)
    if exists:
        assert await listener._resolve_entity(client) is CHANNEL
    else:
        with pytest.raises(ValueError):
            await listener._resolve_entity(client)
    client.get_entity.assert_awaited_once_with(CHAT_ID)
