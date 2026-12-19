import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from ict_signal.autotrade import MessageTrader, STALE_MESSAGE_WINDOW_MS
from ict_signal.config import Settings
from ict_signal.llm import LLMClient
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.tg_listener import STATE_CONNECTED, TelegramGroupListener
from ict_signal.trading import GateFuturesClient, TradeIntent


@pytest.mark.parametrize("scenario", ["direct", "telegram", "slow_model", "missing_entry_id", "missing_stop_id"])
def test_channel_eth_short_places_cross_entry_and_protects_split_leg(tmp_path, scenario):
    entries, stops = [], []
    messages = []
    now = datetime.now(timezone.utc).replace(microsecond=0)
    clock = SimpleNamespace(time=lambda: now.timestamp())
    signal = "# ETH 空 入场 1427-1433 止损 1440 目标 1400/1350/1310 100X+2%"

    def gate(request):
        if request.url.host == "model.test":
            assert request.url.path == "/chat/completions"
            content = json.loads(request.content)["messages"][-1]["content"]
            messages.append(json.loads(content)["message"])
            if scenario == "slow_model":
                clock.time = lambda: now.timestamp() + STALE_MESSAGE_WINDOW_MS / 1000 + 1
            prediction = {"is_trading": True, "action": "open", "contract": "ETH", "direction": "short",
                          "confidence": 1, "price": 1430, "order_type": "limit", "sl": 1440,
                          "take_profits": [1400, 1350, 1310], "position_pct": 2, "leverage": 100}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(prediction)}}]})
        assert request.url.host == "gate.test"
        path = request.url.path.removeprefix("/api/v4/futures/usdt/")
        if (request.method, path) == ("POST", "orders"):
            order = json.loads(request.content)
            if order.get("pos_margin_mode") != "cross":
                return httpx.Response(400, json={
                    "label": "INVALID_ARGUMENT", "message": "position margin mode required",
                })
            entries.append(order)
            return httpx.Response(201, json={} if scenario == "missing_entry_id" else {"id": 101})
        if (request.method, path) == ("POST", "price_orders"):
            stops.append(json.loads(request.content))
            return httpx.Response(201, json={} if scenario == "missing_stop_id" else {"id": 102})
        if (request.method, path) == ("POST", "positions/ETH_USDT/set_leverage"):
            assert dict(request.url.params) == {"margin_mode": "cross", "leverage": "100"}
            return httpx.Response(200, json={"pos_margin_mode": "cross", "lever": "100"})

        assert request.method == "GET", path
        if path == "accounts":
            payload = {"total": "1000", "unrealised_pnl": "0", "available": "1000", "in_dual_mode": True, "mode": "dual", "position_mode": "dual_plus"}
        elif path in {"account_book", "my_trades_timerange", "orders", "price_orders"}:
            payload = []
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

    settings = Settings(trading_env="demo", trading_enabled=True, auto_trade_enabled=True,
                        tg_listen_chat="https://web.telegram.org/k/#-3456789012")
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
                model = LLMClient("https://model.test", "mock-key", "mock-model")
            executor = ManagedTradeExecutor(settings, store, client)
            if scenario == "direct":
                result = await executor.execute("tg:10:73", intent)
                assert result["status"] == "pending", result
            else:
                chat = -1003456789012
                listener = TelegramGroupListener(settings, store, tmp_path)
                listener._chat_id = chat
                listener._state = STATE_CONNECTED
                event = SimpleNamespace(chat_id=chat, message=SimpleNamespace(id=73, message=signal, date=now),
                                        get_sender=AsyncMock(return_value=None))
                with patch("ict_signal.autotrade.time", clock):
                    trader = MessageTrader(settings, store, model, executor)
                    listener.set_message_handler(trader.handle)
                    await listener._on_new_message(event)
                    await listener._on_new_message(event)
                    await asyncio.gather(*listener._handler_tasks)
                assert messages == [signal]
                decision, = store.recent_agent_decisions("demo", chat_id=chat)
                if scenario == "slow_model":
                    assert decision["status"] == "review"
                    assert not store.managed_trades("demo")
                    return
                if scenario == "missing_entry_id":
                    assert decision["status"] == "unknown"
                    await executor.reconcile()
                    assert store.managed_trades("demo")[0]["status"] == "unknown"
                    return
                assert decision["status"] == "pending", decision
            [state] = await executor.reconcile()
            if scenario == "missing_stop_id":
                assert state["status"] == "unknown"
                await executor.reconcile()
                assert not store.managed_trades("demo")[0]["stop_order_id"]
                return
            assert state["status"] == "open", state.get("error")
            assert state["position_mode"] == "dual_plus"
            assert state["take_profits"] == [1400, 1350, 1310]

    try:
        asyncio.run(execute_signal())
    finally:
        store.close()
    if scenario == "slow_model":
        assert not entries and not stops
        return
    [order] = entries
    assert order["contract"] == "ETH_USDT" and order["tif"] == "gtc"
    assert float(order["price"]) == 1430
    assert order["size"] == -139  # 1000 USDT * 2% * 100x / (1430 * 0.01 ETH)
    if scenario == "missing_entry_id":
        assert not stops
        return
    [stop] = stops
    assert stop["pos_margin_mode"] == "cross"
    assert stop["initial"]["auto_size"] == "close_short" and stop["initial"]["reduce_only"]
    assert float(stop["trigger"]["price"]) == 1440 and stop["trigger"]["rule"] == 1
