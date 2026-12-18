from __future__ import annotations

import asyncio

import pytest

from ict_signal.trading import GateFuturesClient, TradingError, explain_trading_error


class FakeGateClient(GateFuturesClient):
    def __init__(self, *, position_limit: str = "50") -> None:
        self.position_limit = position_limit
        self.position_reads = 0
        self.requests: list[tuple[str, str, dict]] = []

    async def get_contract(self, contract: str):
        return {"name": contract, "leverage_min": "1", "leverage_max": "75"}

    async def get_account(self):
        return {"in_dual_mode": False}

    async def get_position(self, contract: str):
        self.position_reads += 1
        return {
            "contract": contract,
            "size": "0",
            "leverage": "0",
            "pos_margin_mode": "cross",
            "cross_leverage_limit": self.position_limit,
            "leverage_max": self.position_limit,
        }

    async def _request(self, method: str, path: str, params=None, **_kwargs):
        self.requests.append((method, path, params or {}))
        return {"ok": True}


def test_set_leverage_checks_current_gate_limit_before_post():
    client = FakeGateClient()

    with pytest.raises(TradingError) as raised:
        asyncio.run(client.set_leverage("HYPE_USDT", 100))

    assert raised.value.label == "LEVERAGE_EXCEEDED"
    assert client.requests == []
    assert "不超过 50 倍" in explain_trading_error(raised.value)


def test_set_leverage_posts_and_confirms_within_current_limit():
    client = FakeGateClient()

    result = asyncio.run(client.set_leverage("HYPE_USDT", 50))

    assert result["cross_leverage_limit"] == "50"
    assert client.requests == [
        (
            "POST",
            "/futures/usdt/positions/HYPE_USDT/leverage",
            {"leverage": "0", "cross_leverage_limit": "50"},
        )
    ]
    assert client.position_reads == 2
