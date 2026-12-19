from __future__ import annotations

import json
import inspect
import re
import time
import asyncio
from dataclasses import replace
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING, InvalidOperation
from typing import Any, Awaitable, Callable

from .account_risk import AccountRisk
from .storage import SignalStore
from .trading import GateFuturesClient, TradeIntent, TradingError, contract_name, explain_trading_error


_FP = re.compile(r"^tg:(-?\d+):(\d+)$")
_DUAL_MODES = {"dual", "dual_plus"}


def _num(value: Any, default: Decimal | None = None) -> Decimal | None:
    try:
        if value is None or value == "" or isinstance(value, bool):
            return default
        number = Decimal(str(value))
        return number if number.is_finite() else default
    except (InvalidOperation, TypeError, ValueError):
        return default


def _integer(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_DOWN))


def _signed(direction: str, size: int) -> int:
    return size if direction == "long" else -size


def _direction_from_size(size: Any) -> str:
    return "long" if _num(size, Decimal(0)) >= 0 else "short"


def _row_value(row: Any, *names: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        for name in names:
            if name in row:
                return row[name]
    else:
        for name in names:
            try:
                value = getattr(row, name)
            except AttributeError:
                continue
            if value is not None:
                return value
    return default


def _account_equity(account: Any) -> Decimal:
    """Gate 经典合约账户 total 不含持仓浮动盈亏。"""
    balance = _num(_row_value(account, "total"))
    unrealised = _num(_row_value(account, "unrealised_pnl"))
    if balance is None or unrealised is None or balance + unrealised <= 0:
        raise TradingError("无法读取有效账户总权益（total + unrealised_pnl），拒绝新增仓位")
    return balance + unrealised


def _position_value(position: Any, *names: str, default: Any = None) -> Any:
    if isinstance(position, list):
        return position[0] if position else default
    return _row_value(position, *names, default=default)


def _exchange_leverage_max(*rows: Any) -> Decimal | None:
    """Return the strictest valid leverage cap reported by Gate."""
    limits: list[Decimal] = []
    for row in rows:
        value = _num(_position_value(row, "leverage_max"))
        if value is not None and value >= 1:
            limits.append(value)
    return min(limits) if limits else None


class ManagedTradeExecutor:
    """Conservative, durable executor for trades originating in one TG channel.

    A submitted order is never treated as filled.  Reconciliation obtains the
    order and live position before installing or changing protection.
    """

    def __init__(self, settings: Any, store: SignalStore, client: Any) -> None:
        self.settings = settings
        self.store = store
        self.client = client
        self.env = str(getattr(settings, "trading_scope", getattr(settings, "trading_env", "demo")))
        self._lock = asyncio.Lock()
        self._position_mode: str | None = None

    # -------------------------------------------------------------- utilities
    def _setting(self, name: str, default: Any) -> Any:
        return getattr(self.settings, name, default)

    def _scope(self, fingerprint: str, intent: TradeIntent) -> tuple[int, int] | None:
        match = re.match(r"^tg:(-?\d+):(\d+)(?::.*)?$", fingerprint)
        if match:
            return int(match.group(1)), int(match.group(2))
        if getattr(intent, "target_message_id", None) is not None:
            chat = getattr(intent, "chat_id", None)
            if chat is not None:
                return int(chat), int(intent.target_message_id)
        return None

    def _state_scope(self, state: dict) -> tuple[int, int]:
        return int(state["chat_id"]), int(state["message_id"])

    def _operation(
        self,
        key: str,
        action: str,
        contract: str,
        request: dict,
        call: Callable[[], Awaitable[Any]],
    ) -> Awaitable[tuple[str, Any]]:
        return self._operation_impl(key, action, contract, request, call)

    async def _operation_impl(
        self,
        key: str,
        action: str,
        contract: str,
        request: dict,
        call: Callable[[], Awaitable[Any]],
    ) -> tuple[str, Any]:
        if not self.store.claim_trade_operation(self.env, key, action, contract, request):
            existing = self.store.trade_operation(self.env, key)
            if existing is None:
                return "duplicate", None
            status = existing.get("status")
            response = existing.get("response")
            if isinstance(response, str):
                try:
                    response = json.loads(response)
                except (TypeError, ValueError):
                    pass
            if status == "success":
                return "success", response
            if status in {"error", "unknown", "submitting"}:
                return ("unknown" if status == "submitting" else status), response
            return "duplicate", response
        try:
            result = await call()
        except Exception as exc:  # write ambiguity is never retried
            unknown = bool(getattr(exc, "unknown", False))
            status = "unknown" if unknown else "error"
            response = {"error": f"{type(exc).__name__}: {exc}"}
            self.store.finish_trade_operation(self.env, key, status, response)
            return status, response
        self.store.finish_trade_operation(self.env, key, "success", result if isinstance(result, dict) else {"result": result})
        return "success", result

    async def _client_call(self, method: str, *args: Any, _contract: str | None = None, **kwargs: Any) -> Any:
        target = getattr(self.client, method)
        if _contract is not None:
            try:
                if "contract" in inspect.signature(target).parameters:
                    kwargs["contract"] = _contract
            except (TypeError, ValueError):
                pass
        return await target(*args, **kwargs)

    async def _price_order(
        self, contract: str, size: int, trigger: Decimal, rule: int, close: bool = False,
        auto_size: str | None = None,
    ) -> Any:
        method = getattr(self.client, "place_price_order")
        kwargs: dict[str, Any] = {"close": close, "reduce_only": True}
        if auto_size is not None:
            kwargs["auto_size"] = auto_size
        try:
            return await method(contract, size, float(trigger), rule, **kwargs)
        except TypeError as exc:
            if "reduce_only" not in str(exc):
                raise
            kwargs.pop("reduce_only", None)
            return await method(contract, size, float(trigger), rule, **kwargs)

    def _state_for(self, fingerprint: str, intent: TradeIntent) -> dict:
        scope = self._scope(fingerprint, intent)
        if scope is None:
            raise ValueError("消息缺少可验证的 tg:chat_id:message_id 来源")
        chat_id, message_id = scope
        source = self.store.tg_message(chat_id, message_id) or {}
        source_text = str(source.get("text") or "")
        code_match = re.search(r"(?<![A-Za-z0-9])(\d{4}-\d{2})(?!\d)", source_text)
        return {
            "fingerprint": fingerprint,
            "chat_id": chat_id,
            "message_id": message_id,
            "source_text": source_text,
            "signal_code": code_match.group(1) if code_match else None,
            "env": self.env,
            "exchange": str(getattr(self.settings, "trading_exchange", "gate")),
            "margin_mode": "cross",
            "position_mode": self._position_mode,
            "contract": contract_name(intent.contract),
            "direction": intent.direction,
            "status": "pending",
            "state": "pending_entry",
            "requested_size": 0,
            "submitted_at": time.time(),
            "filled_size": 0,
            "entry_order_id": None,
            "entry_price": None,
            "stop_order_id": None,
            "stop_price": intent.sl,
            "tp1_order_id": None,
            "tp1_price": None,
            "tp1_filled": False,
            "notify_count": 0,
            "breakeven_done": False,
            "first_reduce_done": False,
            "second_reduce_done": False,
            "last_processed_reply_id": None,
            "pending_action": None,
            "pending_reduce_size": 0,
            "error": None,
        }

    def _save(self, state: dict) -> None:
        status = state.get("status")
        state["lifecycle"] = (
            "MISSED" if status == "missed" else "CANCELLED" if status == "cancelled"
            else "CLOSED" if status == "closed"
            else "UNKNOWN" if status == "unknown" else "REVIEW" if status == "review"
            else "ACTIVE_POSITION" if int(state.get("filled_size") or 0) > 0
            else "PENDING_ENTRY"
        )
        self.store.save_managed_trade(self.env, state)

    @staticmethod
    def _has_pending_reduce(state: dict) -> bool:
        return (state.get("state") == "pending_reduce"
                or state.get("pending_action") in {"reduce", "close"}
                or (state.get("state") not in {"pending_entry", "pending_add"}
                    and int(state.get("pending_reduce_size") or 0) > 0))

    @staticmethod
    def _clear_pending_reduce(state: dict) -> None:
        state.update(
            pending_order_id=None,
            pending_action=None,
            pending_reduce_size=0,
            pending_submitted_at=None,
            pending_previous_size=None,
            pending_operation_key=None,
            pending_order_status=None,
            pending_order_left=None,
            pending_reduce_stage=None,
        )
        for field in ("pending_move_sl_to_entry", "pending_stop_price", "pending_move_sl_to"):
            state.pop(field, None)

    def _pending_reduce_age(self, state: dict, order: Any) -> float:
        submitted = _num(state.get("pending_submitted_at"))
        if submitted is None:
            created = _num(_row_value(order, "create_time", "create_time_ms"))
            if created is not None and created > 0:
                submitted = created / 1000 if created > 10_000_000_000 else created
            else:
                operation_key = state.get("pending_operation_key")
                if not operation_key and state.get("last_processed_reply_id"):
                    operation_key = (
                        f"tg:{state['chat_id']}:{state['last_processed_reply_id']}"
                        f":reduce:{state['fingerprint']}"
                    )
                operation = self.store.trade_operation(self.env, operation_key) if operation_key else None
                updated = (operation or {}).get("updated_at")
                if updated:
                    try:
                        from datetime import datetime, timezone
                        submitted = datetime.fromisoformat(updated).replace(tzinfo=timezone.utc).timestamp()
                    except (TypeError, ValueError):
                        submitted = None
        if submitted is None:
            submitted = time.time()
            state["pending_submitted_at"] = float(submitted)
        return max(0.0, time.time() - float(submitted))

    async def _reconcile_pending_reduce(self, state: dict) -> str:
        """Resolve the exchange order before treating persisted reduce fields as a lock."""
        if not self._has_pending_reduce(state):
            return "resolved"
        order_id = state.get("pending_order_id")
        previous = int(state.get("pending_previous_size") or state.get("filled_size") or 0)
        if not order_id:
            key = state.get("pending_operation_key")
            operation = self.store.trade_operation(self.env, key) if key else None
            if operation and operation["status"] == "success":
                order_id = _row_value(operation.get("response"), "id", "order_id")
                if order_id:
                    state["pending_order_id"] = str(order_id)
                    self._save(state)
            elif not key and state.get("state") != "pending_reduce" and state.get("status") == "open":
                orders = await self._client_call("get_orders", status="open", contract=state["contract"])
                actual = _num(_position_value(await self._live_position(state["contract"], state["direction"]), "size"))
                if isinstance(orders, list) and not orders and actual == _signed(state["direction"], previous):
                    self._clear_pending_reduce(state)
                    self._save(state)
                    return "resolved"
        if not order_id:
            state.update(status="unknown", state="unknown",
                         error="减仓状态缺少订单 ID，无法安全确认或重试")
            self._save(state)
            return "unknown"
        try:
            order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
        except TradingError as exc:
            if exc.label not in {"ORDER_NOT_FOUND", "ORDER_NOT_FOUND_ERROR"}:
                raise
            position = await self._live_position(state["contract"], state["direction"])
            actual = _num(_position_value(position, "size"))
            if actual is None:
                state.update(status="unknown", state="unknown", error="减仓委托不存在且实时仓位不可用")
                self._save(state)
                return "unknown"
            expected_sign = 1 if state["direction"] == "long" else -1
            if actual and (1 if actual > 0 else -1) != expected_sign:
                return self._review(state, "减仓委托不存在，且实时仓位方向已变化")["status"]
            actual_size = abs(_integer(actual))
            if actual_size > previous:
                return self._review(state, "减仓委托不存在，实时仓位大于减仓前数量")["status"]
            return await self._finish_pending_reduce(state, position, actual_size, previous - actual_size)

        order_size = abs(_integer(_num(_row_value(order, "size", default=state.get("pending_reduce_size", 0)), Decimal(0)) or Decimal(0)))
        left_value = _num(_row_value(order, "left", "remaining", default=order_size))
        if left_value is None:
            state.update(status="unknown", state="unknown", error="无法读取减仓委托剩余数量")
            self._save(state)
            return "unknown"
        left = abs(_integer(left_value))
        filled = max(0, order_size - left)
        status = str(_row_value(order, "status", default="")).lower()
        state.update(pending_order_status=status, pending_order_left=left)
        active = left > 0 and status in {"open", "new", "put", "pending"}
        age = self._pending_reduce_age(state, order)
        timeout = int(self._setting("auto_trade_reduce_timeout_seconds", 30))
        if active and filled == 0 and age < timeout:
            position = await self._live_position(state["contract"], state["direction"])
            actual = _num(_position_value(position, "size"))
            signed_previous = _signed(state["direction"], previous)
            if actual is None or actual != signed_previous:
                state.update(status="review", state="review", error="减仓挂单仍在交易所，但实时仓位与下单前状态不符")
                self._save(state)
                return "review"
            state["status"] = "pending"
            state["state"] = "pending_reduce"
            self._save(state)
            return "pending"
        if active:
            key = f"{state['fingerprint']}:cancel-reduce-timeout:{order_id}"
            cancel_status, response = await self._operation(
                key, "cancel_order", state["contract"], {"order_id": str(order_id)},
                lambda: self._client_call("cancel_order", str(order_id), _contract=state["contract"]),
            )
            if cancel_status != "success":
                state.update(status="unknown" if cancel_status in {"unknown", "submitting"} else "review",
                             state="unknown" if cancel_status in {"unknown", "submitting"} else "review",
                             error=f"超时减仓撤单结果未确认: {response}")
                self._save(state)
                return state["status"]
            try:
                order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
            except TradingError:
                raise
            order_size = abs(_integer(_num(_row_value(order, "size", default=order_size), Decimal(order_size)) or Decimal(order_size)))
            left_value = _num(_row_value(order, "left", "remaining"))
            if left_value is None:
                state.update(status="unknown", state="unknown", error="撤单后无法确认减仓委托状态")
                self._save(state)
                return "unknown"
            left = abs(_integer(left_value))
            status = str(_row_value(order, "status", default="")).lower()
            if left > 0 and status in {"open", "new", "put", "pending"}:
                state.update(status="unknown", state="unknown", error="撤单已提交但 Gate 仍显示减仓挂单有效")
                self._save(state)
                return "unknown"
            filled = max(0, order_size - left)
        elif not (status in {"finished", "closed", "cancelled", "canceled", "expired", "failed"} or left == 0):
            state.update(status="unknown", state="unknown", error=f"减仓委托状态无法识别: {status or 'missing'}")
            self._save(state)
            return "unknown"

        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            state.update(status="unknown", state="unknown", error="减仓委托已结束但无法读取实时持仓")
            self._save(state)
            return "unknown"
        actual = _num(_position_value(position, "size"))
        if actual is None:
            state.update(status="unknown", state="unknown", error="减仓委托已结束但实时持仓数量无效")
            self._save(state)
            return "unknown"
        actual_size = abs(_integer(actual))
        expected_size = max(0, previous - filled)
        if (state.get("pending_previous_size") is None and state.get("state") != "pending_reduce"
                and actual_size == int(state.get("filled_size") or 0) and status in {"finished", "closed"}):
            # Old versions already applied the fill but forgot to release pending_action.
            self._clear_pending_reduce(state)
            self._save(state)
            return "resolved"
        if order_size == 0 and state.get("pending_action") == "close" and actual_size == 0:
            filled, expected_size = previous, 0
        if actual_size != expected_size or (actual_size and _direction_from_size(actual) != state["direction"]):
            state.update(status="review", state="review",
                         error=f"减仓成交与实时仓位不符: expected={expected_size}, actual={actual_size}")
            self._save(state)
            return "review"
        return await self._finish_pending_reduce(state, position, actual_size, filled)

    async def _finish_pending_reduce(self, state: dict, position: Any, actual_size: int, filled: int) -> str:
        operation_key = state.get("pending_operation_key")
        stage = state.get("pending_reduce_stage")
        to_entry = bool(state.get("pending_move_sl_to_entry")) and filled > 0
        destination = state.get("pending_move_sl_to", "NONE")
        stop = _num(state.get("pending_stop_price"), _num(state.get("stop_price")))
        # A confirmed terminal order releases the action lock even if protection fails.
        self._clear_pending_reduce(state)
        state.update(filled_size=actual_size, status="closed" if actual_size == 0 else "open",
                     state="closed" if actual_size == 0 else "open", error=None)
        state.pop("sync_error", None)
        if stage in {1, 2}:
            name = "first" if stage == 1 else "second"
            state[f"{name}_reduce_filled"] = int(state.get(f"{name}_reduce_filled") or 0) + filled
            target = int(state.get(f"{name}_reduce_target") or 0)
            if target > 0 and state[f"{name}_reduce_filled"] >= target:
                state[f"{name}_reduce_done"] = True
            if filled > 0:
                state["profit_protection_stage"] = stage
            self._save(state)
            if actual_size:
                return "resolved" if await self._sync_profit_protection(state, position) else state["status"]
        self._save(state)
        if destination == "TP1":
            stop = _num(state.get("tp1_price"))
        if to_entry and actual_size:
            entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
            if entry is None or entry <= 0:
                state.update(status="review", state="review", error="减仓成交后无法确认均价，未移动保本止损")
                self._save(state)
                return "review"
            stop = entry
        previous_stop = _num(state.get("stop_price"))
        if stop is not None and previous_stop is not None:
            stop = max(stop, previous_stop) if state["direction"] == "long" else min(stop, previous_stop)

        if filled > 0 and to_entry:
            state["tp1_filled"] = True
            state["breakeven_done"] = True
            state["state"] = "manual_reduce_be"
        self._save(state)

        if actual_size == 0:
            await self._cancel_if_present(state, "tp1_order_id")
            await self._cancel_if_present(state, "stop_order_id")
            if state.get("tp1_order_id") or state.get("stop_order_id"):
                state.update(status="review", state="review", error="仓位已平，但剩余保护委托撤销未确认")
                self._save(state)
                return "review"
            self._save(state)
            return "resolved"

        if stop is not None and (filled > 0 or not state.get("stop_order_id")):
            key = operation_key or f"{state['fingerprint']}:reduce-stop:{state.get('last_processed_reply_id', 'reconcile')}"
            if not await self._replace_stop_order(state, actual_size, stop, f"{key}:sync-stop"):
                state.update(status="review", state="review", error="减仓成交后止损保护未能同步实际仓位")
                self._save(state)
                return "review"
        if to_entry:
            state["breakeven_done"] = True
            state["tp1_filled"] = True
        self._save(state)
        return "resolved"

    async def _submit_reduce(self, state: dict, size: int, live_size: int, key: str,
                             intent: TradeIntent, *, stage: int | None = None,
                             reply_id: int | None = None, close: bool = False) -> dict:
        state.update(state="pending_reduce", status="pending", pending_order_id=None,
                     pending_reduce_size=size, pending_action="close" if close else "reduce",
                     pending_previous_size=live_size, pending_submitted_at=time.time(),
                     pending_operation_key=key, pending_reduce_stage=stage,
                     pending_move_sl_to_entry=bool(intent.move_sl_to_entry),
                     pending_stop_price=intent.sl, pending_move_sl_to=intent.move_sl_to)
        if reply_id is not None:
            state["last_processed_reply_id"] = reply_id
        self._save(state)
        close_auto_size = ("close_long" if state["direction"] == "long" else "close_short") \
            if close and state.get("position_mode") in _DUAL_MODES else None
        call = (lambda: self._client_call("close_position", state["contract"], auto_size=close_auto_size)
                if close_auto_size else self._client_call("close_position", state["contract"])) if close else (
            lambda: self._client_call("place_order", state["contract"], -_signed(state["direction"], size),
                                     price="0", tif="ioc", reduce_only=True, text="t-managed-reduce"))
        result, response = await self._operation(
            key, "close" if close else "reduce", state["contract"],
            {"size": size, "target": state["fingerprint"], "stage": stage,
             "auto_size": close_auto_size}, call,
        )
        if result != "success":
            if result == "error":
                self._clear_pending_reduce(state)
            state.update(status="review" if result == "error" else "unknown",
                         state="review" if result == "error" else "unknown", error=str(response))
            self._save(state)
            return {"status": state["status"], "reason": state["error"], "state": state}
        order_id = _row_value(response, "id", "order_id")
        if not order_id:
            state.update(status="unknown", state="unknown", error="减仓返回缺少委托 ID，禁止重复提交")
            self._save(state)
            return {"status": "unknown", "reason": state["error"], "state": state}
        state["pending_order_id"] = str(order_id)
        self._save(state)
        try:
            await self._reconcile_pending_reduce(state)
        except TradingError as exc:
            state["sync_error"] = f"减仓提交后暂未确认成交: {exc.label or type(exc).__name__}"
            self._save(state)
        return {"status": "success" if state["status"] == "open" else state["status"], "state": state}

    async def _sync_profit_protection(self, state: dict, position: Any) -> bool:
        if state.get("status") == "unknown":
            return False
        stage = state.get("profit_protection_stage")
        if stage not in {1, 2}:
            return True
        entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
        target = entry if stage == 1 else _num(state.get("tp1_price"))
        if target is None or target <= 0:
            self._review(state, "阶段减仓已成交，但缺少开仓均价或 TP1 价，未移动止损")
            return False
        size = int(state.get("filled_size") or 0)
        actual = _num(_position_value(position, "size"))
        if actual is None or abs(_integer(actual)) != size or size <= 0 or _direction_from_size(actual) != state["direction"]:
            self._review(state, "阶段减仓后实际仓位无法核对，未修改保护")
            return False
        previous = _num(state.get("stop_price"))
        if previous is not None:
            target = max(target, previous) if state["direction"] == "long" else min(target, previous)
        state["stop_price"] = float(target)
        state["entry_price"] = float(entry) if entry is not None else state.get("entry_price")
        self._save(state)
        if not await self._ensure_stop_protection(state, size):
            return False
        state.update(status="open", state="first_reduced_be" if stage == 1 else "second_reduced_tp1",
                     breakeven_done=True, tp1_filled=bool(state.get("first_reduce_done")), error=None,
                     profit_protection_stage=None)
        self._save(state)
        return True

    async def _retire_tp1_order(self, state: dict) -> bool:
        """Cancel legacy TP1 triggers or adopt the ordinary order they already created."""
        order_id = state.get("tp1_order_id")
        if not order_id:
            return True
        order = await self._client_call("get_price_order", str(order_id), _contract=state["contract"])
        finish = str(_row_value(order, "finish_as", default="")).lower()
        status = str(_row_value(order, "status", default="")).lower()
        if finish != "succeeded" and status in {"open", "new", "put", "pending"}:
            result, _ = await self._operation(
                f"{state['fingerprint']}:retire-tp1:{order_id}", "cancel_price", state["contract"],
                {"order_id": str(order_id)},
                lambda: self._client_call("cancel_price_order", str(order_id), _contract=state["contract"]),
            )
            # A cancellation response can race a trigger; the subsequent read is authoritative.
            order = await self._client_call("get_price_order", str(order_id), _contract=state["contract"])
            finish = str(_row_value(order, "finish_as", default="")).lower()
            status = str(_row_value(order, "status", default="")).lower()
            if status in {"open", "new", "put", "pending"} and finish != "succeeded":
                state.update(status="unknown" if result != "success" else "pending",
                             error="TP1 撤单尚未确认，暂停市价减仓")
                self._save(state)
                return False
        if finish == "succeeded":
            trade_id = _row_value(order, "trade_id")
            if not trade_id:
                self._review(state, "TP1 已触发但普通订单 ID 不可用")
                return False
            if state.get("first_reduce_done") and str(state.get("tp1_trade_id")) == str(trade_id):
                state["tp1_order_id"] = None
                self._save(state)
                return True
            initial = int(state.get("initial_position_size") or state.get("entry_filled_size") or state.get("filled_size") or 0)
            state.update(initial_position_size=initial, first_reduce_target=_integer(Decimal(initial) * Decimal("0.7")),
                         state="pending_reduce", status="pending", pending_action="reduce",
                         pending_order_id=str(trade_id), pending_previous_size=int(state.get("filled_size") or 0),
                         pending_reduce_size=state.get("tp1_size") or _integer(Decimal(initial) * Decimal("0.7")),
                         pending_reduce_stage=1, pending_submitted_at=time.time(),
                         tp1_trade_id=str(trade_id),
                         pending_operation_key=f"{state['fingerprint']}:legacy-tp1:{trade_id}",
                         profit_level_requested=max(1, int(state.get("profit_level_requested") or 0)))
            state["tp1_order_id"] = None
            self._save(state)
            return await self._reconcile_pending_reduce(state) == "resolved"
        if status not in {"finished", "closed", "cancelled", "canceled", "expired", "failed"} and finish not in {"cancelled", "canceled", "expired", "failed"}:
            self._review(state, "TP1 委托状态无法确认")
            return False
        state["tp1_order_id"] = None
        self._save(state)
        return True

    async def _run_profit_stages(self, state: dict, level: int, *, reply_id: int | None = None) -> dict:
        state["profit_level_requested"] = max(int(state.get("profit_level_requested") or 0), min(level, 2))
        self._save(state)
        if self._has_pending_reduce(state):
            return {"status": "pending", "state": state}
        if not await self._retire_tp1_order(state):
            return {"status": state["status"], "reason": state.get("error"), "state": state}
        if state.get("entry_orders"):
            if not await self._cancel_range_remainders(state):
                return self._review(state, "入场余量撤单未确认，暂停阶段减仓")
            await self._reconcile_range_entries(state)
            if state.get("status") != "open":
                return {"status": state["status"], "reason": state.get("error"), "state": state}
        for stage, name in ((1, "first"), (2, "second")):
            if stage > state["profit_level_requested"]:
                break
            if state.get("profit_protection_stage"):
                pos = await self._live_position(state["contract"], state["direction"])
                if not await self._sync_profit_protection(state, pos):
                    return {"status": state["status"], "state": state}
            if state.get(f"{name}_reduce_done"):
                continue
            position = await self._live_position(state["contract"], state["direction"])
            actual = _num(_position_value(position, "size"))
            if actual is None or actual == 0 or _direction_from_size(actual) != state["direction"]:
                return self._review(state, "阶段减仓缺少有效的同方向实时持仓")
            size = abs(_integer(actual))
            if size != int(state.get("filled_size") or 0):
                return self._review(state, "阶段减仓前托管数量与交易所不符")
            initial = int(state.get("initial_position_size") or state.get("entry_filled_size") or size)
            state.setdefault("initial_position_size", initial)
            basis = initial if stage == 1 else size
            ratio = Decimal("0.7") if stage == 1 else Decimal("0.5")
            state.setdefault(f"{name}_reduce_target", _integer(Decimal(basis) * ratio))
            if stage == 2 and (_num(state.get("tp1_price")) or Decimal(0)) <= 0:
                return self._review(state, "TP2 阶段缺少 TP1 价格，未减仓")
            entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
            if stage == 1 and (entry is None or entry <= 0):
                return self._review(state, "首轮减仓缺少实际开仓均价，未下单")
            requested = int(state[f"{name}_reduce_target"]) - int(state.get(f"{name}_reduce_filled") or 0)
            if requested <= 0 or requested >= size:
                return self._review(state, "整张数量无法执行阶段比例并保留底仓，需人工核对")
            attempt = int(state.get(f"{name}_reduce_attempt") or 0) + 1
            state[f"{name}_reduce_attempt"] = attempt
            self._save(state)
            intent = TradeIntent(True, "reduce", state["contract"], confidence=1)
            result = await self._submit_reduce(state, requested, size,
                f"{state['fingerprint']}:stage:{stage}:attempt:{attempt}", intent, stage=stage, reply_id=reply_id)
            if result["status"] != "success" or not state.get(f"{name}_reduce_done"):
                return result
        return {"status": "success", "state": state}

    def _find_target(self, intent: TradeIntent, fingerprint: str | None = None) -> dict | None:
        rows = self.store.managed_trades(self.env)
        target_fp = getattr(intent, "target_fingerprint", None)
        if target_fp:
            matches = [row for row in rows if row.get("fingerprint") == target_fp]
        elif getattr(intent, "target_message_id", None) is not None:
            current_scope = self._scope(fingerprint or "", intent)
            if current_scope is None:
                return None
            matches = [
                row for row in rows
                if (row.get("message_id") == int(intent.target_message_id)
                    or int(intent.target_message_id) in row.get("alias_message_ids", []))
                and row.get("chat_id") == current_scope[0]
            ]
        else:
            matches = [row for row in rows if row.get("fingerprint") == fingerprint]
        if len(matches) != 1:
            return None
        return matches[0]

    def _review(self, state: dict | None, reason: str) -> dict:
        if state is not None:
            state["status"] = "review"
            state["state"] = "review"
            state["error"] = reason
            self._save(state)
        return {"status": "review", "reason": reason}

    def _active_trades(self) -> list[dict]:
        return [
            row for row in self.store.managed_trades(self.env)
            if row.get("status") in {"open", "pending", "unknown"}
            or (row.get("status") == "review" and (
                row.get("entry_order_id") or row.get("entry_orders")
                or row.get("pending_order_id") or row.get("filled_size")
            ))
        ]

    async def _risk_reason(self, state: dict, size: int, price, spec=None, account=None) -> str | None:
        try:
            contract = state["contract"]
            if spec is None:
                spec = await self._client_call("get_contract", contract)
            if account is None:
                account = await self._client_call("get_account")
            risk = AccountRisk(self.client, self.settings, self._active_trades())
            await risk.check(account, _account_equity(account), contract, spec, size, price, state.get("stop_price"))
        except TradingError as exc:
            return f"账户风险核对未通过：{exc}"
        except Exception as exc:
            return f"无法完整读取账户持仓、委托或当日账变，拒绝新增仓位（{type(exc).__name__}）"
        return None

    async def _size(self, intent: TradeIntent, contract: dict, execution_price: Any = None,
                    *, risk_budget: Decimal | None = None, state: dict | None = None,
                    account: Any = None) -> int | None:
        mode = str(self._setting("auto_trade_size_mode", "message_margin"))
        explicit = _num(intent.size)
        quanto = _num(_row_value(contract, "quanto_multiplier"))
        if quanto is None or quanto <= 0:
            raise TradingError("缺少有效的合约乘数，无法核实委托张数")
        margin = None
        if mode in {"fixed", "fixed_margin"}:
            margin = (_num(self._setting("auto_trade_fixed_margin_usdt", 5)) if mode == "fixed_margin"
                      else _num(self._setting("auto_trade_size", 0)))
            if margin is None or margin <= 0:
                return None
            if account is None:
                account = await self._client_call("get_account")
            available = _num(_row_value(account, "available", "available_balance", "available_margin"))
            if mode == "fixed" and available is None:
                available = _num(_row_value(account, "balance"))
            if available is None or margin > available:
                if mode == "fixed_margin":
                    raise TradingError(f"可用余额不足或无法读取，固定保证金需要 {margin:f} USDT")
                return None
            price = _num(execution_price, _num(intent.price))
            requested_leverage = _num(intent.leverage, Decimal(self._setting("auto_trade_leverage", 100)))
            max_leverage = Decimal(str(self._setting("auto_trade_max_leverage", 100)))
            if not requested_leverage or not 0 < requested_leverage <= max_leverage or price is None or price <= 0:
                return None
            if mode == "fixed_margin":
                cap = _exchange_leverage_max(contract)
                if cap is not None and requested_leverage > cap:
                    raise TradingError(f"杠杆超出交易所当前上限 {cap:g}x")
            value = _integer(margin * requested_leverage / (price * quanto))
        elif risk_budget is not None:
            price = _num(execution_price, _num(intent.price))
            stop = _num(intent.sl)
            leverage = _num(intent.leverage, Decimal(self._setting("auto_trade_leverage", 100)))
            if (risk_budget <= 0 or price is None or price <= 0 or stop is None or stop <= 0
                    or price == stop or leverage is None or leverage <= 0):
                return None
            if account is None:
                account = await self._client_call("get_account")
            available = _num(_row_value(account, "available", "available_balance", "available_margin"))
            if available is None or available <= 0:
                return None
            risk_size = risk_budget / (abs(price - stop) * quanto)
            affordable_size = available * leverage / (price * quanto)
            value = _integer(min(risk_size, affordable_size))
        elif explicit is not None:
            if explicit <= 0 or explicit != explicit.to_integral_value():
                return None
            value = int(explicit)
        else:
            pct = _num(intent.position_pct)
            if account is None:
                account = await self._client_call("get_account")
            available = _num(_row_value(account, "available", "available_balance", "available_margin", "balance", default=0), Decimal(0)) or Decimal(0)
            if pct is None:
                margin = Decimal(str(self._setting("auto_trade_default_margin_usdt", 50)))
                if margin <= 0 or margin > available:
                    return None
            else:
                if pct <= 0 or pct > Decimal(str(self._setting("auto_trade_max_position_pct", 10))):
                    return None
                # If the model provides a range, position_pct is its lower end.
                margin = _account_equity(account) * pct / Decimal(100)
                available = _num(_row_value(account, "available", "available_balance", "available_margin"))
                if available is None or margin > available:
                    raise TradingError(f"可用余额不足或无法读取，按账户总权益计算需保证金 {margin:f} USDT")
            price = _num(execution_price, _num(intent.price))
            requested_leverage = _num(intent.leverage, Decimal(self._setting("auto_trade_leverage", 100))) or Decimal(1)
            max_leverage = Decimal(str(self._setting("auto_trade_max_leverage", 100)))
            if requested_leverage > max_leverage:
                return None
            if price is None or price <= 0 or quanto <= 0:
                return None
            value = _integer(margin * requested_leverage / (price * quanto))
        min_raw = _num(_row_value(contract, "order_size_min", default=1), Decimal(1)) or Decimal(1)
        max_raw = _num(_row_value(contract, "order_size_max", default=10**18), Decimal(10**18)) or Decimal(10**18)
        minimum = int(min_raw.to_integral_value(rounding="ROUND_CEILING"))
        maximum = int(max_raw.to_integral_value(rounding=ROUND_DOWN))
        min_quote = _num(_row_value(contract, "order_size_min_quote"))
        price_value = _num(execution_price, _num(intent.price))
        unit = quanto * price_value if price_value else None
        if mode == "fixed_margin":
            quote_size = int((min_quote / unit).to_integral_value(rounding=ROUND_CEILING)) if min_quote else 0
            required = max(1, minimum, quote_size)
            if value < required:
                reason = "低于合约最小张数" if value < minimum else "低于合约最小名义价值"
                needed = (required * unit / requested_leverage).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
                raise TradingError(f"{reason}，至少 {required} 张，所需最少保证金 {needed:f} USDT")
        if value < minimum or value > maximum or (min_quote and unit and value * unit < min_quote):
            return None
        if state is not None and unit:
            estimated = value * unit / Decimal(state["leverage"])
            state["margin_usdt"] = float(margin if margin is not None else estimated)
            state["estimated_margin_usdt"] = float(estimated)
        return value

    async def _mode_ok(self) -> bool:
        getter = getattr(self.client, "get_account", None)
        account = await getter() if getter is not None else None
        self._position_mode = GateFuturesClient._account_position_mode(account)
        return self._position_mode is not None

    # --------------------------------------------------------------- execute
    async def execute(self, fingerprint: str, intent: TradeIntent) -> dict:
        async with self._lock:
            return await self._execute(fingerprint, intent)

    async def _execute(self, fingerprint: str, intent: TradeIntent) -> dict:
        if not getattr(intent, "is_trading", False) or intent.action == "ignore":
            return {"status": "ignored"}
        if getattr(self.settings, "auto_trade_enabled", False) is not True:
            return {"status": "review", "reason": "自动交易开关未启用"}
        if not getattr(self.settings, "trading_enabled", False):
            return {"status": "review", "reason": "交易总开关未启用"}
        current_scope = getattr(
            self.settings,
            "trading_scope",
            getattr(self.settings, "trading_env", self.env),
        )
        if self.env != current_scope:
            return {"status": "review", "reason": "环境不一致"}
        action = str(intent.action).lower()
        try:
            mode_ok = await self._mode_ok()
        except Exception as exc:
            return {"status": "review", "reason": f"无法确认持仓模式: {exc}"}
        replaces_entry = action == "update_params" and (intent.price is not None or intent.entry_min is not None)
        if (action in {"open", "reopen", "add"} or replaces_entry) and self._position_mode != "dual_plus":
            return {"status": "review", "reason": "频道入场和加仓要求全仓保证金及分仓持仓，请先在 Gate 确认并切换至分仓（dual_plus）"}
        if not mode_ok:
            return {"status": "review", "reason": "交易所持仓模式无法识别，托管执行已停止"}
        if intent.requires_review or intent.confidence < float(self._setting("auto_trade_min_confidence", 0.9)):
            return {"status": "review", "reason": intent.reason or "置信度不足或模型要求人工复核"}
        if action in {"open", "reopen"}:
            scope = self._scope(fingerprint, intent)
            if scope:
                album_target = self.store.managed_trade_for_message(self.env, scope[0], scope[1])
                if album_target is not None and album_target.get("fingerprint") != fingerprint:
                    return {"status": album_target.get("status", "pending"), "state": album_target, "duplicate": True}
            existing = next((row for row in self.store.managed_trades(self.env) if row.get("fingerprint") == fingerprint), None)
            if existing is not None:
                return {"status": existing.get("status", "pending"), "state": existing, "duplicate": True}
            if action == "reopen":
                return await self._reopen(fingerprint, intent)
            return await self._open(fingerprint, intent)
        if action in {"add", "reduce", "close", "cancel", "move_stop", "early_reduce", "partial_and_breakeven",
                      "take_profit_step", "update_params", "close_all"}:
            return await self._followup(fingerprint, intent, action)
        return {"status": "review", "reason": f"不支持动作 {action}"}

    async def _reopen(self, fingerprint: str, intent: TradeIntent) -> dict:
        if not intent.reentry_confirmed:
            return {"status": "review", "reason": "当前频道消息未明确允许重新进场"}
        previous = self._find_target(intent, fingerprint)
        scope = self._scope(fingerprint, intent)
        if (previous is None or scope is None or previous.get("chat_id") != scope[0]
                or previous.get("env", self.env) != self.env):
            return {"status": "review", "reason": "重新进场必须关联唯一的同频道踏空信号"}
        if (previous.get("status") != "missed" or int(previous.get("filled_size") or 0)
                or int(previous.get("entry_filled_size") or 0)):
            return {"status": "review", "reason": "重新进场只适用于已确认零成交并撤单的 MISSED 信号"}
        if (contract_name(intent.contract) != previous["contract"]
                or (intent.direction and intent.direction != previous["direction"])):
            return {"status": "review", "reason": "重新进场的合约或方向与原信号不一致"}
        if intent.reply_target_fingerprint:
            if intent.reply_target_fingerprint != previous["fingerprint"]:
                return {"status": "review", "reason": "重新进场目标与频道回复链不一致"}
        else:
            eligible = [row for row in self.store.managed_trades(self.env, chat_id=scope[0])
                        if row.get("status") == "missed"
                        and row.get("contract") == previous["contract"]
                        and row.get("direction") == previous["direction"]]
            if len(eligible) != 1 or eligible[0].get("fingerprint") != previous["fingerprint"]:
                return {"status": "review", "reason": "存在多个可重新进场的踏空信号，无法唯一关联"}
        if any(row.get("contract") == previous["contract"]
               and row.get("direction") == previous["direction"]
               and row.get("status") not in {"closed", "error", "missed"}
               for row in self.store.managed_trades(self.env)):
            return {"status": "review", "reason": "该方向仍有未结束的托管交易，不能重复进场"}
        try:
            position = await self._live_position(previous["contract"], previous["direction"])
            if _num(_position_value(position, "size")) != 0:
                return {"status": "review", "reason": "重新进场前未能确认实时持仓为零"}
            order_ids = [leg.get("order_id") for leg in previous.get("entry_orders") or []]
            order_ids.append(previous.get("entry_order_id"))
            order_ids = list(dict.fromkeys(str(value) for value in order_ids if value))
            if not order_ids:
                return {"status": "review", "reason": "原信号缺少可核实的入场委托记录"}
            for order_id in order_ids:
                order = await self._client_call("get_order", str(order_id), _contract=previous["contract"])
                if str(_row_value(order, "status", default="")).lower() not in {"finished", "closed", "cancelled", "canceled", "expired", "failed"}:
                    return {"status": "review", "reason": "原信号入场委托尚未确认结束，不能重新进场"}
                ordered, left = _num(_row_value(order, "size")), _num(_row_value(order, "left", "remaining"))
                if ordered is None or left is None or abs(ordered) != abs(left):
                    return {"status": "review", "reason": "原入场委托存在成交或无法核实零成交，不能重新进场"}
            price = intent.price
            order_type = intent.order_type or ("limit" if price is not None or intent.entry_min is not None else "market")
            if order_type == "market":
                quote = await self._client_call("get_ticker", previous["contract"])
                current = _num(_row_value(quote, "mark_price"))
                if current is None or current <= 0:
                    return {"status": "review", "reason": "无法读取重新进场的当前标记价"}
                price = float(current)
        except Exception as exc:
            return {"status": "review", "reason": f"无法核实重新进场条件: {type(exc).__name__}"}
        replacement = replace(
            intent, action="open", direction=previous["direction"], price=price, order_type=order_type,
            sl=intent.sl if intent.sl is not None else previous.get("stop_price"),
            tp=intent.tp if intent.tp is not None else previous.get("tp1_price"),
            take_profits=intent.take_profits or (() if intent.tp is not None else tuple(previous.get("take_profits") or ())),
            size=None, position_pct=None, position_pct_max=None,
        )
        return await self._open(fingerprint, replacement, reentry_of=previous["fingerprint"])

    async def _open(self, fingerprint: str, intent: TradeIntent, *, reentry_of: str | None = None) -> dict:
        state = self._state_for(fingerprint, intent)
        mode = str(self._setting("auto_trade_size_mode", "message_margin"))
        state["size_mode"] = mode
        if reentry_of:
            state["reentry_of"] = reentry_of
            if mode == "message_margin":
                state.update(sizing_mode="stop_risk",
                             risk_budget_usdt=float(self._setting("auto_trade_default_margin_usdt", 50)))
        leverage_explicit = intent.leverage is not None
        major_asset = intent.contract in {'BTC_USDT', 'ETH_USDT'}
        if mode != "fixed_margin" and major_asset and intent.leverage is None:
            intent = replace(intent, leverage=int(self._setting('auto_trade_default_major_leverage', 100)))
        if str(intent.order_type or '').lower() == 'market' and intent.price is not None and intent.price_tolerance is not None:
            try:
                quote = await self._client_call('get_ticker', state['contract'])
                current = _num(_row_value(quote, 'mark_price')) if reentry_of else _num(_row_value(quote, 'last', 'mark_price', 'price'))
                reference = _num(intent.price)
                tolerance = _num(intent.price_tolerance)
            except Exception as exc:
                return self._review(state, f'无法读取市价参考价格: {type(exc).__name__}')
            if current is None or reference is None or tolerance is None or abs(current - reference) > tolerance:
                return self._review(state, '当前价格超出消息允许的价差范围，未追价')
            intent = replace(intent, price=float(current))
        if intent.entry_min is not None and intent.entry_max != intent.entry_min:
            lower, upper = _num(intent.entry_min), _num(intent.entry_max)
            if lower is None or upper is None or lower >= upper:
                return self._review(state, '区间上下界无效')
            if intent.direction not in {'long', 'short'}:
                return self._review(state, '区间入场缺少有效方向')
            stop_check = _num(intent.sl)
            if stop_check is None:
                return self._review(state, "开仓缺少止损价，拒绝下单")
            if (intent.direction == 'long' and stop_check >= lower) or (intent.direction == 'short' and stop_check <= upper):
                return self._review(state, "止损价与入场方向不匹配")
            targets = tuple(getattr(intent, 'take_profits', ()) or ())
            first_target = _num(targets[0]) if targets else _num(intent.tp)
            midpoint = (lower + upper) / Decimal(2)
            if first_target is not None and ((intent.direction == 'long' and first_target <= midpoint) or (intent.direction == 'short' and first_target >= midpoint)):
                return self._review(state, '首级止盈价与区间入场方向不匹配')
            if str(intent.order_type or '').lower() == 'market':
                try:
                    quote = await self._client_call('get_ticker', state['contract'])
                except Exception as exc:
                    return self._review(state, f'无法读取实时价格，市价入场未执行: {type(exc).__name__}')
                current = _num(_row_value(quote, 'mark_price')) if reentry_of else _num(_row_value(quote, 'last', 'mark_price', 'price'))
                if current is None:
                    return self._review(state, '无法读取实时价格，市价入场未执行')
                if (intent.direction == 'long' and current > upper) or (intent.direction == 'short' and current < lower):
                    return self._review(state, '当前价格位于区间劣侧，未追价')
                state['entry_min'] = float(lower)
                state['entry_max'] = float(upper)
                state['entry_order_type'] = 'market'
                intent = replace(intent, price=float(current), order_type='market')
                state['execution_price'] = float(current)
            else:
                entry_price = midpoint
                intent = replace(intent, price=float(entry_price), order_type='limit')
                state['entry_min'] = float(lower)
                state['entry_max'] = float(upper)
                state['entry_order_type'] = 'limit_midpoint'
                state['execution_price'] = float(entry_price)
        if intent.direction not in {"long", "short"}:
            return self._review(state, "缺少有效方向")
        if mode == "fixed_margin" and intent.leverage is not None:
            leverage_value = _num(intent.leverage)
            if not leverage_value or leverage_value != leverage_value.to_integral_value():
                return self._review(state, "杠杆必须为正整数")
        requested_leverage = int(intent.leverage or self._setting("auto_trade_leverage", 100))
        if requested_leverage < 1 or requested_leverage > int(self._setting("auto_trade_max_leverage", 100)):
            return self._review(state, "杠杆超出配置上限")
        if intent.order_type and str(intent.order_type).lower() not in {"limit", "market"}:
            return self._review(state, "只支持 limit 或 market 入场")
        if intent.order_type and str(intent.order_type).lower() == "limit" and (_num(intent.price) is None or _num(intent.price) <= 0):
            return self._review(state, "限价单需要有效限价")
        stop = _num(intent.sl)
        entry_level = _num(intent.price)
        if stop is None:
            return self._review(state, "开仓缺少止损价，拒绝下单")
        if entry_level is None or entry_level <= 0 or stop <= 0:
            return self._review(state, "入场价和止损价必须是有效正数")
        if mode != "fixed_margin" and (intent.position_pct is not None or intent.position_pct_max is not None):
            lower_pct = _num(intent.position_pct)
            upper_pct = _num(intent.position_pct_max) if intent.position_pct_max is not None else lower_pct
            limit = Decimal(str(self._setting("auto_trade_max_position_pct", 10)))
            if intent.size is not None:
                return self._review(state, "同时指定了合约张数和仓位比例，需人工确认数量")
            if lower_pct is None or upper_pct is None or not 0 < lower_pct <= upper_pct <= limit:
                return self._review(state, f"开仓仓位比例不完整或超出本地上限 {limit:g}%")
        if intent.requires_review or intent.confidence < float(self._setting("auto_trade_min_confidence", 0.9)):
            return self._review(state, intent.reason or "置信度不足或模型要求人工复核")
        if ((intent.direction == "long" and stop >= entry_level)
                or (intent.direction == "short" and stop <= entry_level)):
            return self._review(state, "止损价与入场方向不匹配")
        tps = tuple(getattr(intent, "take_profits", ()) or ())
        tp1 = _num(tps[0]) if tps else _num(intent.tp)
        if tp1 is not None and ((intent.direction == "long" and tp1 <= entry_level) or (intent.direction == "short" and tp1 >= entry_level)):
            return self._review(state, "TP1 价位与方向不一致")
        state["stop_price"] = float(stop)
        state["tp1_price"] = float(tp1) if tp1 is not None else None
        state["take_profits"] = [float(_num(price) or Decimal(0)) for price in tps]
        state["price_tolerance"] = float(intent.price_tolerance) if intent.price_tolerance is not None else None
        try:
            contract_info = await self._client_call("get_contract", state["contract"])
            # Existing exposure is not adopted implicitly. This prevents the
            # executor from managing manual positions or another channel's trade.
            existing_position = await self._live_position(state["contract"], state["direction"])
            if reentry_of and _num(_position_value(existing_position, "size")) != 0:
                return self._review(state, "重新进场前实时持仓未能确认归零")
            existing_size = abs(_integer(_num(_position_value(existing_position, "size", default=0), Decimal(0)) or Decimal(0))) if existing_position else 0
            if existing_size:
                return self._review(state, "该合约已有持仓，不能将人工或其他频道持仓自动纳入管理")
            exchange_max = _exchange_leverage_max(contract_info, existing_position)
            if exchange_max is not None and requested_leverage > exchange_max:
                if leverage_explicit or mode == "fixed_margin":
                    return self._review(
                        state,
                        f"{state['contract']} 杠杆 {requested_leverage}x 超出交易所当前上限 {int(exchange_max)}x",
                    )
                # The configured fallback is an upper bound.  For contracts
                # with a lower Gate limit, use the limit consistently for
                # both position sizing and the leverage mutation.
                requested_leverage = int(exchange_max)
                intent = replace(intent, leverage=requested_leverage)
            # A pending order may fill after a restart or a lost acknowledgement.
            # A review raised before submission has no exposure to reserve.
            active = self._active_trades()
            for row in active:
                if row.get("contract") != state["contract"] or row.get("margin_mode", "cross") != "cross":
                    continue
                if row.get("direction") == state["direction"]:
                    return self._review(state, "同合约同方向已有持仓、挂单或未核对的委托，暂停重复开仓")
                if row.get("status") in {"pending", "unknown", "review"} and (
                    row.get("direction") not in {"long", "short"}
                    or _num(row.get("leverage")) != requested_leverage
                ):
                    return self._review(state, "对向全仓委托尚未核对，不能修改该合约的共享杠杆")
            if len(active) >= int(self._setting("auto_trade_max_positions", 1)):
                return self._review(state, "托管持仓已达到最大同时持仓数")
            risk_budget = _num(state.get("risk_budget_usdt")) if reentry_of else None
            state["leverage"] = requested_leverage
            account = await self._client_call("get_account")
            size = await self._size(intent, contract_info or {}, state.get("execution_price"),
                                    risk_budget=risk_budget, state=state, account=account)
        except Exception as exc:
            if isinstance(exc, TradingError) and exc.label == "CONTRACT_NOT_FOUND":
                environment = "模拟盘" if self.env == "demo" else "真实盘"
                return self._review(state, f"Gate {environment}不支持合约 {state['contract']}，未提交订单（CONTRACT_NOT_FOUND）")
            return self._review(state, f"无法计算合约数量: {exc}")
        if not size:
            return self._review(state, "无法得到合法的整数合约数量")
        reason = await self._risk_reason(state, size, entry_level, contract_info, account)
        if reason:
            return self._review(state, reason)
        state['price'] = float(intent.price) if intent.price is not None else None
        if state.get('entry_min') is None and intent.entry_min is not None:
            state['entry_min'] = float(intent.entry_min)
        if state.get('entry_max') is None and intent.entry_max is not None:
            state['entry_max'] = float(intent.entry_max)
        if state.get('entry_order_type') is None:
            state['entry_order_type'] = str(intent.order_type or 'limit')
        state['requested_size'] = size
        state["source_size"] = intent.size
        state["source_position_pct"] = intent.position_pct
        state["source_position_pct_max"] = intent.position_pct_max
        state["source_leverage"] = intent.leverage
        state["order_type"] = str(intent.order_type or "limit").lower()
        tps = tuple(getattr(intent, "take_profits", ()) or ())
        tp1 = _num(tps[0]) if tps else _num(intent.tp)
        state["tp1_price"] = float(tp1) if tp1 is not None else None
        state["take_profits"] = [float(_num(price) or Decimal(0)) for price in tps]
        state["price_tolerance"] = float(intent.price_tolerance) if intent.price_tolerance is not None else None
        self._save(state)  # durable pending before mutation
        leverage = requested_leverage
        key = f"{fingerprint}:open"
        result, order = await self._operation(
            key, "open", state["contract"], {"size": size, "price": intent.price, "direction": intent.direction,
                                          "margin_mode": "cross", "leverage": leverage},
            lambda: self._place_entry(state["contract"], _signed(intent.direction, size), intent, leverage,
                                      state.get("position_mode")),
        )
        if result != "success":
            state["status"] = "unknown" if result == "unknown" else "review"
            state["state"] = result
            state["error"] = explain_trading_error(order)
            self._save(state)
            return {"status": state["status"], "reason": state["error"]}
        state["entry_order_id"] = str(_row_value(order, "id", "order_id", default=""))
        self._save(state)
        return {"status": "pending", "state": state}

    async def _place_entry(self, contract: str, size: int, intent: TradeIntent, leverage: int,
                           position_mode: str | None = None) -> Any:
        if position_mode in _DUAL_MODES:
            positions = await self._client_call("get_position", contract)
            if isinstance(positions, list):
                for position in positions:
                    side = self._dual_position_direction(position)
                    live_size = _num(_row_value(position, "size"), Decimal(0)) or Decimal(0)
                    if side == intent.direction or live_size == 0:
                        continue
                    if side is None or self._position_margin_is_cross(position) is None:
                        raise TradingError("对向持仓腿信息不完整，无法确认全仓杠杆是否可安全设置")
                    if self._position_margin_is_cross(position) is True:
                        current_limit = _num(_row_value(position, "lever")) or _num(_row_value(position, "cross_leverage_limit"))
                        if current_limit is None or current_limit != Decimal(leverage):
                            raise TradingError("Gate 双向全仓杠杆上限按合约共享；为避免改变对向持仓风险，已停止开仓")
        await self._client_call("set_leverage", contract, leverage)
        order_type = str(intent.order_type or "limit").lower()
        price = intent.price if order_type == "limit" else "0"
        tif = "gtc" if order_type == "limit" else "ioc"
        return await self._client_call(
            "place_order", contract, size, price=price, tif=tif, reduce_only=False, text="t-managed",
            pos_margin_mode="cross",
        )

    async def _cancel_pending_entry(self, state: dict, operation_fingerprint: str) -> dict:
        if state.get("entry_orders"):
            if state.get("status") == "unknown":
                return {"status": "review", "reason": "入场单状态未知，需先人工核对交易所委托"}
            state["state"] = "pending_entry" if not int(state.get("filled_size") or 0) else "range_partial_open"
            state["status"] = "pending" if not int(state.get("filled_size") or 0) else "open"
            await self._reconcile_range_entries(state)
            if state.get("status") == "review":
                return {"status": "review", "reason": state.get("error") or "区间委托状态无法确认"}

            terminal = {"finished", "closed", "cancelled", "canceled", "expired", "failed"}
            remaining = any(
                int(leg.get("left_size") or 0) > 0 and str(leg.get("status", "")).lower() not in terminal
                for leg in state.get("entry_orders") or []
            )
            filled = int(state.get("filled_size") or 0)
            if not remaining:
                if filled:
                    return self._review(state, "入场单已全部成交，没有未成交委托可取消；持仓保持不变")
                state["status"] = "closed"
                state["state"] = "entry_cancelled"
                state["error"] = None
                self._save(state)
                return {"status": "cancelled", "reason": "没有未成交区间入场单，托管目标已结束", "state": state}
            if remaining and not await self._cancel_range_remainders(state):
                uncertain = any(
                    leg.get("cancel_status") in {"unknown", "submitting"}
                    for leg in state.get("entry_orders") or []
                )
                state["status"] = "unknown" if uncertain else "review"
                state["state"] = state["status"]
                state["error"] = "区间未成交入场单撤销结果未确认"
                self._save(state)
                return {"status": state["status"], "reason": state["error"]}
            if remaining:
                await self._reconcile_range_entries(state)
                if state.get("status") == "review":
                    return {"status": "review", "reason": state.get("error") or "区间委托撤销后状态无法确认"}

            filled = int(state.get("filled_size") or 0)
            if filled:
                return {"status": "cancelled", "reason": "未成交区间入场单已取消；已成交仓位保留", "state": state}
            state["status"] = "closed"
            state["state"] = "entry_cancelled"
            state["error"] = None
            self._save(state)
            return {"status": "cancelled", "reason": "未成交区间入场单已取消", "state": state}

        order_id = state.get("entry_order_id")
        if not order_id and state.get("state") == "pending_entry":
            order_id = state.get("pending_order_id")
        if not order_id:
            return self._review(state, "找不到该托管交易对应的入场委托")
        if state.get("status") == "unknown":
            return {"status": "review", "reason": "入场单状态未知，需先人工核对交易所委托"}

        order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
        order_size = abs(_integer(_num(
            _row_value(order, "size", default=state.get("requested_size", 0)), Decimal(0)
        ) or Decimal(0)))
        left_value = _num(_row_value(order, "left", "remaining"))
        if left_value is None or order_size <= 0:
            return self._review(state, "无法确认入场委托剩余数量，未执行撤单")
        left = abs(_integer(left_value))
        status = str(_row_value(order, "status", default="")).lower()
        terminal = {"finished", "closed", "cancelled", "canceled", "expired", "failed"}
        has_remainder = left > 0 and status not in terminal
        filled = max(0, order_size - left)
        if not has_remainder:
            if filled:
                return self._review(state, "入场单已全部成交，没有未成交委托可取消；持仓保持不变")
            if status in terminal:
                state["status"] = "closed"
                state["state"] = "entry_cancelled"
                state["error"] = None
                self._save(state)
                return {"status": "cancelled", "reason": "入场单已结束且未成交", "state": state}
            return self._review(state, f"入场委托状态 {status or '未知'} 不明确，未执行撤单")
        if has_remainder:
            if status not in {"open", "new", "put", "pending"}:
                return self._review(state, f"入场委托状态 {status or '未知'} 不明确，未执行撤单")
            result, response = await self._operation(
                f"{operation_fingerprint}:cancel-entry:{state['fingerprint']}:{order_id}",
                "cancel_order", state["contract"], {"order_id": str(order_id)},
                lambda: self._client_call("cancel_order", str(order_id), _contract=state["contract"]),
            )
            if result != "success":
                state["status"] = "unknown" if result in {"unknown", "submitting"} else "review"
                state["state"] = state["status"]
                state["error"] = f"入场委托撤销结果未确认: {response}"
                self._save(state)
                return {"status": state["status"], "reason": state["error"]}
            order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
            order_size = abs(_integer(_num(
                _row_value(order, "size", default=order_size), Decimal(order_size)
            ) or Decimal(order_size)))
            left_value = _num(_row_value(order, "left", "remaining"))
            status = str(_row_value(order, "status", default="")).lower()
            if left_value is None:
                return self._review(state, "撤单后无法确认委托剩余数量")
            left = abs(_integer(left_value))
            if left > 0 and status not in terminal:
                state["status"] = "unknown"
                state["state"] = "unknown"
                state["error"] = "撤单请求已返回，但交易所仍显示入场委托未结束"
                self._save(state)
                return {"status": "unknown", "reason": state["error"]}

        filled = max(0, order_size - left)
        state["state"] = "pending_entry"
        await self._reconcile_one(state)
        if state.get("status") in {"review", "unknown"}:
            return {"status": state["status"], "reason": state.get("error") or "撤单后仓位未能安全核对"}
        live_filled = int(state.get("filled_size") or filled)
        if live_filled:
            return {"status": "cancelled", "reason": "未成交入场余量已取消；已成交仓位保留", "state": state}
        if state.get("status") != "closed":
            return self._review(state, "撤单后仍无法确认入场委托已结束")
        state["state"] = "entry_cancelled"
        state["error"] = None
        self._save(state)
        return {"status": "cancelled", "reason": "未成交入场单已取消", "state": state}

    async def _followup(self, fingerprint: str, intent: TradeIntent, action: str) -> dict:
        state = self._find_target(intent, fingerprint)
        if state is None:
            return {"status": "review", "reason": "找不到唯一的同频道托管目标"}
        if intent.reply_target_fingerprint and intent.reply_target_fingerprint != state["fingerprint"]:
            return {"status": "review", "reason": "后续指令目标与频道回复链不一致"}
        scope = self._scope(fingerprint, intent)
        if scope is None or int(state["chat_id"]) != scope[0]:
            return {"status": "review", "reason": "后续指令无法确认与托管目标同频道"}
        if state.get("env", self.env) != self.env:
            return {"status": "review", "reason": "托管目标环境不一致"}
        if contract_name(intent.contract) != state.get("contract"):
            return {"status": "review", "reason": "后续指令合约与托管目标不一致"}
        if intent.direction and intent.direction != state.get("direction"):
            return {"status": "review", "reason": "后续指令方向与托管目标不一致"}
        if state.get("status") in {"missed", "cancelled"} or (state.get("status") == "closed" and action != "cancel"):
            return {"status": "ignored", "reason": "托管交易已结束，不再执行后续动作", "state": state}
        if (state.get("status") == "pending" and state.get("state") == "pending_entry"
                and not int(state.get("filled_size") or 0)
                and action in {"reduce", "move_stop", "early_reduce", "partial_and_breakeven", "take_profit_step"}):
            missed = await self._check_missed_entry(state)
            if missed is not None:
                return missed
            if not int(state.get("filled_size") or 0):
                return {"status": "pending", "reason": "入场尚未成交，不执行减仓或止损移动", "state": state}
        pending_reduce_result = "resolved"
        if self._has_pending_reduce(state):
            try:
                pending_reduce_result = await self._reconcile_pending_reduce(state)
            except Exception as exc:
                state["sync_error"] = f"减仓状态暂不可读取: {type(exc).__name__}"
                self._save(state)
                return {"status": "pending", "reason": state["sync_error"], "state": state}
            if pending_reduce_result in {"review", "unknown"}:
                return {"status": pending_reduce_result, "reason": state.get("error") or "减仓状态仍未确认", "state": state}
        reply_id = scope[1]
        if action in {"reduce", "early_reduce", "partial_and_breakeven"} and (
            state.get("last_processed_reply_id") == reply_id
            or self.store.trade_operation(self.env, f"{fingerprint}:reduce:{state['fingerprint']}")
        ):
            return {"status": "ignored", "reason": "该回复的减仓已处理，不重复执行", "state": state}
        if state.get("state") == "pending_reduce":
            if action in {"early_reduce", "partial_and_breakeven", "take_profit_step"}:
                state["tp_level_reached"] = max(int(state.get("tp_level_reached") or 0), intent.tp_level_reached or 1)
                state["profit_level_requested"] = max(int(state.get("profit_level_requested") or 0), min(intent.tp_level_reached or 1, 2))
                self._save(state)
            return {"status": "pending", "reason": "已有减仓委托等待交易所确认", "state": state}
        if action != "cancel" and state.get("status") not in {"open", "pending"}:
            return {"status": "review", "reason": "托管目标当前状态不允许后续操作"}
        progress = action in {"early_reduce", "partial_and_breakeven", "take_profit_step"}
        if progress:
            state["tp_level_reached"] = max(int(state.get("tp_level_reached") or 0), intent.tp_level_reached or 1)
            state["profit_progress_reported"] = True
            self._save(state)
        if progress:
            level = intent.tp_level_reached or 1
            flag = "second_reduce_done" if level >= 2 else "first_reduce_done"
            if state.get(flag) and not state.get("profit_protection_stage"):
                return {"status": "ignored", "reason": "该轮减仓已完成，跳过重复事件", "state": state}
            return await self._run_profit_stages(state, level, reply_id=reply_id)
        if action == "update_params":
            return await self._update_params(state, intent, fingerprint)
        if action == "close_all":
            if state.get("state") == "pending_entry" or state.get("entry_orders"):
                cancelled = await self._cancel_pending_entry(state, fingerprint)
                if cancelled.get("status") != "cancelled" or not int(state.get("filled_size") or 0):
                    return cancelled
            action = "close"
        if action == "cancel":
            if state.get("status") == "closed" and state.get("state") == "entry_cancelled":
                return {"status": "cancelled", "reason": "该入场单此前已取消", "state": state}
            if state.get("status") == "unknown":
                return {"status": "review", "reason": "入场单状态未知，需先人工核对交易所委托"}
            if state.get("status") not in {"open", "pending", "review"}:
                return {"status": "review", "reason": "托管目标当前状态不允许取消入场单"}
            return await self._cancel_pending_entry(state, fingerprint)
        legacy_pending_entry = (
            action == "close"
            and state.get("status") in {"pending", "review"}
            and state.get("state") in {"pending_entry", "review"}
            and bool(state.get("entry_orders") or state.get("entry_order_id"))
        )
        if legacy_pending_entry:
            return await self._cancel_pending_entry(state, fingerprint)
        if state.get("status") not in {"open", "pending"}:
            return self._review(state, "托管目标当前状态不允许后续操作")
        if state.get('entry_orders') and action in {'reduce','close'}:
            if not await self._cancel_range_remainders(state):
                return self._review(state, '区间剩余入场挂单撤销未确认，暂停减仓/平仓')
        if action == "move_stop":
            return await self._move_stop(state, intent, fingerprint)
        if action == "add" and (
            state.get("pending_order_id")
            or state.get("state") in {"pending_entry", "pending_add", "pending_reduce", "range_partial_open"}
        ):
            return {"status": "review", "reason": "目标仓位仍有加仓或减仓委托处理中，确认完成后再加仓"}
        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            return self._review(state, "无法确认实时持仓")
        actual = _num(_position_value(position, "size", default=0), Decimal(0)) or Decimal(0)
        live_size = abs(_integer(actual))
        direction = _direction_from_size(actual)
        managed = int(state.get("filled_size") or 0)
        if direction != state["direction"] and live_size > 0:
            return self._review(state, "实时持仓方向与托管方向不一致")
        if managed and live_size != managed:
            return self._review(state, "实时持仓与托管数量不一致，拒绝继续操作")
        requested_value = _num(intent.size)
        reduce_pct = _num(intent.reduce_pct)
        if action == "close":
            requested = live_size
        elif requested_value is not None and requested_value == requested_value.to_integral_value():
            requested = int(requested_value)
        elif action == "reduce" and reduce_pct is not None and Decimal(0) < reduce_pct <= Decimal(100):
            requested = _integer(Decimal(live_size) * reduce_pct / Decimal(100))
        else:
            requested = 0
        if action in {"reduce", "close"}:
            if requested <= 0 or requested > live_size:
                return self._review(state, "减仓数量超过实时持仓或数量无效")
            if state.get("tp1_order_id") and not state.get("tp1_filled"):
                await self._cancel_if_present(state, "tp1_order_id")
                if state.get("tp1_order_id"):
                    return self._review(state, "TP1 撤单未确认，暂停减仓以避免数量冲突")
                confirmed = await self._live_position(state["contract"], state["direction"])
                confirmed_size = _num(_position_value(confirmed, "size"))
                if confirmed_size != actual:
                    return self._review(state, "撤销 TP1 期间仓位发生变化，暂停市价减仓")
            return await self._submit_reduce(state, requested, live_size,
                f"{fingerprint}:reduce:{state['fingerprint']}", intent, reply_id=reply_id, close=requested == live_size)
        if action == "add":
            if live_size <= 0:
                return {"status": "review", "reason": "没有可确认的实时持仓，不能加仓"}
            return await self._add(state, intent, live_size, fingerprint, position)
        return self._review(state, f"动作 {action} 尚未实现")

    async def _check_missed_entry(self, state: dict) -> dict | None:
        if (state.get("status") != "pending" or state.get("state") != "pending_entry"
                or int(state.get("filled_size") or 0) or int(state.get("entry_filled_size") or 0)
                or state.get("order_type", "limit") != "limit"):
            return None
        tp = _num(state.get("tp1_price"))
        if tp is None or tp <= 0 or not hasattr(self.client, "get_ticker"):
            return None
        quote = await self._client_call("get_ticker", state["contract"])
        mark = _num(_row_value(quote, "mark_price"))
        reached = mark is not None and mark > 0 and (
            (state["direction"] == "long" and mark >= tp)
            or (state["direction"] == "short" and mark <= tp)
        )
        if not reached:
            return None
        return await self._miss_pending_entry(
            state, f"{state['fingerprint']}:missed", "标记价已触及或越过 TP1，入场未成交，撤单放弃"
        )

    async def _miss_pending_entry(self, state: dict, operation_key: str, reason: str) -> dict | None:
        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            return {"status": "review", "reason": "无法确认实时仓位，暂停踏空撤单"}
        size = _num(_position_value(position, "size"))
        if size is None:
            return {"status": "review", "reason": "实时仓位数量无效，暂停踏空撤单"}
        if size != 0:
            await self._reconcile_one(state)
            return None if state.get("status") == "open" else {"status": state["status"], "state": state}
        result = await self._cancel_pending_entry(state, operation_key)
        if result.get("status") != "cancelled":
            return result
        # A fill can race a cancellation. Never label a live position as missed.
        position = await self._live_position(state["contract"], state["direction"])
        size = _num(_position_value(position, "size"))
        if size is None:
            return self._review(state, "撤单后无法确认实际仓位")
        if size != 0 or int(state.get("filled_size") or 0) > 0:
            return None
        state.update(status="missed", state="missed", entry_filled_size=0,
                     pending_order_id=None, missed_reason=reason, missed_at=time.time(), error=None)
        self._save(state)
        return {"status": "missed", "reason": reason, "state": state}

    async def _update_params(self, state: dict, intent: TradeIntent, fingerprint: str) -> dict:
        existing = self.store.trade_operation(self.env, f"{fingerprint}:update-entry:{state['fingerprint']}")
        if existing is not None:
            return {"status": "ignored", "reason": "该回复的入场修改已提交，不重复执行", "state": state}
        entry_change = intent.price is not None or intent.entry_min is not None
        if entry_change:
            if state.get("state") != "pending_entry" or int(state.get("filled_size") or 0):
                return {"status": "review", "reason": "入场参数只允许在未成交时替换"}
            low, high = _num(intent.entry_min), _num(intent.entry_max)
            price = (low + high) / 2 if low is not None and high is not None else _num(intent.price)
            stop = _num(intent.sl, _num(state.get("stop_price")))
            tp = _num(intent.take_profits[0]) if intent.take_profits else _num(intent.tp, _num(state.get("tp1_price")))
            if ((low is None) != (high is None) or (low is not None and (low <= 0 or low > high))
                    or price is None or stop is None or price <= 0 or stop <= 0):
                return {"status": "review", "reason": "替换入场价与止损价无效"}
            if ((state["direction"] == "long" and (stop >= price or (tp is not None and tp <= price)))
                    or (state["direction"] == "short" and (stop <= price or (tp is not None and tp >= price)))):
                return {"status": "review", "reason": "替换价格与交易方向不匹配"}
            cancelled = await self._cancel_pending_entry(state, fingerprint)
            if cancelled.get("status") != "cancelled":
                return cancelled
            if int(state.get("filled_size") or 0):
                return {"status": "review", "reason": "撤单期间已有成交，未重新入场", "state": state}
            replacement = replace(intent, action="open", direction=state["direction"], price=float(price),
                                  order_type="limit", sl=float(stop), tp=float(tp) if tp else None,
                                  take_profits=intent.take_profits or ((intent.tp,) if intent.tp is not None else tuple(state.get("take_profits") or ())),
                                  leverage=int(state.get("leverage") or self._setting("auto_trade_leverage", 100)))
            result, order = await self._operation(
                f"{fingerprint}:update-entry:{state['fingerprint']}", "update_entry", state["contract"],
                {"price": float(price), "size": state["requested_size"]},
                lambda: self._place_entry(state["contract"], _signed(state["direction"], int(state["requested_size"])),
                                          replacement, replacement.leverage, self._position_mode),
            )
            state.update(status="pending" if result == "success" else "unknown" if result == "unknown" else "review",
                         state="pending_entry" if result == "success" else result,
                         entry_order_id=str(_row_value(order, "id", "order_id", default="")),
                         price=float(price), entry_min=float(low) if low is not None else float(price),
                         entry_max=float(high) if high is not None else float(price),
                         stop_price=float(stop), tp1_price=float(tp) if tp else None,
                         take_profits=list(replacement.take_profits), error=None if result == "success" else str(order))
            state.update(entry_orders=[], pending_order_id=None, entry_filled_size=0,
                         position_mode=self._position_mode, margin_mode="cross")
            self._save(state)
            return {"status": state["status"], "state": state}
        if state.get("state") == "pending_entry" and not int(state.get("filled_size") or 0):
            entry = _num(state.get("price"))
            stop = _num(intent.sl, _num(state.get("stop_price")))
            tp = _num(intent.take_profits[0]) if intent.take_profits else _num(intent.tp, _num(state.get("tp1_price")))
            if (entry is None or stop is None or stop <= 0
                    or (state["direction"] == "long" and (stop >= entry or (tp is not None and tp <= entry)))
                    or (state["direction"] == "short" and (stop <= entry or (tp is not None and tp >= entry)))):
                return {"status": "review", "reason": "新的保护参数与入场方向不匹配"}
            state.update(stop_price=float(stop), tp1_price=float(tp) if tp else None)
            if intent.take_profits or intent.tp is not None:
                state["take_profits"] = list(intent.take_profits) or [intent.tp]
            self._save(state)
            return {"status": "success", "reason": "未成交信号的保护参数已更新", "state": state}
        changed = False
        tp = _num(intent.take_profits[0]) if intent.take_profits else _num(intent.tp)
        if tp is not None:
            position = await self._live_position(state["contract"], state["direction"])
            actual = _num(_position_value(position, "size"))
            entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
            if (actual is None or actual == 0 or abs(_integer(actual)) != int(state.get("filled_size") or 0)
                    or _direction_from_size(actual) != state["direction"] or entry is None
                    or (state["direction"] == "long" and tp <= entry)
                    or (state["direction"] == "short" and tp >= entry)):
                return {"status": "review", "reason": "新目标位与实际持仓或方向不匹配"}
        if intent.sl is not None:
            result = await self._move_stop(state, intent, fingerprint)
            if result["status"] != "success":
                return result
            changed = True
        tp = _num(intent.take_profits[0]) if intent.take_profits else _num(intent.tp)
        if tp is not None:
            if not await self._retire_tp1_order(state):
                return {"status": state["status"], "reason": state.get("error"), "state": state}
            state["tp1_price"] = float(tp)
            state["take_profits"] = list(intent.take_profits) or [float(tp)]
            self._save(state)
            changed = True
        return {"status": "success" if changed else "review", "reason": "参数已更新" if changed else "没有明确的新参数", "state": state}

    async def _add(
        self, state: dict, intent: TradeIntent, live_size: int,
        operation_fingerprint: str, position: Any,
    ) -> dict:
        size_value = _num(intent.size)
        if size_value is not None:
            if size_value <= 0 or size_value != size_value.to_integral_value():
                return {"status": "review", "reason": "加仓张数必须是正整数"}
            size = int(size_value)
        elif intent.position_pct is not None:
            pct = _num(intent.position_pct)
            pct_max = _num(intent.position_pct_max)
            maximum_pct = Decimal(str(self._setting("auto_trade_max_position_pct", 10)))
            if pct is None or pct <= 0 or pct > maximum_pct or (pct_max is not None and pct_max > maximum_pct):
                return {"status": "review", "reason": f"加仓仓位比例必须在 0 至 {maximum_pct:g}% 本地上限内"}
            # For a follow-up add, "加仓5%" means 5% of the currently
            # confirmed position. Open-entry position_pct means margin allocation.
            size = _integer(Decimal(live_size) * pct / Decimal(100))
            if size <= 0:
                size = 1
        else:
            return {"status": "review", "reason": "加仓需明确正整数张数或当前仓位比例"}
        try:
            ticker = await self._client_call("get_ticker", state["contract"])
            price = _num(_row_value(ticker, "last", "mark_price"))
        except Exception:
            price = None
        if price is None or price <= 0:
            return {"status": "review", "reason": "无法读取加仓参考价，拒绝加仓"}
        reason = await self._risk_reason(state, size, price)
        if reason:
            return {"status": "review", "reason": reason}
        key = f"{operation_fingerprint}:add:{state['fingerprint']}:{size}"
        order_result, order = await self._operation(
            key, "add", state["contract"], {"size": size, "target": state["fingerprint"]},
            lambda: self._client_call("place_order", state["contract"], _signed(state["direction"], size),
                                      price="0", tif="ioc", reduce_only=False, text="t-managed-add",
                                      pos_margin_mode="cross"),
        )
        if order_result != "success":
            if order_result in {"unknown", "submitting", "duplicate"}:
                state.update(status="unknown", state="unknown",
                             error="加仓提交结果未知，请核对交易所委托和持仓，禁止重复加仓")
                self._save(state)
                return {"status": "unknown", "reason": state["error"]}
            return {"status": "review", "reason": str(order)}
        order_id = _row_value(order, "id", "order_id")
        state["state"] = "pending_add"
        state["status"] = "pending"
        state["pending_order_id"] = str(order_id) if order_id else None
        state["requested_size"] = size
        state["previous_size"] = live_size
        state["add_reference_price"] = float(price)
        self._save(state)
        return {"status": "pending", "state": state}


    @staticmethod
    def _position_margin_is_cross(position: Any) -> bool | None:
        margin_mode = _row_value(position, "pos_margin_mode", "margin_mode")
        if margin_mode is not None:
            mode = str(margin_mode).strip().lower()
            if mode in {"cross", "full", "全仓"}:
                return True
            if mode in {"isolated", "isolated_margin", "逐仓"}:
                return False
            return None
        if _row_value(position, "position_mode") == "dual_plus":
            return None
        leverage = _num(_row_value(position, "leverage"))
        if leverage is not None:
            return leverage == 0
        return None

    @staticmethod
    def _dual_position_direction(position: Any) -> str | None:
        mode = str(_row_value(position, "mode", "position_mode", default="")).lower()
        if mode in {"dual_long", "long", "buy"}:
            return "long"
        if mode in {"dual_short", "short", "sell"}:
            return "short"
        return None

    def _signed_position(self, position: dict, direction: str) -> dict:
        size = _num(_row_value(position, "size"))
        if size is None:
            raise TradingError("交易所返回的仓位数量无效")
        result = dict(position)
        quantity = abs(size)
        result["size"] = str(quantity if direction == "long" else -quantity)
        result["direction"] = direction
        result["position_mode"] = "dual_plus" if (
            position.get("position_mode") == "dual_plus" or self._position_mode == "dual_plus"
        ) else "dual"
        result["margin_mode"] = "cross"
        return result

    async def _live_position(self, contract: str, direction: str | None = None) -> Any:
        getter = getattr(self.client, "get_position", None)
        if getter is not None:
            position = await getter(contract)
        else:
            positions = await self._client_call("get_positions")
            if isinstance(positions, list):
                position = next((p for p in positions if _row_value(p, "contract") == contract), None)
            else:
                position = positions
        if isinstance(position, list):
            if direction not in {"long", "short"}:
                raise TradingError("双向持仓查询必须指定目标仓位方向")
            expected_mode = "dual_long" if direction == "long" else "dual_short"
            split = self._position_mode == "dual_plus" or any(
                _row_value(row, "position_mode") == "dual_plus" for row in position
            )
            side_positions = [
                row for row in position if self._dual_position_direction(row) == direction
                and not (split and _row_value(row, "pos_margin_mode") == "isolated")
            ]
            cross_positions = [row for row in side_positions
                               if self._position_margin_is_cross(row) is True]
            active_positions = [row for row in side_positions
                                if (_num(_row_value(row, "size"), Decimal(0)) or Decimal(0)) != 0]
            if len(cross_positions) > 1 or len(active_positions) > 1:
                raise TradingError(f"{contract} {direction} 向存在多个仓位腿，无法安全区分全仓仓位")
            if active_positions and (len(active_positions) != 1
                                     or self._position_margin_is_cross(active_positions[0]) is not True):
                raise TradingError(f"{contract} {direction} 向存在逐仓或模式不明的仓位，无法安全操作全仓仓位")
            if len(cross_positions) == 1:
                return self._signed_position(cross_positions[0], direction)
            if active_positions:
                raise TradingError(f"{contract} {direction} 向仓位不是全仓，托管执行已暂停")
            return {"contract": contract, "size": "0", "mode": expected_mode,
                    "leverage": "0", "position_mode": "dual_plus" if split else "dual", "direction": direction,
                    "margin_mode": "cross"}
        if isinstance(position, dict):
            position_direction = self._dual_position_direction(position)
            if position_direction is not None:
                if direction is not None and direction != position_direction:
                    return {"contract": contract, "size": "0", "mode": "dual_long" if direction == "long" else "dual_short",
                            "leverage": "0", "position_mode": "dual", "direction": direction,
                            "margin_mode": "cross"}
                if self._position_margin_is_cross(position) is not True:
                    raise TradingError(f"{contract} {position_direction} 向仓位不是全仓，托管执行已暂停")
                return self._signed_position(position, position_direction)
        return position

    async def refresh_reply_target(self, fingerprint: str) -> dict:
        """Refresh exchange truth for a resolved reply before classifying it."""
        async with self._lock:
            state = next((row for row in self.store.managed_trades(self.env)
                          if row.get("fingerprint") == fingerprint), None)
            if state is None:
                return {"available": False, "state": None, "position": None}
            position = await self._live_position(state["contract"], state["direction"])
            if not isinstance(position, dict) or "size" not in position or position.get("error"):
                return {"available": False, "state": state, "position": position}
            actual = _num(position.get("size"))
            if actual is None:
                return {"available": False, "state": state, "position": position}
            if actual == 0:
                return {"available": True, "state": state, "position": position}
            if state.get("status") in {"closed", "cancelled", "error", "missed", "unknown"}:
                return {"available": True, "state": state, "position": position}

            if _direction_from_size(actual) != state.get("direction"):
                state.update(status="review", state="review", error="实时持仓方向与回复目标不一致")
                self._save(state)
                return {"available": True, "state": state, "position": position}

            stale_entry = not int(state.get("filled_size") or 0) and not self._has_pending_reduce(state)
            if stale_entry:
                other = [row for row in self.store.managed_trades(self.env)
                         if row.get("fingerprint") != fingerprint and row.get("contract") == state["contract"]
                         and row.get("status") not in {"closed", "cancelled", "error", "missed"}]
                if other:
                    return {"available": True, "state": state, "position": position}
                # Real exchange size is authoritative for a known entry. Any
                # remaining entry order must be terminal before resuming it.
                order_ids = [leg.get("order_id") for leg in state.get("entry_orders") or []]
                order_ids.append(state.get("entry_order_id"))
                for order_id in dict.fromkeys(str(value) for value in order_ids if value):
                    order = await self._client_call("get_order", order_id, _contract=state["contract"])
                    order_status = str(_row_value(order, "status", default="")).lower()
                    terminal = {"finished", "closed", "cancelled", "canceled", "expired", "failed"}
                    if order_status not in terminal:
                        result, _ = await self._operation(
                            f"{fingerprint}:reply-cancel-entry:{order_id}", "cancel_order", state["contract"],
                            {"order_id": order_id},
                            lambda: self._client_call("cancel_order", order_id, _contract=state["contract"]),
                        )
                        confirmed = await self._client_call("get_order", order_id, _contract=state["contract"])
                        if result != "success" or str(_row_value(confirmed, "status", default="")).lower() not in terminal:
                            return {"available": True, "state": state, "position": position}
                position = await self._live_position(state["contract"], state["direction"])
                if not isinstance(position, dict) or "size" not in position:
                    return {"available": False, "state": state, "position": position}
                actual = _num(position.get("size"))
                if actual is None or actual == 0:
                    return {"available": actual is not None, "state": state, "position": position}
                if _direction_from_size(actual) != state.get("direction"):
                    return {"available": True, "state": state, "position": position}

            actual_size = abs(_integer(actual))
            entry = _num(_row_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
            if actual_size <= 0 or entry is None or entry <= 0:
                state.update(status="review", state="review", error="实时持仓缺少有效数量或开仓均价")
                self._save(state)
                return {"available": True, "state": state, "position": position}
            if stale_entry:
                state.update(status="open", state="open", filled_size=actual_size,
                             entry_filled_size=actual_size, initial_position_size=actual_size,
                             entry_price=float(entry), pending_order_id=None, entry_orders=[],
                             error=None, sync_error=None)
                self._save(state)
            elif state.get("status") == "open":
                if actual_size != int(state.get("filled_size") or 0):
                    return {"available": True, "state": state, "position": position}
                state.update(entry_price=float(entry))
                self._save(state)
            if state.get("status") == "open" and not await self._ensure_stop_protection(state, actual_size):
                return {"available": True, "state": state, "position": position}
            state = next((row for row in self.store.managed_trades(self.env)
                          if row.get("fingerprint") == fingerprint), state)
            return {"available": True, "state": state, "position": position}

    async def cancel_deleted_message(self, chat_id: int, message_id: int) -> dict | None:
        """Cancel an unfilled entry when its source post is deleted or redacted."""
        async with self._lock:
            state = self.store.managed_trade_for_message(self.env, chat_id, message_id)
            if state is None or state.get("status") in {"closed", "cancelled", "error", "missed"}:
                return None
            if state.get("state") not in {"pending_entry", "range_partial_open"}:
                return None
            if int(state.get("filled_size") or 0) or int(state.get("entry_filled_size") or 0):
                return None
            state.update(cancel_on_delete=True, deleted_message_id=int(message_id))
            self._save(state)
            return await self._cancel_deleted_entry(state)

    async def _cancel_deleted_entry(self, state: dict) -> dict:
        try:
            position = await self._live_position(state["contract"], state["direction"])
            if not isinstance(position, dict) or "size" not in position:
                state["sync_error"] = "撤回信号后无法确认交易所持仓，稍后重试撤单"
                self._save(state)
                return {"status": "pending", "reason": state["sync_error"]}
            size = _num(position.get("size"))
            if size is None:
                state["sync_error"] = "撤回信号后交易所持仓数量无效，稍后重试撤单"
                self._save(state)
                return {"status": "pending", "reason": state["sync_error"]}
            if size != 0:
                await self._reconcile_one(state)
                state = next((row for row in self.store.managed_trades(self.env)
                              if row.get("fingerprint") == state["fingerprint"]), state)
                state.pop("cancel_on_delete", None)
                state["source_deleted"] = True
                self._save(state)
                return {"status": state["status"], "reason": "信号撤回时已有成交，持仓保留并继续保护"}
            if state.get("entry_order_id") or state.get("entry_orders") or state.get("pending_order_id"):
                result = await self._cancel_pending_entry(state, f"{state['fingerprint']}:source-deleted")
                if result.get("status") != "cancelled":
                    state["sync_error"] = result.get("reason") or "撤回信号的入场委托尚未确认取消"
                    state["cancel_on_delete"] = True
                    self._save(state)
                    return {"status": "pending", "reason": state["sync_error"]}
                state = next((row for row in self.store.managed_trades(self.env)
                              if row.get("fingerprint") == state["fingerprint"]), state)
                if int(state.get("filled_size") or 0) or state.get("status") == "open":
                    state.pop("cancel_on_delete", None)
                    state["source_deleted"] = True
                    self._save(state)
                    return {"status": "open", "reason": "撤单期间出现成交，持仓保留并继续保护"}
            state.update(status="cancelled", state="source_deleted_cancelled", error=None,
                         cancel_on_delete=False, source_deleted=True, cancelled_reason="Telegram 信号已撤回")
            state.pop("sync_error", None)
            self._save(state)
            return {"status": "cancelled", "reason": "未成交信号已撤回，入场委托已取消"}
        except Exception as exc:
            state["sync_error"] = f"撤回信号的取消暂未确认: {type(exc).__name__}"
            state["cancel_on_delete"] = True
            self._save(state)
            return {"status": "pending", "reason": state["sync_error"]}

    async def _cancel_protection(self, state: dict, kind: str, order_id: str) -> None:
        key = f"{state['fingerprint']}:cancel:{kind}:{order_id}"
        method = "cancel_price_order"
        result, response = await self._operation(
            key, "cancel_price", state["contract"], {"order_id": order_id},
            lambda: self._client_call(method, order_id, _contract=state["contract"]),
        )
        if result == "success":
            state[f"{kind}_order_id"] = None
            self._save(state)

    async def _move_stop(self, state: dict, intent: TradeIntent, operation_fingerprint: str) -> dict:
        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            return self._review(state, "无法确认实时持仓")
        actual = _num(_position_value(position, "size", default=0), Decimal(0)) or Decimal(0)
        size = abs(_integer(actual))
        if size <= 0 or _direction_from_size(actual) != state.get("direction"):
            return self._review(state, "实时仓位方向无效或与托管方向不一致")
        if int(state.get("filled_size") or 0) != size:
            return self._review(state, "实时仓位数量与托管数量不一致")
        entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
        if size <= 0 or entry is None:
            return self._review(state, "没有有效实时持仓或入场均价")
        target = _num(intent.sl) if intent.sl is not None else (entry if intent.move_sl_to_entry or intent.move_sl_to == "BREAKEVEN" else None)
        if intent.move_sl_to == "TP1" and intent.sl is None:
            target = _num(state.get("tp1_price"))
        if target is None:
            return self._review(state, "缺少止损目标价")
        current_stop = _num(state.get("stop_price"))
        if current_stop is not None and ((state["direction"] == "long" and target < current_stop)
                                         or (state["direction"] == "short" and target > current_stop)):
            return {"status": "ignored", "reason": "已有止损更紧，不回退保护", "state": state}
        if state.get("stop_order_id") and hasattr(self.client, "amend_price_order"):
            key = f"{operation_fingerprint}:move_stop:{state['fingerprint']}:{target}"
            result, response = await self._operation(
                key, "move_stop", state["contract"], {"trigger_price": float(target)},
                lambda: self._client_call("amend_price_order", state["stop_order_id"], float(target), _contract=state["contract"]),
            )
            if result != "success":
                return self._review(state, f"移动止损失败: {response}")
            state["stop_price"] = float(target)
            self._save(state)
        else:
            if not await self._replace_stop_order(state, size, target, f"{operation_fingerprint}:move-stop:{state['fingerprint']}:{target}"):
                return self._review(state, "移动止损失败；旧保护保持未撤销")
        if intent.move_sl_to_entry or intent.move_sl_to == "BREAKEVEN":
            state["breakeven_done"] = True
            self._save(state)
        return {"status": "success", "state": state}

    # ------------------------------------------------------------- reconcile
    async def check_open_stops(self) -> None:
        async with self._lock:
            for state in self.store.managed_trades(self.env):
                if state.get("status") != "open":
                    continue
                try:
                    position = await self._live_position(state["contract"], state["direction"])
                    actual = _num(_position_value(position, "size"))
                    if actual == 0:
                        continue
                    if (actual is None or actual != actual.to_integral_value()
                            or _direction_from_size(actual) != state["direction"]):
                        raise TradingError("无法确认托管仓位方向或张数")
                    await self._ensure_stop_protection(state, abs(int(actual)))
                except Exception as exc:
                    state["sync_error"] = f"启动止损巡检失败，将继续核对: {type(exc).__name__}"
                    self._save(state)

    async def reconcile(self) -> list[dict]:
        async with self._lock:
            return await self._reconcile()

    async def _reconcile(self) -> list[dict]:
        rows = self.store.managed_trades(self.env)
        active: list[dict] = []
        for state in rows:
            if state.get("status") in {"closed", "cancelled", "error", "missed"}:
                continue
            if state.get("cancel_on_delete"):
                await self._cancel_deleted_entry(state)
                if state.get("status") != "cancelled":
                    active.append(state)
                continue
            if state.get("profit_protection_stage") and not self._has_pending_reduce(state):
                try:
                    position = await self._live_position(state["contract"], state["direction"])
                    await self._sync_profit_protection(state, position)
                except Exception as exc:
                    state["sync_error"] = f"阶段止损同步失败，将继续核对: {type(exc).__name__}"
                    self._save(state)
                active.append(state)
                continue
            if self._has_pending_reduce(state):
                try:
                    result = await self._reconcile_pending_reduce(state)
                except Exception as exc:
                    if getattr(exc, "retryable", False):
                        state["sync_error"] = f"减仓状态暂不可读取，将在下次同步重试: {type(exc).__name__}"
                    else:
                        state.update(status="review", state="review",
                                     error=f"减仓 reconcile: {type(exc).__name__}: {exc}")
                    self._save(state)
                    active.append(state)
                    continue
                if result != "resolved":
                    active.append(state)
                    continue
                if state.get("status") == "closed":
                    continue
                state.pop("sync_error", None)
                state["last_synced_at"] = time.time()
                self._save(state)
                active.append(state)
                continue
            if state.get("status") in {"review", "unknown"} and not self._has_pending_reduce(state):
                if state.get("protection_retryable") and state.get("status") != "unknown":
                    try:
                        position = await self._live_position(state["contract"], state["direction"])
                        actual = _num(_position_value(position, "size"))
                        if (actual is not None and actual != 0
                                and _direction_from_size(actual) == state.get("direction")
                                and abs(_integer(actual)) == int(state.get("filled_size") or 0)
                                and await self._ensure_stop_protection(state, abs(_integer(actual)))):
                            resume = state.pop("protection_resume_state", "open")
                            state.update(status="pending" if resume in {"pending_entry", "pending_add"} else "open",
                                         state=resume, error=None, protection_retryable=False)
                            self._save(state)
                    except Exception:
                        pass
                # Observe unresolved exposure without replaying any mutation.
                try:
                    state["observed_position"] = await self._live_position(state["contract"], state["direction"])
                    state["last_observed_at"] = time.time()
                    self._save(state)
                except Exception:
                    pass
                active.append(state)
                continue
            try:
                result = await self._check_missed_entry(state)
                if result is not None:
                    if state.get("status") not in {"closed", "missed"}:
                        active.append(state)
                    continue
                await self._reconcile_one(state)
                state.pop("sync_error", None)
                state["last_synced_at"] = time.time()
                self._save(state)
            except Exception as exc:  # never reconcile the next target away
                if getattr(exc, "retryable", False):
                    state["sync_error"] = f"交易所读取暂时失败，将在下次同步重试: {type(exc).__name__}"
                    self._save(state)
                    active.append(state)
                    continue
                state["status"] = "review"
                state["state"] = "review"
                state["error"] = f"reconcile: {type(exc).__name__}: {exc}"
                self._save(state)
            if state.get("status") not in {"closed", "error", "missed"}:
                active.append(state)
        return active

    async def _reconcile_range_entries(self, state: dict) -> None:
        legs = state.get('entry_orders') or []
        if not legs:
            return
        total_filled = 0
        remaining: list[dict] = []
        for leg in legs:
            order_id = leg.get('order_id')
            if not order_id:
                remaining.append(leg)
                continue
            order = await self._client_call('get_order', str(order_id), _contract=state['contract'])
            order_size = abs(_integer(_num(_row_value(order, 'size', default=leg.get('size', 0)), Decimal(0)) or Decimal(0)))
            left_value = _num(_row_value(order, 'left', 'remaining', default=order_size))
            left = abs(_integer(left_value if left_value is not None else Decimal(order_size)))
            filled = max(0, order_size-left)
            leg['filled_size'] = filled
            leg['left_size'] = left
            leg['status'] = str(_row_value(order, 'status', default='unknown')).lower()
            leg['fill_price'] = _row_value(order, 'fill_price')
            total_filled += filled
            if left and leg['status'] not in {'finished','cancelled','canceled','expired','failed'}:
                remaining.append(leg)
        state['entry_orders'] = legs
        position = await self._live_position(state['contract'], state['direction'])
        if position is None:
            self._review(state, '无法确认区间入场对应的实时持仓')
            return
        signed_size = _num(_position_value(position, 'size'))
        if signed_size is None or (signed_size != 0 and _direction_from_size(signed_size) != state['direction']):
            self._review(state, '区间入场持仓数量或方向无效')
            return
        actual = abs(_integer(signed_size))
        if actual != total_filled:
            state['status']='review'; state['state']='review'
            state['error']=f'区间订单成交汇总与账户持仓不一致: orders={total_filled}, position={actual}'
            self._save(state)
            return
        if remaining:
            state['filled_size']=actual
            state['status']='pending' if actual == 0 else 'open'
            state['state']='pending_entry' if actual == 0 else 'range_partial_open'
            if actual:
                state['entry_filled_size'] = actual
                state['entry_price'] = _row_value(position, 'entry_price', 'entry_price_avg', 'average_entry_price')
                await self._ensure_stop_protection(state, actual)
            self._save(state)
            return
        state['filled_size']=actual
        state['entry_filled_size']=actual
        state['status']='open' if actual else 'closed'
        state['state']='open' if actual else 'range_unfilled'
        state['pending_order_id']=None
        state['error']=None if actual else '所有区间挂单已结束且未成交'
        if actual:
            entry = _num(_position_value(position, 'entry_price','entry_price_avg','average_entry_price'))
            if entry is None:
                self._review(state,'区间挂单已成交但无法读取实际均价')
                return
            state['entry_price']=float(entry)
            state['entry_order_id']=','.join(str(leg.get('order_id')) for leg in legs if leg.get('order_id'))
            self._save(state)
            await self._protect_actual(state)
        else:
            self._save(state)

    async def _cancel_range_remainders(self, state: dict) -> bool:
        ok = True
        for leg in state.get('entry_orders') or []:
            order_id = leg.get('order_id')
            terminal = str(leg.get('status', '')).lower() in {'finished', 'closed', 'cancelled', 'canceled', 'expired', 'failed'}
            if not order_id or int(leg.get('left_size') or 0) <= 0 or terminal:
                continue
            key=f"{state['fingerprint']}:cancel-entry-leg:{order_id}"
            result,response=await self._operation(key,'cancel_order',state['contract'],{'order_id':str(order_id)},
                lambda oid=str(order_id):self._client_call('cancel_order',oid,_contract=state['contract']))
            if result!='success':
                leg['cancel_status']=result; leg['cancel_error']=str(response); ok=False
            else:
                confirmed = await self._client_call('get_order', str(order_id), _contract=state['contract'])
                status = str(_row_value(confirmed, 'status', default='')).lower()
                left = _num(_row_value(confirmed, 'left', 'remaining'))
                if left is None or (left > 0 and status not in {'finished','closed','cancelled','canceled','expired','failed'}):
                    leg['cancel_status'] = 'unknown'
                    ok = False
                else:
                    leg['left_size'] = abs(_integer(left))
                    leg['status'] = status
                    leg['cancel_status'] = 'success'
        state['entry_orders'] = state.get('entry_orders') or []
        self._save(state)
        return ok

    async def _reconcile_one(self, state: dict) -> None:
        if self._has_pending_reduce(state):
            await self._reconcile_pending_reduce(state)
            return
        phase = state.get('state')
        if state.get('entry_orders') and phase in {'pending_entry','range_partial_open'}:
            await self._reconcile_range_entries(state)
            return
        if phase in {"pending_entry", "pending_add"}:
            order_id = state.get("pending_order_id") or state.get("entry_order_id")
            if not order_id:
                return
            order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
            requested = int(state.get("requested_size") or 0)
            order_size = abs(_integer(_num(_row_value(order, "size", default=requested), Decimal(requested)) or Decimal(requested)))
            left_value = _num(_row_value(order, "left", "remaining", default=order_size))
            left = abs(_integer(left_value if left_value is not None else Decimal(order_size)))
            order_status = str(_row_value(order, "status", default="")).lower()
            if phase == "pending_entry":
                state["entry_order_status"] = order_status
                state["entry_finish_as"] = _row_value(order, "finish_as")
            filled = max(0, order_size - left)
            if filled <= 0:
                terminal = order_status in {"finished", "closed", "cancelled", "canceled", "expired", "failed"}
                if terminal and phase in {"pending_entry", "pending_add"}:
                    observed = await self._live_position(state["contract"], state["direction"])
                    observed_size = _num(_position_value(observed, "size"))
                    expected_size = 0 if phase == "pending_entry" else _signed(state["direction"], int(state.get("filled_size") or 0))
                    if observed_size is None or observed_size != expected_size:
                        self._review(state, "未成交委托已结束，但实时仓位尚未能核对")
                        return
                    state["pending_order_id"] = None
                    state["status"] = "closed" if phase == "pending_entry" and not state.get("filled_size") else "open"
                    state["state"] = "entry_cancelled" if phase == "pending_entry" else "add_cancelled"
                    if phase == "pending_entry":
                        state["entry_filled_size"] = 0
                    state["error"] = "限价订单终止且未成交"
                    self._save(state)
                return
            pos = await self._live_position(state["contract"], state["direction"])
            if pos is None:
                return
            actual = _num(_position_value(pos, "size", default=0), Decimal(0)) or Decimal(0)
            actual_size = abs(_integer(actual))
            expected_live = filled if phase == "pending_entry" else int(state.get("previous_size") or state.get("filled_size") or 0) + filled
            if actual_size != expected_live:
                state["status"] = "review"
                state["state"] = "review"
                state["error"] = f"订单确认成交数量与实时仓位不符: expected={expected_live}, actual={actual_size}"
                self._save(state)
                return
            if actual_size <= 0 or _direction_from_size(actual) != state["direction"]:
                self._review(state, "已成交仓位方向与托管方向不一致")
                return
            entry = _num(_position_value(pos, "entry_price", "entry_price_avg", "average_entry_price"))
            if entry is None or entry <= 0:
                self._review(state, "已成交但无法确认实际持仓均价")
                return
            # Protect confirmed exposure before waiting on remainder cancellation.
            state.update(filled_size=actual_size, entry_price=float(entry))
            if phase == "pending_entry":
                state["entry_filled_size"] = actual_size
            self._save(state)
            if not await self._ensure_stop_protection(state, actual_size):
                return
            # Entry/add limits must be cancelled before treating the live
            # exposure as settled; no order submission is equivalent to a fill.
            if left > 0 and order_status in {"open", "new", "put", "pending"}:
                cancel_status, cancel_result = await self._operation(
                    f"{state['fingerprint']}:cancel-remainder:{order_id}", "cancel_order", state["contract"], {"order_id": str(order_id)},
                    lambda: self._client_call("cancel_order", str(order_id), _contract=state["contract"]),
                )
                if cancel_status != "success":
                    state["status"] = "unknown" if cancel_status in {"unknown", "submitting"} else "review"
                    state["state"] = state["status"]
                    state["error"] = f"撤销未成交余量未确认: {cancel_result}"
                    self._save(state)
                    return
            if actual_size <= 0 or _direction_from_size(actual) != state["direction"]:
                return
            entry = _num(_position_value(pos, "entry_price", "entry_price_avg", "average_entry_price"))
            if entry is None or entry <= 0:
                state["status"] = "review"
                state["state"] = "review"
                state["error"] = "已成交但无法确认实际持仓均价"
                self._save(state)
                return
            state["entry_price"] = float(entry)
            state["pending_order_id"] = None
            if phase == "pending_add":
                state["filled_size"] = actual_size
                state["status"] = "open"
                state["state"] = "open"
                self._save(state)
                stop = _num(state.get("stop_price"))
                if stop is not None and not await self._replace_stop_order(state, actual_size, stop, f"{state['fingerprint']}:add-fill:{order_id}"):
                    state["status"] = "review"
                    state["state"] = "review"
                    state["error"] = "加仓后止损保护未能同步实际仓位"
                    self._save(state)
                    return
                return
            state["filled_size"] = actual_size
            state["entry_filled_size"] = actual_size
            state["status"] = "open"
            state["state"] = "open"
            self._save(state)
            await self._protect_actual(state)
            return

        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            return
        actual = _num(_position_value(position, "size", default=0), Decimal(0)) or Decimal(0)
        live_size = abs(_integer(actual))
        stop_trigger_filled = False
        if state.get("stop_order_id"):
            try:
                stop_order = await self._client_call("get_price_order", str(state["stop_order_id"]), _contract=state["contract"])
            except TradingError as exc:
                if exc.label not in {"ORDER_NOT_FOUND", "-2013"}:
                    raise
                stop_order = {"status": "cancelled", "finish_as": "cancelled"}
            finish = str(_row_value(stop_order, "finish_as", default="")).lower()
            stop_status = str(_row_value(stop_order, "status", default="")).lower()
            if finish in {"expired", "cancelled", "canceled", "failed"} or stop_status in {"cancelled", "canceled", "expired"}:
                state["stop_order_id"] = None
                self._save(state)
            if finish == "succeeded":
                stop_trade_id = _row_value(stop_order, "trade_id")
                if stop_trade_id:
                    stop_trade = await self._client_call("get_order", str(stop_trade_id), _contract=state["contract"])
                    stop_size = abs(_integer(_num(_row_value(stop_trade, "size", default=0), Decimal(0)) or Decimal(0)))
                    stop_left_value = _num(_row_value(stop_trade, "left", "remaining", default=stop_size))
                    stop_left = abs(_integer(stop_left_value if stop_left_value is not None else Decimal(stop_size)))
                    stop_finished = str(_row_value(stop_trade, "status", default="")).lower() in {"finished", "closed"}
                    stop_trigger_filled = stop_size > 0 and stop_left == 0 and stop_finished
        if live_size == 0 and state.get("filled_size"):
            if not stop_trigger_filled:
                self._review(state, "实时持仓消失，但没有对应的已成交托管平仓记录")
                return
            await self._cancel_if_present(state, "tp1_order_id")
            if state.get("tp1_order_id"):
                self._review(state, "止损已成交，但 TP1 委托撤销未确认")
                return
            state["filled_size"] = 0
            state["status"] = "closed"
            state["state"] = "stop_filled_closed"
            self._save(state)
            return
        if live_size and _direction_from_size(actual) != state.get("direction"):
            self._review(state, "实时持仓方向与托管方向不一致")
            return
        if live_size and not await self._ensure_stop_protection(state, live_size):
            return
        if not await self._retire_tp1_order(state):
            return
        if self._has_pending_reduce(state) or state.get("status") != "open":
            return
        position = await self._live_position(state["contract"], state["direction"])
        actual = _num(_position_value(position, "size"))
        if actual is None or abs(_integer(actual)) != int(state.get("filled_size") or 0):
            self._review(state, "实时持仓数量发生未经托管操作确认的变化")
            return
        level = int(state.get("profit_level_requested") or 0)
        if hasattr(self.client, "get_ticker"):
            ticker = await self._client_call("get_ticker", state["contract"])
            price = _num(_row_value(ticker, "last", "mark_price", "price"))
            targets = state.get("take_profits") or []
            for index, target in enumerate((state.get("tp1_price"), targets[1] if len(targets) > 1 else None), 1):
                target = _num(target)
                if price is not None and target is not None and (
                    (state["direction"] == "long" and price >= target)
                    or (state["direction"] == "short" and price <= target)
                ):
                    level = max(level, index)
        if level:
            await self._run_profit_stages(state, level)


    async def _ensure_stop_protection(self, state: dict, size: int) -> bool:
        def matches_leg(order: Any) -> bool:
            initial = _row_value(order, "initial", default={}) or {}
            margin_mode = _row_value(order, "pos_margin_mode")
            if margin_mode != "cross" and (margin_mode is not None or state.get("position_mode") == "dual_plus"):
                return False
            if state.get("position_mode") not in _DUAL_MODES:
                return True
            expected_auto_size = "close_long" if state["direction"] == "long" else "close_short"
            return _row_value(initial, "auto_size") == expected_auto_size

        def valid_stop(order: Any) -> bool:
            initial = _row_value(order, "initial", default={}) or {}
            flags = (_row_value(order, "reduce_only", "reduceOnly"), _row_value(order, "close", "closePosition"),
                     _row_value(initial, "reduce_only"), _row_value(initial, "close"))
            protected = any(value is True or str(value).lower() == "true" for value in flags)
            finish = str(_row_value(order, "finish_as", default="")).lower()
            status = str(_row_value(order, "status", default="")).lower()
            trigger = _row_value(order, "trigger", default={}) or {}
            return (protected and finish in {"", "open"} and status in {"open", "new", "put", "pending"}
                    and matches_leg(order)
                    and _num(_row_value(trigger, "price")) == _num(state.get("stop_price")))

        stop_id = state.get("stop_order_id")
        if stop_id:
            try:
                stop = await self._client_call("get_price_order", str(stop_id), _contract=state["contract"])
            except TradingError as exc:
                if exc.label not in {"ORDER_NOT_FOUND", "-2013"}:
                    raise
                stop = {"status": "cancelled", "finish_as": "cancelled"}
            if valid_stop(stop):
                return True
            finish = str(_row_value(stop, "finish_as", default="")).lower()
            stop_status = str(_row_value(stop, "status", default="")).lower()
            if finish == "succeeded":
                return False  # A triggered stop may have a closing order still in flight.
            if (finish in {"expired", "cancelled", "canceled", "failed"}
                    or stop_status in {"cancelled", "canceled", "expired"} or not matches_leg(stop)):
                # Do not try to cancel a finished stop or a different leg's protection.
                state["stop_order_id"] = None
                stop_id = None
                self._save(state)
        operations = self.store.trade_operations_for(self.env, state["fingerprint"], "protect_sl")
        for operation in operations:
            if operation["status"] in {"unknown", "submitting"}:
                state.update(status="unknown", state="protection_error", protection_retryable=False,
                             error="止损提交结果不明确，禁止重复补挂，请核对交易所")
                self._save(state)
                return False
        if not stop_id:
            for operation in operations:
                response = operation.get("response") or {}
                recovered_id = _row_value(response, "id", "order_id")
                if operation["status"] != "success" or not recovered_id:
                    continue
                try:
                    order = await self._client_call("get_price_order", str(recovered_id), _contract=state["contract"])
                except TradingError as exc:
                    if exc.label not in {"ORDER_NOT_FOUND", "-2013"}:
                        raise
                    continue
                if valid_stop(order):
                    state["stop_order_id"] = str(recovered_id)
                    self._save(state)
                    return True
                if str(_row_value(order, "finish_as", default="")).lower() == "succeeded":
                    return False
        price = _num(state.get("stop_price"))
        if price is None or price <= 0:
            self._review(state, "实际持仓缺少有效止损价")
            return False
        sequence = int(state.get("stop_repair_sequence") or 0) + 1
        state["stop_repair_sequence"] = sequence
        self._save(state)
        key = f"{state['fingerprint']}:repair-stop:{sequence}"
        if not await self._replace_stop_order(state, size, price, key):
            operation = self.store.trade_operation(self.env, key + ":new") or {}
            unknown = (operation.get("status") in {"unknown", "submitting"}
                       or bool(state.get("replacement_stop_order_id"))
                       or (operation.get("status") == "success" and not _row_value(operation.get("response"), "id", "order_id")))
            if state.get("state") != "protection_error":
                state["protection_resume_state"] = state.get("state", "open")
            state.update(status="unknown" if unknown else "review", state="protection_error",
                         protection_retryable=not unknown)
            self._save(state)
            return False
        state["protection_retryable"] = False
        return True

    async def _replace_stop_order(self, state: dict, size: int, price: Decimal, operation_key: str) -> bool:
        rule = 2 if state["direction"] == "long" else 1
        auto_size = None
        if state.get("position_mode") in _DUAL_MODES:
            auto_size = "close_long" if state["direction"] == "long" else "close_short"
        result, response = await self._operation(
            f"{operation_key}:new", "protect_sl", state["contract"],
            {"size": size, "price": float(price), "auto_size": auto_size},
            lambda: self._price_order(
                state["contract"], 0 if auto_size else -_signed(state["direction"], size),
                price, rule, close=True, auto_size=auto_size,
            ),
        )
        if result != "success":
            state["error"] = f"replacement stop {result}: {response}"
            self._save(state)
            return False
        new_id = _row_value(response, "id", "order_id")
        if not new_id:
            state["error"] = "replacement stop response missing order id"
            self._save(state)
            return False
        old_id = state.get("stop_order_id")
        state["replacement_stop_order_id"] = str(new_id)
        self._save(state)
        if old_id and str(old_id) != str(new_id):
            cancel_status, cancel_response = await self._operation(
                f"{operation_key}:cancel-old:{old_id}", "cancel_price", state["contract"], {"order_id": str(old_id)},
                lambda: self._client_call("cancel_price_order", str(old_id), _contract=state["contract"]),
            )
            if cancel_status != "success":
                state["error"] = f"replacement stop active; old stop cancellation {cancel_status}: {cancel_response}"
                self._save(state)
                return False
        state["stop_order_id"] = str(new_id)
        state.pop("replacement_stop_order_id", None)
        state["stop_price"] = float(price)
        self._save(state)
        return True

    async def _protect_actual(self, state: dict) -> None:
        position = await self._live_position(state["contract"], state["direction"])
        if position is None:
            state["state"] = "review"
            state["status"] = "review"
            state["error"] = "订单有成交但无法确认实时持仓"
            self._save(state)
            return
        size = abs(_integer(_num(_position_value(position, "size", default=0), Decimal(0)) or Decimal(0)))
        entry = _num(_position_value(position, "entry_price", "entry_price_avg", default=state.get("entry_price")))
        if size <= 0 or entry is None or state.get("stop_price") is None:
            state["state"] = "review"
            state["status"] = "review"
            state["error"] = "成交后缺少实际持仓均价或止损价"
            self._save(state)
            return
        state["filled_size"] = size
        state.setdefault("initial_position_size", int(state.get("entry_filled_size") or size))
        if not await self._ensure_stop_protection(state, size):
            return
        state["filled_size"] = size
        state["entry_price"] = float(entry)
        state["status"] = "open"
        state["state"] = "open"
        self._save(state)

    async def _cancel_if_present(self, state: dict, field: str) -> None:
        order_id = state.get(field)
        if not order_id:
            return
        method = "cancel_price_order"
        result, _ = await self._operation(
            f"{state['fingerprint']}:cancel:{field}:{order_id}", "cancel_price", state["contract"], {"order_id": order_id},
            lambda: self._client_call(method, order_id, _contract=state["contract"]),
        )
        if result == "success":
            state[field] = None
            self._save(state)

    async def context(self, chat_id: int, *, reconcile: bool = True) -> dict:
        """Return reconciled, active managed trades and live positions for one TG channel."""
        if reconcile:
            await self.reconcile()
        rows = self.store.managed_trades(self.env, chat_id=int(chat_id))
        active: list[dict] = []
        positions: list[dict] = []
        available = True
        by_contract: dict[tuple[str, str], Any] = {}
        for state in rows:
            try:
                position_key = (state["contract"], state["direction"])
                if position_key not in by_contract:
                    by_contract[position_key] = await self._live_position(state["contract"], state["direction"])
                position = by_contract[position_key]
            except Exception as exc:
                position = {"error": f"{type(exc).__name__}: {exc}"}
            if not isinstance(position, dict) or position.get("error") or "size" not in position:
                available = False
            active.append({**state, "live_position": position})
            if position is not None:
                positions.append(position)
        return {
            "env": self.env,
            "chat_id": int(chat_id),
            "managed_trades": active,
            "positions": positions,
            "positions_available": available,
        }
