from __future__ import annotations

import csv
import io
import json
import time
from collections import defaultdict
from datetime import datetime, timezone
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


def _iter_ids(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"id", "order_id", "trade_id"} and item not in (None, ""):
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
    if source is None:
        return "review"
    if not has_fee:
        return "fee_pending"
    if action in {"reduce", "close"} and not has_pnl:
        return "pnl_pending"
    return "verified"


def _history_item(trade: dict, source: dict | None, flow_by_trade: dict[tuple[str, str], dict]) -> dict | None:
    trade_id = str(trade.get("trade_id") or trade.get("id") or "")
    order_id = str(trade.get("order_id") or "")
    if not trade_id or not order_id:
        return None
    size = _decimal(trade.get("size"))
    close_size = _decimal(trade.get("close_size"))
    if size is None or close_size is None:
        return None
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
    raw_fee = _decimal(trade.get("fee"))
    if fee is None and raw_fee is not None:
        fee = -abs(raw_fee)
    pnl = _decimal(pnl_flow.get("change")) if pnl_flow else None
    status = _event_status(source=source, action=action, has_fee=fee is not None,
                           has_pnl=pnl is not None or action in {"open", "add"})
    point_fee = _decimal(trade.get("point_fee"))
    if point_fee not in (None, Decimal(0)) and status == "verified":
        status = "fee_pending"
    return {
        "trade_id": trade_id, "order_id": order_id,
        "contract": str(trade.get("contract") or ""),
        "event_ts": float(trade.get("create_time") or 0),
        "signed_size": str(size), "close_size": str(close_size),
        "price": str(trade.get("price") or ""), "fee": str(fee) if fee is not None else None,
        "point_fee": str(trade.get("point_fee") or "0"),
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
    event_ts = float(flow.get("time") or 0)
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


async def sync_history(store, client, *, env: str, account_scope: str) -> dict:
    now = int(time.time())
    sources_data = store.trade_history_sources(env)
    sources = sources_data["trades"]
    previous = store.trade_history_sync_state(account_scope)
    if previous.get("covered_to"):
        start = max(0, int(previous["covered_to"]) - 86400)
    elif not sources:
        start = now - 180 * 24 * 60 * 60
    else:
        start = max(0, min(int(float((row.get("state") or {}).get("submitted_at") or now))
                           for row in sources) - 86400)
    store.save_trade_history_sync_state(account_scope, status="syncing", error=None)
    order_sources = source_order_map(sources_data)
    total_fills = total_flows = 0
    complete = True
    try:
        window_start = start
        raw_trades = []
        raw_flows = []
        while window_start < now:
            window_end = min(window_start + WINDOW_SECONDS, now)
            fills, fills_complete = await _fetch_pages(client, "get_personal_trades", window_start, window_end)
            flows, flows_complete = await _fetch_pages(client, "get_account_book", window_start, window_end)
            raw_trades.extend(fills)
            raw_flows.extend(flows)
            complete = complete and fills_complete and flows_complete
            window_start = window_end
        flow_by_trade: dict[tuple[str, str], dict] = {}
        for flow in raw_flows:
            if flow.get("type") in {"fee", "pnl"} and flow.get("trade_id"):
                flow_by_trade[(str(flow["trade_id"]), str(flow["type"]))] = flow
        fills_by_id: dict[str, dict] = {}
        for trade in raw_trades:
            trade_id = str(trade.get("trade_id") or trade.get("id") or "")
            if trade_id:
                fills_by_id[trade_id] = trade
        for trade_id, trade in fills_by_id.items():
            source_entry = order_sources.get(str(trade.get("order_id") or ""))
            source = {**source_entry[0], "_execution_action": source_entry[1]} if source_entry else None
            item = _history_item(trade, source, flow_by_trade)
            if item:
                store.upsert_trade_execution(account_scope, item)
                total_fills += int(source is not None)
        for flow in raw_flows:
            flow_type = str(flow.get("type") or "")
            if flow_type not in {"pnl", "fee", "fund"}:
                continue
            trade_id = str(flow.get("trade_id") or "")
            fill = fills_by_id.get(trade_id)
            source_entry = order_sources.get(str(fill.get("order_id"))) if fill else None
            source = {**source_entry[0], "_execution_action": source_entry[1]} if source_entry else None
            if flow_type == "fund":
                source = _associate_funding(
                    flow, sources, start,
                    lambda contract, from_ts, to_ts, fingerprint: store.has_external_trade_activity(
                        account_scope, contract, from_ts, to_ts, fingerprint,
                    ),
                )
            amount = _decimal(flow.get("change"))
            if amount is None:
                continue
            associated = source is not None
            item = {
                "record_id": str(flow.get("id") or f"{flow_type}:{flow.get('time')}:{trade_id}"),
                "event_ts": float(flow.get("time") or 0),
                "contract": flow.get("contract"), "trade_id": trade_id or None,
                "flow_type": flow_type, "currency": "USDT", "amount": str(amount),
                "direction": source.get("direction") if source else None,
                "fingerprint": source.get("fingerprint") if source else None,
                "chat_id": source.get("chat_id") if source else None,
                "message_id": source.get("message_id") if source else None,
                "status": "verified" if associated else "review",
                "raw": json.dumps(flow, ensure_ascii=False, separators=(",", ":")),
            }
            store.upsert_trade_cashflow(account_scope, item)
            if associated:
                total_flows += 1
        for trade in fills_by_id.values():
            trade_id = str(trade.get("trade_id") or trade.get("id") or "")
            source_entry = order_sources.get(str(trade.get("order_id") or ""))
            source = {**source_entry[0], "_execution_action": source_entry[1]} if source_entry else None
            if source is None:
                continue
            fee_flow = flow_by_trade.get((trade_id, "fee"))
            if fee_flow:
                store.upsert_trade_execution(account_scope, _history_item(trade, source, flow_by_trade))
        store.save_trade_history_sync_state(
            account_scope, covered_from=previous.get("covered_from") or start, covered_to=now,
            synced_at=datetime.now(timezone.utc).isoformat(),
            status="complete" if complete else "partial", error=None,
        )
        return {"status": "complete" if complete else "partial", "executions": total_fills,
                "cashflows": total_flows, "covered_from": start}
    except Exception as exc:
        store.save_trade_history_sync_state(account_scope, status="error", error=f"{type(exc).__name__}: {exc}")
        raise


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
