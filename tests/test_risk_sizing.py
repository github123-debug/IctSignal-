import time
from dataclasses import replace

import pytest

from ict_signal.autotrade import MessageTrader
from ict_signal.config import Settings
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent
from test_dual_mode_execution import DualExchange, dual_leg, managed_state
from test_missed_reentry import FakeExchange, _missed_state, _settings


class SizingExchange(FakeExchange):
    def __init__(self):
        super().__init__("1395")
        self.available = "100"
        self.account = {"total": "100", "unrealised_pnl": "0"}
        self.fills = []
        self.midnight = "100"
        self.spec = {"quanto_multiplier": "0.01", "order_size_min": 1, "leverage_max": "100"}
        self.last_price = "1395"
        self.book = []
        self.positions = []
        self.pending = []
        self.triggers = []

    async def get_account(self):
        return {"position_mode": "dual_plus", "available": self.available, **self.account}

    async def get_personal_trades(self, start, end, **kwargs):
        return self.fills

    async def get_midnight_mark(self, contract, start):
        return self.midnight

    async def get_contract(self, contract):
        return {"name": contract, **self.spec}

    async def get_account_book(self, start, end, **kwargs):
        assert start % 86400 == 0 and start <= int(time.time()) < end
        offset = kwargs["offset"]
        return self.book[offset:offset + kwargs["limit"]] if self.book is not None else None

    async def get_positions(self):
        return self.positions

    async def get_orders(self, **kwargs):
        return self.pending

    async def get_price_orders(self, **kwargs):
        return self.triggers


@pytest.fixture
def executor(tmp_path):
    settings = _settings()
    settings.auto_trade_size_mode = "fixed_margin"
    settings.auto_trade_leverage = 100
    settings.auto_trade_max_positions = 5
    store = SignalStore(tmp_path / "sizing.sqlite3")
    try:
        yield ManagedTradeExecutor(settings, store, SizingExchange())
    finally:
        store.close()


def signal(**values):
    return replace(TradeIntent(True, "open", "ETH_USDT", direction="short", price=1395,
                               entry_min=1392, entry_max=1398, sl=1405, confidence=1,
                               leverage=100, order_type="limit"), **values)


def test_default_configuration(tmp_path, monkeypatch):
    for key in ("AUTO_TRADE_SIZE_MODE", "AUTO_TRADE_FIXED_MARGIN_USDT"):
        monkeypatch.delenv(key, raising=False)
    settings = Settings.from_env(tmp_path / "absent")
    assert settings.auto_trade_size_mode == "message_margin"
    assert settings.auto_trade_fixed_margin_usdt == 5
    for value in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="AUTO_TRADE_FIXED_MARGIN_USDT"):
            replace(settings, auto_trade_size_mode="fixed_margin", auto_trade_fixed_margin_usdt=value).validate()


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [
    {"position_pct": 2}, {"position_pct": 10}, {}, {"size": 999},
    {"size": 999, "position_pct": 25, "position_pct_max": 50}, {"leverage": None},
])
async def test_fixed_margin_ignores_message_size(executor, values):
    intent = signal(**values)
    result = await executor.execute("tg:10:1", intent)
    assert result["status"] == "pending"
    assert executor.client.placed[0]["size"] == -35
    executor.store.save_channel_trade_record("demo", {"chat_id": 10, "message_id": 1, "sent_ts": 1000, "text": "ETH空"},
                                             {"contract": "ETH_USDT", "action": "open"},
                                             recognition_status="identified", execution_status="pending")
    for row in (result["state"], executor.store.channel_trade_records("demo")[0]):
        assert row["size_mode"] == "fixed_margin"
        assert row["margin_usdt"] == 5
        assert row["estimated_margin_usdt"] == 4.8825


@pytest.mark.asyncio
async def test_75_equity_10_margin_zec_signal_exceeds_configured_stop_risk(executor):
    executor.settings.auto_trade_size_mode = "fixed"
    executor.settings.auto_trade_size = 10
    executor.settings.auto_trade_leverage = 50
    executor.settings.auto_trade_max_total_risk_pct = 15
    executor.client.available = "75"
    executor.client.account = {"total": "75", "unrealised_pnl": "0"}
    intent = signal(contract="ZEC_USDT", price=650, entry_min=645, entry_max=655,
                    sl=670, take_profits=(620, 600, 590), leverage=50,
                    position_pct=2, position_pct_max=2)

    result = await executor.execute("tg:10:122101", intent)

    assert result["status"] == "review"
    assert "总止损风险" in result["reason"]
    assert "75 USDT 的 15% 上限" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
@pytest.mark.parametrize("balance,spec,leverage,reason", [
    ("4.99", {}, 100, "可用余额"),
    ("100", {"leverage_max": "99"}, 100, "交易所当前上限"),
    ("100", {"leverage_max": "99"}, None, "交易所当前上限"),
    ("100", {}, 101, "配置上限"),
    ("100", {"order_size_min": 36}, 100, "最小张数"),
    ("100", {"order_size_min_quote": 500}, 100, "最小名义价值"),
])
async def test_fixed_rejections(executor, balance, spec, leverage, reason):
    executor.client.available = balance
    executor.client.spec.update(spec)
    result = await executor.execute("tg:10:2", signal(leverage=leverage))
    assert result["status"] == "review" and reason in result["reason"]
    if "最小" in reason:
        assert "最少保证金 5.022" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
async def test_fixed_reentry(executor):
    old = dict(_missed_state(), contract="ETH_USDT", status="missed", state="missed",
               stop_price=1405, tp1_price=1350, take_profits=[1350])
    executor.store.save_managed_trade("demo", old)
    executor.client.orders["entry-1"]["status"] = "cancelled"
    intent = signal(action="reopen", target_fingerprint=old["fingerprint"], reentry_confirmed=True)
    result = await executor.execute("tg:10:101", intent)
    assert result["status"] == "pending"
    assert result["state"]["requested_size"] == 35
    assert "risk_budget_usdt" not in result["state"]
    assert result["state"]["margin_usdt"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("available", ["1000", "600", "19.99"])
async def test_percentage_uses_equity(executor, available):
    executor.settings.auto_trade_size_mode = "message_margin"
    executor.client.account.update(total="950", unrealised_pnl="50")
    executor.client.available = available
    result = await executor.execute("tg:10:1", signal(position_pct=2))
    if available == "19.99":
        assert result["status"] == "review" and "可用余额不足" in result["reason"]
        assert not executor.client.placed
    else:
        assert result["status"] == "pending"
        assert result["state"]["margin_usdt"] == 20
        assert executor.client.placed[0]["size"] == -143


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [
    {"total": "100"}, {"unrealised_pnl": "1"}, {"total": "nan", "unrealised_pnl": "0"},
    {"total": "100", "unrealised_pnl": "-100"}, {"total": "100", "unrealised_pnl": "-101"},
])
async def test_invalid_equity_rejected(executor, account):
    executor.settings.auto_trade_size_mode = "message_margin"
    executor.client.account = account
    result = await executor.execute("tg:10:1", signal(position_pct=2))
    assert result["status"] == "review" and "总权益" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [True, False])
@pytest.mark.parametrize("stop,reason", [
    (None, "开仓缺少止损价，拒绝下单"), (1394, "止损价与入场方向不匹配"),
])
async def test_entry_stop_required(executor, interval, stop, reason):
    intent = signal(sl=stop) if interval else signal(sl=stop, entry_min=None, entry_max=None)
    result = await executor.execute("tg:10:1", intent)
    assert result == {"status": "review", "reason": reason}
    assert not executor.client.placed


def test_risk_defaults_and_bounds():
    settings = Settings()
    assert settings.auto_trade_max_total_risk_pct == 15
    assert settings.auto_trade_max_daily_loss_pct == 10
    for key in ("auto_trade_max_total_risk_pct", "auto_trade_max_daily_loss_pct"):
        for value in (0, -1, 101, float("nan"), float("inf")):
            with pytest.raises(ValueError, match=key.upper()):
                replace(settings, **{key: value}).validate()


def existing(executor, size=140, stop=90):
    row = dict(managed_state("long", size), contract="BTC_USDT", stop_price=stop)
    executor.store.save_managed_trade("demo", row)
    executor.client.positions = [{"contract": "BTC_USDT", "size": str(size), "entry_price": "100"}]
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed_margin", "message_margin"])
async def test_risk_releases_after_close(executor, mode):
    executor.settings.auto_trade_size_mode = mode
    row = existing(executor)
    intent = signal(position_pct=2)
    result = await executor.execute("tg:10:1", intent)
    assert result["status"] == "review" and "总止损风险" in result["reason"]
    assert not executor.client.placed
    executor.store.save_managed_trade("demo", dict(row, status="closed", filled_size=0))
    executor.client.positions.clear()
    assert (await executor.execute("tg:10:2", intent))["status"] == "pending"


@pytest.mark.asyncio
async def test_partial_fill_and_current_stop_count_once(executor):
    row = existing(executor, size=15, stop=90)
    row.update(status="pending", state="pending_entry", requested_size=115, entry_order_id="25",
               entry_filled_size=15, price=100)
    executor.store.save_managed_trade("demo", row)
    executor.client.pending = [{"contract": "BTC_USDT", "size": "115", "price": "100", "left": "100", "id": 25}]
    result = await executor.execute("tg:10:1", signal(sl=1405.01))
    assert result["status"] == "review" and "总止损风险" in result["reason"]
    # 15 * .01 * 10 + 100 * .01 * 10 + 35 * .01 * 10 = 15, exactly allowed.
    assert (await executor.execute("tg:10:2", signal()))["status"] == "pending"


@pytest.mark.asyncio
async def test_reduced_size_and_moved_stop(executor):
    row = existing(executor, size=10, stop=99)
    row.update(initial_position_size=1500, requested_size=1500, entry_filled_size=1500)
    executor.store.save_managed_trade("demo", row)
    assert (await executor.execute("tg:10:1", signal()))["status"] == "pending"


def flow(kind, amount):
    return {"time": int(time.time()), "type": kind, "change": str(amount)}


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [("0", "pending"), ("-0.00001", "review")])
async def test_daily_loss_fees_funding_transfers_and_utc(executor, value, expected):
    now = int(time.time())
    executor.client.account.update(total="190", unrealised_pnl="20")
    executor.client.book = [flow("dnw", "100"), flow("pnl", "-9"), flow("fee", "-0.5"),
                            flow("fund", "-0.5"), flow("fund", value),
                            dict(flow("fee", "-200"), time=now - now % 86400 - 1)]
    executor.client.fills = [{"contract": "BTC_USDT", "create_time": now, "size": "100", "price": "100"},
                             {"contract": "BTC_USDT", "create_time": now, "size": "-100", "price": "91"}]
    result = await executor.execute("tg:10:1", signal())
    assert result["status"] == expected
    if expected == "review":
        assert "当日已实现净亏损" in result["reason"] and not executor.client.placed


@pytest.mark.asyncio
async def test_carried_position_and_partial_close_at_midnight(executor):
    existing(executor, size=50, stop=100)
    executor.client.midnight = "110"
    executor.client.account.update(total="79.9", unrealised_pnl="80")
    executor.client.book = [flow("pnl", "-10"), flow("fee", "-0.1")]
    executor.client.fills = [{"contract": "BTC_USDT", "create_time": int(time.time()), "size": "-50", "price": "80"}]
    result = await executor.execute("tg:10:1", signal())
    assert result["status"] == "review" and "起始权益 100" in result["reason"]


@pytest.mark.asyncio
async def test_daily_loss_pagination_and_reentry(executor):
    old = dict(_missed_state(), contract="ETH_USDT", status="missed", state="missed",
               stop_price=1405, tp1_price=1350, take_profits=[1350])
    executor.store.save_managed_trade("demo", old)
    executor.client.orders["entry-1"]["status"] = "cancelled"
    executor.client.book = [dict(flow("fee", "-0.1"), id=i) for i in range(1, 121)]
    intent = signal(action="reopen", target_fingerprint=old["fingerprint"], reentry_confirmed=True)
    result = await executor.execute("tg:10:101", intent)
    assert result["status"] == "review" and "当日" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
@pytest.mark.parametrize("book", [None, [flow("fee", "bad")], [flow("fund", "-12")]])
async def test_review_reason_reaches_channel(executor, book):
    class Classifier:
        last_usage = {}

        async def classify(self, text, context):
            return signal()

    executor.client.book = book
    executor.settings.tg_listen_chat = "10"
    trader = MessageTrader(executor.settings, executor.store, Classifier(), executor)
    now = int(time.time() * 1000)
    trader._baseline_ms = now - 10
    result = await trader.handle({"chat_id": 10, "message_id": 5, "sent_ts": now, "text": "ETH 空单 1395 止损 1405"})
    assert result["status"] == "review" and "当日" in result["reason"]
    assert executor.store.channel_trade_records("demo")[0]["reason"] == result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
@pytest.mark.parametrize("action,expected", [
    ("open", "review"), ("add", "review"), ("reduce", "success"), ("close", "closed"), ("move_stop", "success"),
])
async def test_daily_limit_only_blocks_increased_exposure(executor, action, expected):
    class LosingExchange(DualExchange):
        async def get_account_book(self, start, end, **kwargs):
            return [flow("fund", "-120")]

    exchange = LosingExchange(dual_leg(short_size="4"))
    row = managed_state("short", 4)
    row["position_mode"] = "dual_plus"
    executor.store.save_managed_trade("demo", row)
    executor.client = exchange
    if action == "open":
        intent = signal(leverage=50)
    else:
        intent = TradeIntent(True, action, "HYPE_USDT", direction="short", size=1, confidence=1,
                             sl=110 if action == "move_stop" else None, target_fingerprint=row["fingerprint"])
    result = await executor.execute("tg:10:101", intent)
    assert result["status"] == expected, result
    if expected == "review":
        assert "当日" in result["reason"] and not exchange.placed and not exchange.leverage_changes
        assert executor.store.managed_trade_for_message("demo", 10, 100)["status"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_price", [None, "80"])
async def test_mismatched_protection(executor, trigger_price):
    row = existing(executor, size=2)
    row["stop_order_id"] = "123"
    executor.store.save_managed_trade("demo", row)
    if trigger_price:
        executor.client.triggers = [{
            "id": 123, "pos_margin_mode": "cross",
            "initial": {"contract": "BTC_USDT", "auto_size": "close_long", "reduce_only": True},
            "trigger": {"rule": 2, "price": trigger_price},
        }]
    result = await executor.execute("tg:10:1", signal())
    assert result["status"] == "review" and "止损" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
async def test_add_checks_combined_stop_risk_before_writing(executor):
    executor.client = DualExchange(dual_leg(short_size="4"))
    executor.settings.auto_trade_max_total_risk_pct = 0.9
    row = managed_state("short", 4)
    executor.store.save_managed_trade("demo", row)
    intent = TradeIntent(True, "add", "HYPE_USDT", direction="short", size=1, confidence=1,
                         target_fingerprint=row["fingerprint"])
    result = await executor.execute("tg:10:101", intent)
    assert result["status"] == "review" and "总止损风险" in result["reason"]
    assert not executor.client.placed
    assert executor.store.managed_trade_for_message("demo", 10, 100)["status"] == "open"


@pytest.mark.asyncio
async def test_missing_midnight_mark_rejects_entry(executor):
    existing(executor, size=1)
    executor.client.midnight = None
    result = await executor.execute("tg:10:1", signal())
    assert result["status"] == "review" and "零点标记价" in result["reason"]
    assert not executor.client.placed


@pytest.mark.asyncio
async def test_unfilled_order_reserves_risk(executor):
    row = dict(managed_state("long", 0), contract="BTC_USDT", status="pending", state="pending_entry",
               entry_order_id="21", price=100, stop_price=90, requested_size=140)
    executor.store.save_managed_trade("demo", row)
    executor.client.pending = [{"id": "21", "contract": "BTC_USDT", "size": 140, "left": 140, "price": 100}]
    result = await executor.execute("tg:10:1", signal())
    assert result["status"] == "review" and "总止损风险" in result["reason"]
    assert not executor.client.placed
