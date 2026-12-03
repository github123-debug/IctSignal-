import json

import httpx
import pytest

from ict_signal.trading import GateFuturesClient, TradingError, gate_sign


@pytest.mark.asyncio
async def test_gate_protocol_endpoints_and_exact_signature():
    requests = []

    def transport(request):
        requests.append(request)
        suffix = request.url.path
        query = request.url.query.decode()
        assert request.headers['sign'] == gate_sign(
            'secret', request.method, suffix + ('?' + query if query else ''),
            request.content.decode(), request.headers['timestamp'])
        return httpx.Response(200, json={'id': '123', 'size': 0})

    client = GateFuturesClient('https://fx-api-testnet.gateio.ws/api/v4', 'key', 'secret')
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    try:
        await client.get_position('ETH_USDT')
        assert requests[-1].url.path.endswith('/positions/ETH_USDT')
        await client.get_contract('ETH_USDT')
        assert requests[-1].headers['X-Gate-Size-Decimal'] == '1'
        await client.set_leverage('ETH_USDT', 100)
        assert requests[-1].url.query == b'leverage=100'
        assert not requests[-1].content
        await client.close_position('ETH_USDT')
        body = json.loads(requests[-1].content)
        assert body['size'] == 0 and body['close'] and body['reduce_only']
        assert requests[-1].url.path.endswith('/orders')
        await client.place_price_order('ETH_USDT', -8, 1650, 1, close=False)
        initial = json.loads(requests[-1].content)['initial']
        assert initial['size'] == -8 and initial['reduce_only'] and not initial['close']
        assert initial['price'] == '0' and 'order_price' not in initial
        await client.amend_price_order('123', 1620)
        assert requests[-1].url.path.endswith('/price_orders/amend/123')
        assert json.loads(requests[-1].content)['trigger_price'] == '1620'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_mutation_timeout_is_unknown_and_never_retried():
    calls = 0
    def transport(request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout('secret must not be echoed', request=request)
    client = GateFuturesClient('https://fx-api-testnet.gateio.ws/api/v4', 'key', 'secret')
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(TradingError) as caught:
            await client.place_order('ETH_USDT', 10)
        assert caught.value.unknown and calls == 1
        assert 'secret' not in str(caught.value)
        with pytest.raises(TradingError):
            await client.place_order('ETH_USDT', 0.5)
        assert calls == 1
    finally:
        await client.close()
