import sqlite3

import pytest

from ict_signal.cli import _parser, _reset_local_data
from ict_signal.config import Settings
from ict_signal.maintenance import BUSINESS_TABLES
from ict_signal.storage import SignalStore


CONFIRMATION = "我已停止监控台并确认重置数据库"


def settings_for(path, **overrides):
    return Settings(database_path=path, **overrides)


def add_local_data(store, *, managed_status=None, operation_status=None):
    store.insert_tg_message({"chat_id": -200, "message_id": 50, "sent_ts": 1000, "text": "local message"})
    store.record_trade_log("demo", "agent_decision", "ETH_USDT", {"message_id": 50})
    if managed_status:
        store.save_managed_trade("demo", {
            "fingerprint": "tg:-200:50", "chat_id": -200, "message_id": 50,
            "contract": "ETH_USDT", "direction": "short", "status": managed_status,
            "state": "pending_entry", "entry_order_id": "entry-order",
        })
    if operation_status:
        store.claim_trade_operation("demo", "tg:-200:50:open", "open", "ETH_USDT", {"size": 1})
        store.finish_trade_operation("demo", "tg:-200:50:open", operation_status, {"id": "entry-order"})


def test_parser_exposes_local_data_reset_command():
    args = _parser().parse_args(["reset-local-data"])
    assert args.command == "reset-local-data"


def test_reset_decline_keeps_data_and_does_not_create_backup(tmp_path, monkeypatch):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    with pytest.raises(SystemExit, match="确认文字不匹配"):
        _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 1
        assert store.recent_trade_log()
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("status", ["pending", "open", "review", "unknown"])
def test_confirmed_reset_clears_unfinished_managed_trade(tmp_path, monkeypatch, status):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store, managed_status=status)
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)
    _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 0
        assert store.managed_trades("demo") == []
    with sqlite3.connect(next((tmp_path / "backups").glob("*.sqlite3"))) as backup:
        assert backup.execute('SELECT status FROM managed_trades').fetchone()[0] == status


@pytest.mark.parametrize("status", ["submitting", "unknown"])
def test_confirmed_reset_clears_uncertain_exchange_operation(tmp_path, monkeypatch, status):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store, operation_status=status)
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)
    _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 0
        assert store.trade_operation("demo", "tg:-200:50:open") is None


@pytest.mark.parametrize("field", ["trading_enabled", "auto_trade_enabled"])
def test_confirmed_reset_allows_enabled_trading_switch(tmp_path, field, monkeypatch):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store, managed_status="review", operation_status="unknown")
        store.record_auto_trade('legacy', 'ETH', 'short', 'ETH_USDT', 1, status='open')
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)
    _reset_local_data(settings_for(path, **{field: True}))
    with SignalStore(path) as store:
        for table in BUSINESS_TABLES:
            assert store.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


def test_reset_backs_up_then_clears_local_channel_and_trade_data(tmp_path, monkeypatch, capsys):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store)
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)

    _reset_local_data(settings_for(path))

    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 0
        assert store.recent_trade_log() == []
        assert store.managed_trades("demo") == []
        assert store.message_was_cleared(-200, 50)
    backups = list((tmp_path / "backups").glob("*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as connection:
        assert connection.execute("SELECT COUNT(*) FROM tg_messages").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM trade_log").fetchone()[0] == 1
    output = capsys.readouterr().out
    assert "本地业务数据已清空" in output
    assert "备份文件" in output


def test_reset_clears_all_business_tables_and_preserves_replay_boundary(tmp_path, monkeypatch):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store, managed_status="missed", operation_status="success")
        store.record_auto_trade("legacy", "ETH", "short", "ETH_USDT", 1, status="closed")
        store.claim_agent_message("demo", -200, 50)
        store.finish_agent_message("demo", -200, 50, "ignored", None, {"status": "ignored"})
        message = {"chat_id": -200, "message_id": 50, "sent_ts": 1000, "text": "local signal"}
        store.save_channel_trade_record("demo", message, {}, recognition_status="identified",
                                        execution_status="closed")
        store.automation.enqueue("demo", {**message, "message_id": 80})
        store.automation.alert("demo", "sample", "local alert")
        store.tg_set_state("chat_id", "-200")
        store.connection.execute(
            'INSERT INTO deleted_channel_trade_records(env,chat_id,message_id) VALUES (?,?,?)',
            ("demo", -200, 70),
        )
        store.connection.commit()
        for table in BUSINESS_TABLES:
            assert store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)
    _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        for table in BUSINESS_TABLES:
            assert store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert store.message_was_cleared(-200, 80)
        assert not store.claim_agent_message("demo", -200, 80)
        assert not store.automation.enqueue("demo", {**message, "message_id": 80})
        assert store.claim_agent_message("demo", -200, 81)
    backup = next((tmp_path / "backups").glob("*.sqlite3"))
    with sqlite3.connect(backup) as connection:
        for table in BUSINESS_TABLES:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0


def test_backup_failure_keeps_original_records(tmp_path, monkeypatch):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store)
    monkeypatch.setattr("builtins.input", lambda _prompt: CONFIRMATION)

    def fail_backup(*_args):
        raise OSError("No space")

    monkeypatch.setattr("ict_signal.maintenance.backup_database", fail_backup)
    with pytest.raises(SystemExit, match="未完成重置"):
        _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 1
        assert store.recent_trade_log()
        assert not store.message_was_cleared(-200, 50)


def test_reset_without_interactive_confirmation_keeps_records(tmp_path, monkeypatch):
    path = tmp_path / "signals.db"
    with SignalStore(path) as store:
        add_local_data(store)

    def no_input(_prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_input)
    with pytest.raises(SystemExit, match="未完成确认"):
        _reset_local_data(settings_for(path))
    with SignalStore(path) as store:
        assert store.tg_message_count(-200) == 1
