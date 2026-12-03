import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.storage import SignalStore
from ict_signal.trade_records import extract_signal_preview, record_channel_signal
from ict_signal.llm import LLMClient
from ict_signal.autotrade import MessageTrader
from ict_signal.trading import TradeIntent

SAMPLE = '''⭐️1203-01
#BTC 多📈
📍入场位: 59400-59000
❌ 止损位:  58500
🎯目标位: 60000-61000-62000
⚙️杠杆+仓位：100X+2%
（短线盈利自行减仓或推保护）'''
MESSAGE = {'chat_id': -10077, 'message_id': 7, 'sent_ts': 1800000000010, 'text': SAMPLE}


@pytest.fixture
def store(tmp_path):
    instance = SignalStore(tmp_path / 'records.db')
    yield instance
    instance.close()


def test_exact_sample_is_record_preview_not_an_exchange_order():
    result = extract_signal_preview(SAMPLE)
    assert result['signal_code'] == '1203-01'
    assert result['contract'] == 'BTC_USDT' and result['direction'] == 'long'
    assert (result['entry_min'], result['entry_max']) == (59000, 59400)
    assert result['price'] is None
    assert result['sl'] == 58500
    assert result['take_profits'] == [60000, 61000, 62000]
    assert result['leverage'] == 100 and result['position_pct'] == 2
    assert 'requires_review' not in result or result['requires_review'] is False
    assert extract_signal_preview('短线盈利自行减仓或推保护') is None


def test_signal_is_saved_without_trading_and_deduplicated(store):
    assert record_channel_signal(store, 'demo', MESSAGE)
    assert record_channel_signal(store, 'demo', MESSAGE)
    records = store.channel_trade_records('demo')
    assert len(records) == 1
    row = records[0]
    assert row['recognition_status'] == 'pending_model'
    assert row['execution_status'] == 'not_submitted'
    assert row['fill_status'] == 'not_submitted'
    assert row['filled_size'] is None and row['entry_order_id'] is None
    assert row['raw_text'] == SAMPLE and store.channel_trade_records('real') == []


def test_only_unsubmitted_record_without_managed_trade_can_be_deleted(store):
    record_channel_signal(store, 'demo', MESSAGE)
    record_id = store.channel_trade_records('demo')[0]['id']
    assert store.delete_unsubmitted_channel_trade_record('demo', record_id)
    assert store.channel_trade_records('demo') == []
    assert not record_channel_signal(store, 'demo', MESSAGE)

    # A later distinct message may create a new record.
    later = {**MESSAGE, 'message_id': MESSAGE['message_id'] + 1,
             'sent_ts': MESSAGE['sent_ts'] + 60_000}
    assert record_channel_signal(store, 'demo', later)
    record_id = store.channel_trade_records('demo')[0]['id']
    store.save_channel_trade_record('demo', later, {}, recognition_status='identified',
        execution_status='pending', reason='submitted')
    assert not store.delete_unsubmitted_channel_trade_record('demo', record_id)
    assert len(store.channel_trade_records('demo')) == 1

    failed = {**later, 'message_id': later['message_id'] + 1,
              'sent_ts': later['sent_ts'] + 60_000}
    store.save_channel_trade_record('demo', failed, {}, recognition_status='error',
        execution_status='error', reason='明确执行失败')
    failed_id = next(row['id'] for row in store.channel_trade_records('demo')
                     if row['message_id'] == failed['message_id'])
    assert store.delete_unsubmitted_channel_trade_record('demo', failed_id)
    assert all(row['message_id'] != failed['message_id'] for row in store.channel_trade_records('demo'))


def test_unsubmitted_record_with_managed_trade_cannot_be_deleted(store):
    record_channel_signal(store, 'demo', MESSAGE)
    record_id = store.channel_trade_records('demo')[0]['id']
    store.save_managed_trade('demo', {'fingerprint': 'tg:-10077:7', 'chat_id': -10077,
        'message_id': 7, 'contract': 'BTC_USDT', 'direction': 'long', 'status': 'pending'})
    assert not store.delete_unsubmitted_channel_trade_record('demo', record_id)
    assert len(store.channel_trade_records('demo')) == 1


def test_template_reindex_does_not_overwrite_agent_identification(store):
    record_channel_signal(store, 'demo', MESSAGE)
    store.save_channel_trade_record('demo', MESSAGE, {'action': 'open', 'contract': 'BTC_USDT'},
        recognition_status='identified', execution_status='disabled', reason='no submission')
    record_channel_signal(store, 'demo', MESSAGE)
    row = store.channel_trade_records('demo')[0]
    assert row['recognition_status'] == 'identified'
    assert row['execution_status'] == 'disabled'
    assert row['entry_min'] == 59000 and row['entry_max'] == 59400


@pytest.mark.parametrize('filled,status,expected', [(0, 'pending', 'unfilled'),
    (2, 'open', 'partial'), (10, 'open', 'filled'), (0, 'unknown', 'unknown')])
def test_submission_is_not_reported_as_a_fill(store, filled, status, expected):
    record_channel_signal(store, 'demo', MESSAGE)
    state = {'fingerprint': 'tg:-10077:7', 'chat_id': -10077, 'message_id': 7,
        'contract': 'BTC_USDT', 'direction': 'long', 'status': status,
        'entry_order_id': '123', 'requested_size': 10, 'filled_size': filled}
    store.save_managed_trade('demo', state)
    row = store.channel_trade_records('demo')[0]
    assert row['fill_status'] == expected and row['entry_order_id'] == '123'


def test_closed_position_keeps_original_entry_fill_history(store):
    record_channel_signal(store, 'demo', MESSAGE)
    store.save_managed_trade('demo', {'fingerprint': 'tg:-10077:7', 'chat_id': -10077,
        'message_id': 7, 'contract': 'BTC_USDT', 'direction': 'long', 'status': 'closed',
        'entry_order_id': '123', 'requested_size': 10, 'filled_size': 0, 'entry_filled_size': 10})
    row = store.channel_trade_records('demo')[0]
    assert row['fill_status'] == 'filled' and row['filled_size'] == 10
    assert row['execution_status'] == 'closed'


def test_dashboard_deletes_only_unsubmitted_trade_records(tmp_path):
    path = tmp_path / 'records.db'
    with SignalStore(path) as store:
        record_channel_signal(store, 'demo', MESSAGE)
        second_message = {**MESSAGE, 'message_id': MESSAGE['message_id'] + 1}
        record_channel_signal(store, 'demo', second_message)
        store.save_channel_trade_record('demo', second_message, {},
            recognition_status='identified', execution_status='pending', reason='submitted')
        first_id, current_id = [row['id'] for row in store.channel_trade_records('demo')][::-1]
    settings = Settings(database_path=path, trading_env='demo')
    with TestClient(create_app(settings, workspace=tmp_path)) as client:
        response = client.delete(f'/api/trade/records/{first_id}')
        assert response.status_code == 200
        assert [row['id'] for row in client.get('/api/trade/records').json()] == [current_id]
        response = client.delete(f'/api/trade/records/{current_id}')
        assert response.status_code == 409
        assert len(client.get('/api/trade/records').json()) == 1


def test_disabled_dashboard_shows_existing_message_without_gate_or_llm_calls(tmp_path):
    path = tmp_path / 'records.db'
    with SignalStore(path) as store:
        store.insert_tg_message(MESSAGE)
    settings = Settings(database_path=path, tg_listen_chat='-10077')
    with patch('ict_signal.dashboard.GateFuturesClient') as gate, patch('ict_signal.dashboard.LLMClient') as llm:
        with TestClient(create_app(settings, workspace=tmp_path)) as client:
            response = client.get('/api/trade/records')
            assert response.status_code == 200
            row = response.json()[0]
            assert row['contract'] == 'BTC_USDT'
            assert row['execution_status'] == row['fill_status'] == 'not_submitted'
            assert client.get('/api/trade/account').status_code == 503
            assert 'tradeRecordsBody' in client.get('/').text
        gate.assert_not_called()
        llm.assert_not_called()


@pytest.mark.asyncio
async def test_entry_range_is_preserved_without_guessing_single_order_price():
    client = LLMClient('https://example.test/v1', 'dummy', 'dummy')
    try:
        intent = client._to_intent({'is_trading': True, 'action': 'open', 'contract': 'BTC_USDT',
            'direction': 'long', 'entry_min': 59000, 'entry_max': 59400,
            'order_type': 'limit', 'confidence': 0.99}, SAMPLE)
        assert not intent.requires_review and intent.action == 'open'
        assert intent.price is None and intent.order_type is None
        assert intent.entry_min == 59000 and intent.entry_max == 59400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_recognition_only_creates_record_without_any_gate_operation(store, monkeypatch):
    monkeypatch.setattr('ict_signal.autotrade.time.time', lambda: 1800000000)
    settings = Settings(tg_listen_chat='-10077', trading_enabled=False, auto_trade_enabled=False)
    llm = AsyncMock()
    llm.last_usage = {}
    llm.classify.return_value = TradeIntent(True, 'open', 'BTC_USDT', direction='long',
        price=59400, confidence=0.99, sl=58500, order_type='limit')
    executor = AsyncMock()
    trader = MessageTrader(settings, store, llm, executor, recognize_only=True)
    result = await trader.handle(MESSAGE)
    assert result['status'] == 'identified'
    assert store.channel_trade_records('demo')[0]['execution_status'] == 'not_submitted'
    executor.execute.assert_not_called()
    executor.reconcile.assert_not_called()
    executor.context.assert_not_called()
