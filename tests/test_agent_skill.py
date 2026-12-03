import json
import sqlite3

import httpx
import pytest

from ict_signal.agent_skill import (
    HISTORY_LIMIT, HISTORY_TEXT_LIMIT, MESSAGE_LIMIT, SKILL_PATH, TRADE_LIMIT,
    compact_context, load_channel_skill, skill_version,
)
from ict_signal.llm import LLMClient, LLMError, SYSTEM_PROMPT


def test_existing_decision_database_migrates_without_losing_history(tmp_path):
    from ict_signal.storage import SignalStore
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as connection:
        connection.executescript('''
            CREATE TABLE agent_decisions (env TEXT, chat_id INTEGER, message_id INTEGER,
                status TEXT, intent TEXT, result TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(env,chat_id,message_id));
            INSERT INTO agent_decisions(env,chat_id,message_id,status) VALUES ('demo',-100,1,'ignored');
        ''')
    store = SignalStore(path)
    try:
        assert store.recent_agent_decisions('demo')[0]['message_id'] == 1
        assert store.recent_agent_decisions('demo')[0]['llm_metadata'] is None
        store.claim_agent_message('demo', -100, 2)
        store.finish_agent_message('demo', -100, 2, 'ignored', None, {'status': 'ignored'},
                                   {'skill_version': 'v1', 'prompt_tokens': 20})
        row = next(row for row in store.recent_agent_decisions('demo') if row['message_id'] == 2)
        assert json.loads(row['llm_metadata'])['prompt_tokens'] == 20
    finally:
        store.close()


def test_skill_is_project_file_and_loaded_once():
    assert SKILL_PATH.is_file()
    assert SYSTEM_PROMPT == SKILL_PATH.read_text(encoding='utf-8').strip()
    assert load_channel_skill() is load_channel_skill()
    assert len(skill_version()) == 16
    for action in ('open', 'limit', 'market', 'reduce', 'close', 'review'):
        assert action in SYSTEM_PROMPT


def large_context():
    position = {'contract': 'ETH_USDT', 'size': 10, 'entry_price': '1620',
                'mark_price': '1630', 'mode': 'single', 'unnecessary_api_payload': 'x' * 2000}
    return {
        'env': 'demo', 'chat_id': -100,
        'managed_trades': [{'fingerprint': 'tg:-100:1', 'message_id': 1,
            'contract': 'ETH_USDT', 'direction': 'long', 'status': 'open',
            'entry_price': 1620, 'filled_size': 10, 'live_position': position,
            'operation_requests': 'x' * 2000}],
        'positions': [position],
        'history': [{'message_id': i, 'text': 'history ' * 150,
                     'sender_name': 'channel', 'received_at': 'unused'} for i in range(1, 21)],
        'reply': {'message_id': 1, 'text': 'original signal'},
        'reply_to_message_id': 1, 'account_secret': 'do-not-send',
    }


def test_bounded_whitelisted_context_reduces_payload_without_losing_targets():
    raw = large_context()
    result = compact_context(raw)
    assert len(result['history']) == HISTORY_LIMIT
    assert all(len(row['text']) <= HISTORY_TEXT_LIMIT for row in result['history'])
    assert result['reply']['message_id'] == 1
    assert all(row['message_id'] != 1 for row in result['history'])
    assert result['managed_trades'][0]['fingerprint'] == 'tg:-100:1'
    assert result['managed_trades'][0]['live_position']['size'] == 10
    assert 'positions' not in result
    serialized = json.dumps(result)
    assert 'do-not-send' not in serialized and 'unnecessary_api_payload' not in serialized
    assert len(serialized) < len(json.dumps(raw)) * 0.3
    assert len(raw['history']) == 20  # compaction does not change the original record


@pytest.mark.asyncio
async def test_stable_skill_prefix_usage_metadata_and_sparse_output():
    captured = []
    def transport(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            'choices': [{'message': {'content': json.dumps({
                'is_trading': False, 'action': 'ignore', 'confidence': 1})}}],
            'usage': {'prompt_tokens': 800, 'completion_tokens': 15, 'total_tokens': 815,
                      'prompt_tokens_details': {'cached_tokens': 600}},
        })
    client = LLMClient('https://example.test/v1', 'dummy-secret', 'dummy-model')
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    try:
        result = await client.classify('通知：今天休息', large_context())
        assert result.action == 'ignore'
        await client.classify('其他通知', {})
        assert captured[0]['messages'][0] == captured[1]['messages'][0]
        assert captured[0]['messages'][0]['content'] == SYSTEM_PROMPT
        envelope = json.loads(captured[0]['messages'][1]['content'])
        assert len(envelope['context']['history']) == HISTORY_LIMIT
        assert client.last_usage['cached_tokens'] == 600
        assert client.last_usage['prompt_tokens'] == 800
        assert client.last_usage['skill_version'] == skill_version()
        assert client.last_usage['model'] == 'dummy-model'
        assert 'dummy-secret' not in json.dumps(client.last_usage)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_candidate_overflow_is_review_not_guess():
    raw = {'managed_trades': [{'fingerprint': f'tg:-100:{i}', 'message_id': i,
                             'contract': 'ETH_USDT'} for i in range(1, TRADE_LIMIT + 2)]}
    def transport(request):
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({
            'is_trading': True, 'action': 'close', 'contract': 'ETH_USDT',
            'target_fingerprint': 'tg:-100:1', 'confidence': 0.99})}}]})
    client = LLMClient('https://example.test/v1', 'key', 'model')
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    try:
        result = await client.classify('平掉之前那单', raw)
        assert result.action == 'review' and result.requires_review
        assert compact_context(raw)['targets_truncated']
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_large_current_message_is_not_silently_truncated_or_sent():
    client = LLMClient('https://example.test/v1', 'key', 'model')
    try:
        with pytest.raises(LLMError, match='too long'):
            await client.classify('x' * (MESSAGE_LIMIT + 1))
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('order_type,price', [('market', None), ('limit', 1620)])
async def test_market_vs_pending_limit_intent_preserved(order_type, price):
    client = LLMClient('https://example.test/v1', 'key', 'model')
    try:
        intent = client._to_intent({'is_trading': True, 'action': 'open', 'contract': 'ETH_USDT',
            'direction': 'long', 'order_type': order_type, 'price': price, 'confidence': 0.99}, 'raw')
        assert intent.order_type == order_type and intent.price == price
    finally:
        await client.close()
