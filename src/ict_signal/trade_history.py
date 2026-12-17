from __future__ import annotations

import csv
import io
import json
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any


PAGE_SIZE = 1000
WINDOW_SECONDS = 30 * 24 * 60 * 60
MAX_PAGES_PER_WINDOW = 100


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


def source_order_map(sources: dict) -> dict[str, dict]:
    """Map exchange order IDs to a unique managed channel message."""
    orders: dict[str, dict[str, tuple[dict, str]]] = defaultdict(dict)
    trades = sources.get("trades", [])
    by_fingerprint = {row["fingerprint"]: row for row in trades}
    for row in trades:
        state = row.get("state") or {}
        if state.get("entry_order_id"):
            orders[str(state["entry_order_id"])][row["fingerprint"]] = (row, "open")
        for value in (state.get("entry_orders", []),):
            for order_id in _iter_ids(value):
                orders[order_id][row["fingerprint"]] = (row, "open")
        if state.get("pending_order_id"):
            orders[str(state["pending_order_id"])][row["fingerprint"]] = (row, "unknown")
        for value in (state.get("operations", []),):
            for order_id in _iter_ids(value):
                orders[order_id][row["fingerprint"]] = (row, "unknown")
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
    if source is None and not has_fee:
        return "fee_pending"
    if source is None and action in {"reduce", "close"} and not has_pnl:
        return "pnl_pending"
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
    if size is None:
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
        "event_ts": _event_timestamp(trade.get("create_time") or trade.get("create_time_ms") or trade.get("time")),
        "signed_size": str(size), "close_size": str(close_size),
        "price": str(trade.get("price") or ""), "fee": str(fee) if fee is not None else None,
        "point_fee": str(point_fee),
        "direction": source.get("direction") if source else ("long" if size > 0 else "short"),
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
    if not flow.get("contract"):
        return None
    event_ts = _event_timestamp(flow.get("time"))
    candidates = []
    for source in trades:
        state = source.get("state") or {}
        if source.get("contract") != flow.get("contract"):
            continue
        submitted = float(state.get("submitted_at") or 0)
        if has_external_activity and has_external_activity(
            str(flow["contract"]), submitted, event_ts, str(source.get("fingerprint") or "")
        ):
            continue
        if submitted <= event_ts and (state.get("status") not in {"closed", "missed", "cancelled", "error"}
                                      or event_ts <= start_ts):
            candidates.append(source)
    return candidates[0] if len(candidates) == 1 else None


async def _fetch_pages(client, method: str, start: int, end: int) -> tuple[list[dict], bool]:
    rows = []
    complete = True
    for offset_page in range(MAX_PAGES_PER_WINDOW):
        page = await getattr(client, method)(start, end, limit=PAGE_SIZE, offset=offset_page * PAGE_SIZE)
        if not isinstance(page, list):
            raise RuntimeError(f"Gate {method} 返回格式无效")
        rows.extend(item for item in page if isinstance(item, dict))
        if len(page) < PAGE_SIZE:
            break
    else:
        complete = False
    return rows, complete


async def fetch_history(
    client,
    store,
    *,
    env: str,
    start_ts: int,
    end_ts: int,
    account_scope: str | None = None,
) -> dict[str, Any]:
    """Read the requested history from Gate and build the display rows in memory.

    The exchange is the source of truth for fills and account-book events. The
    local store is consulted only for managed channel order IDs so an exchange
    fill can be labelled with its source message. No history rows or cursors are
    written by this function.
    """
    now = int(time.time())
    start = max(0, int(start_ts))
    end = min(int(end_ts), now + 1)
    if end <= start:
        return {"executions": [], "cashflows": [], "complete": True,
                "covered_from": start, "covered_to": end}

    sources_data = store.trade_history_sources(env) if store is not None else {"trades": [], "operations": []}
    sources = sources_data["trades"]
    order_sources = source_order_map(sources_data)
    raw_trades: list[dict] = []
    raw_flows: list[dict] = []
    complete = True
    window_start = start
    while window_start < end:
        window_end = min(window_start + WINDOW_SECONDS, end)
        fills, fills_complete = await _fetch_pages(client, "get_personal_trades", window_start, window_end)
        flows, flows_complete = await _fetch_pages(client, "get_account_book", window_start, window_end)
        raw_trades.extend(fills)
        raw_flows.extend(flows)
        complete = complete and fills_complete and flows_complete
        window_start = window_end

    # Overlapping windows and some Gate pagination responses can repeat a row.
    fills_by_id: dict[str, dict] = {}
    for trade in raw_trades:
        trade_id = str(trade.get("trade_id") or trade.get("id") or "")
        if trade_id:
            fills_by_id[trade_id] = trade
    unique_flows: dict[str, dict] = {}
    for flow in raw_flows:
        record_id = str(flow.get("id") or "")
        if not record_id:
            record_id = ":".join(str(flow.get(key) or "") for key in
                                  ("type", "time", "trade_id", "reference_id", "change"))
        unique_flows[record_id] = flow
    raw_flows = list(unique_flows.values())

    flow_by_trade: dict[tuple[str, str], dict] = {}
    for flow in raw_flows:
        flow_type = str(flow.get("type") or "")
        trade_id = str(flow.get("trade_id") or flow.get("reference_id") or "")
        if flow_type in {"fee", "pnl"} and trade_id:
            key = (trade_id, flow_type)
            previous = flow_by_trade.get(key)
            if previous is None:
                flow_by_trade[key] = flow
            else:
                old_amount = _decimal(previous.get("change"))
                new_amount = _decimal(flow.get("change"))
                if old_amount is not None and new_amount is not None:
                    previous = {**previous, "change": str(old_amount + new_amount)}
                flow_by_trade[key] = previous

    def live_external_activity(contract: str, from_ts: float, to_ts: float, fingerprint: str) -> bool:
        for trade in fills_by_id.values():
            if str(trade.get("contract") or "") != contract:
                continue
            event_ts = _event_timestamp(trade.get("create_time") or trade.get("create_time_ms") or trade.get("time"))
            if not (from_ts <= event_ts <= to_ts):
                continue
            mapped = order_sources.get(str(trade.get("order_id") or trade.get("order") or ""))
            mapped_fingerprint = mapped[0].get("fingerprint") if mapped else None
            if mapped_fingerprint != fingerprint:
                return True
        return False

    executions: list[dict] = []
    for trade in fills_by_id.values():
        source_entry = order_sources.get(str(trade.get("order_id") or trade.get("order") or ""))
        source = {**source_entry[0], "_execution_action": source_entry[1]} if source_entry else None
        item = _history_item(trade, source, flow_by_trade)
        if item:
            executions.append(item)

    cashflows: list[dict] = []
    for flow in raw_flows:
        flow_type = str(flow.get("type") or "")
        if flow_type not in {"pnl", "fee", "fund"}:
            continue
        trade_id = str(flow.get("trade_id") or flow.get("reference_id") or "")
        fill = fills_by_id.get(trade_id)
        source_entry = order_sources.get(
            str(fill.get("order_id") or fill.get("order") or "")
        ) if fill else None
        source = {**source_entry[0], "_execution_action": source_entry[1]} if source_entry else None
        if flow_type == "fund":
            source = _associate_funding(
                {**flow, "contract": flow.get("contract") or flow.get("text")},
                sources,
                start,
                live_external_activity,
            )
        amount = _decimal(flow.get("change"))
        if amount is None:
            continue
        associated = source is not None
        cashflows.append({
            "record_id": str(flow.get("id") or f"{flow_type}:{flow.get('time')}:{trade_id}"),
            "event_ts": _event_timestamp(flow.get("time")),
            "contract": flow.get("contract"), "trade_id": trade_id or None,
            "flow_type": flow_type, "currency": str(flow.get("currency") or "USDT"),
            "amount": str(amount),
            "direction": source.get("direction") if source else None,
            "fingerprint": source.get("fingerprint") if source else None,
            "chat_id": source.get("chat_id") if source else None,
            "message_id": source.get("message_id") if source else None,
            "status": "verified" if associated else "review",
            "raw": json.dumps(flow, ensure_ascii=False, separators=(",", ":")),
        })
    return {"executions": executions, "cashflows": cashflows, "complete": complete,
            "covered_from": start, "covered_to": end}


async def sync_history(store, client, *, env: str, account_scope: str) -> dict:
    """Compatibility wrapper for callers that still use the old sync name.

    History reads are now live and in-memory. Keep this entry point for older
    integrations, but never write fills, cashflows, or sync cursors locally.
    """
    now = int(time.time())
    payload = await fetch_history(
        client, store, env=env, start_ts=now - 180 * 24 * 60 * 60, end_ts=now,
        account_scope=account_scope,
    )
    return {
        "status": "complete" if payload["complete"] else "partial",
        "executions": len(payload["executions"]),
        "cashflows": len(payload["cashflows"]),
        "covered_from": payload["covered_from"],
    }


def history_summary(executions: list[dict], cashflows: list[dict], principal: Decimal | None) -> dict:
    pnl = sum((_decimal(row.get("realized_pnl")) or Decimal(0) for row in executions
               if row.get("status") == "verified"), Decimal(0))
    fees = sum((_decimal(row.get("fee")) or Decimal(0) for row in executions
                if row.get("status") in {"verified", "pnl_pending"}), Decimal(0))
    funding = sum((_decimal(row.get("amount")) or Decimal(0) for row in cashflows
                   if row.get("flow_type") == "fund" and row.get("status") == "verified"), Decimal(0))
    net = pnl + fees + funding
    verified = [row for row in executions if row.get("status") == "verified"]
    included = [row for row in executions if row.get("status") in {"verified", "pnl_pending"}]
    curve = []
    running = Decimal(0)
    events = [(float(row["event_ts"]), (_decimal(row.get("fee")) or Decimal(0)) + (_decimal(row.get("realized_pnl")) or Decimal(0)))
              for row in included]
    events.extend((float(row["event_ts"]), _decimal(row.get("amount")) or Decimal(0)) for row in cashflows
                  if row.get("flow_type") == "fund" and row.get("status") == "verified")
    for timestamp, amount in sorted(events):
        running += amount
        curve.append({"time": timestamp, "pnl": str(running),
                      "return_pct": str((running / principal * 100) if principal else "")})
    has_data = bool(included or funding)
    return {"trade_pnl": str(pnl) if has_data else None,
            "fees": str(fees) if has_data else None,
            "funding": str(funding) if has_data else None,
            "net_pnl": str(net) if has_data else None,
            "return_pct": str(net / principal * 100) if principal and has_data else None,
            "principal": str(principal) if principal else None,
            "verified_count": len(verified),
            "incomplete_count": sum(row.get("status") != "verified" for row in executions),
            "has_data": has_data, "curve": curve}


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
