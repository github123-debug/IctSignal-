from pathlib import Path

import pytest

from ict_signal.config import Settings
from ict_signal.tg_listener import parse_proxy, session_file


def test_parse_proxy_http_with_credentials():
    proxy = parse_proxy("http://user:p%40ss@127.0.0.1:7890")
    assert proxy == {
        "proxy_type": "http",
        "addr": "127.0.0.1",
        "port": 7890,
        "username": "user",
        "password": "p@ss",
        "rdns": True,
    }


def test_parse_proxy_defaults():
    assert parse_proxy(None) is None
    assert parse_proxy("") is None
    socks = parse_proxy("socks5://127.0.0.1")
    assert socks is not None
    assert socks["port"] == 1080
    http = parse_proxy("http://127.0.0.1")
    assert http is not None
    assert http["port"] == 8080


def test_parse_proxy_rejects_unknown_scheme():
    with pytest.raises(ValueError):
        parse_proxy("ftp://127.0.0.1:21")


def test_session_file_adds_extension(tmp_path):
    settings = Settings(tg_session_path=tmp_path / "tg_listener")
    assert session_file(settings, tmp_path) == tmp_path / "tg_listener.session"
    settings = Settings(tg_session_path=tmp_path / "custom.session")
    assert session_file(settings, tmp_path) == tmp_path / "custom.session"


def test_listen_enabled_requires_credentials():
    with pytest.raises(ValueError, match="TG_LISTEN_ENABLED"):
        Settings(tg_listen_enabled=True).validate()


def test_backfill_limit_bounds():
    Settings(tg_backfill_limit=0).validate()
    Settings(tg_backfill_limit=500).validate()
    with pytest.raises(ValueError, match="TG_BACKFILL_LIMIT"):
        Settings(tg_backfill_limit=501).validate()
    with pytest.raises(ValueError, match="TG_BACKFILL_LIMIT"):
        Settings(tg_backfill_limit=-1).validate()


def test_invalid_api_id_and_proxy():
    with pytest.raises(ValueError, match="TG_API_ID"):
        Settings(tg_api_id=-5).validate()
    with pytest.raises(ValueError, match="TG_PROXY"):
        Settings(tg_proxy="ftp://127.0.0.1").validate()
    Settings(tg_proxy="http://127.0.0.1:7890").validate()


def test_from_env_accepts_empty_optional_numbers(tmp_path, monkeypatch):
    for name in (
        "TG_API_ID",
        "TG_BACKFILL_LIMIT",
        "TG_LISTEN_ENABLED",
        "TG_PROXY",
        "TG_API_HASH",
        "TG_LISTEN_CHAT",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env(tmp_path / "missing.env")
    assert settings.tg_api_id == 0
    assert settings.tg_backfill_limit == 200
    assert settings.tg_listen_enabled is False
    assert settings.tg_session_path == Path("data/tg_listener.session")


def test_from_env_parses_group_listener_values(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_API_ID", "123456")
    monkeypatch.setenv("TG_API_HASH", "abcdef")
    monkeypatch.setenv("TG_LISTEN_CHAT", "@mygroup")
    monkeypatch.setenv("TG_BACKFILL_LIMIT", "50")
    monkeypatch.setenv("TG_PROXY", "http://127.0.0.1:7890")
    settings = Settings.from_env(tmp_path / "missing.env")
    assert settings.tg_api_id == 123456
    assert settings.tg_api_hash == "abcdef"
    assert settings.tg_listen_chat == "@mygroup"
    assert settings.tg_backfill_limit == 50
    assert settings.tg_proxy == "http://127.0.0.1:7890"
