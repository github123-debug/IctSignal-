from __future__ import annotations

import asyncio

import pytest

from ict_signal.trading import GateFuturesClient, TradingError


class DualGateClient(GateFuturesClient):
    def __init__(self, *, dual: bool = True) -> None:
        self.dual = dual
        self.limit = "10"
        self.requests: list[dict] = []

    async def _request(self, method, path, params=None, json_body=None, retry=False, **_kwargs):
        request = {"method": method, "path": path, "params": params or {}, "json_body": json_body}
        self.requests.append(request)
        if path == "/futures/usdt/accounts":
            return {"in_dual_mode": self.dual}
        if path == "/futures/usdt/dual_comp/positions/BTC_USDT":
            return [
                {"contract": "BTC_USDT", "mode": "dual_long", "size": "2",
                 "leverage": "0", "cross_leverage_limit": self.limit},
                {"contract": "BTC_USDT", "mode": "dual_short", "size": "-3",
                 "leverage": "0", "cross_leverage_limit": self.limit},
            ]
        if path == "/futures/usdt/positions":
            return [
                {"contract": "BTC_USDT", "mode": "dual_long", "size": "2", "leverage": "0"},
                {"contract": "BTC_USDT", "mode": "dual_short", "size": "3", "leverage": "5"},
            ]
        if path == "/futures/usdt/positions/BTC_USDT":
            return {"contract": "BTC_USDT", "size": "2", "leverage": "0",
                    "pos_margin_mode": "cross", "cross_leverage_limit": self.limit}
        return {"ok": True}

    async def get_contract(self, contract):
        return {"name": contract, "leverage_min": "1", "leverage_max": "50"}


class EmptyDualGateClient(DualGateClient):
    async def _request(self, method, path, params=None, json_body=None, retry=False, **kwargs):
        if path == "/futures/usdt/accounts":
            return {"in_dual_mode": True, "available": "1000"}
        if path == "/futures/usdt/dual_comp/positions/BTC_USDT":
            raise TradingError("POSITION_NOT_FOUND", label="POSITION_NOT_FOUND")
        return await super()._request(method, path, params, json_body, retry, **kwargs)


def test_get_position_uses_gate_dual_comp_route_in_legacy_dual_mode():
    client = DualGateClient(dual=True)

    result = asyncio.run(client.get_position("BTC_USDT"))

    assert [row["mode"] for row in result] == ["dual_long", "dual_short"]
    assert client.requests[-1]["path"] == "/futures/usdt/dual_comp/positions/BTC_USDT"


def test_empty_dual_contract_is_treated_as_no_positions():
    client = EmptyDualGateClient(dual=True)

    result = asyncio.run(client.get_position("BTC_USDT"))

    assert result == []


def test_dual_leverage_can_be_set_before_first_position_exists():
    client = EmptyDualGateClient(dual=True)

    result = asyncio.run(client.set_leverage("BTC_USDT", 10))

    posts = [row for row in client.requests if row["method"] == "POST"]
    assert posts[0]["path"] == "/futures/usdt/dual_comp/positions/BTC_USDT/leverage"
    assert result == []


def test_one_way_position_route_remains_unchanged():
    client = DualGateClient(dual=False)

    asyncio.run(client.get_position("BTC_USDT"))

    assert client.requests[-1]["path"] == "/futures/usdt/positions/BTC_USDT"


def test_positions_for_the_dashboard_normalize_dual_sides_and_margin_mode():
    client = DualGateClient(dual=True)

    result = asyncio.run(client.get_positions())

    assert [(row["direction"], row["size"], row["margin_mode"]) for row in result] == [
        ("long", 2, "cross"), ("short", -3, "isolated"),
    ]


def test_dual_full_close_uses_auto_size_and_reduce_only():
    client = DualGateClient(dual=True)

    asyncio.run(client.close_position("BTC_USDT", auto_size="close_long"))

    body = client.requests[-1]["json_body"]
    assert body["size"] == 0
    assert body["auto_size"] == "close_long"
    assert body["reduce_only"] is True
    assert "close" not in body


def test_dual_stop_uses_leg_specific_auto_size():
    client = DualGateClient(dual=True)

    asyncio.run(client.place_price_order(
        "BTC_USDT", 0, 70000, 1, close=True, auto_size="close_short"
    ))

    initial = client.requests[-1]["json_body"]["initial"]
    assert initial["size"] == 0
    assert initial["auto_size"] == "close_short"
    assert initial["reduce_only"] is True
    assert "close" not in initial


def test_dual_partial_stop_preserves_signed_size_for_target_side():
    client = DualGateClient(dual=True)

    asyncio.run(client.place_price_order("BTC_USDT", -2, 60000, 2, close=True, reduce_only=True))

    initial = client.requests[-1]["json_body"]["initial"]
    assert initial["size"] == -2
    assert initial["reduce_only"] is True
    assert "auto_size" not in initial and "close" not in initial


def test_dual_cross_leverage_uses_dual_comp_endpoint_and_confirms_limit():
    client = DualGateClient(dual=True)
    client.limit = "20"

    result = asyncio.run(client.set_leverage("BTC_USDT", 20))

    posts = [row for row in client.requests if row["method"] == "POST"]
    assert posts == [{
        "method": "POST",
        "path": "/futures/usdt/dual_comp/positions/BTC_USDT/leverage",
        "params": {"leverage": "0", "cross_leverage_limit": "20"},
        "json_body": None,
    }]
    assert all(row["leverage"] == "0" for row in result)


class SplitGateClient(DualGateClient):
    async def get_account(self):
        return {"position_mode": "dual_plus", "in_dual_mode": False}


def test_account_split_support_is_distinct_from_active_mode():
    classify = GateFuturesClient._account_position_mode
    assert classify({"enable_dual_plus": True, "in_dual_mode": True}) == "dual"
    assert classify({"position_mode": "single", "in_dual_mode": True}) == "single"
    assert classify({"enable_dual_plus": True}) is None
    assert classify({"position_mode": "unknown", "in_dual_mode": True}) is None


@pytest.mark.parametrize("margin", ["cross", "isolated"])
def test_split_close_and_triggers_send_margin_mode_at_top_level(margin):
    client = SplitGateClient()
    asyncio.run(client.close_position("ETH_USDT", auto_size="close_short", pos_margin_mode=margin))
    close = client.requests[-1]["json_body"]
    assert (close["pos_margin_mode"], close["auto_size"], close["reduce_only"]) == (margin, "close_short", True)

    asyncio.run(client.place_price_order("ETH_USDT", 0, 1440, 1, auto_size="close_short", pos_margin_mode=margin))
    stop = client.requests[-1]["json_body"]
    assert stop["pos_margin_mode"] == margin
    assert "pos_margin_mode" not in stop["initial"]
    assert stop["initial"]["auto_size"] == "close_short"

    asyncio.run(client.place_price_order("ETH_USDT", 2, 1400, 2, pos_margin_mode=margin))
    take_profit = client.requests[-1]["json_body"]
    assert take_profit["pos_margin_mode"] == margin
    assert take_profit["initial"]["size"] == 2 and take_profit["initial"]["reduce_only"]


@pytest.mark.parametrize("dual", [True, False])
def test_other_modes_omit_split_field_and_refuse_an_explicit_split_order(dual):
    client = DualGateClient(dual=dual)
    asyncio.run(client.place_order("ETH_USDT", -1))
    assert "pos_margin_mode" not in client.requests[-1]["json_body"]
    asyncio.run(client.place_price_order("ETH_USDT", 1, 1440, 1))
    assert "pos_margin_mode" not in client.requests[-1]["json_body"]
    with pytest.raises(TradingError, match="分仓"):
        asyncio.run(client.place_order("ETH_USDT", -1, pos_margin_mode="cross"))
    assert len([r for r in client.requests if r["method"] == "POST"]) == 2
