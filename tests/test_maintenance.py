import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, patch

import psutil
import pytest
from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import ProcessController, create_app
from ict_signal.maintenance import BUSINESS_TABLES, MaintenanceError, clear_history, reset_database
from ict_signal.storage import SignalStore
from ict_signal.trade_records import record_channel_signal

MESSAGE = {'chat_id': -10077, 'message_id': 7, 'sent_ts': 1800000000010,
           'text': '#BTC 多\n入场位:59400-59000\n止损位:58500\n目标位:60000-61000-62000\n杠杆+仓位：100X+2%'}


@pytest.fixture
def store(tmp_path):
    instance = SignalStore(tmp_path / 'state.db')
    yield instance
    instance.close()


def populate(store):
    store.insert_tg_message(MESSAGE)
    store.insert_tg_message({**MESSAGE, 'chat_id': -10088, 'message_id': 11})
    record_channel_signal(store, 'demo', MESSAGE)
    store.claim_agent_message('demo', -10077, 7)
    store.finish_agent_message('demo', -10077, 7, 'identified', {}, {'status': 'identified'})
    store.record_trade_log('demo', 'agent_decision', 'BTC_USDT', {})


def test_clear_current_channel_retains_other_history_records_and_idempotency(store):
    populate(store)
    result = clear_history(store, -10077)
    assert result['deleted_counts'] == {'tg_messages': 1}
    assert store.tg_message_count(-10077) == 0
    assert store.tg_message_count(-10088) == 1
    assert len(store.channel_trade_records('demo')) == 1
    assert len(store.recent_trade_log()) == 1
    assert not store.claim_agent_message('demo', -10077, 7)
    assert not store.insert_tg_message(MESSAGE)
    assert not store.insert_tg_message({**MESSAGE, 'message_id': 6})
    assert not record_channel_signal(store, 'real', MESSAGE)
    assert store.insert_tg_message({**MESSAGE, 'message_id': 8})
    backup = store.path.parent / 'backups' / result['backup_file']
    with sqlite3.connect(backup) as connection:
        assert connection.execute('SELECT COUNT(*) FROM tg_messages').fetchone()[0] == 2


def test_reset_business_data_preserves_configuration_session_and_clear_boundaries(store, tmp_path):
    populate(store)
    config = tmp_path / '.env'
    session = tmp_path / 'tg_listener.session'
    config.write_text('KEEP=true', encoding='utf-8')
    session.write_bytes(b'private-session')
    result = reset_database(store)
    for table in BUSINESS_TABLES:
        assert store.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
    assert config.read_text() == 'KEEP=true' and session.read_bytes() == b'private-session'
    assert not store.insert_tg_message(MESSAGE)
    assert not store.claim_agent_message('real', -10077, 7)
    assert not record_channel_signal(store, 'demo', MESSAGE)
    assert store.insert_tg_message({**MESSAGE, 'message_id': 8})
    assert (tmp_path / 'backups' / result['backup_file']).exists()
    # Migration/reopen must not restore deleted history or lose the safety boundary.
    reopened = SignalStore(store.path)
    try:
        assert not reopened.insert_tg_message(MESSAGE)
    finally:
        reopened.close()


@pytest.mark.parametrize('status', ['pending', 'open', 'review', 'unknown'])
def test_reset_refuses_unresolved_managed_trades(store, status):
    populate(store)
    store.save_managed_trade('real', {'fingerprint': 'tg:-10077:7', 'chat_id': -10077,
        'message_id': 7, 'contract': 'BTC_USDT', 'direction': 'long', 'status': status})
    with pytest.raises(MaintenanceError):
        reset_database(store)
    assert store.tg_message_count() == 2
    assert not list(store.path.parent.glob('backups/*'))


def test_reset_refuses_unknown_submission(store):
    store.claim_trade_operation('demo', 'op1', 'open', 'BTC_USDT', {})
    with pytest.raises(MaintenanceError):
        reset_database(store)


def test_backup_failure_aborts_without_deleting(store):
    populate(store)
    with patch('ict_signal.maintenance.backup_database', side_effect=OSError('disk full')):
        with pytest.raises(OSError):
            clear_history(store, -10077)
    assert store.tg_message_count() == 2
    assert not store.message_was_cleared(-10077, 7)


def test_reset_transaction_rolls_back_on_partial_delete_failure(store):
    populate(store)
    store.connection.execute("CREATE TRIGGER stop_reset BEFORE DELETE ON trade_log BEGIN SELECT RAISE(ABORT,'no'); END")
    store.connection.commit()
    with pytest.raises(sqlite3.Error):
        reset_database(store)
    assert store.tg_message_count() == 2
    assert not store.message_was_cleared(-10077, 7)


def settings_for(tmp_path, **overrides):
    return Settings(database_path=tmp_path / 'api.db', tg_listen_chat='-10077', **overrides)


def test_api_confirmation_noop_on_wrong_phrase_and_scope(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings, workspace=tmp_path)
    with SignalStore(settings.database_path) as store, TestClient(app) as client:
        populate(store)
        assert client.get('/api/maintenance/status').json()['can_clear']
        assert client.post('/api/maintenance/clear-history', json={'confirmation': 'wrong'}).status_code == 400
        assert store.tg_message_count() == 2
        assert client.post('/api/maintenance/clear-history', json={'confirmation': '清空历史消息'},
                           headers={'Origin': 'https://attacker.test'}).status_code == 403
        response = client.post('/api/maintenance/clear-history', json={'confirmation': '清空历史消息'})
        assert response.status_code == 200
        assert response.json()['backup_file'].endswith('.sqlite3')
        assert store.tg_message_count(-10077) == 0
        assert store.tg_message_count(-10088) == 1


def test_reset_api_blocks_scanner_and_active_trade_then_resets_temp_db(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings, workspace=tmp_path)
    with SignalStore(settings.database_path) as store, TestClient(app) as client:
        data = app.state.dashboard
        populate(store)
        with patch.object(data.process, 'assert_stopped', side_effect=MaintenanceError('scanner active')):
            assert not client.get('/api/maintenance/status').json()['can_reset']
            assert client.post('/api/maintenance/reset', json={'confirmation': '重置数据库'}).status_code == 409
        assert store.tg_message_count() == 2
        response = client.post('/api/maintenance/reset', json={'confirmation': '重置数据库'})
        assert response.status_code == 200
        assert not response.json()['listener_restarted']
        assert store.tg_message_count() == 0
        assert client.get('/api/trade/records').json() == []


def test_trading_enabled_blocks_both_maintenance_operations_without_private_api(tmp_path):
    settings = settings_for(tmp_path, trading_enabled=True, gate_demo_api_key='dummy', gate_demo_api_secret='dummy')
    with patch('ict_signal.dashboard.GateFuturesClient') as gate:
        gate.return_value.close = AsyncMock()
        app = create_app(settings, workspace=tmp_path)
        with TestClient(app) as client:
            for route, phrase in [('clear-history', '清空历史消息'), ('reset', '重置数据库')]:
                assert client.post('/api/maintenance/' + route, json={'confirmation': phrase}).status_code == 409
            assert not client.get('/api/maintenance/status').json()['can_clear']
            gate.return_value.get_account.assert_not_called()


@pytest.mark.parametrize('route,phrase,should_restart', [
    ('clear-history', '清空历史消息', True), ('reset', '重置数据库', False),
])
def test_listener_pauses_before_delete_and_only_clear_resumes(tmp_path, route, phrase, should_restart):
    settings = settings_for(tmp_path)
    app = create_app(settings, workspace=tmp_path)
    calls = []
    class Listener:
        running = True
        def status(self):
            return {'chat_id': -10077, 'running': self.running}
        async def stop(self):
            calls.append('stop')
            self.running = False
        async def start(self):
            calls.append('start')
            self.running = True
    listener = Listener()
    with SignalStore(settings.database_path) as store, TestClient(app) as client:
        populate(store)
        data = app.state.dashboard
        data.listener = listener
        response = client.post('/api/maintenance/' + route, json={'confirmation': phrase})
        assert response.status_code == 200
        assert calls == (['stop', 'start'] if should_restart else ['stop'])
        assert response.json()['listener_restarted'] is should_restart
        assert store.tg_message_count(-10077) == 0


def test_malformed_scanner_pid_does_not_allow_reset(tmp_path):
    controller = ProcessController(tmp_path)
    controller.data_dir.mkdir()
    controller.pid_path.write_text('invalid', encoding='ascii')
    with pytest.raises(MaintenanceError):
        controller.assert_stopped()


def test_process_access_denial_is_not_treated_as_stopped(tmp_path):
    controller = ProcessController(tmp_path)
    controller.data_dir.mkdir()
    controller.pid_path.write_text('1234', encoding='ascii')
    with patch('ict_signal.dashboard.psutil.Process', side_effect=psutil.AccessDenied(1234)):
        with pytest.raises(MaintenanceError):
            controller.assert_stopped()
