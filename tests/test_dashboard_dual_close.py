from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app


class FakeDualClient:
    def __init__(self, positions, *, split=False, dual=True):
        self.positions = positions
        self.split = split
        self.dual = dual
        self.closes = []
        self.stops = []
        self.orders = []
        self.leverages = []

    async def get_account(self):
        return {"position_mode": "dual_plus"} if self.split else {"in_dual_mode": self.dual}

    async def get_position(self, _contract):
        return list(self.positions)

    async def set_leverage(self, contract, leverage):
        self.leverages.append((contract, leverage))

    async def place_order(self, contract, size, **kwargs):
        self.orders.append({"contract": contract, "size": size, **kwargs})
        return {"id": "order-1"}

    async def close_position(self, contract, size=None, price=None, *, auto_size=None, **kwargs):
        self.closes.append({"contract": contract, "size": size, "price": price, "auto_size": auto_size, **kwargs})
        return {"id": "close-1"}

    async def place_price_order(self, contract, size, trigger_price, rule, *, close=True,
                                order_price="0", auto_size=None, **kwargs):
        self.stops.append({"contract": contract, "size": size, "trigger_price": trigger_price,
                           "rule": rule, "close": close, "auto_size": auto_size, **kwargs})
        return {"id": "stop-1"}


def _app(tmp_path):
    settings = Settings(database_path=tmp_path / "dashboard.sqlite3", trading_enabled=True,
                        gate_demo_api_key="demo-key", gate_demo_api_secret="demo-secret")
    return create_app(settings, tmp_path)


def test_manual_dual_close_selects_direction_leg(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        exchange = FakeDualClient([
            {"contract": "BTC_USDT", "mode": "dual_long", "size": "2", "leverage": "0"},
            {"contract": "BTC_USDT", "mode": "dual_short", "size": "3", "leverage": "0"},
        ])
        app.state.dashboard.trade_client = exchange

        response = client.post("/api/trade/positions/BTC_USDT/close", json={"direction": "short"})

        assert response.status_code == 200
        assert exchange.closes == [{"contract": "BTC_USDT", "size": None, "price": None,
                                    "auto_size": "close_short"}]


def test_manual_dual_close_refuses_ambiguous_same_side_legs(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        exchange = FakeDualClient([
            {"contract": "BTC_USDT", "mode": "dual_long", "size": "2", "leverage": "0"},
            {"contract": "BTC_USDT", "mode": "dual_long", "size": "1", "leverage": "5"},
        ])
        app.state.dashboard.trade_client = exchange

        response = client.post("/api/trade/positions/BTC_USDT/close", json={"direction": "long"})

        assert response.status_code == 409
        assert not exchange.closes


def test_manual_dual_stop_refuses_ambiguous_same_side_legs(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        exchange = FakeDualClient([
            {"contract": "BTC_USDT", "mode": "dual_long", "size": "2", "leverage": "0"},
            {"contract": "BTC_USDT", "mode": "dual_long", "size": "1", "leverage": "5"},
        ])
        app.state.dashboard.trade_client = exchange

        response = client.post("/api/trade/price_orders", json={
            "contract": "BTC_USDT", "size": -1, "trigger_price": 90, "rule": 2, "close": True,
        })

        assert response.status_code == 409
        assert not exchange.stops


@pytest.mark.parametrize("margin_mode", ["isolated", "cross"])
def test_manual_split_close_and_protection_target_selected_margin_mode(tmp_path, margin_mode):
    app = _app(tmp_path)
    with TestClient(app) as client:
        exchange = FakeDualClient([
            {"contract": "ETH_USDT", "mode": "dual_short", "size": "-5", "pos_margin_mode": "isolated"},
            {"contract": "ETH_USDT", "mode": "dual_short", "size": "-3", "pos_margin_mode": "cross"},
        ], split=True)
        app.state.dashboard.trade_client = exchange
        selector = {"direction": "short", "pos_margin_mode": margin_mode}

        close_endpoint = "/api/trade/positions/ETH_USDT/close"
        assert client.post(close_endpoint, json=selector).status_code == 200
        assert client.post(close_endpoint, json={**selector, "size": 2}).status_code == 200
        assert client.post("/api/trade/price_orders", json={
            "contract": "ETH_USDT", "size": 2, "trigger_price": 1440,
            "rule": 1, "pos_margin_mode": margin_mode,
        }).status_code == 200
        assert [row["pos_margin_mode"] for row in exchange.closes] == [margin_mode, margin_mode]
        assert exchange.closes[0]["auto_size"] == "close_short"
        assert exchange.closes[1]["size"] == 2
        assert exchange.stops[0]["pos_margin_mode"] == margin_mode

        exchange.positions = [row for row in exchange.positions if row["pos_margin_mode"] != margin_mode]
        assert client.post(close_endpoint, json=selector).status_code == 409
        assert len(exchange.closes) == 2


@pytest.mark.parametrize("dual", [True, False])
def test_legacy_manual_orders_and_stale_split_selection(tmp_path, dual):
    app = _app(tmp_path)
    with TestClient(app) as client:
        exchange = FakeDualClient([{"mode": "dual_short", "size": "-3"}], dual=dual)
        app.state.dashboard.trade_client = exchange
        order = {"contract": "ETH_USDT", "size": -3}
        stop = {**order, "size": 3, "trigger_price": 1440, "rule": 1}
        close = {"direction": "short"}
        close_endpoint = "/api/trade/positions/ETH_USDT/close"

        for endpoint, payload in (("/api/trade/orders", order), ("/api/trade/price_orders", stop), (close_endpoint, close)):
            assert client.post(endpoint, json={**payload, "pos_margin_mode": "cross"}).status_code == 409
        assert not (exchange.leverages or exchange.orders or exchange.stops or exchange.closes)

        assert client.post("/api/trade/orders", json=order).status_code == 200
        assert client.post("/api/trade/price_orders", json=stop).status_code == 200
        assert client.post(close_endpoint, json=close).status_code == 200
        for request in [*exchange.orders, *exchange.stops, *exchange.closes]:
            assert request.get("pos_margin_mode") is None
