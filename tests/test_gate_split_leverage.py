import asyncio

import pytest

from ict_signal.trading import GateFuturesClient, TradingError


class SplitGateClient(GateFuturesClient):
    def __init__(self, rows=(), confirmed="100"):
        self.rows = list(rows)
        self.confirmed = confirmed
        self.leverage_requests = []

    async def _request(self, method, path, params=None, **kwargs):
        if path == "/futures/usdt/accounts":
            return {"position_mode": "dual_plus"}
        if path == "/futures/usdt/contracts/ETH_USDT":
            return {"leverage_max": "100"}
        if path == "/futures/usdt/positions":
            return self.rows
        self.leverage_requests.append((method, path, params))
        if path == "/futures/usdt/positions/ETH_USDT/set_leverage":
            return {"pos_margin_mode": "cross", "lever": "100"}
        if path == "/futures/usdt/get_leverage/ETH_USDT":
            return {"Lever": self.confirmed}
        raise AssertionError(path)


def test_split_leverage_before_first_cross_short():
    client = SplitGateClient([{"contract": "ETH_USDT", "mode": "dual_short", "size": "-5",
                               "pos_margin_mode": "isolated", "leverage_max": "20"}])

    asyncio.run(client.set_leverage("ETH_USDT", 100))

    assert client.leverage_requests == [
        ("POST", "/futures/usdt/positions/ETH_USDT/set_leverage", {"margin_mode": "cross", "leverage": "100"}),
        ("GET", "/futures/usdt/get_leverage/ETH_USDT", {"pos_margin_mode": "cross", "dual_side": "dual_long"}),
    ]


@pytest.mark.parametrize("confirmed", ["80", None, "NaN"])
def test_split_leverage_requires_matching_readback(confirmed):
    client = SplitGateClient(confirmed=confirmed)
    with pytest.raises(TradingError) as exc:
        asyncio.run(client.set_leverage("ETH_USDT", 100))
    assert exc.value.label == "MARGIN_MODE_UNCONFIRMED"


def test_split_positions_preserve_explicit_margin_and_side():
    client = SplitGateClient([
        {"contract": "ETH_USDT", "mode": "dual_short", "pos_margin_mode": "cross", "size": "3", "leverage": "100"},
        {"contract": "ETH_USDT", "mode": "dual_short", "pos_margin_mode": "isolated", "size": "5", "leverage": "0"},
        {"contract": "BTC_USDT", "mode": "dual_long", "pos_margin_mode": "cross", "size": "2"},
    ])
    for contract in ["ETH_USDT", None]:
        positions = asyncio.run(client.get_positions(contract))
        assert [(row["size"], row["margin_mode"]) for row in positions[:2]] == [(-3, "cross"), (-5, "isolated")]
        assert all(row["position_mode"] == "dual_plus" for row in positions)
        assert len(positions) == (2 if contract else 3)
