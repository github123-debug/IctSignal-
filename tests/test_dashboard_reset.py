import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.maintenance import BUSINESS_TABLES
from ict_signal.storage import SignalStore


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [False, True])
async def test_reset_only_requires_confirmation_with_pending_records_and_enabled_trading(tmp_path, enabled):
    with SignalStore(tmp_path / 'signals.db') as store:
        store.insert_tg_message({'chat_id': -200, 'message_id': 48, 'sent_ts': 1000, 'text': 'signal'})
        store.save_managed_trade('real', {
            'fingerprint': 'tg:-200:48', 'chat_id': -200, 'message_id': 48,
            'contract': 'BTC_USDT', 'direction': 'short', 'status': 'review', 'state': 'review',
        })
        store.record_auto_trade('legacy', 'ETH', 'short', 'ETH_USDT', 1, status='open')
        store.claim_trade_operation('real', 'tg:-200:48:open', 'open', 'BTC_USDT', {})
        store.finish_trade_operation('real', 'tg:-200:48:open', 'unknown', {'error': 'timeout'})
        app = create_app(Settings(trading_enabled=enabled, auto_trade_enabled=enabled, tg_listen_chat='-200'))
        data = app.state.dashboard
        data.store = store
        events = []

        async def stop_listener():
            events.append('listener_stopped')
            data.listener.running = False

        async def stop_trader():
            events.append('trader_stopped')

        data.listener = SimpleNamespace(running=True, stop=AsyncMock(side_effect=stop_listener),
                                        start=AsyncMock(), status=lambda: {'chat_id': -200})
        data.trader = SimpleNamespace(_monitor_task=object(), stop=AsyncMock(side_effect=stop_trader), start=AsyncMock())
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://testserver') as client:
            status = (await client.get('/api/maintenance/status')).json()
            assert status['can_reset'] and status['reset_blockers'] == []
            assert len(status['reset_warnings']) == 3
            assert not status['can_review']  # No exchange credentials are needed to reset.
            for confirmation in [None, 'no']:
                response = await client.post('/api/maintenance/reset', json={'confirmation': confirmation})
                assert response.status_code == 400
                assert store.tg_message_count(-200) == 1
                assert events == []
            assert not (tmp_path / 'backups').exists()
            response = await client.post('/api/maintenance/reset', json={'confirmation': '重置数据库'})
            assert response.status_code == 200
            assert response.json()['listener_restarted'] is False
            assert events == ['listener_stopped', 'trader_stopped']
            for table in BUSINESS_TABLES:
                assert store.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
            assert store.message_was_cleared(-200, 48)
            data.listener.start.assert_not_awaited()
            data.trader.start.assert_not_awaited()

            async def start_listener():
                data.listener.running = True
                return {'running': True}

            data.listener.start.side_effect = start_listener
            response = await client.post('/api/tg/listener/start')
            assert response.status_code == 200
            data.trader.start.assert_awaited_once()
        with sqlite3.connect(next((tmp_path / 'backups').glob('*.sqlite3'))) as backup:
            assert backup.execute('SELECT status FROM managed_trades').fetchone()[0] == 'review'
            assert backup.execute('SELECT status FROM trade_operations').fetchone()[0] == 'unknown'


@pytest.mark.asyncio
async def test_failed_backup_preserves_records_and_restores_background_tasks(tmp_path, monkeypatch):
    with SignalStore(tmp_path / 'signals.db') as store:
        store.insert_tg_message({'chat_id': -200, 'message_id': 48, 'sent_ts': 1000, 'text': 'signal'})
        app = create_app(Settings(trading_enabled=True, auto_trade_enabled=True))
        data = app.state.dashboard
        data.store = store
        data.listener = SimpleNamespace(running=True, stop=AsyncMock(), start=AsyncMock(), status=lambda: {})
        data.trader = SimpleNamespace(_monitor_task=object(), stop=AsyncMock(), start=AsyncMock())

        def fail_backup(*_args):
            raise OSError('No space')

        monkeypatch.setattr('ict_signal.maintenance.backup_database', fail_backup)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://testserver') as client:
            response = await client.post('/api/maintenance/reset', json={'confirmation': '重置数据库'})
            assert response.status_code == 409
        assert store.tg_message_count(-200) == 1
        data.listener.start.assert_awaited_once()
        data.trader.start.assert_awaited_once()
