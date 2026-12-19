from dataclasses import replace

import pytest

from ict_signal.config import Settings
from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent
from test_missed_reentry import FakeExchange, _missed_state, _settings


class SizingExchange(FakeExchange):
    def __init__(self):
        super().__init__("1395")
        self.available = "100"
        self.account = {"total": "100", "unrealised_pnl": "0"}
        self.spec = {"quanto_multiplier": "0.01", "order_size_min": 1, "leverage_max": "100"}
        self.last_price = "1395"
        self.book = []
        self.positions = []
        self.pending = []

    async def get_account(self):
        return {**await super().get_account(), **self.account}

    async def get_contract(self, contract):
        return {"name": contract, **self.spec}

    async def get_account_book(self, start, end, **kwargs):
        return self.book

    async def get_positions(self):
        return self.positions

    async def get_orders(self, **kwargs):
        return self.pending

    async def get_price_orders(self, **kwargs):
        return []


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
