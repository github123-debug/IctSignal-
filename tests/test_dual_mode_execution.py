from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent, TradingError


class DualExchange:
    def __init__(self, positions=None):
        self.positions = list(positions or [])
        self.orders = {}
        self.stops = {}
        self.placed = []
        self.closed = []
        self.mode = "dual_plus"
        self.leverage_changes = []

    async def get_account(self):
        return {"position_mode": self.mode, "in_dual_mode": True, "total": "1000", "unrealised_pnl": "0", "available": "1000"}

    async def get_account_book(self, start, end, **kwargs):
        return []

    async def get_personal_trades(self, start, end, **kwargs):
        return []

    async def get_orders(self, **kwargs):
        return []

    async def get_positions(self):
        return [dict(row, pos_margin_mode="cross" if row.get("leverage") == "0" else "isolated")
                for row in self.positions]

    async def get_midnight_mark(self, contract, start):
        return "100"

    async def get_price_orders(self, **kwargs):
        return [{"initial": {"contract": row["contract"], "auto_size": "close_" + row["mode"][5:],
                             "reduce_only": True}, "pos_margin_mode": row["pos_margin_mode"],
                 "trigger": {"price": "80" if row["mode"] == "dual_long" else "120",
                             "rule": 2 if row["mode"] == "dual_long" else 1}}
                for row in await self.get_positions() if int(row["size"])]

    async def get_position(self, contract):
        return [dict(row) for row in self.positions if row["contract"] == contract]

    async def get_contract(self, contract):
        return {"name": contract, "quanto_multiplier": "0.1", "order_size_min": 1,
                "order_size_max": 100000, "leverage_max": "50"}

    async def get_ticker(self, _contract):
        return {"last": "100", "mark_price": "100"}

    async def set_leverage(self, _contract, _leverage):
        self.leverage_changes.append((_contract, _leverage))
        return {"pos_margin_mode": "cross"}

    async def place_order(self, contract, size, **kwargs):
        self.placed.append({"contract": contract, "size": size, **kwargs})
        order_id = f"order-{len(self.orders) + 1}"
        order_size = 0 if kwargs.get("auto_size") else size
        self.orders[order_id] = {"id": order_id, "size": str(order_size),
                                 "left": "0" if kwargs.get("reduce_only") else str(abs(size)),
                                 "status": "finished" if kwargs.get("reduce_only") else "open"}
        if kwargs.get("auto_size"):
            side = "dual_long" if kwargs["auto_size"] == "close_long" else "dual_short"
            self._set_size(contract, side, 0)
            self.closed.append(kwargs["auto_size"])
        elif kwargs.get("reduce_only"):
            # In dual mode, a sell reduces long; a buy reduces short.
            side = "dual_long" if size < 0 else "dual_short"
            old = self._side_size(contract, side)
            delta = abs(size)
            new_size = max(0, abs(old) - delta)
            self._set_size(contract, side, new_size)
        return {"id": order_id}

    async def close_position(self, contract, size=None, price=None, *, auto_size=None):
        return await self.place_order(contract, 0, price=price or "0", tif="ioc",
                                      reduce_only=True, auto_size=auto_size)

    async def place_price_order(self, contract, size, trigger_price, rule, **kwargs):
        order_id = f"stop-{len(self.stops) + 1}"
        self.stops[order_id] = {
            "id": order_id, "status": "open", "reduce_only": True,
            "pos_margin_mode": "cross",
            "initial": {"reduce_only": True, "auto_size": kwargs.get("auto_size")},
            "trigger": {"price": str(trigger_price)},
        }
        return {"id": order_id}

    async def get_order(self, order_id, **_kwargs):
        return dict(self.orders[order_id])

    async def get_price_order(self, order_id, **_kwargs):
        return dict(self.stops[order_id])

    async def cancel_price_order(self, order_id, **_kwargs):
        self.stops[order_id]["status"] = "cancelled"
        return dict(self.stops[order_id])

    def _side_size(self, contract, mode):
        row = next((row for row in self.positions if row["contract"] == contract and row["mode"] == mode), None)
        return float(row["size"]) if row else 0

    def _set_size(self, contract, mode, size):
        row = next((row for row in self.positions if row["contract"] == contract and row["mode"] == mode), None)
        if row is None:
            row = {"contract": contract, "mode": mode, "leverage": "0", "entry_price": "100"}
            self.positions.append(row)
        row["size"] = str(size)


def settings():
    return SimpleNamespace(
        trading_env="demo", trading_scope="demo", trading_enabled=True, auto_trade_enabled=True,
        auto_trade_min_confidence=0.8, auto_trade_max_positions=3,
        auto_trade_default_margin_usdt=50, auto_trade_default_major_leverage=10,
        auto_trade_leverage=10, auto_trade_max_leverage=100,
        auto_trade_size_mode="message_margin", auto_trade_max_position_pct=10,
    )


def test_fixed_mode_uses_configured_usdt_and_ignores_message_size_and_pct(tmp_path):
    store = SignalStore(tmp_path / "fixed.sqlite3")
    exchange = DualExchange(dual_leg())
    config = settings()
    config.auto_trade_size_mode = "fixed"
    config.auto_trade_size = 50
    executor = ManagedTradeExecutor(config, store, exchange)
    intent = TradeIntent(is_trading=True, action="open", contract="HYPE_USDT", direction="long",
                         confidence=1, price=100, leverage=10, size=999, position_pct=1)
    contract = {"quanto_multiplier": "0.1", "order_size_min": 1, "order_size_max": 100000}

    size = asyncio.run(executor._size(intent, contract))

    # 50 USDT margin * 10x / (100 price * 0.1 multiplier) = 50 contracts.
    assert size == 50
    store.close()


def dual_leg(contract="HYPE_USDT", long_size="0", short_size="0", *, leverage="0"):
    return [
        {"contract": contract, "mode": "dual_long", "size": long_size,
         "leverage": leverage, "entry_price": "100", "cross_leverage_limit": "10"},
        {"contract": contract, "mode": "dual_short", "size": short_size,
         "leverage": leverage, "entry_price": "100", "cross_leverage_limit": "10"},
    ]


def managed_state(direction="short", size=4, *, fingerprint="tg:10:100", stop_id=None):
    return {
        "fingerprint": fingerprint, "chat_id": 10, "message_id": int(fingerprint.rsplit(":", 1)[1]),
        "env": "demo", "exchange": "gate", "position_mode": "dual", "margin_mode": "cross",
        "contract": "HYPE_USDT", "direction": direction, "status": "open", "state": "open",
        "filled_size": size, "entry_filled_size": size, "initial_position_size": size,
        "requested_size": size, "entry_price": 100, "stop_price": 120 if direction == "short" else 80,
        "stop_order_id": stop_id, "take_profits": [80 if direction == "short" else 120],
        "tp1_price": 80 if direction == "short" else 120,
    }


def test_dual_position_read_selects_side_and_rejects_same_side_margin_ambiguity(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="3"))
    executor = ManagedTradeExecutor(settings(), store, exchange)

    async def read_both_legs():
        return await asyncio.gather(
            executor._live_position("HYPE_USDT", "long"),
            executor._live_position("HYPE_USDT", "short"),
        )

    long_position, short_position = asyncio.run(read_both_legs())

    assert long_position["size"] == "2"
    assert short_position["size"] == "-3"
    exchange.positions.append({"contract": "HYPE_USDT", "mode": "dual_short", "size": "1",
                               "leverage": "5", "entry_price": "100"})
    with pytest.raises(TradingError, match="多个仓位腿"):
        asyncio.run(executor._live_position("HYPE_USDT", "short"))
    store.close()


def test_dual_open_targets_requested_direction_even_when_other_leg_is_open(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="0", short_size="3"))
    executor = ManagedTradeExecutor(settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="open", contract="HYPE_USDT", direction="long",
                         confidence=1, price=100, sl=90, size=2, order_type="limit")

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "pending"
    assert executor._position_mode == "dual_plus"
    assert exchange.placed[0]["size"] == 2
    assert exchange.placed[0]["pos_margin_mode"] == "cross"
    assert exchange._side_size("HYPE_USDT", "dual_short") == 3
    state = store.managed_trades("demo")[0]
    assert state["position_mode"] == "dual_plus"
    store.close()


@pytest.mark.parametrize("mode", ["single", "dual", "unknown", None])
@pytest.mark.parametrize("action", ["open", "reopen", "add", "update_params"])
def test_channel_entry_requires_confirmed_split_before_any_writes(tmp_path, action, mode):
    store = SignalStore(tmp_path / "split.sqlite3")
    exchange = DualExchange()
    exchange.mode = mode
    executor = ManagedTradeExecutor(settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action=action, contract="ETH_USDT", direction="short",
                         confidence=1, price=1430, sl=1440, leverage=100, position_pct=2,
                         take_profits=(1400, 1350, 1310))

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "review"
    assert "分仓" in result["reason"]
    assert not exchange.placed and not exchange.leverage_changes
    store.close()


def test_split_reads_only_explicit_cross_leg_even_after_restart(tmp_path):
    store = SignalStore(tmp_path / "split.sqlite3")
    leg = {"contract": "ETH_USDT", "mode": "dual_short", "position_mode": "dual_plus"}
    exchange = DualExchange([
        dict(leg, size="5", pos_margin_mode="isolated", leverage="0"),
        dict(leg, size="2", pos_margin_mode="cross", leverage="10"),
    ])
    executor = ManagedTradeExecutor(settings(), store, exchange)

    position = asyncio.run(executor._live_position("ETH_USDT", "short"))

    assert position["size"] == "-2"
    assert position["position_mode"] == "dual_plus"
    exchange.positions.pop()
    assert asyncio.run(executor._live_position("ETH_USDT", "short"))["size"] == "0"
    exchange.positions.append(dict(leg, size="2", leverage="0"))
    with pytest.raises(TradingError, match="模式不明"):
        asyncio.run(executor._live_position("ETH_USDT", "short"))
    store.close()


def test_dual_open_preserves_opposite_isolated_leg(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange([
        {"contract": "HYPE_USDT", "mode": "dual_long", "size": "0", "leverage": "0",
         "entry_price": "100", "cross_leverage_limit": "10"},
        {"contract": "HYPE_USDT", "mode": "dual_short", "size": "3", "leverage": "5",
         "entry_price": "100"},
    ])
    executor = ManagedTradeExecutor(settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="open", contract="HYPE_USDT", direction="long",
                         confidence=1, price=100, sl=90, size=2, order_type="limit")

    result = asyncio.run(executor.execute("tg:10:102", intent))

    assert result["status"] == "pending"
    assert exchange.placed[0]["size"] == 2
    assert exchange._side_size("HYPE_USDT", "dual_short") == 3
    store.close()


def test_dual_open_refuses_to_change_opposite_cross_leverage(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    positions = dual_leg(long_size="0", short_size="3")
    positions[1]["cross_leverage_limit"] = "20"
    exchange = DualExchange(positions)
    executor = ManagedTradeExecutor(settings(), store, exchange)
    intent = TradeIntent(is_trading=True, action="open", contract="HYPE_USDT", direction="long",
                         confidence=1, price=100, sl=90, size=2, order_type="limit", leverage=10)

    result = asyncio.run(executor.execute("tg:10:103", intent))

    assert result["status"] == "review"
    assert "按合约共享" in result["reason"]
    assert exchange.placed == []
    store.close()


def test_dual_context_keeps_long_and_short_positions_separate(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="3"))
    store.save_managed_trade("demo", managed_state("long", 2, fingerprint="tg:10:100"))
    store.save_managed_trade("demo", managed_state("short", 3, fingerprint="tg:10:101"))
    executor = ManagedTradeExecutor(settings(), store, exchange)

    context = asyncio.run(executor.context(10, reconcile=False))

    sizes = {row["direction"]: row["live_position"]["size"] for row in context["managed_trades"]}
    assert sizes == {"long": "2", "short": "-3"}
    assert len(context["positions"]) == 2
    store.close()


def test_unconfirmed_add_cannot_be_repeated_by_a_second_message(tmp_path):
    store = SignalStore(tmp_path / "add.sqlite3")
    exchange = DualExchange(dual_leg(short_size="4"))
    state = managed_state("short", 4)
    store.save_managed_trade("demo", state)
    intent = TradeIntent(is_trading=True, action="add", contract="HYPE_USDT", direction="short",
                         confidence=1, size=1, target_fingerprint=state["fingerprint"])

    async def lost_ack(*args, **kwargs):
        exchange.placed.append(kwargs)
        raise TradingError("acknowledgement lost", unknown=True)

    exchange.place_order = lost_ack
    try:
        executor = ManagedTradeExecutor(settings(), store, exchange)
        assert asyncio.run(executor.execute("tg:10:101", intent))["status"] == "unknown"
        executor = ManagedTradeExecutor(settings(), store, exchange)
        assert asyncio.run(executor.execute("tg:10:102", intent))["status"] == "review"
        assert len(exchange.placed) == 1
        assert store.managed_trades("demo")[0]["status"] == "unknown"
    finally:
        store.close()
def test_dual_add_order_uses_only_the_managed_direction(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="4"))
    executor = ManagedTradeExecutor(settings(), store, exchange)
    state = managed_state("short", 4)
    store.save_managed_trade("demo", state)
    intent = TradeIntent(is_trading=True, action="add", contract="HYPE_USDT", direction="short",
                         confidence=1, size=1, target_fingerprint=state["fingerprint"])

    result = asyncio.run(executor.execute("tg:10:101", intent))

    assert result["status"] == "pending"
    assert exchange.placed[0]["size"] == -1
    assert exchange.placed[0]["pos_margin_mode"] == "cross"
    assert exchange._side_size("HYPE_USDT", "dual_long") == 2
    assert exchange._side_size("HYPE_USDT", "dual_short") == 4
    store.close()


@pytest.mark.parametrize("mode", ["dual", "dual_plus"])
def test_dual_close_and_stop_target_only_the_short_leg(tmp_path, mode):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="4"))
    executor = ManagedTradeExecutor(settings(), store, exchange)
    state = managed_state("short", 4)
    state["position_mode"] = mode
    exchange.mode = mode
    store.save_managed_trade("demo", state)
    intent = TradeIntent(is_trading=True, action="close", contract="HYPE_USDT", direction="short", confidence=1)

    result = asyncio.run(executor._submit_reduce(state, 4, 4, "tg:10:100:close", intent, close=True))

    assert result["status"] == "closed"
    assert exchange.closed == ["close_short"]
    assert exchange._side_size("HYPE_USDT", "dual_long") == 2
    assert exchange._side_size("HYPE_USDT", "dual_short") == 0
    store.close()


@pytest.mark.parametrize("mode", ["dual", "dual_plus"])
def test_dual_partial_reduce_and_protective_stop_keep_leg_selector(tmp_path, mode):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="4"))
    executor = ManagedTradeExecutor(settings(), store, exchange)
    state = managed_state("short", 4, stop_id="old-stop")
    state["position_mode"] = mode
    exchange.mode = mode
    exchange.stops["old-stop"] = {"id": "old-stop", "status": "open", "reduce_only": True,
                                   "trigger": {"price": "120"}}
    store.save_managed_trade("demo", state)
    intent = TradeIntent(is_trading=True, action="reduce", contract="HYPE_USDT", direction="short", confidence=1)

    result = asyncio.run(executor._submit_reduce(state, 1, 4, "tg:10:100:reduce", intent))

    assert result["status"] == "success"
    reduce_order = exchange.placed[0]
    assert reduce_order["size"] == 1 and reduce_order["reduce_only"] is True
    assert exchange._side_size("HYPE_USDT", "dual_long") == 2
    assert exchange._side_size("HYPE_USDT", "dual_short") == 3
    replacement = exchange.stops[state["stop_order_id"]]
    assert replacement["initial"]["auto_size"] == "close_short"
    store.close()


def test_reconcile_checks_short_leg_without_replacing_other_side(tmp_path):
    store = SignalStore(tmp_path / "dual.sqlite3")
    exchange = DualExchange(dual_leg(long_size="2", short_size="3"))
    state = managed_state("short", 3, stop_id="short-stop")
    exchange.stops["short-stop"] = {"id": "short-stop", "status": "open", "reduce_only": True,
                                     "trigger": {"price": "120"},
                                     "initial": {"reduce_only": True}}
    store.save_managed_trade("demo", state)
    executor = ManagedTradeExecutor(settings(), store, exchange)

    asyncio.run(executor.reconcile())

    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert saved["filled_size"] == 3
    assert exchange._side_size("HYPE_USDT", "dual_long") == 2
    assert exchange._side_size("HYPE_USDT", "dual_short") == 3
    assert not exchange.placed
    store.close()


@pytest.mark.parametrize("margin,auto_size", [("isolated", "close_short"), ("cross", "close_long")])
def test_split_stop_repair_keeps_other_legs_stop(tmp_path, margin, auto_size):
    store = SignalStore(tmp_path / "split.sqlite3")
    exchange = DualExchange(dual_leg(short_size="3"))
    state = managed_state("short", 3, stop_id="other-stop")
    state["position_mode"] = "dual_plus"
    exchange.stops["other-stop"] = {
        "id": "other-stop", "status": "open", "pos_margin_mode": margin,
        "trigger": {"price": "120"}, "initial": {"reduce_only": True, "auto_size": auto_size},
    }
    store.save_managed_trade("demo", state)
    executor = ManagedTradeExecutor(settings(), store, exchange)

    asyncio.run(executor.reconcile())
    asyncio.run(executor.reconcile())

    saved = store.managed_trades("demo")[0]
    assert saved["status"] == "open"
    assert exchange.stops["other-stop"]["status"] == "open"
    assert len(exchange.stops) == 2
    stop = exchange.stops[saved["stop_order_id"]]
    assert stop["pos_margin_mode"] == "cross"
    assert stop["initial"]["auto_size"] == "close_short"
    store.close()
