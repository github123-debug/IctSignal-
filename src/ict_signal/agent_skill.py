"""Local, bounded prompt construction; no model/exchange calls or trade decisions."""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

SKILL_PATH = Path(__file__).with_name("skills") / "channel-trade" / "SKILL.md"
HISTORY_LIMIT = 6
HISTORY_TEXT_LIMIT = 600
TRADE_LIMIT = 32
MESSAGE_LIMIT = 12000

_TRADE_FIELDS = (
    "fingerprint", "message_id", "contract", "direction", "status", "state",
    "filled_size", "requested_size", "entry_price", "stop_price", "tp1_price",
    "take_profits", "tp1_filled", "error", "pending_order_id",
    "pending_action", "pending_reduce_size", "pending_submitted_at", "pending_order_status",
    "pending_order_left", "previous_size",
    "lifecycle", "breakeven_done", "last_processed_reply_id", "tp_level_reached", "margin_mode", "position_mode",
    "first_reduce_done", "second_reduce_done", "initial_position_size", "pending_reduce_stage",
    "price", "entry_min", "entry_max", "order_type", "reentry_of", "notify_count", "risk_budget_usdt",
    "alias_message_ids", "signal_code", "source_text",
)
_POSITION_FIELDS = ("contract", "size", "entry_price", "mark_price", "mode", "error",
                    "pos_margin_mode", "margin_mode", "position_mode", "leverage", "cross_leverage_limit")
_MESSAGE_FIELDS = ("message_id", "reply_to_message_id", "sent_ts", "edited_ts", "sender_id", "sender_name", "text")


@lru_cache(maxsize=1)
def load_channel_skill() -> str:
    text = SKILL_PATH.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError("Channel trade skill is empty")
    return text


def skill_version() -> str:
    return hashlib.sha256(load_channel_skill().encode("utf-8")).hexdigest()[:16]


def _select(source: dict, fields: tuple[str, ...]) -> dict:
    return {key: source[key] for key in fields if key in source and source[key] is not None}


def _message(source: dict) -> dict:
    result = _select(source, _MESSAGE_FIELDS)
    if isinstance(result.get("text"), str) and len(result["text"]) > HISTORY_TEXT_LIMIT:
        result["text"] = result["text"][:HISTORY_TEXT_LIMIT]
        result["text_truncated"] = True
    return result


def compact_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Keep bounded reference data, not raw account/API payloads or repeated history."""
    context = context or {}
    # Validate before projection too: malformed data must not disappear silently.
    json.dumps(context, allow_nan=False)
    result = _select(context, ("env", "chat_id", "reply_to_message_id", "reply_target_fingerprint"))
    trades = context.get("managed_trades") or []
    if not isinstance(trades, list):
        raise ValueError("managed_trades must be a list")
    selected = []
    for row in trades[:TRADE_LIMIT]:
        if not isinstance(row, dict):
            raise ValueError("managed_trades entries must be objects")
        trade = _select(row, _TRADE_FIELDS)
        if isinstance(row.get("live_position"), dict):
            trade["live_position"] = _select(row["live_position"], _POSITION_FIELDS)
        selected.append(trade)
    if selected:
        result["managed_trades"] = selected
    if len(trades) > TRADE_LIMIT:
        result["targets_truncated"] = True
    positions = context.get("positions", context.get("live_positions")) or []
    # The real executor already embeds live_position in each trade; do not repeat it.
    if positions and not any("live_position" in trade for trade in selected):
        if not isinstance(positions, list) or any(not isinstance(row, dict) for row in positions):
            raise ValueError("positions must be a list of objects")
        result["positions"] = [_select(row, _POSITION_FIELDS) for row in positions[:TRADE_LIMIT]]
        if len(positions) > TRADE_LIMIT:
            result["targets_truncated"] = True
    history = context.get("history") or []
    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
        raise ValueError("history must be a list of objects")
    reply = context.get("reply")
    reply_id = reply.get("message_id") if isinstance(reply, dict) else None
    recent = [row for row in history if row.get("message_id") != reply_id][-HISTORY_LIMIT:]
    if recent:
        result["history"] = [_message(row) for row in recent]
    if isinstance(reply, dict):
        result["reply"] = _select(reply, _MESSAGE_FIELDS)
    original = context.get("original_signal")
    if isinstance(original, dict):
        result["original_signal"] = _select(original, _MESSAGE_FIELDS)
    if "reply_context_complete" in context:
        result["reply_context_complete"] = context["reply_context_complete"]
    if "positions_available" in context:
        result["positions_available"] = context["positions_available"]
    return result
