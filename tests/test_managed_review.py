import json
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.maintenance import (
    MaintenanceError, REVIEW_CONFIRMATION, check_managed_review, pending_trade_warnings,
    reset_database, resolve_managed_review,
)
from ict_signal.storage import SignalStore
from ict_signal.trading import TradingError


FINGERPRINT = 'tg:-200:48'


class ReadOnlyExchange:
    def __init__(self):
        self.positions = [{'contract': 'BTC_USDT', 'size': '0'}]
        self.orders = []
        self.price_orders = []
        self.position_reads = 0

    async def get_positions(self):
        self.position_reads += 1
        return self.positions

    async def get_orders(self, status, contract, limit):
        assert (status, contract) == ('open', 'BTC_USDT')
        return self.orders

    async def get_price_orders(self, status, contract, limit):
        assert (status, contract) == ('open', 'BTC_USDT')
        return self.price_orders


@pytest.fixture
def store(tmp_path):
    with SignalStore(tmp_path / 'signals.db') as value:
        value.save_managed_trade('demo', {
            'fingerprint': FINGERPRINT, 'chat_id': -200, 'message_id': 48,
            'contract': 'BTC_USDT', 'direction': 'short', 'status': 'review',
            'state': 'review', 'filled_size': 340, 'requested_size': 340,
            'entry_order_id': 'entry-48', 'error': 'Live position disappeared',
        })
        value.save_channel_trade_record('demo', {
            'chat_id': -200, 'message_id': 48, 'sent_ts': 1000, 'text': 'signal',
        }, {}, recognition_status='identified', execution_status='pending')
        yield value


@pytest.mark.asyncio
async def test_review_closes_local_state_with_audit_then_allows_guarded_reset(store):
    key = FINGERPRINT + ':open'
    store.claim_trade_operation('demo', key, 'open', 'BTC_USDT', {'size': 340})
    store.finish_trade_operation('demo', key, 'unknown', {'error': 'timeout'})
    exchange = ReadOnlyExchange()
    assert pending_trade_warnings(store.connection)
    assert store.channel_trade_records('demo')[0]['can_review']
    checked = await check_managed_review(store, exchange, 'demo', FINGERPRINT)
    assert checked['can_resolve']
    assert store.managed_trades('demo')[0]['status'] == 'review'
    await resolve_managed_review(store, exchange, 'demo', FINGERPRINT, 'Verified exchange is flat')
    assert exchange.position_reads == 2
    state = store.managed_trades('demo')[0]
    assert state['status'] == 'closed'
    assert state['entry_order_id'] == 'entry-48'
    assert state['manual_review']['previous_error'] == 'Live position disappeared'
    operation = store.trade_operation('demo', key)
    assert operation['status'] == 'manually_resolved'
    assert operation['response'] == {'error': 'timeout'}
    assert not store.claim_trade_operation('demo', key, 'open', 'BTC_USDT', {})
    audit = json.loads(store.recent_trade_log()[0]['payload'])
    assert audit['operations'][0]['status'] == 'unknown'
    assert audit['note'] == 'Verified exchange is flat'
    view = store.channel_trade_records('demo')[0]
    assert view['execution_status'] == 'closed'
    assert not view['can_review'] and not view['can_delete']
    assert 'Verified exchange is flat' in view['reason']
    assert pending_trade_warnings(store.connection) == []
    result = reset_database(store)
    assert result['backup_file']


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [
    ('positions', [{'contract': 'BTC_USDT', 'size': '-1'}]),
    ('positions', [{'contract': 'BTC_USDT', 'size': '1'}, {'contract': 'BTC_USDT', 'size': '-1'}]),
    ('orders', [{'id': 'open-entry'}]),
    ('price_orders', [{'id': 'stop-order'}]),
    ('positions', None),
    ('positions', [{'contract': 'BTC_USDT'}]),
    ('positions', [{'contract': 'BTC_USDT', 'size': 'NaN'}]),
    ('orders', {'error': 'bad response'}),
    ('price_orders', [None]),
])
async def test_exposure_orders_or_incomplete_read_prevent_resolution(store, field, value):
    exchange = ReadOnlyExchange()
    setattr(exchange, field, value)
    with pytest.raises(MaintenanceError):
        await resolve_managed_review(store, exchange, 'demo', FINGERPRINT, 'checked')
    assert store.managed_trades('demo')[0]['status'] == 'review'
    assert store.recent_trade_log() == []


@pytest.mark.asyncio
async def test_confirmation_rechecks_exchange_and_blocks_new_exposure(store):
    exchange = ReadOnlyExchange()
    assert (await check_managed_review(store, exchange, 'demo', FINGERPRINT))['can_resolve']
    exchange.orders = [{'id': 'new-order'}]
    with pytest.raises(MaintenanceError, match='普通挂单'):
        await resolve_managed_review(store, exchange, 'demo', FINGERPRINT, 'checked')
    assert store.managed_trades('demo')[0]['status'] == 'review'


@pytest.mark.asyncio
async def test_review_does_not_resolve_other_trades_or_environments(store):
    for env, key in [('demo', 'tg:-200:480:open'), ('real', FINGERPRINT + ':open')]:
        store.claim_trade_operation(env, key, 'open', 'BTC_USDT', {})
        store.finish_trade_operation(env, key, 'unknown', {'error': 'timeout'})
    await resolve_managed_review(store, ReadOnlyExchange(), 'demo', FINGERPRINT, 'checked')
    assert store.trade_operation('demo', 'tg:-200:480:open')['status'] == 'unknown'
    assert store.trade_operation('real', FINGERPRINT + ':open')['status'] == 'unknown'
    assert pending_trade_warnings(store.connection)


@pytest.mark.asyncio
async def test_followup_operation_for_target_is_resolved_but_keeps_original_response(store):
    key = 'tg:-200:50:reduce:' + FINGERPRINT
    store.claim_trade_operation('demo', key, 'reduce', 'BTC_USDT', {'size': 10})
    store.finish_trade_operation('demo', key, 'unknown', {'error': 'timeout'})
    await resolve_managed_review(store, ReadOnlyExchange(), 'demo', FINGERPRINT, 'checked')
    assert store.trade_operation('demo', key)['status'] == 'manually_resolved'


def client_for(store, settings=None):
    app = create_app(settings or Settings(tg_listen_chat='-200'))
    app.state.dashboard.store = store
    app.state.dashboard.trade_client = ReadOnlyExchange()
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://testserver'), app.state.dashboard


@pytest.mark.asyncio
async def test_api_exposes_blocked_orders_and_requires_explicit_confirmation(store):
    client, data = client_for(store)
    status = (await client.get('/api/maintenance/status')).json()
    assert status['can_reset']
    assert status['reset_warnings']
    assert status['managed_reviews'][0]['fingerprint'] == FINGERPRINT
    payload = {'env': 'demo', 'fingerprint': FINGERPRINT}
    assert (await client.post('/api/maintenance/managed-trades/check', json=payload)).json()['can_resolve']
    for extra in [{}, {'confirmation': REVIEW_CONFIRMATION}, {'confirmation': REVIEW_CONFIRMATION, 'note': ' '}]:
        assert (await client.post('/api/maintenance/managed-trades/resolve', json={**payload, **extra})).status_code == 400
    payload.update(confirmation=REVIEW_CONFIRMATION, note='Manually checked exchange')
    assert (await client.post('/api/maintenance/managed-trades/resolve', json=payload)).status_code == 200
    assert (await client.get('/api/maintenance/status')).json()['can_reset']
    assert (await client.post('/api/maintenance/managed-trades/resolve', json=payload)).status_code == 409


@pytest.mark.parametrize('field', ['trading_enabled', 'auto_trade_enabled'])
@pytest.mark.asyncio
async def test_api_refuses_review_with_trading_enabled(store, field):
    settings = replace(Settings(), **{field: True})
    client, data = client_for(store, settings)
    response = await client.post('/api/maintenance/managed-trades/check', json={'env': 'demo', 'fingerprint': FINGERPRINT})
    assert response.status_code == 409
    assert data.trade_client.position_reads == 0


@pytest.mark.asyncio
async def test_api_rejects_cross_origin_wrong_environment_and_missing_credentials(store):
    client, data = client_for(store)
    payload = {'env': 'demo', 'fingerprint': FINGERPRINT}
    assert (await client.post('/api/maintenance/managed-trades/check', json=payload,
                             headers={'Origin': 'https://example.com'})).status_code == 403
    assert (await client.post('/api/maintenance/managed-trades/check', json={**payload, 'env': 'real'})).status_code == 409
    data.trade_client = None
    assert (await client.post('/api/maintenance/managed-trades/check', json=payload)).status_code == 503
    assert store.managed_trades('demo')[0]['status'] == 'review'


@pytest.mark.asyncio
async def test_api_exchange_failure_preserves_review(store):
    class UnavailableExchange(ReadOnlyExchange):
        async def get_positions(self):
            raise TradingError('Cannot read exchange')

    client, data = client_for(store)
    data.trade_client = UnavailableExchange()
    response = await client.post('/api/maintenance/managed-trades/check', json={'env': 'demo', 'fingerprint': FINGERPRINT})
    assert response.status_code == 502
    assert store.managed_trades('demo')[0]['status'] == 'review'
