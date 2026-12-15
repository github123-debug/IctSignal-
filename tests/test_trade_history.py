from __future__ import annotations

import asyncio
import hashlib
import time
from decimal import Decimal

from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app
from ict_signal.storage import SignalStore
from ict_signal.trade_history import _history_item, history_summary, source_order_map, sync_history


def _store(tmp_path, *, status="open"):
    store = SignalStore(tmp_path / "history.sqlite3")
    fingerprint = "tg:100:200"
    state = {
        "fingerprint": fingerprint,
        "chat_id": 100,
        "message_id": 200,
        "contract": "BTC_USDT",
        "direction": "long",
        "status": status,
        "submitted_at": time.time() - 60,
        "entry_order_id": "1001",
        "filled_size": 2,
    }
    store.save_managed_trade("demo", state)
    store.claim_trade_operation("demo", "reply:reduce:tg:100:200", "reduce", "BTC_USDT",
                               {"target": fingerprint})
    store.finish_trade_operation("demo", "reply:reduce:tg:100:200", "success", {"id": "1002"})
    return store


class FakeGate:
    def __init__(self, now):
        self.trades = [
            {"trade_id": "501", "order_id": "1001", "contract": "BTC_USDT", "create_time": now - 40,
             "size": "2", "close_size": "0", "price": "100", "fee": "0.1", "point_fee": "0"},
            {"trade_id": "502", "order_id": "1002", "contract": "BTC_USDT", "create_time": now - 20,
             "size": "-2", "close_size": "-2", "price": "103", "fee": "0.2", "point_fee": "0"},
        ]
        self.flows = [
            {"id": "f501", "time": now - 40, "contract": "BTC_USDT", "trade_id": "501", "type": "fee", "change": "-0.1"},
            {"id": "p502", "time": now - 20, "contract": "BTC_USDT", "trade_id": "502", "type": "pnl", "change": "5"},
            {"id": "f502", "time": now - 20, "contract": "BTC_USDT", "trade_id": "502", "type": "fee", "change": "-0.2"},
            {"id": "fund1", "time": now - 10, "contract": "BTC_USDT", "type": "fund", "change": "-0.25"},
        ]

    async def get_personal_trades(self, start, end, **kwargs):
        return [row for row in self.trades if start <= row["create_time"] < end]

    async def get_account_book(self, start, end, **kwargs):
        return [row for row in self.flows if start <= row["time"] < end]


def test_source_mapping_uses_managed_order_and_targeted_followup(tmp_path):
    store = _store(tmp_path)
    source = store.trade_history_sources("demo")
    mapped = source_order_map(source)
    assert mapped["1001"][0]["fingerprint"] == "tg:100:200"
    assert mapped["1001"][1] == "open"
    assert mapped["1002"][0]["fingerprint"] == "tg:100:200"
    assert mapped["1002"][1] == "reduce"
    store.close()


def test_sync_deduplicates_fills_and_computes_verified_net(tmp_path):
    now = int(time.time())
    store = _store(tmp_path)
    client = FakeGate(now)
    result = asyncio.run(sync_history(store, client, env="demo", account_scope="gate:demo:42"))
    assert result["executions"] == 2
    asyncio.run(sync_history(store, client, env="demo", account_scope="gate:demo:42"))
    rows, total = store.trade_history_page("gate:demo:42", start_ts=now - 3600, end_ts=now + 1, page=1)
    assert total == 2
    by_id = {row["trade_id"]: row for row in rows}
    assert by_id["501"]["action"] == "open"
    assert by_id["501"]["status"] == "verified"
    assert by_id["502"]["action"] == "reduce"
    assert by_id["502"]["realized_pnl"] == "5"
    assert by_id["502"]["status"] == "verified"
    _, flows = store.trade_history_all("gate:demo:42", start_ts=now - 3600, end_ts=now + 1)
    funding = [row for row in flows if row["flow_type"] == "fund"]
    assert len(funding) == 1
    assert funding[0]["fingerprint"] == "tg:100:200"
    summary = history_summary(rows, flows, Decimal("100"))
    assert Decimal(summary["trade_pnl"]) == Decimal("5")
    assert Decimal(summary["fees"]) == Decimal("-0.3")
    assert Decimal(summary["funding"]) == Decimal("-0.25")
    assert Decimal(summary["net_pnl"]) == Decimal("4.45")
    assert Decimal(summary["return_pct"]) == Decimal("4.45")
    store.close()


def test_ambiguous_order_source_is_not_attributed():
    source = {"trades": [
        {"fingerprint": "one", "chat_id": 1, "message_id": 1, "state": {"entry_order_id": "same"}},
        {"fingerprint": "two", "chat_id": 2, "message_id": 2, "state": {"entry_order_id": "same"}},
    ], "operations": []}
    assert "same" not in source_order_map(source)


def test_closing_fill_without_exchange_pnl_remains_incomplete():
    source = {"fingerprint": "tg:100:200", "chat_id": 100, "message_id": 200,
              "direction": "long", "_execution_action": "reduce"}
    item = _history_item({"trade_id": "502", "order_id": "1002", "contract": "BTC_USDT",
                          "create_time": 1, "size": "-2", "close_size": "-2",
                          "price": "103", "fee": "0.2"}, source, {})
    assert item["status"] == "pnl_pending"
    assert item["realized_pnl"] is None


def test_full_close_action_stays_distinct_from_partial_reduce():
    source = {"fingerprint": "tg:100:200", "chat_id": 100, "message_id": 200,
              "direction": "long", "_execution_action": "close"}
    item = _history_item({"trade_id": "503", "order_id": "1003", "contract": "BTC_USDT",
                          "create_time": 1, "size": "-2", "close_size": "-2",
                          "price": "103", "fee": "0.2"}, source, {})
    assert item["action"] == "close"


def test_history_routes_filter_summary_export_and_save_principal(tmp_path):
    settings = Settings(database_path=tmp_path / "web.sqlite3", gate_demo_api_key="demo-key",
                        gate_demo_api_secret="demo-secret")
    app = create_app(settings, tmp_path)
    with TestClient(app) as client:
        data = app.state.dashboard
        scope = "gate:demo:42"
        fingerprint = hashlib.sha256(b"demo-key").hexdigest()
        client.portal.call(data.store.bind_history_key, "demo", fingerprint, scope)
        client.portal.call(data.store.upsert_trade_execution, scope, {
            "trade_id": "501", "order_id": "1001", "contract": "BTC_USDT", "event_ts": time.time(),
            "signed_size": "1", "close_size": "0", "price": "100", "fee": "-1",
            "point_fee": "0", "direction": "long", "action": "open", "chat_id": 100,
            "message_id": 200, "fingerprint": "tg:100:200", "realized_pnl": None,
            "status": "verified", "raw": "{}",
        })
        response = client.get("/api/trade/history", params={"contract": "BTC_USDT"})
        assert response.status_code == 200
        assert response.json()["total"] == 1
        summary = client.get("/api/trade/history/summary").json()
        assert summary["fees"] == "-1"
        saved = client.put("/api/trade/history/settings", json={"principal": "100"})
        assert saved.status_code == 200
        summary = client.get("/api/trade/history/summary").json()
        assert Decimal(summary["return_pct"]) == Decimal("-1")
        export = client.get("/api/trade/history/export")
        assert export.status_code == 200
        assert export.content.startswith(b"\xef\xbb\xbf")
        assert "501" in export.text


def test_funding_without_unique_active_channel_position_is_review():
    now = time.time()
    from ict_signal.trade_history import _associate_funding

    row = {"contract": "BTC_USDT", "state": {"submitted_at": now - 60, "status": "closed"}}
    assert _associate_funding({"contract": "BTC_USDT", "time": now - 10}, [row], now - 3600) is None
    row["state"]["status"] = "open"
    assert _associate_funding({"contract": "BTC_USDT", "time": now - 10}, [row], now - 3600) is row
    assert _associate_funding(
        {"contract": "BTC_USDT", "time": now - 10}, [row], now - 3600,
        lambda *_args: True,
    ) is None


def test_unattributed_activity_does_not_render_as_zero_verified_profit():
    summary = history_summary([{"event_ts": 1, "status": "review", "fee": None,
                               "realized_pnl": None}], [], Decimal("100"))
    assert summary["net_pnl"] is None
    assert summary["return_pct"] is None
    assert summary["incomplete_count"] == 1
