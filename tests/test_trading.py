import hashlib
import hmac

import httpx
import pytest

from ict_signal.config import Settings
from ict_signal.storage import SignalStore
from ict_signal.trading import (
    GateFuturesClient,
    TradeExecutor,
    TradeIntent,
    TradingError,
    contract_name,
    gate_sign,
)


def test_gate_sign_vector():
    secret = "12345"
    method = "GET"
    path = "/futures/usdt/accounts"
    body = ""
    timestamp = "1541993715"
    body_hash = hashlib.sha512(body.encode()).hexdigest()
    expected = hmac.new(
        secret.encode(), f"{method}\n{path}\n\n{body_hash}\n{timestamp}".encode(), hashlib.sha512
    ).hexdigest()
    assert gate_sign(secret, method, path, body, timestamp) == expected


def test_contract_name():
    assert contract_name("BTCUSDT") == "BTC_USDT"
    assert contract_name("BTC_USDT") == "BTC_USDT"
    assert contract_name("btc_usdt") == "BTC_USDT"


def test_place_order_builds_signed_request(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["body"] = request.content.decode()
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={"id": "123", "size": 1})

    client = GateFuturesClient("https://api.gateio.ws/api/v4", "key", "secret")
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        return await client.place_order("BTC_USDT", 1, price="0", tif="ioc")

    import asyncio

    asyncio.run(run())
    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.gateio.ws/api/v4/futures/usdt/orders"
    assert "key" in captured["headers"]
    assert "timestamp" in captured["headers"]
    assert "sign" in captured["headers"]
    assert captured["headers"]["sign"] == gate_sign(
        "secret", "POST", "/api/v4/futures/usdt/orders", captured["body"], captured["headers"]["timestamp"]
    )
    assert '"contract":"BTC_USDT"' in captured["body"]


def test_error_mapped_to_trading_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"label": "INVALID_PARAM", "message": "bad size"})

    client = GateFuturesClient("https://api.gateio.ws/api/v4", "key", "secret")
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    import asyncio

    with pytest.raises(TradingError, match="INVALID_PARAM"):
        asyncio.run(client.get_account())


def test_read_requests_retry_on_server_error():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(500, json={"label": "SERVER_ERROR", "message": "retry"})
        return httpx.Response(200, json={"total": "100"})

    client = GateFuturesClient("https://api.gateio.ws/api/v4", "key", "secret")
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    import asyncio

    result = asyncio.run(client.get_account())
    assert result == {"total": "100"}
    assert calls["count"] == 2


class FakeGateClient:
    def __init__(self):
        self.placed: list[dict] = []
        self.price_orders: list[dict] = []
        self.closed: list[dict] = []
        self.leverage_calls: list[tuple] = []
        self.entry_price = 100.0
        self.fail_place = False

    async def set_leverage(self, contract, leverage):
        self.leverage_calls.append((contract, leverage))
        return {}

    async def place_order(self, contract, size, price="0", tif="ioc", reduce_only=False, close=False, text="t-ict"):
        if self.fail_place:
            raise TradingError("INSUFFICIENT_BALANCE: not enough")
        self.placed.append({"contract": contract, "size": size})
        return {"id": f"o{len(self.placed)}", "fill_price": str(self.entry_price)}

    async def get_positions(self, contract=None):
        return {"contract": contract, "entry_price": str(self.entry_price)}

    async def place_price_order(self, contract, size, trigger_price, rule, close=True, order_price="0"):
        self.price_orders.append({"contract": contract, "size": size, "trigger": trigger_price, "rule": rule})
        return {"id": f"p{len(self.price_orders)}"}

    async def close_position(self, contract, size=None, price=None):
        self.closed.append({"contract": contract, "size": size})
        return {"id": "c1"}


def make_settings(tmp_path, **overrides):
    values = {
        "database_path": tmp_path / "db.sqlite",
        "trading_enabled": True,
        "trading_env": "demo",
        "gate_demo_api_key": "k",
        "gate_demo_api_secret": "s",
        "auto_trade_enabled": True,
        "auto_trade_size": 1.0,
        "auto_trade_leverage": 3,
        "auto_trade_tp_pct": 2.0,
        "auto_trade_sl_pct": 1.0,
        "auto_trade_max_positions": 2,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def store(tmp_path):
    instance = SignalStore(tmp_path / "db.sqlite")
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.asyncio
async def test_executor_open_long(tmp_path, store):
    settings = make_settings(tmp_path)
    client = FakeGateClient()
    executor = TradeExecutor(settings, store, client)
    intent = TradeIntent(True, "open", "BTC_USDT", direction="long")
    result = await executor.execute("tg:1:1", intent)
    assert result["status"] == "success"
    assert client.placed[0]["size"] == 1.0  # long positive
    assert len(client.price_orders) == 2
    assert client.price_orders[0]["rule"] == 1  # TP for long
    assert client.price_orders[1]["rule"] == 2  # SL for long
    row = store.auto_trade_by_fingerprint("tg:1:1")
    assert row is not None
    assert row["status"] == "open"
    assert row["entry_order_id"] == "o1"


@pytest.mark.asyncio
async def test_executor_open_short_signs_negative(tmp_path, store):
    settings = make_settings(tmp_path)
    client = FakeGateClient()
    executor = TradeExecutor(settings, store, client)
    intent = TradeIntent(True, "open", "BTC_USDT", direction="short")
    await executor.execute("tg:1:2", intent)
    assert client.placed[0]["size"] == -1.0
    assert client.price_orders[0]["rule"] == 2  # TP for short
    assert client.price_orders[1]["rule"] == 1  # SL for short


@pytest.mark.asyncio
async def test_executor_skips_duplicate_contract(tmp_path, store):
    settings = make_settings(tmp_path)
    client = FakeGateClient()
    executor = TradeExecutor(settings, store, client)
    store.record_auto_trade("a", "BTCUSDT", "long", "BTC_USDT", 1.0)
    result = await executor.execute("tg:1:3", TradeIntent(True, "open", "BTC_USDT", direction="long"))
    assert result["status"] == "duplicate"


@pytest.mark.asyncio
async def test_executor_add_and_close(tmp_path, store):
    settings = make_settings(tmp_path)
    client = FakeGateClient()
    executor = TradeExecutor(settings, store, client)
    store.record_auto_trade("a", "BTCUSDT", "long", "BTC_USDT", 1.0, entry_order_id="o0")
    add = await executor.execute("tg:1:4", TradeIntent(True, "add", "BTC_USDT", direction="long", size=0.5))
    assert add["status"] == "success"
    assert client.placed[0]["size"] == 0.5
    close = await executor.execute("tg:1:4", TradeIntent(True, "close", "BTC_USDT"))
    assert close["status"] == "success"
    assert client.closed[0]["contract"] == "BTC_USDT"
    assert store.auto_trade_by_fingerprint("a")["status"] == "closed"


@pytest.mark.asyncio
async def test_executor_entry_failure_does_not_crash(tmp_path, store):
    settings = make_settings(tmp_path)
    client = FakeGateClient()
    client.fail_place = True
    executor = TradeExecutor(settings, store, client)
    result = await executor.execute("tg:1:5", TradeIntent(True, "open", "BTC_USDT", direction="long"))
    assert result["status"] == "error"
    assert store.open_auto_trades() == []
