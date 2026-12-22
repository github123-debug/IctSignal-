import asyncio
from types import SimpleNamespace

import pytest

from ict_signal.account_risk import AccountRisk
from ict_signal.trading import TradingError


def test_unclassified_conditional_order_identifies_order_and_contract():
    class Client:
        async def get_orders(self, **_kwargs):
            return []

        async def get_price_orders(self, **_kwargs):
            return [{
                "id": "987654",
                "initial": {"contract": "ZEC_USDT", "reduce_only": False},
                "trigger": {"rule": "1", "price": "670"},
            }]

    risk = AccountRisk(Client(), SimpleNamespace(), [])
    with pytest.raises(TradingError, match=r"ZEC_USDT 条件单 987654.*只减仓或平仓"):
        asyncio.run(risk._existing_risk([]))
