from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.trading import GateFuturesClient, TradingError


@pytest.mark.asyncio
async def test_readonly_client_gets_balance_but_refuses_all_mutations():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'total': '1000', 'available': '800'})
    client = GateFuturesClient('https://fx-api-testnet.gateio.ws/api/v4', 'dummy', 'secret', read_only=True)
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert (await client.get_account())['available'] == '800'
        for method in ('POST', 'PUT', 'DELETE'):
            with pytest.raises(TradingError, match='只读'):
                await client._request(method, '/futures/usdt/orders')
        assert len(requests) == 1 and requests[0].method == 'GET'
    finally:
        await client.close()


def test_dashboard_readonly_credentials_allow_account_reads_not_trades(tmp_path):
    settings = Settings(database_path=tmp_path / 'db.sqlite', gate_demo_api_key='dummy',
                        gate_demo_api_secret='dummy-secret', trading_enabled=False)
    with patch('ict_signal.dashboard.GateFuturesClient') as factory:
        gate = factory.return_value
        gate.close = AsyncMock()
        gate.get_account = AsyncMock(return_value={'total': '1000', 'available': '800', 'currency': 'USDT'})
        gate.get_positions = AsyncMock(return_value=[])
        gate.get_orders = AsyncMock(return_value=[])
        gate.get_price_orders = AsyncMock(return_value=[])
        gate.place_order = AsyncMock()
        with TestClient(create_app(settings, workspace=tmp_path)) as client:
            status = client.get('/api/trade/status').json()
            assert not status['enabled'] and status['read_only'] and status['account_read_enabled']
            assert client.get('/api/trade/account').json()['available'] == '800'
            assert client.get('/api/trade/positions').status_code == 200
            assert client.get('/api/trade/orders').status_code == 200
            assert client.get('/api/trade/price_orders').status_code == 200
            for method, route, body in [
                ('POST', '/api/trade/orders', {'contract': 'BTC_USDT', 'size': 1}),
                ('DELETE', '/api/trade/orders/1', None),
                ('PUT', '/api/trade/orders/1', {'price': 100}),
                ('POST', '/api/trade/positions/BTC_USDT/close', {}),
                ('POST', '/api/trade/positions/BTC_USDT/leverage', {'leverage': 3}),
                ('POST', '/api/trade/price_orders', {}),
                ('DELETE', '/api/trade/price_orders/1', None),
            ]:
                response = client.request(method, route, json=body)
                assert response.status_code == 403
            gate.place_order.assert_not_called()
            assert 'dummy-secret' not in client.get('/api/config').text
        assert factory.call_args.kwargs['read_only'] is True


@pytest.mark.asyncio
async def test_gate_key_error_redacts_secrets_and_explains_environment():
    client = GateFuturesClient('https://fx-api-testnet.gateio.ws/api/v4', 'dummy-key', 'dummy-secret', read_only=True)
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        401, json={'label': 'INVALID_KEY', 'message': 'dummy-key dummy-secret'})))
    try:
        with pytest.raises(TradingError) as caught:
            await client.get_account()
        assert 'INVALID_KEY' in str(caught.value) and '环境' in str(caught.value)
        assert 'dummy-key' not in str(caught.value) and 'dummy-secret' not in str(caught.value)
    finally:
        await client.close()
