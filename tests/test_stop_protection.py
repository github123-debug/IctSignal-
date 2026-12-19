from types import SimpleNamespace

import pytest

from ict_signal.autotrade import MessageTrader
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import GateFuturesClient, PRICE_ORDER_EXPIRATION_SECONDS


class FakeExchange(GateFuturesClient):
    def __init__(self):
        self.requests = []
        self.positions_read = []
        self.stops = {
            "expired": {"status": "finished", "finish_as": "expired"},
            "valid": {"status": "open", "trigger": {"price": "90"},
                      "initial": {"reduce_only": True, "auto_size": "close_long"}, "pos_margin_mode": "cross"},
        }

    async def get_account(self):
        return {"position_mode": "dual_plus"}

    async def get_position(self, contract):
        self.positions_read.append(contract)
        if contract == "FAIL_USDT":
            raise TimeoutError
        return {"size": "0" if contract == "EMPTY_USDT" else "5"}

    async def get_price_order(self, order_id):
        return self.stops[order_id]

    async def _request(self, method, path, *, json_body=None, **kwargs):
        assert (method, path) == ("POST", "/futures/usdt/price_orders")
        self.requests.append(json_body)
        order_id = f"new-{len(self.requests)}"
        self.stops[order_id] = {**json_body, "status": "open"}
        return {"id": order_id}


@pytest.mark.asyncio
async def test_price_order_expiration():
    exchange = FakeExchange()
    await exchange.place_price_order("ETH_USDT", 0, 1400, 1, auto_size="close_short")
    assert exchange.requests[0]["trigger"]["expiration"] == PRICE_ORDER_EXPIRATION_SECONDS == 604800


@pytest.mark.asyncio
async def test_start_repairs_open_stops_before_monitor_runs(tmp_path):
    settings = SimpleNamespace(trading_env="demo", trading_enabled=True, auto_trade_enabled=True,
                               auto_trade_monitor_seconds=5)
    store = SignalStore(tmp_path / "trades.sqlite3")
    exchange = FakeExchange()
    executor = ManagedTradeExecutor(settings, store, exchange)
    trader = MessageTrader(settings, store, None, executor)
    try:
        for i, (contract, stop_id) in enumerate([
            ("FAIL_USDT", None), ("ETH_USDT", "expired"), ("BTC_USDT", "valid"),
            ("SOL_USDT", None), ("EMPTY_USDT", None), ("PENDING_USDT", None),
        ], start=1):
            store.save_managed_trade("demo", {
                "fingerprint": f"tg:10:{i}", "chat_id": 10, "message_id": i,
                "contract": contract, "direction": "long", "position_mode": "dual_plus",
                "status": "pending" if contract == "PENDING_USDT" else "open",
                "stop_price": 90, "filled_size": 5, "stop_order_id": stop_id,
            })

        await trader.start()
        await trader.start()

        rows = {row["contract"]: row for row in store.managed_trades("demo")}
        assert sorted(exchange.positions_read) == sorted(set(rows) - {"PENDING_USDT"})
        assert rows["FAIL_USDT"]["sync_error"]
        assert rows["BTC_USDT"]["stop_order_id"] == "valid"
        assert sorted(req["initial"]["contract"] for req in exchange.requests) == ["ETH_USDT", "SOL_USDT"]
        for contract in ("ETH_USDT", "SOL_USDT"):
            assert rows[contract]["status"] == "open"
            assert rows[contract]["stop_order_id"].startswith("new-")
    finally:
        await trader.stop()
        store.close()


@pytest.mark.asyncio
async def test_disabled_trader_does_not_start_protection():
    settings = SimpleNamespace(trading_enabled=True, auto_trade_enabled=False)
    trader = MessageTrader(settings, None, None, None)
    await trader.start()
    assert trader._monitor_task is None
