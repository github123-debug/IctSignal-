from unittest.mock import patch

import httpx
import pytest

from ict_signal.trading import GateFuturesClient, TradingError


@pytest.fixture(params=["orders", "price_orders"])
def submit(request):
    """Exercise both placement paths, including the preliminary mode check."""
    endpoint = request.param
    writes = []

    async def place(reply):
        def gate(req):
            if req.method == "GET" and req.url.path == "/api/v4/futures/usdt/accounts":
                return httpx.Response(200, json={"position_mode": "dual_plus"})
            writes.append((req.method, req.url.path))
            if isinstance(reply, Exception):
                raise reply
            return reply

        async with httpx.AsyncClient(transport=httpx.MockTransport(gate)) as http:
            with patch("ict_signal.trading.httpx.AsyncClient", return_value=http):
                client = GateFuturesClient("https://gate.test/api/v4", "mock-key", "mock-secret")
            if endpoint == "orders":
                return await client.place_order("ETH_USDT", 1)
            return await client.place_price_order("ETH_USDT", 0, 1400, 2, auto_size="close_long")

    yield place
    assert writes == [("POST", f"/api/v4/futures/usdt/{endpoint}")]


@pytest.mark.asyncio
@pytest.mark.parametrize("order_id", [9123456789012345678, "9123456789012345678"])
async def test_preserves_order_number_and_response(submit, order_id):
    payload = {"id": order_id, "status": "open"}
    assert await submit(httpx.Response(201, json=payload)) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {}, [{"id": 1}], {"id": None}, {"id": False}, {"id": True}, {"id": 1.5},
    {"id": 0}, {"id": -1}, {"id": ""}, {"id": "0"}, {"id": "unavailable"},
])
async def test_unusable_ack_requires_reconciliation(submit, payload):
    with pytest.raises(TradingError) as exc:
        await submit(httpx.Response(201, json=payload))
    assert exc.value.unknown and not exc.value.retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    httpx.Response(204),
    httpx.Response(200, content=b"<html>unexpected</html>"),
    httpx.Response(307, headers={"Location": "/redirect"}, json={"id": 123}),
    httpx.Response(408),
    httpx.Response(502),
    httpx.ReadTimeout("ack lost"),
], ids=["empty", "invalid-json", "redirect", "request-timeout", "gateway", "read-timeout"])
async def test_unconfirmed_post_is_never_replayed(submit, reply):
    with pytest.raises(TradingError) as exc:
        await submit(reply)
    assert exc.value.unknown and not exc.value.retryable


@pytest.mark.asyncio
async def test_explicit_rejection_remains_distinct_from_unknown(submit):
    with pytest.raises(TradingError) as exc:
        await submit(httpx.Response(400, json={"label": "INVALID_ARGUMENT"}))
    assert exc.value.label == "INVALID_ARGUMENT"
    assert not exc.value.unknown and not exc.value.retryable
