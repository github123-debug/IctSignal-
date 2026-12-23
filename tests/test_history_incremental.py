from __future__ import annotations

import asyncio
import time

import pytest

from ict_signal.storage import SignalStore
from ict_signal.trading import GateFuturesClient
from ict_signal.trade_history import _associate_funding, _fetch_pages, fetch_history, history_summary, sync_history


class SmallPageGate:
    """A server may clamp page length below the client's requested limit."""

    def __init__(self, now):
        self.rows = [dict(id=str(i), order_id=str(i), contract="BTC_USDT",
                          create_time=now - 10, size="1", price="100", fee="0.1")
                     for i in range(5)]
        self.requests = []

    async def get_personal_trades(self, start, end, *, offset=0, limit=1000):
        self.requests.append((start, end, offset))
        rows = [row for row in self.rows if start <= row["create_time"] < end]
        return rows[offset:offset + min(limit, 2)]

    async def get_account_book(self, start, end, **kwargs):
        return []


def test_decimal_history_repairs_integer_cache_without_moving_checkpoint_on_failure(tmp_path):
    now = int(time.time())
    scope = "gate:demo:42"
    store = SignalStore(tmp_path / "decimal.sqlite3")
    old = dict(trade_id="t", contract="ETH_USDT", create_time=now - 86400,
               size=0, close_size=0, price="100", fee="0.01")
    with store.connection:
        store.upsert_history_raw_event(scope, "fill", "t", old["create_time"], old)
    store.save_trade_history_sync_state(scope, covered_from=now - 100000, covered_to=now - 60,
                                        status="failed")

    class Gate(GateFuturesClient):
        def __init__(self):
            self.old_calls = 0

        async def _request(self, method, path, *, params, **kwargs):
            assert method == "GET"
            if path.endswith("account_book"):
                return []
            assert path.endswith("my_trades_timerange")
            assert kwargs["extra_headers"] == {"X-Gate-Size-Decimal": "1"}
            if not params["offset"] and params["from"] <= old["create_time"] < params["to"]:
                self.old_calls += 1
                if self.old_calls > 1:
                    return [dict(old, size="-0.4", close_size="0.4")]
            return []

    gate = Gate()

    def sync():
        return asyncio.run(sync_history(store, gate, env="demo", account_scope=scope,
                                        start_ts=now - 100000, end_ts=now))

    assert sync()["status"] == "failed"
    assert store.trade_history_sync_state(scope)["covered_to"] == now - 60
    assert sync()["status"] == sync()["status"] == "complete"
    assert gate.old_calls == 2
    rows, _ = store.trade_history_all(scope, start_ts=now - 100000, end_ts=now)
    assert [(row["signed_size"], row["close_size"]) for row in rows] == [("-0.4", "0.4")]


def test_regression_fetch_history_reads_persisted_rows_offline(tmp_path):
    now = int(time.time())
    store = SignalStore(tmp_path / "history.sqlite3")
    gate = SmallPageGate(now)
    asyncio.run(sync_history(store, gate, env="demo", account_scope="gate:demo:42"))
    class Offline:
        def __getattr__(self, name):
            raise AssertionError("A local history read must never call Gate")
    result = asyncio.run(fetch_history(Offline(), store, env="demo", start_ts=now - 60,
                                      end_ts=now + 1, account_scope="gate:demo:42"))
    assert len(result["executions"]) == 5


def test_regression_manual_sync_persists_coverage(tmp_path):
    now = int(time.time())
    store = SignalStore(tmp_path / "history.sqlite3")
    asyncio.run(sync_history(store, SmallPageGate(now), env="demo", account_scope="gate:demo:42"))
    state = store.trade_history_sync_state("gate:demo:42")
    assert state["status"] == "complete"
    assert state["covered_to"] >= now
    assert len(store.trade_history_all("gate:demo:42", start_ts=now - 60, end_ts=now + 1)[0]) == 5


def test_regression_funding_retains_closed_position_interval():
    source = {"contract": "BTC_USDT", "state": {
        "status": "closed", "submitted_at": 100, "closed_at": 200,
    }}
    assert _associate_funding({"contract": "BTC_USDT", "time": 150}, [source], 0) is source
    assert _associate_funding({"contract": "BTC_USDT", "time": 201}, [source], 0) is None


def test_regression_clamped_page_does_not_silently_lose_rows():
    gate = SmallPageGate(100)
    rows, complete = asyncio.run(_fetch_pages(gate, "get_personal_trades", 0, 101))
    assert len(rows) == 5
    assert complete
    assert [row[2] for row in gate.requests] == [0, 2, 4, 5]


def test_incremental_sync_is_idempotent_and_account_scoped(tmp_path):
    now = int(time.time())
    store = SignalStore(tmp_path / "history.sqlite3")
    gate = SmallPageGate(now)
    first = asyncio.run(sync_history(store, gate, env="demo", account_scope="gate:demo:42",
                                     start_ts=now - 60, end_ts=now))
    before = len(store.trade_history_all("gate:demo:42", start_ts=now - 60, end_ts=now)[0])
    second = asyncio.run(sync_history(store, gate, env="demo", account_scope="gate:demo:42",
                                      start_ts=now - 60, end_ts=now))
    after = len(store.trade_history_all("gate:demo:42", start_ts=now - 60, end_ts=now)[0])
    assert first["status"] == second["status"] == "complete"
    assert before == after == 5
    assert store.trade_history_all("gate:demo:43", start_ts=now - 60, end_ts=now) == ([], [])


def test_failed_window_does_not_advance_and_next_sync_resumes(tmp_path):
    now = int(time.time())
    store = SignalStore(tmp_path / "history.sqlite3")

    class FailsOnce(SmallPageGate):
        def __init__(self, timestamp):
            super().__init__(timestamp)
            self.failed = False

        async def get_account_book(self, start, end, **kwargs):
            if not self.failed and start >= now - 30 * 86400:
                self.failed = True
                raise OSError("private request details must not reach status")
            return []

    gate = FailsOnce(now)
    failed = asyncio.run(sync_history(store, gate, env="demo", account_scope="gate:demo:42",
                                      start_ts=now - 60 * 86400, end_ts=now))
    assert failed["status"] == "failed"
    assert "private request details" not in failed["error"]
    first_coverage = store.trade_history_sync_state("gate:demo:42")["covered_to"]
    resumed = asyncio.run(sync_history(store, gate, env="demo", account_scope="gate:demo:42",
                                       start_ts=now - 60 * 86400, end_ts=now))
    assert resumed["status"] == "complete"
    assert resumed["covered_to"] >= now - 1
    assert first_coverage is None or resumed["covered_to"] >= first_coverage


def test_summary_has_all_account_and_channel_signal_views():
    executions = [
        {"trade_id": "o", "fingerprint": "sig", "contract": "BTC_USDT", "action": "open",
         "signed_size": "1", "fee": "-1", "realized_pnl": None, "event_ts": 100, "status": "verified"},
        {"trade_id": "c", "fingerprint": "sig", "contract": "BTC_USDT", "action": "close",
         "signed_size": "-1", "fee": "-1", "realized_pnl": "12", "event_ts": 200, "status": "verified"},
        {"trade_id": "m", "fingerprint": None, "contract": "BTC_USDT", "action": "external",
         "signed_size": "1", "fee": "-0.5", "realized_pnl": None, "event_ts": 300, "status": "verified"},
    ]
    all_summary = history_summary(executions, [], None)
    channel_summary = history_summary(executions, [], None, channel_only=True)
    assert all_summary["fees"] == "-2.5"
    assert channel_summary["fees"] == "-2"
    assert channel_summary["statistics_scope"] == "channel"
    assert channel_summary["signals"][0]["net_pnl"] == "10"
    assert channel_summary["by_symbol"][0]["win_rate_pct"] == "100"


class Portfolio:
    def __init__(self):
        self.fills = [
            dict(id="1", order_id="entry", contract="ETH_USDT", size="5", close_size="0",
                 price="2000", fee="0.3", create_time=100),
            dict(id="2", order_id="exit", contract="ETH_USDT", size="-2", close_size="-2",
                 price="2020", fee="0.2", create_time=180),
            dict(id="3", order_id="exit", contract="ETH_USDT", size="-3", close_size="-3",
                 price="2030", fee="0.2", create_time=200),
        ]
        self.flows = [
            dict(id="f", time=150, type="fund", contract="ETH_USDT", change="-0.1"),
            dict(id="p", time=180, type="pnl", contract="ETH_USDT", trade_id="2", change="-3"),
            dict(id="q", time=200, type="pnl", contract="ETH_USDT", trade_id="3", change="4"),
        ]

    async def get_personal_trades(self, start, end, *, offset, limit):
        return [row for row in self.fills if start <= row["create_time"] < end][offset:offset + 2]

    async def get_account_book(self, start, end, *, offset, limit):
        return [row for row in self.flows if start <= row["time"] < end][offset:offset + 1]


def _save_signals(store, env="demo"):
    state = {"chat_id": 1, "message_id": 1, "fingerprint": "tg:1:1", "direction": "long",
             "contract": "ETH_USDT", "submitted_at": 80, "status": "closed",
             "entry_order_id": "entry", "closed_at": 200, "filled_size": 0}
    store.history_source_key = (env, "key-id")
    store.bind_history_key(env, "key-id", f"gate:{env}:42")
    store.save_managed_trade(env, state)
    store.claim_trade_operation(env, "tg:1:1:close", "close", "ETH_USDT", {})
    store.finish_trade_operation(env, "tg:1:1:close", "success", {"id": "exit"})
    for message_id, status in enumerate(("missed", "cancelled"), 2):
        store.save_managed_trade(env, {**state, "message_id": message_id, "status": status,
                                      "fingerprint": f"tg:1:{message_id}", "entry_order_id": None})


def _sync(store, gate, env="demo", user=42):
    result = asyncio.run(sync_history(store, gate, env=env, account_scope=f"gate:{env}:{user}",
                                      start_ts=1, end_ts=300))
    assert result["status"] == "complete"


def test_signal_summary_uses_all_fills_and_funding_across_dates(tmp_path):
    with SignalStore(tmp_path / "history.sqlite3") as store:
        _save_signals(store)
        gate = Portfolio()
        _sync(store, gate)
        scope = "gate:demo:42"
        for _ in range(2):
            executions, flows = store.trade_history_all(scope, start_ts=195, end_ts=205)
            assert len(executions) == 1
            summary = history_summary(executions, flows, None, ledger=(store, scope, 195, 205),
                                      sources=store.history_source_snapshots(scope))
            assert summary["trade_pnl"] == "4"
            statuses = {row["status"]: row for row in summary["signals"]}
            assert set(statuses) == {"closed", "missed", "cancelled"}
            assert statuses["closed"]["net_pnl"] == "0.2"
            assert statuses["closed"]["fill_count"] == 3
            assert summary["by_symbol"][0]["trades"] == 1
            assert summary["by_symbol"][0]["win_rate_pct"] == "100"
            store.clear_trade_history(scope)
            assert store.trade_history_all(scope, start_ts=1, end_ts=300) == ([], [])
            _sync(store, gate)


def test_provenance_isolated_across_environments_and_accounts(tmp_path):
    with SignalStore(tmp_path / "history.sqlite3") as store:
        for env in ("demo", "real"):
            _save_signals(store, env)
            # Simulate coincident order IDs before syncing the true owner.
            _sync(store, Portfolio(), env, 43)
            assert not store.history_source_snapshots(f"gate:{env}:43")
            _sync(store, Portfolio(), env)
            assert len(store.history_source_snapshots(f"gate:{env}:42")) == 3


@pytest.mark.parametrize("manual_time", [90, 120])
def test_funding_remains_visible_but_unassigned_with_manual_overlap(tmp_path, manual_time):
    with SignalStore(tmp_path / "history.sqlite3") as store:
        _save_signals(store)
        gate = Portfolio()
        gate.fills.append(dict(gate.fills[0], id="external", order_id="m", create_time=manual_time))
        _sync(store, gate)
        rows, flows = store.trade_history_all("gate:demo:42", start_ts=1, end_ts=300)
        summary = history_summary(rows, flows, None, channel_only=True)
        assert summary["unattributed_funding"] == "-0.1"
        assert summary["unattributed_funding_count"] == 1
        assert summary["unattributed_funding_rows"][0]["status"] == "review"
        assert summary["funding"] == "0"
        assert history_summary(rows, flows, None)["funding"] == "-0.1"


def test_missing_fee_and_missing_profit_not_verified_as_zero(tmp_path):
    with SignalStore(tmp_path / "history.sqlite3") as store:
        _save_signals(store)
        gate = Portfolio()
        gate.fills[2].pop("fee")
        gate.flows.pop(1)
        _sync(store, gate)
        result = asyncio.run(fetch_history(None, store, env="demo", account_scope="gate:demo:42",
                                           start_ts=1, end_ts=300))
        rows = result["executions"]
        assert rows[1]["status"] == "pnl_pending" and rows[1]["realized_pnl"] is None
        assert rows[2]["status"] == "fee_pending" and rows[2]["fee"] is None
        summary = history_summary(rows, result["cashflows"], None)
        assert summary["incomplete_count"] == 2
        assert summary["signals"][0]["net_pnl"] is None
        assert summary["by_symbol"][0]["win_rate_pct"] is None
        assert history_summary([rows[1]], [], None)["trade_pnl"] is None
        assert history_summary([rows[2]], [], None)["fees"] is None


def test_overlap_backfill_extends_contiguous_coverage_and_recovers_cancel(tmp_path):
    with SignalStore(tmp_path / "history.sqlite3") as store:
        now = int(time.time())
        scope = "gate:demo:42"
        gate = SmallPageGate(now)
        asyncio.run(sync_history(store, gate, env="demo", account_scope=scope,
                                 start_ts=now - 600, end_ts=now - 60))
        gate.requests.clear()
        asyncio.run(sync_history(store, gate, env="demo", account_scope=scope,
                                 start_ts=now - 600, end_ts=now))
        assert gate.requests[0][0] == now - 60 - 300
        requested = now - 70 * 86400
        class Cancelled(SmallPageGate):
            async def get_account_book(self, start, end, **kwargs):
                raise asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(sync_history(store, Cancelled(now), env="demo", account_scope=scope,
                                     start_ts=requested, end_ts=now))
        state = store.trade_history_sync_state(scope)
        assert state["covered_from"] == now - 600 and state["status"] == "partial"
        resumed = asyncio.run(sync_history(store, gate, env="demo", account_scope=scope,
                                          start_ts=requested, end_ts=now))
        assert resumed["covered_from"] == requested
        assert resumed["covered_to"] == now
