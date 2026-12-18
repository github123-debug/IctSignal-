import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import GateFuturesClient, TradeIntent


def test_channel_eth_short_places_cross_entry_and_protects_split_leg(tmp_path):
    entries, stops = [], []

    def gate(request):
        path = request.url.path.removeprefix("/api/v4/futures/usdt/")
        if (request.method, path) == ("POST", "orders"):
            order = json.loads(request.content)
            if order.get("pos_margin_mode") != "cross":
                return httpx.Response(400, json={
                    "label": "INVALID_ARGUMENT", "message": "position margin mode required",
                })
            entries.append(order)
            return httpx.Response(201, json={"id": 101})
        if (request.method, path) == ("POST", "price_orders"):
            stops.append(json.loads(request.content))
            return httpx.Response(201, json={"id": 102})
        if (request.method, path) == ("POST", "positions/ETH_USDT/set_leverage"):
            assert dict(request.url.params) == {"margin_mode": "cross", "leverage": "100"}
            return httpx.Response(200, json={"pos_margin_mode": "cross", "lever": "100"})

        assert request.method == "GET", path
        if path == "accounts":
            payload = {"available": "1000", "in_dual_mode": True, "mode": "dual", "position_mode": "dual_plus"}
        elif path == "positions":
            payload = [{
                "contract": "ETH_USDT", "mode": "dual_short", "pos_margin_mode": "cross",
                "size": str(entries[0]["size"]), "entry_price": "1430", "lever": "100",
            }] if entries else []
        elif path == "contracts/ETH_USDT":
            payload = {"name": "ETH_USDT", "quanto_multiplier": "0.01", "leverage_max": "100"}
        elif path == "get_leverage/ETH_USDT":
            assert request.url.params["pos_margin_mode"] == "cross"
            payload = {"Lever": "100"}
        elif path == "orders/101":
            payload = dict(entries[0], id=101, left="0", status="finished", fill_price="1430")
        elif path == "tickers":
            payload = [{"contract": "ETH_USDT", "mark_price": "1430"}]
        elif path == "price_orders/102":
            payload = dict(stops[0], id=102, status="open")
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=payload)

    settings = SimpleNamespace(trading_env="demo", trading_enabled=True, auto_trade_enabled=True)
    intent = TradeIntent(
        is_trading=True, action="open", contract="ETH_USDT", direction="short", confidence=1,
        entry_min=1427, entry_max=1433, price=1430, order_type="limit", sl=1440,
        take_profits=(1400, 1350, 1310), position_pct=2, leverage=100,
    )
    store = SignalStore(tmp_path / "channel.sqlite3")

    async def execute_signal():
        async with httpx.AsyncClient(transport=httpx.MockTransport(gate)) as http:
            with patch("ict_signal.trading.httpx.AsyncClient", return_value=http):
                client = GateFuturesClient("https://gate.test/api/v4", "mock-key", "mock-secret")
            executor = ManagedTradeExecutor(settings, store, client)
            result = await executor.execute("tg:10:73", intent)
            assert result["status"] == "pending", result
            [state] = await executor.reconcile()
            assert state["status"] == "open", state.get("error")
            assert state["position_mode"] == "dual_plus"
            assert state["take_profits"] == [1400, 1350, 1310]

    try:
        asyncio.run(execute_signal())
    finally:
        store.close()
    [order] = entries
    assert order["contract"] == "ETH_USDT" and order["tif"] == "gtc"
    assert float(order["price"]) == 1430
    assert order["size"] == -139  # 1000 USDT * 2% * 100x / (1430 * 0.01 ETH)
    [stop] = stops
    assert stop["pos_margin_mode"] == "cross"
    assert stop["initial"]["auto_size"] == "close_short" and stop["initial"]["reduce_only"]
    assert float(stop["trigger"]["price"]) == 1440 and stop["trigger"]["rule"] == 1
