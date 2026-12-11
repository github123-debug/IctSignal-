from dataclasses import replace

import httpx
import pytest

from ict_signal.config import Settings
from ict_signal.dashboard import DashboardData, create_app
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import GateFuturesClient, TradeExecutor, TradeIntent, TradingError


@pytest.fixture
def store(tmp_path):
    with SignalStore(tmp_path / "cross-margin.db") as value:
        yield value


def make_client(respond):
    client = GateFuturesClient.__new__(GateFuturesClient)
    client.read_only = False
    client.base_url = "https://example.test/api/v4"
    client.api_key, client.api_secret = "test", "test"
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [
    {"pos_margin_mode": "cross", "leverage": "100", "cross_leverage_limit": "20"},
    {"leverage": "0", "cross_leverage_limit": "20"},
    {"leverage": "0.000", "cross_leverage_limit": "20.0"},
])
async def test_gate_sets_cross_margin_and_verifies_real_position(position):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=position if request.method == "GET" else {})

    client = make_client(respond)
    try:
        assert await client.set_leverage("ETH_USDT", 20) == position
    finally:
        await client.close()
    assert [request.method for request in requests] == ["POST", "GET"]
    assert requests[0].url.path == "/api/v4/futures/usdt/positions/ETH_USDT/leverage"
    assert dict(requests[0].url.params) == {"leverage": "0", "cross_leverage_limit": "20"}
    assert requests[1].url.path == "/api/v4/futures/usdt/positions/ETH_USDT"


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [
    {"pos_margin_mode": "isolated", "leverage": "0", "cross_leverage_limit": "20"},
    {"leverage": "20", "cross_leverage_limit": "20"},
    {"pos_margin_mode": "cross", "cross_leverage_limit": "10"},
    {"pos_margin_mode": "cross"},
    {"leverage": False, "cross_leverage_limit": "20"},
    {}, [],
])
async def test_gate_refuses_unconfirmed_margin_mode_or_leverage(position):
    client = make_client(lambda request: httpx.Response(200, json=position))
    try:
        with pytest.raises(TradingError, match="未.*确认|无法确认"):
            await client.set_leverage("ETH_USDT", 20)
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("leverage", [0, -1, 101, True, 20.5, "20"])
async def test_invalid_leverage_never_reaches_gate(leverage):
    def unexpected(_request):
        pytest.fail("Invalid leverage must not reach exchange")

    client = make_client(unexpected)
    try:
        with pytest.raises(TradingError, match="全仓杠杆"):
            await client.set_leverage("ETH_USDT", leverage)
    finally:
        await client.close()


def trading_settings():
    return Settings(trading_enabled=True, auto_trade_enabled=True, auto_trade_size_mode="fixed",
                    auto_trade_size=10, auto_trade_leverage=20, auto_trade_default_major_leverage=20)


def opening_intent():
    return TradeIntent(True, "open", "ETH_USDT", "short", price=100, sl=110,
                       take_profits=(90, 80), order_type="limit", leverage=20, confidence=1)


class GateStub:
    def __init__(self, *, failure=None):
        self.requests = []
        self.failure = failure
        self.margin_set = False

    def __call__(self, request):
        self.requests.append(request)
        path, method = request.url.path, request.method
        if path.endswith("/accounts"):
            return httpx.Response(200, json={"mode": "single", "available": "1000"})
        if path.endswith("/contracts/ETH_USDT"):
            return httpx.Response(200, json={"quanto_multiplier": "1", "order_size_min": 1,
                                            "order_size_max": 10000, "maintenance_rate": "0.005"})
        if path.endswith("/leverage"):
            if self.failure == "rejected":
                return httpx.Response(400, json={"label": "INVALID_PARAM_VALUE", "message": "cannot switch mode"})
            self.margin_set = True
            return httpx.Response(200, json={"pos_margin_mode": "cross"})
        if path.endswith("/positions/ETH_USDT"):
            mode = "isolated" if self.failure == "unconfirmed" else "cross"
            return httpx.Response(200, json={"size": 0, "mode": "single", "pos_margin_mode": mode,
                                            "leverage": "0", "cross_leverage_limit": "20"})
        if path.endswith("/orders") and method == "POST":
            assert self.margin_set
            return httpx.Response(200, json={"id": "entry-1"})
        pytest.fail(f"Unexpected request: {method} {path}")


@pytest.mark.asyncio
async def test_managed_entry_uses_cross_margin_before_order_and_records_it(store):
    stub = GateStub()
    client = make_client(stub)
    executor = ManagedTradeExecutor(trading_settings(), store, client)
    try:
        result = await executor.execute("tg:-200:1", opening_intent())
    finally:
        await client.close()
    assert result["status"] == "pending"
    assert result["state"]["margin_mode"] == "cross"
    write_requests = [request for request in stub.requests if request.method == "POST"]
    assert len(write_requests) == 2
    assert write_requests[0].url.path.endswith("/leverage")
    assert dict(write_requests[0].url.params) == {"leverage": "0", "cross_leverage_limit": "20"}
    assert write_requests[1].url.path.endswith("/orders")
    operation = store.trade_operation("demo", "tg:-200:1:open")
    assert operation["request"]["margin_mode"] == "cross"
    assert operation["request"]["leverage"] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejected", "unconfirmed"])
async def test_managed_open_never_places_order_when_cross_setup_fails(store, failure):
    stub = GateStub(failure=failure)
    client = make_client(stub)
    executor = ManagedTradeExecutor(trading_settings(), store, client)
    try:
        result = await executor.execute("tg:-200:1", opening_intent())
    finally:
        await client.close()
    assert result["status"] == "review"
    assert not any(request.url.path.endswith("/orders") for request in stub.requests)
    assert not store.managed_trades("demo")[0].get("entry_order_id")


@pytest.mark.asyncio
async def test_legacy_open_also_stops_on_margin_setup_failure(store):
    stub = GateStub(failure="rejected")
    client = make_client(stub)
    executor = TradeExecutor(trading_settings(), store, client)
    try:
        result = await executor.execute("tg:-200:1", opening_intent())
    finally:
        await client.close()
    assert result["status"] == "error"
    assert not any(request.url.path.endswith("/orders") for request in stub.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected_status", [(None, 200), ("unconfirmed", 502)])
async def test_manual_open_confirms_cross_margin_before_order(tmp_path, failure, expected_status):
    stub = GateStub(failure=failure)
    client = make_client(stub)
    settings = replace(trading_settings(), auto_trade_enabled=False)
    app = create_app(settings, tmp_path)
    app.state.dashboard.trade_client = client
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as api:
            result = await api.post("/api/trade/orders", json={"contract": "ETH", "size": -10, "price": "100", "tif": "gtc"})
    finally:
        await client.close()
    assert result.status_code == expected_status
    assert any(request.url.path.endswith("/orders") for request in stub.requests) == (failure is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("flags", [{"reduce_only": True}, {"reduce_only": True, "close": True}])
async def test_manual_exit_does_not_change_existing_margin_mode(tmp_path, flags):
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.path.endswith("/orders")
        return httpx.Response(200, json={"id": "exit-1"})

    client = make_client(respond)
    app = create_app(replace(trading_settings(), auto_trade_enabled=False), tmp_path)
    app.state.dashboard.trade_client = client
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as api:
            result = await api.post("/api/trade/orders", json={"contract": "ETH", "size": 0 if flags.get("close") else 5,
                                                             **flags})
    finally:
        await client.close()
    assert result.status_code == 200
    assert len(requests) == 1


def test_gate_config_uses_only_gate_credentials_and_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_ENV", "demo")
    monkeypatch.setenv("TRADING_ENABLED", "false")
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "false")
    monkeypatch.setenv("TG_LISTEN_ENABLED", "false")
    monkeypatch.setenv("GATE_DEMO_API_KEY", "gate-key")
    monkeypatch.setenv("GATE_DEMO_API_SECRET", "gate-secret")
    settings = Settings.from_env(tmp_path / "missing.env")
    assert settings.trading_exchange == "gate"
    assert settings.trading_api_key == "gate-key"
    assert settings.trading_api_secret == "gate-secret"
    assert settings.trading_base_url == settings.gate_demo_base_url
    assert settings.trading_scope == "demo"
    assert DashboardData(settings, tmp_path).trade_status()["margin_mode"] == "cross"
