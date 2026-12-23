from __future__ import annotations

import csv
import asyncio
import hashlib
import io
import json
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta
from typing import Any


PAGE_SIZE = 100
WINDOW_SECONDS = 30 * 24 * 60 * 60
MAX_PAGES_PER_WINDOW = 100
OVERLAP_SECONDS = 300
INITIAL_LOOKBACK_SECONDS = 180 * 24 * 60 * 60


def _decimal(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _first_decimal(value: dict, keys: tuple[str, ...]) -> Decimal | None:
    for key in keys:
        if value.get(key) in (None, ""):
            continue
        parsed = _decimal(value.get(key))
        if parsed is not None:
            return parsed
    return None


def _iter_ids(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"id", "order", "order_id", "trade_id"} and item not in (None, ""):
                yield str(item)
            yield from _iter_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_ids(item)


def source_order_map(sources: dict) -> dict[str, tuple[dict, str]]:
    """Map exchange order IDs to a unique managed channel message."""
    orders: dict[str, dict[str, tuple[dict, str]]] = defaultdict(dict)
    trades = sources.get("trades", [])
    by_fingerprint = {row["fingerprint"]: row for row in trades}
    for row in trades:
        state = row.get("state") or {}
        for order_id, action in row.get("_order_actions", {}).items():
            orders[order_id][row["fingerprint"]] = (row, action)
        if state.get("entry_order_id"):
            orders[str(state["entry_order_id"])][row["fingerprint"]] = (row, "open")
        if state.get("position_open_time"):
            state.setdefault("opened_at", state.get("position_open_time"))
        for value in (state.get("entry_orders", []),):
            for order_id in _iter_ids(value):
                orders[order_id][row["fingerprint"]] = (row, "open")
        if state.get("pending_order_id"):
            orders[str(state["pending_order_id"])].setdefault(row["fingerprint"], (row, "unknown"))
        for value in (state.get("operations", []),):
            for order_id in _iter_ids(value):
                orders[order_id].setdefault(row["fingerprint"], (row, "unknown"))
    for operation in sources.get("operations", []):
        key = str(operation.get("operation_key") or "")
        request = operation.get("request") or {}
        target = str(request.get("target") or "") if isinstance(request, dict) else ""
        candidates = [item for item in by_fingerprint
                      if key.startswith(item + ":") or item == target or f":{item}:" in f":{key}:"]
        fingerprint = candidates[0] if len(candidates) == 1 else None
        if fingerprint:
            action = str(operation.get("action") or "")
            if action not in {"open", "add", "reduce", "close"}:
                continue
            for order_id in _iter_ids(operation.get("response") or {}):
                orders[order_id][fingerprint] = (by_fingerprint[fingerprint], action)
    return {key: next(iter(value.values())) for key, value in orders.items() if len(value) == 1}


def _event_status(*, source: dict | None, action: str, has_fee: bool, has_pnl: bool) -> str:
    # The Gate response is authoritative even when the local channel journal
    # no longer contains the matching order.  Keep the row labelled external
    # for source display, while still counting it when the exchange supplied
    # the fee/PnL evidence needed for that event.
    if not has_fee:
        return "fee_pending"
    if action in {"reduce", "close"} and not has_pnl:
        return "pnl_pending"
    return "verified"


def _event_timestamp(value: Any) -> float:
    """Normalize Gate's seconds or millisecond timestamps."""
    parsed = _decimal(value)
    if parsed is None:
        return 0.0
    result = float(parsed)
    return result / 1000 if abs(result) >= 100_000_000_000 else result


def _history_item(trade: dict, source: dict | None, flow_by_trade: dict[tuple[str, str], dict]) -> dict | None:
    # Gate's personal-trades response uses ``id`` for the fill ID.  Keep the
    # normalized fields in the in-memory history shape so callers do not need
    # to know which version of the official response they received.
    trade_id = str(trade.get("trade_id") or trade.get("id") or "")
    order_id = str(trade.get("order_id") or trade.get("order") or (f"trade:{trade_id}" if trade_id else ""))
    if not trade_id:
        return None
    size = _decimal(trade.get("size"))
    close_size = _decimal(trade.get("close_size"))
    if size is None or size == 0:
        return None
    # Older Gate responses do not always include close_size.  A managed
    # reduce/close operation gives us the same fact; otherwise treat the fill
    # as an opening fill and let the account-book PnL determine verification.
    if close_size is None:
        managed_action = source.get("_execution_action") if source else None
        close_flag = trade.get("close") in {True, 1, "1", "true", "True"}
        close_size = size if managed_action in {"reduce", "close"} or close_flag else Decimal(0)
    if close_size == 0:
        action = "open" if source is None else source.get("_execution_action", "add")
        if action not in {"open", "add"}:
            action = "add"
    else:
        action = source.get("_execution_action", "reduce") if source else "reduce"
        if action not in {"reduce", "close"}:
            action = "reduce"
    fee_flow = flow_by_trade.get((trade_id, "fee"))
    pnl_flow = flow_by_trade.get((trade_id, "pnl"))
    fee = _decimal(fee_flow.get("change")) if fee_flow else None
    raw_fee = _first_decimal(trade, ("fee", "taker_fee", "maker_fee"))
    if fee is None and raw_fee is not None:
        fee = -abs(raw_fee)
    pnl = _decimal(pnl_flow.get("change")) if pnl_flow else None
    if pnl is None:
        pnl = _first_decimal(trade, ("profit", "pnl", "realized_pnl"))
    status = _event_status(source=source, action=action, has_fee=fee is not None,
                           has_pnl=pnl is not None or action in {"open", "add"})
    point_fee = _first_decimal(trade, ("point_fee", "points_fee")) or Decimal(0)
    if point_fee not in (None, Decimal(0)) and status == "verified":
        status = "fee_pending"
    return {
        "trade_id": trade_id, "order_id": order_id,
        "contract": str(trade.get("contract") or ""),
        "event_ts": _raw_time(trade, "fill"),
        "signed_size": str(size), "close_size": str(close_size),
        "price": str(trade.get("price") or ""), "fee": str(fee) if fee is not None else None,
        "point_fee": str(point_fee),
        "direction": source.get("direction") if source else ("long" if (size > 0) == (close_size == 0) else "short"),
        "action": action if source else "external",
        "chat_id": source.get("chat_id") if source else None,
        "message_id": source.get("message_id") if source else None,
        "fingerprint": source.get("fingerprint") if source else None,
        "realized_pnl": str(pnl) if pnl is not None else None,
        "status": status,
        "raw": json.dumps(trade, ensure_ascii=False, separators=(",", ":")),
    }


def _associate_funding(flow: dict, trades: list[dict], start_ts: float,
                       has_external_activity=None) -> dict | None:
    """Attribute only when exactly one position held the contract at settlement."""
    if not flow.get("contract"):
        return None
    event_ts = _event_timestamp(flow.get("time"))
    candidates = []
    for source in trades:
        state = source.get("state") or {}
        if source.get("contract") != flow.get("contract"):
            continue
        opened = _event_timestamp(state.get("opened_at") or state.get("submitted_at"))
        closed = _event_timestamp(state.get("closed_at"))
        intervals = source.get("_position_intervals")
        if intervals is not None:
            held = any(first <= event_ts <= last for first, last in intervals)
        elif closed:
            held = opened > 0 and opened <= event_ts <= closed
        else:
            held = (opened > 0 and opened <= event_ts
                    and state.get("status") not in {"closed", "missed", "cancelled", "error"}
                    and (_decimal(state.get("filled_size")) or Decimal(0)) > 0)
        if not held:
            continue
        candidates.append(source)
    if len(candidates) != 1:
        return None
    source = candidates[0]
    state = source.get("state") or {}
    opened = _event_timestamp(state.get("opened_at") or state.get("submitted_at"))
    if has_external_activity and has_external_activity(
        str(flow["contract"]), opened, event_ts, str(source.get("fingerprint") or "")
    ):
        return None
    return source


async def _fetch_pages(client, method: str, start: int, end: int) -> tuple[list[dict], bool]:
    rows = []
    offset = 0
    previous_pages = set()
    for _ in range(MAX_PAGES_PER_WINDOW):
        page = await getattr(client, method)(start, end, limit=PAGE_SIZE, offset=offset)
        if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
            raise RuntimeError(f"Gate {method} 返回格式无效")
        if not page:
            return rows, True
        signature = hashlib.sha256(json.dumps(page, sort_keys=True, separators=(",", ":")).encode()).digest()
        if signature in previous_pages:
            return rows, False
        previous_pages.add(signature)
        rows.extend(page)
        # Some servers clamp the requested page length. Only an empty page
        # establishes exhaustion, and the next offset uses the actual count.
        offset += len(page)
        await asyncio.sleep(0)
    return rows, False


def _raw_id(row: dict, kind: str) -> str:
    value = row.get("trade_id") or row.get("id") if kind == "fill" else row.get("id")
    if value not in (None, ""):
        return str(value)
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _raw_time(row: dict, kind: str) -> float:
    if kind == "fill" and row.get("create_time_us"):
        return float(Decimal(str(row["create_time_us"])) / 1_000_000)
    value = (row.get("create_time_ms") or row.get("create_time") or row.get("time")) if kind == "fill" else row.get("time")
    return _event_timestamp(value)


def _write_batches(store, rows, write):
    # WAL still permits only one writer. Release the write lock regularly so
    # inbox and order-journal commits can run during a large initial import.
    for index in range(0, len(rows), 100):
        with store.connection:
            for row in rows[index:index + 100]:
                write(row)


def _rebuild_history(store, *, env: str, account_scope: str) -> tuple[int, int]:
    """Recompute from persisted evidence so a later close cannot erase funding."""
    raw_trades = store.history_raw_events(account_scope, "fill")
    raw_flows = store.history_raw_events(account_scope, "flow")
    current = store.trade_history_sources(env)
    current["trades"] = [row for row in current["trades"] if not row["has_history_key"]
                         or row["account_scope"] == account_scope]
    current_trades = {row["fingerprint"]: row for row in current["trades"]}
    existing = {row["fingerprint"]: row for row in store.history_source_snapshots(account_scope)}
    for source in current["trades"]:
        if source["account_scope"] == account_scope:
            existing.setdefault(source["fingerprint"], source)
    filled_orders = {(str(fill.get("order_id") or fill.get("order") or ""), fill.get("contract"))
                     for fill in raw_trades}
    current_map = source_order_map(current)
    for order_id, (source, action) in current_map.items():
        # An exact exchange order is evidence for binding a legacy env-only
        # source. Retain snapshots after local Telegram messages are removed.
        if (order_id, source["contract"]) in filled_orders:
            if not store.bind_history_source(account_scope, source["fingerprint"]):
                continue
            snapshot = {**existing.get(source["fingerprint"], {}), **source}
            snapshot["_order_actions"] = dict(snapshot.get("_order_actions", {}))
            snapshot["_order_actions"][order_id] = action
            existing[source["fingerprint"]] = snapshot
    sources = [source for fingerprint, source in existing.items()
               if store.bind_history_source(account_scope, fingerprint)]
    # Refresh lifecycle state only for sources already bound to this account.
    for source in sources:
        live = current_trades.get(source["fingerprint"])
        if live:
            source.update({key: value for key, value in live.items() if key != "_order_actions"})
    _write_batches(store, sources, lambda source: store.save_history_source_snapshot(account_scope, source))
    order_sources = source_order_map({"trades": sources, "operations": current["operations"]})
    fills_by_id = {_raw_id(row, "fill"): row for row in raw_trades}
    flow_by_trade = {}
    for flow in raw_flows:
        flow_type = str(flow.get("type") or "")
        trade_id = str(flow.get("trade_id") or flow.get("reference_id") or "")
        if flow_type not in {"fee", "pnl"} or not trade_id:
            continue
        # Only USDT evidence can enter USDT summaries.
        if str(flow.get("currency") or "USDT").upper() != "USDT":
            continue
        key = (trade_id, flow_type)
        previous = flow_by_trade.get(key)
        if previous:
            a, b = _decimal(previous.get("change")), _decimal(flow.get("change"))
            flow_by_trade[key] = {**flow, "change": str(a + b) if a is not None and b is not None else None}
        else:
            flow_by_trade[key] = flow
    executions = []
    by_signal = defaultdict(list)
    for trade in raw_trades:
        entry = order_sources.get(str(trade.get("order_id") or trade.get("order") or ""))
        source = ({**entry[0], "_execution_action": entry[1]}
                  if entry and entry[0]["contract"] == trade.get("contract") else None)
        item = _history_item(trade, source, flow_by_trade)
        if not item or not item["event_ts"] or not item["contract"]:
            raise ValueError("无效的 Gate 成交记录")
        executions.append(item)
        by_signal[item["fingerprint"]].append(item)
    _write_batches(store, executions, lambda row: store.upsert_trade_execution(account_scope, row))
    # Reconstruct intervals from exchange fills, including partial reductions.
    for source in sources:
        matched = by_signal[source["fingerprint"]]
        balance, opened = Decimal(0), None
        intervals = []
        for row in matched:
            size = abs(_decimal(row.get("signed_size")) or Decimal(0))
            if row["action"] in {"open", "add"}:
                if balance == 0:
                    opened = row["event_ts"]
                balance += size
            else:
                balance = max(Decimal(0), balance - size)
                if balance == 0 and opened is not None:
                    intervals.append((opened, row["event_ts"]))
                    opened = None
        if opened is not None:
            # A terminal source without a complete closing fill has unknown
            # closing time. Do not extend this interval through later funding.
            closed = _event_timestamp((source.get("state") or {}).get("closed_at"))
            if (source.get("state") or {}).get("status") == "closed" and not closed:
                last = matched[-1]["event_ts"]
                intervals.append((opened, last))
            else:
                intervals.append((opened, closed or float("inf")))
        source["_position_intervals"] = intervals

    def external_activity(contract, start, end, fingerprint):
        # A manual position can already be open when a channel order fills.
        # Any external fill since the entry or nonzero prior exposure is ambiguous.
        balances = defaultdict(Decimal)
        for row in by_signal[None]:
            if row["contract"] != contract or row["event_ts"] > end:
                continue
            if row["event_ts"] >= start:
                return True
            balances[row["direction"]] += Decimal(row["signed_size"])
        return any(balances.values())

    cashflows = []
    for flow in raw_flows:
        flow_type = str(flow.get("type") or "")
        if flow_type not in {"pnl", "fee", "fund"}:
            continue
        trade_id = str(flow.get("trade_id") or flow.get("reference_id") or "")
        fill = fills_by_id.get(trade_id)
        entry = order_sources.get(str(fill.get("order_id") or fill.get("order") or "")) if fill else None
        source = entry[0] if entry else None
        if source and source["contract"] != fill.get("contract"):
            source = None
        contract = flow.get("contract") or (flow.get("text") if flow_type == "fund" else None)
        if flow_type == "fund":
            source = _associate_funding({**flow, "contract": contract}, sources, 0, external_activity)
        amount = _decimal(flow.get("change"))
        if not _raw_time(flow, "flow"):
            raise ValueError("无效的 Gate 流水时间")
        currency = str(flow.get("currency") or "USDT")
        item = {
            "record_id": _raw_id(flow, "flow"), "event_ts": _raw_time(flow, "flow"),
            "contract": contract, "trade_id": trade_id or None, "flow_type": flow_type,
            "currency": currency, "amount": str(amount) if amount is not None else "",
            "direction": source.get("direction") if source else None,
            "fingerprint": source.get("fingerprint") if source else None,
            "chat_id": source.get("chat_id") if source else None,
            "message_id": source.get("message_id") if source else None,
            "status": "verified" if source and amount is not None and currency.upper() == "USDT" else "review",
            "raw": json.dumps(flow, ensure_ascii=False, separators=(",", ":")),
        }
        cashflows.append(item)
    _write_batches(store, cashflows, lambda row: store.upsert_trade_cashflow(account_scope, row))
    return len(executions), len(cashflows)


async def fetch_history(client, store, *, env: str, start_ts: int, end_ts: int,
                        account_scope: str | None = None) -> dict[str, Any]:
    """Read the local account cache without making any exchange request."""
    scope = account_scope or env
    executions, cashflows = store.trade_history_all(scope, start_ts=int(start_ts), end_ts=int(end_ts))
    for row in executions:
        if row.get("fee") == "":
            row["fee"] = None
    state = store.trade_history_sync_state(scope)
    now = int(time.time())
    # For an open-ended "today" view allow the scheduled sync interval, while
    # always exposing the exact last covered second and any incomplete window.
    requested_end = end_ts if end_ts <= now else now - 60
    complete = (state.get("status") == "complete" and state.get("covered_from") is not None
                and state["covered_from"] <= start_ts and (state.get("covered_to") or 0) >= requested_end)
    return {"executions": executions, "cashflows": cashflows, "complete": complete,
            "covered_from": state.get("covered_from"), "covered_to": state.get("covered_to"), "sync": state}


async def _restore_decimal_sizes(store, client, account_scope: str) -> None:
    """Re-fetch old integer fills without resetting coverage or dropping cached data."""
    pending = store.integer_history_fills(account_scope)
    index = 0
    while index < len(pending):
        start = pending[index][1]
        expected = set()
        while index < len(pending) and pending[index][1] < start + WINDOW_SECONDS:
            expected.add(pending[index][0])
            index += 1
        end = pending[index - 1][1] + 1
        rows, complete = await _fetch_pages(client, "get_history_trades", start, end)
        replacements = {_raw_id(row, "fill"): row for row in rows
                        if isinstance(row.get("size"), str) and _decimal(row["size"])
                        and row.get("contract") and _raw_time(row, "fill")}
        if not complete or not expected.issubset(replacements):
            raise ValueError("Gate 未完整返回历史成交的小数张数")
        _write_batches(store, sorted(expected), lambda key: store.upsert_history_raw_event(
            account_scope, "fill", key, _raw_time(replacements[key], "fill"), replacements[key]))


async def sync_history(store, client, *, env: str, account_scope: str,
                       start_ts: int | None = None, end_ts: int | None = None) -> dict:
    """Persist read-only exchange history, checkpointing only complete windows."""
    now = int(time.time())
    end = min(int(end_ts if end_ts is not None else now), now)
    state = store.trade_history_sync_state(account_scope)
    covered_from, covered_to = state.get("covered_from"), state.get("covered_to")
    requested_start = int(start_ts if start_ts is not None else now - INITIAL_LOOKBACK_SECONDS)
    # Cover contiguous windows in either direction, including a prolonged outage
    # exceeding the initial history horizon. Never advertise a gap as complete.
    windows = []
    if covered_from is not None and covered_to is not None:
        boundary = covered_from
        while requested_start < boundary:
            first = max(requested_start, boundary - WINDOW_SECONDS)
            windows.append((first, boundary))
            boundary = first
        first = max(covered_from, covered_to - OVERLAP_SECONDS)
    else:
        first = requested_start
    while first < end:
        last = min(first + WINDOW_SECONDS, end)
        windows.append((first, last))
        first = last
    counts = (0, 0)
    status, error = "complete", None
    try:
        store.save_trade_history_sync_state(account_scope, status="syncing", error=None)
        fill_method = "get_personal_trades"
        if hasattr(client, "get_history_trades"):
            fill_method = "get_history_trades"
            await _restore_decimal_sizes(store, client, account_scope)
        for window_start, window_end in windows:
            fills, fills_complete = await _fetch_pages(client, fill_method, window_start, window_end)
            flows, flows_complete = await _fetch_pages(client, "get_account_book", window_start, window_end)
            for kind, rows in (("fill", fills), ("flow", flows)):
                _write_batches(store, rows, lambda row: store.upsert_history_raw_event(
                    account_scope, kind, _raw_id(row, kind), _raw_time(row, kind), row))
            if fills or flows or window_end == end:
                counts = _rebuild_history(store, env=env, account_scope=account_scope)
            if not (fills_complete and flows_complete):
                status, error = "partial", "Gate 分页未完整结束，覆盖位置未推进"
                break
            if covered_from is None:
                covered_from, covered_to = window_start, window_end
            elif window_start <= covered_from and window_end >= covered_from:
                covered_from = window_start
                covered_to = max(covered_to or window_end, window_end)
            elif window_start <= (covered_to or 0):
                covered_to = max(covered_to or window_end, window_end)
            store.save_trade_history_sync_state(
                account_scope, covered_from=covered_from, covered_to=covered_to,
                synced_at=datetime.now(timezone.utc).isoformat(), status="syncing", error=None)
    except asyncio.CancelledError:
        store.save_trade_history_sync_state(account_scope, status="partial", error="历史同步已中断，稍后续传")
        raise
    except Exception as exc:
        # Exception text may contain request headers, credentials, or bodies.
        status, error = "failed", f"Gate 历史同步失败 ({type(exc).__name__})"
    previous = store.trade_history_sync_state(account_scope)
    store.save_trade_history_sync_state(
        account_scope, covered_from=covered_from, covered_to=covered_to,
        synced_at=previous.get("synced_at"), status=status, error=error)
    return {"status": status, "executions": counts[0], "cashflows": counts[1],
            "covered_from": covered_from, "covered_to": covered_to, "error": error}


def history_summary(executions: list[dict], cashflows: list[dict], principal: Decimal | None,
                    *, channel_only: bool = False, sources=None, ledger=None,
                    include_unfilled: bool = True, contract: str = "", direction: str = "") -> dict:
    """Summarize known Decimal amounts and whole channel signals separately."""
    all_flows = cashflows
    if channel_only:
        executions = [row for row in executions if row.get("fingerprint")]
        cashflows = [row for row in cashflows if row.get("fingerprint")]
    pnl_values = [_decimal(row.get("realized_pnl")) for row in executions
                  if row.get("status") in {"verified", "fee_pending"}]
    fee_values = [_decimal(row.get("fee")) for row in executions
                  if row.get("status") in {"verified", "pnl_pending"}]
    pnl = sum((v for v in pnl_values if v is not None), Decimal(0))
    fees = sum((v for v in fee_values if v is not None), Decimal(0))
    funding_rows = [row for row in cashflows if row.get("flow_type") == "fund"
                    and str(row.get("currency") or "USDT").upper() == "USDT"
                    and _decimal(row.get("amount")) is not None
                    and (row.get("status") == "verified" or not channel_only)]
    funding = sum((_decimal(row.get("amount")) for row in funding_rows), Decimal(0))
    unassigned = [row for row in all_flows if row.get("flow_type") == "fund"
                  and row.get("status") != "verified"]
    unassigned_total = sum((_decimal(row.get("amount")) or Decimal(0) for row in unassigned
                            if str(row.get("currency") or "USDT").upper() == "USDT"), Decimal(0))
    net = pnl + fees + funding
    verified = [row for row in executions if row.get("status") == "verified"]
    # A partial event contributes only known components. Missing PnL never
    # becomes a confirmed zero and makes both totals and the curve incomplete.
    included = [row for row in executions
                if (row.get("status") in {"verified", "pnl_pending"} and _decimal(row.get("fee")) is not None)
                or (row.get("status") == "fee_pending" and _decimal(row.get("realized_pnl")) is not None)]
    curve = []
    running = Decimal(0)
    events = []
    for row in included:
        amounts = []
        if row.get("status") != "fee_pending":
            amounts.append(_decimal(row.get("fee")))
        if row.get("status") != "pnl_pending":
            amounts.append(_decimal(row.get("realized_pnl")))
        events.append((float(row["event_ts"]), sum((v for v in amounts if v is not None), Decimal(0))))
    events.extend((float(row["event_ts"]), _decimal(row.get("amount"))) for row in funding_rows)
    daily_amounts = defaultdict(Decimal)
    tz = timezone(timedelta(hours=8))
    for timestamp, amount in sorted(events):
        running += amount
        day = datetime.fromtimestamp(timestamp, tz).date().isoformat()
        daily_amounts[day] += amount
        curve.append({"time": timestamp, "pnl": str(running),
                      "return_pct": str((running / principal * 100) if principal else "")})
    has_data = bool(included or funding_rows)
    sources_rows = sources.get("trades", []) if isinstance(sources, dict) else sources or []
    source_by_id = {row["fingerprint"]: row for row in sources_rows}
    # The curve follows the event filter. The trade table and win rate use
    # complete round trips, including entry fees paid before the selected dates.
    signal_executions, signal_cashflows = executions, cashflows
    if ledger:
        store, scope, start_ts, end_ts = ledger
        keys = {row["fingerprint"] for row in executions if row.get("fingerprint")}
        signal_executions, signal_cashflows = store.whole_signal_history(scope, sorted(keys))
    funding_by_signal = defaultdict(list)
    for flow in signal_cashflows:
        if flow.get("flow_type") == "fund":
            funding_by_signal[flow.get("fingerprint")].append(flow)
    groups = defaultdict(list)
    for row in signal_executions:
        if row.get("fingerprint"):
            groups[row["fingerprint"]].append(row)
    for key, source in source_by_id.items():
        state = source.get("state") or {}
        if (include_unfilled and (not contract or source.get("contract") == contract)
                and (not direction or source.get("direction") == direction)
                and (state.get("status", source.get("status")) in {"missed", "cancelled"}
                     or state.get("state") in {"entry_cancelled", "range_unfilled"})):
            groups.setdefault(key, [])
    signals = []
    for fingerprint, rows in groups.items():
        source = source_by_id.get(fingerprint, {})
        state = source.get("state") or {}
        associated_funding = funding_by_signal[fingerprint]
        source_status = state.get("status") or source.get("status")
        opened = sum((abs(_decimal(row.get("signed_size")) or Decimal(0)) for row in rows
                      if row.get("action") in {"open", "add"}), Decimal(0))
        reduced = sum((abs(_decimal(row.get("signed_size")) or Decimal(0)) for row in rows
                       if row.get("action") in {"reduce", "close"}), Decimal(0))
        status = source_status or "open"
        if not rows and state.get("state") in {"entry_cancelled", "range_unfilled"}:
            status = "cancelled"
        if opened and reduced == opened:
            status = "closed"
        complete = (bool(rows) and opened > 0 and reduced == opened
                    and all(row.get("status") == "verified" for row in rows)
                    and all(_decimal(row.get("fee")) is not None and
                            (row.get("action") in {"open", "add"} or _decimal(row.get("realized_pnl")) is not None)
                            for row in rows)
                    and all(row.get("status") == "verified" and _decimal(row.get("amount")) is not None
                            for row in associated_funding))
        signal_net = None
        if complete:
            signal_net = sum(((_decimal(row.get("realized_pnl")) or Decimal(0))
                              + _decimal(row.get("fee")) for row in rows), Decimal(0))
            signal_net += sum((_decimal(row.get("amount")) for row in associated_funding), Decimal(0))
        last = max((float(row["event_ts"]) for row in rows),
                   default=_event_timestamp(state.get("missed_at") or state.get("cancelled_at")
                                            or state.get("closed_at") or state.get("submitted_at")))
        if ledger and not start_ts <= last < end_ts:
            continue
        first_row = rows[0] if rows else {}
        signals.append({"fingerprint": fingerprint, "chat_id": source.get("chat_id", first_row.get("chat_id")),
                        "message_id": source.get("message_id", first_row.get("message_id")),
                        "contract": source.get("contract", first_row.get("contract")),
                        "direction": source.get("direction", first_row.get("direction")),
                        "status": status, "net_pnl": str(signal_net) if signal_net is not None else None,
                        "complete": complete, "fill_count": len(rows), "ended_at": last})
    by_symbol = []
    contracts = sorted({row["contract"] for row in signals if row.get("contract")})
    for contract in contracts:
        closed = [row for row in signals if row["contract"] == contract and row["status"] == "closed"]
        values = [_decimal(row["net_pnl"]) for row in closed if row["net_pnl"] is not None]
        winners = [value for value in values if value > 0]
        losers = [value for value in values if value < 0]
        by_symbol.append({"contract": contract, "symbol": contract, "trades": len(closed),
                          "verified_trades": len(values), "wins": len(winners),
                          "win_rate_pct": str(Decimal(len(winners)) / Decimal(len(values)) * 100) if values else None,
                          "net_pnl": str(sum(values, Decimal(0))) if values else None,
                          "max_win": str(max(winners)) if winners else None,
                          "max_loss": str(min(losers)) if losers else None})
    incomplete = sum(row.get("status") != "verified" for row in executions)
    incomplete += sum(row.get("status") != "verified" for row in cashflows if row.get("flow_type") == "fund")
    return {"trade_pnl": str(pnl) if any(v is not None for v in pnl_values) else None,
            "fees": str(fees) if any(v is not None for v in fee_values) else None,
            "funding": str(funding) if has_data else None,
            "net_pnl": str(net) if has_data else None,
            "return_pct": str(net / principal * 100) if principal and has_data else None,
            "principal": str(principal) if principal else None,
            "verified_count": len(verified), "incomplete_count": incomplete,
            "has_data": has_data, "curve": curve,
            "statistics_scope": "channel" if channel_only else "all",
            "unattributed_funding": str(unassigned_total),
            "unattributed_funding_count": len(unassigned),
            "unattributed_funding_rows": unassigned,
            "signals": sorted(signals, key=lambda row: row["ended_at"], reverse=True),
            "by_symbol": by_symbol,
            "daily": [{"date": day, "net_pnl": str(value)} for day, value in sorted(daily_amounts.items())]}


def csv_content(executions: list[dict], cashflows: list[dict]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    def safe_text(value: Any) -> Any:
        if isinstance(value, str) and value[:1] in {"=", "+", "-", "@", "\t", "\r"}:
            return "'" + value
        return value

    writer.writerow(["记录类型", "时间戳", "合约", "方向", "动作/费用类型", "成交编号", "委托编号",
                     "数量", "价格", "交易盈亏", "手续费", "金额", "来源消息", "状态"])
    for row in executions:
        writer.writerow(["成交", row["event_ts"], safe_text(row["contract"]), safe_text(row["direction"]),
                         safe_text(row["action"]), safe_text(row["trade_id"]), safe_text(row["order_id"]),
                         row["signed_size"], row["price"], row["realized_pnl"], row["fee"], "",
                         row["message_id"], safe_text(row["status"])])
    for row in cashflows:
        if row.get("flow_type") != "fund":
            continue
        writer.writerow(["资金流水", row["event_ts"], safe_text(row["contract"]), "", safe_text(row["flow_type"]),
                         safe_text(row["trade_id"]), "", "", "", "", "", row["amount"], row["message_id"],
                         safe_text(row["status"])])
    return "\ufeff" + output.getvalue()
