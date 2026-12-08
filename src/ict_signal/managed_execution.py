from __future__ import annotations

import json
import inspect
import re
import time
from dataclasses import replace
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING, InvalidOperation
from typing import Any, Awaitable, Callable

from .storage import SignalStore
from .trading import TradeIntent, TradingError, contract_name, explain_trading_error


_FP = re.compile(r"^tg:(-?\d+):(\d+)$")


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


def _position_value(position: Any, *names: str, default: Any = None) -> Any:
    if isinstance(position, list):
        return position[0] if position else default
    return _row_value(position, *names, default=default)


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
        self, contract: str, size: int, trigger: Decimal, rule: int, close: bool = False
    ) -> Any:
        method = getattr(self.client, "place_price_order")
        try:
            return await method(
                contract, size, float(trigger), rule, close=close, reduce_only=True
            )
        except TypeError as exc:
            if "reduce_only" not in str(exc):
                raise
            return await method(contract, size, float(trigger), rule, close=close)

    def _state_for(self, fingerprint: str, intent: TradeIntent) -> dict:
        scope = self._scope(fingerprint, intent)
        if scope is None:
            raise ValueError("消息缺少可验证的 tg:chat_id:message_id 来源")
        chat_id, message_id = scope
        return {
            "fingerprint": fingerprint,
            "chat_id": chat_id,
            "message_id": message_id,
            "env": self.env,
            "exchange": str(getattr(self.settings, "trading_exchange", "gate")),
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
            "error": None,
        }

    def _save(self, state: dict) -> None:
        self.store.save_managed_trade(self.env, state)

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
                if row.get("message_id") == int(intent.target_message_id)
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

    async def _size(self, intent: TradeIntent, contract: dict, execution_price: Any = None) -> int | None:
        explicit = _num(intent.size)
        if explicit is not None:
            if explicit <= 0 or explicit != explicit.to_integral_value():
                return None
            value = int(explicit)
        else:
            pct = _num(intent.position_pct)
            mode = str(self._setting("auto_trade_size_mode", "message_margin"))
            if pct is None and mode == "fixed":
                fallback = _num(self._setting("auto_trade_size", 0)) or Decimal(0)
                if fallback <= 0 or fallback != fallback.to_integral_value():
                    return None
                value = int(fallback)
            else:
                account = await self._client_call("get_account")
                available = _num(_row_value(account, "available", "available_balance", "available_margin", "balance", default=0), Decimal(0)) or Decimal(0)
                if available <= 0:
                    return None
                if pct is None:
                    margin = Decimal(str(self._setting("auto_trade_default_margin_usdt", 50)))
                    if margin <= 0 or margin > available:
                        return None
                else:
                    if pct <= 0 or pct > Decimal(str(self._setting("auto_trade_max_position_pct", 10))):
                        return None
                    # If the model provides a range, position_pct is its lower end.
                    margin = available * pct / Decimal(100)
                price = _num(execution_price, _num(intent.price))
                quanto = _num(_row_value(contract, "quanto_multiplier", default=1), Decimal(1)) or Decimal(1)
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
        if value < minimum or value > maximum:
            return None
        min_quote = _num(_row_value(contract, "order_size_min_quote"))
        price_value = _num(execution_price, _num(intent.price))
        multiplier = _num(_row_value(contract, "quanto_multiplier", default=1), Decimal(1)) or Decimal(1)
        if min_quote and price_value and Decimal(value) * multiplier * price_value < min_quote:
            return None
        return value

    async def _mode_ok(self) -> bool:
        getter = getattr(self.client, "get_account", None)
        if getter is None:
            return True
        account = await getter()
        mode = str(_row_value(account, "mode", "position_mode", default="single")).lower()
        return not any(token in mode for token in ("dual", "hedge"))

    # --------------------------------------------------------------- execute
    async def execute(self, fingerprint: str, intent: TradeIntent) -> dict:
        if not getattr(intent, "is_trading", False) or intent.action == "ignore":
            return {"status": "ignored"}
        if getattr(self.settings, "auto_trade_enabled", False) is not True:
            return {"status": "review", "reason": "自动交易开关未启用"}
        if not getattr(self.settings, "trading_enabled", False):
            return {"status": "review", "reason": "交易总开关未启用"}
        if self.env != getattr(self.settings, "trading_env", self.env):
            return {"status": "review", "reason": "环境不一致"}
        try:
            if not await self._mode_ok():
                return {"status": "review", "reason": "双向持仓模式不支持托管执行"}
        except Exception as exc:
            return {"status": "review", "reason": f"无法确认持仓模式: {exc}"}
        action = str(intent.action).lower()
        if intent.requires_review or intent.confidence < float(self._setting("auto_trade_min_confidence", 0.9)):
            return {"status": "review", "reason": intent.reason or "置信度不足或模型要求人工复核"}
        if action == "open":
            existing = next((row for row in self.store.managed_trades(self.env) if row.get("fingerprint") == fingerprint), None)
            if existing is not None:
                return {"status": existing.get("status", "pending"), "state": existing, "duplicate": True}
            return await self._open(fingerprint, intent)
        if action in {"add", "reduce", "close", "cancel", "move_stop"}:
            return await self._followup(fingerprint, intent, action)
        return {"status": "review", "reason": f"不支持动作 {action}"}

    async def _open(self, fingerprint: str, intent: TradeIntent) -> dict:
        state = self._state_for(fingerprint, intent)
        major_asset = intent.contract in {'BTC_USDT', 'ETH_USDT'}
        if major_asset and intent.leverage is None:
            intent = replace(intent, leverage=int(self._setting('auto_trade_default_major_leverage', 100)))
        if str(intent.order_type or '').lower() == 'market' and intent.price is not None and intent.price_tolerance is not None:
            try:
                quote = await self._client_call('get_ticker', state['contract'])
                current = _num(_row_value(quote, 'last', 'mark_price', 'price'))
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
            if stop_check is None or (intent.direction == 'long' and stop_check >= lower) or (intent.direction == 'short' and stop_check <= upper):
                return self._review(state, '止损价与区间入场方向不匹配')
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
                current = _num(_row_value(quote, 'last', 'mark_price', 'price'))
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
        requested_leverage = int(intent.leverage or self._setting("auto_trade_leverage", 100))
        if requested_leverage < 1 or requested_leverage > int(self._setting("auto_trade_max_leverage", 100)):
            return self._review(state, "杠杆超出配置上限")
        if intent.order_type and str(intent.order_type).lower() not in {"limit", "market"}:
            return self._review(state, "只支持 limit 或 market 入场")
        if intent.order_type and str(intent.order_type).lower() == "limit" and (_num(intent.price) is None or _num(intent.price) <= 0):
            return self._review(state, "限价单需要有效限价")
        if _num(intent.price) is None or _num(intent.sl) is None:
            return self._review(state, "开仓缺少入场价或止损价")
        if intent.requires_review or intent.confidence < float(self._setting("auto_trade_min_confidence", 0.9)):
            return self._review(state, intent.reason or "置信度不足或模型要求人工复核")
        stop = _num(intent.sl)
        entry_level = _num(intent.price)
        if intent.direction == "long" and stop >= entry_level:
            return self._review(state, "多单止损价必须低于入场价")
        if intent.direction == "short" and stop <= entry_level:
            return self._review(state, "空单止损价必须高于入场价")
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
            liquidation_reason = await self._liquidation_preflight(
                state, intent, contract_info or {}, requested_leverage,
            )
            if liquidation_reason:
                return self._review(state, liquidation_reason)
            # Existing exposure is not adopted implicitly. This prevents the
            # executor from managing manual positions or another channel's trade.
            existing_position = await self._live_position(state["contract"])
            existing_size = abs(_integer(_num(_position_value(existing_position, "size", default=0), Decimal(0)) or Decimal(0))) if existing_position else 0
            if existing_size:
                return self._review(state, "该合约已有持仓，不能将人工或其他频道持仓自动纳入管理")
            active = [
                row for row in self.store.managed_trades(self.env)
                if row.get("status") in {"open", "pending"}
            ]
            if len(active) >= int(self._setting("auto_trade_max_positions", 1)):
                return self._review(state, "托管持仓已达到最大同时持仓数")
            size = await self._size(intent, contract_info or {}, state.get("execution_price"))
        except Exception as exc:
            if isinstance(exc, TradingError) and exc.label == "CONTRACT_NOT_FOUND":
                environment = "模拟盘" if self.env == "demo" else "真实盘"
                exchange = "Binance" if getattr(self.settings, "trading_exchange", "gate") == "binance" else "Gate"
                return self._review(state, f"{exchange} {environment}不支持合约 {state['contract']}，未提交订单（CONTRACT_NOT_FOUND）")
            return self._review(state, f"无法计算合约数量: {exc}")
        if not size:
            return self._review(state, "无法得到合法的整数合约数量")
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
        state["leverage"] = requested_leverage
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
            key, "open", state["contract"], {"size": size, "price": intent.price, "direction": intent.direction},
            lambda: self._place_entry(state["contract"], _signed(intent.direction, size), intent, leverage),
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

    async def _liquidation_preflight(
        self, state: dict, intent: TradeIntent, contract: dict,
        leverage: int,
    ) -> str | None:
        """Reject entries that Gate can prove would liquidate immediately."""
        maintenance = _num(_row_value(contract, "maintenance_rate"))
        entry = _num(intent.price)
        if maintenance is None or maintenance <= 0 or entry is None or entry <= 0:
            return None
        ticker_getter = getattr(self.client, "get_ticker", None)
        if ticker_getter is None:
            return None
        try:
            ticker = await ticker_getter(state["contract"])
        except Exception as exc:
            return f"无法读取 {state['contract']} 标记价，未提交订单: {type(exc).__name__}"
        mark = _num(_row_value(ticker, "mark_price", "mark", "last"))
        if mark is None or mark <= 0:
            return f"无法读取 {state['contract']} 标记价，未提交订单"
        leverage_value = Decimal(leverage)
        # Gate's isolated liquidation boundary is approximated from entry,
        # leverage, and maintenance rate. Rejecting at the boundary is safer
        # than sending an order the exchange will reject after leverage setup.
        if intent.direction == "long":
            estimated_liq = entry * (Decimal(1) - Decimal(1) / leverage_value + maintenance)
            immediate = mark <= estimated_liq
        else:
            estimated_liq = entry * (Decimal(1) + Decimal(1) / leverage_value - maintenance)
            immediate = mark >= estimated_liq
        if not immediate:
            return None
        state["mark_price"] = float(mark)
        state["estimated_liquidation_price"] = float(estimated_liq)
        return (
            f"当前标记价 {mark:g} 已触及预估强平价 {estimated_liq:g}；"
            f"{leverage}x {intent.direction} 入场会立即触发强平保护，未提交订单。"
            "请降低杠杆或调整入场价"
        )


    async def _place_entry(self, contract: str, size: int, intent: TradeIntent, leverage: int) -> Any:
        await self._client_call("set_leverage", contract, leverage)
        order_type = str(intent.order_type or "limit").lower()
        price = intent.price if order_type == "limit" else "0"
        tif = "gtc" if order_type == "limit" else "ioc"
        return await self._client_call(
            "place_order", contract, size, price=price, tif=tif, reduce_only=False, text="t-managed"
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
        scope = self._scope(fingerprint, intent)
        if scope is None or int(state["chat_id"]) != scope[0]:
            return {"status": "review", "reason": "后续指令无法确认与托管目标同频道"}
        if state.get("env", self.env) != self.env:
            return {"status": "review", "reason": "托管目标环境不一致"}
        if contract_name(intent.contract) != state.get("contract"):
            return {"status": "review", "reason": "后续指令合约与托管目标不一致"}
        if intent.direction and intent.direction != state.get("direction"):
            return {"status": "review", "reason": "后续指令方向与托管目标不一致"}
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
        position = await self._live_position(state["contract"])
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
            key = f"{fingerprint}:{action}:{requested}"
            request = {"size": requested, "target": state["fingerprint"]}
            if requested == live_size:
                call = lambda: self._client_call("close_position", state["contract"])
            else:
                signed = -_signed(state["direction"], requested)
                call = lambda: self._client_call("place_order", state["contract"], signed, price="0", tif="ioc", reduce_only=True, text="t-managed-reduce")
            result, response = await self._operation(key, action, state["contract"], request, call)
            if result != "success":
                return {"status": "unknown" if result in {"unknown", "submitting", "duplicate"} else "review", "reason": str(response)}
            order_id = _row_value(response, "id", "order_id")
            state["state"] = "pending_reduce"
            state["status"] = "pending"
            state["pending_order_id"] = str(order_id) if order_id else None
            state["pending_reduce_size"] = requested
            state["pending_action"] = action
            state["pending_move_sl_to_entry"] = bool(intent.move_sl_to_entry)
            self._save(state)
            return {"status": "pending", "state": state}
        if action == "add":
            if live_size <= 0:
                return {"status": "review", "reason": "没有可确认的实时持仓，不能加仓"}
            return await self._add(state, intent, live_size, fingerprint, position)
        return self._review(state, f"动作 {action} 尚未实现")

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
        key = f"{operation_fingerprint}:add:{state['fingerprint']}:{size}"
        order_result, order = await self._operation(
            key, "add", state["contract"], {"size": size, "target": state["fingerprint"]},
            lambda: self._client_call("place_order", state["contract"], _signed(state["direction"], size), price="0", tif="ioc", reduce_only=False, text="t-managed-add"),
        )
        if order_result != "success":
            return {"status": "unknown" if order_result in {"unknown", "submitting", "duplicate"} else "review", "reason": str(order)}
        order_id = _row_value(order, "id", "order_id")
        state["state"] = "pending_add"
        state["status"] = "pending"
        state["pending_order_id"] = str(order_id) if order_id else None
        state["requested_size"] = size
        state["previous_size"] = live_size
        self._save(state)
        return {"status": "pending", "state": state}


    async def _live_position(self, contract: str) -> Any:
        getter = getattr(self.client, "get_position", None)
        if getter is not None:
            return await getter(contract)
        positions = await self._client_call("get_positions")
        if isinstance(positions, list):
            return next((p for p in positions if _row_value(p, "contract") == contract), None)
        return positions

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
        position = await self._live_position(state["contract"])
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
        target = _num(intent.sl) if intent.sl is not None else (entry if intent.move_sl_to_entry else None)
        if target is None:
            return self._review(state, "缺少止损目标价")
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
        return {"status": "success", "state": state}

    # ------------------------------------------------------------- reconcile
    async def reconcile(self) -> list[dict]:
        rows = self.store.managed_trades(self.env)
        active: list[dict] = []
        for state in rows:
            if state.get("status") in {"closed", "error"}:
                continue
            if state.get("status") in {"review", "unknown"}:
                # Observe unresolved exposure without replaying any mutation.
                try:
                    state["observed_position"] = await self._live_position(state["contract"])
                    state["last_observed_at"] = time.time()
                    self._save(state)
                except Exception:
                    pass
                active.append(state)
                continue
            try:
                await self._reconcile_one(state)
            except Exception as exc:  # never reconcile the next target away
                state["status"] = "review"
                state["state"] = "review"
                state["error"] = f"reconcile: {type(exc).__name__}: {exc}"
                self._save(state)
            if state.get("status") not in {"closed", "error"}:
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
            order = await self._client_call('get_order', str(order_id))
            order_size = abs(_integer(_num(_row_value(order, 'size', default=leg.get('size', 0)), Decimal(0)) or Decimal(0)))
            left = abs(_integer(_num(_row_value(order, 'left', 'remaining', default=order_size), Decimal(order_size)) or Decimal(order_size)))
            filled = max(0, order_size-left)
            leg['filled_size'] = filled
            leg['left_size'] = left
            leg['status'] = str(_row_value(order, 'status', default='unknown')).lower()
            leg['fill_price'] = _row_value(order, 'fill_price')
            total_filled += filled
            if left and leg['status'] not in {'finished','cancelled','canceled','expired','failed'}:
                remaining.append(leg)
        state['entry_orders'] = legs
        position = await self._live_position(state['contract'])
        actual = abs(_integer(_num(_position_value(position, 'size', default=0), Decimal(0)) or Decimal(0))) if position is not None else 0
        if actual != total_filled:
            state['status']='review'; state['state']='review'
            state['error']=f'区间订单成交汇总与账户持仓不一致: orders={total_filled}, position={actual}'
            self._save(state)
            return
        if remaining:
            state['filled_size']=actual
            state['status']='pending' if actual == 0 else 'open'
            state['state']='pending_entry' if actual == 0 else 'range_partial_open'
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
                lambda oid=str(order_id):self._client_call('cancel_order',oid))
            if result!='success':
                leg['cancel_status']=result; leg['cancel_error']=str(response); ok=False
            else:
                leg['left_size']=0; leg['status']='cancelled'; leg['cancel_status']='success'
        state['entry_orders'] = state.get('entry_orders') or []
        self._save(state)
        return ok

    async def _reconcile_one(self, state: dict) -> None:
        phase = state.get('state')
        if state.get('entry_orders') and phase in {'pending_entry','range_partial_open'}:
            await self._reconcile_range_entries(state)
            return
        if phase in {"pending_entry", "pending_add", "pending_reduce"}:
            order_id = state.get("pending_order_id") or state.get("entry_order_id")
            if not order_id:
                return
            order = await self._client_call("get_order", str(order_id), _contract=state["contract"])
            requested = int(state.get("pending_reduce_size") or state.get("requested_size") or 0)
            order_size = abs(_integer(_num(_row_value(order, "size", default=requested), Decimal(requested)) or Decimal(requested)))
            left_value = _num(_row_value(order, "left", "remaining", default=order_size))
            left = abs(_integer(left_value if left_value is not None else Decimal(order_size)))
            order_status = str(_row_value(order, "status", default="")).lower()
            if phase == "pending_entry":
                state["entry_order_status"] = order_status
                state["entry_finish_as"] = _row_value(order, "finish_as")
            filled = max(0, order_size - left)
            if filled <= 0 and phase == "pending_reduce" and state.get("pending_action") == "close" and order_status in {"finished", "closed"}:
                close_position = await self._live_position(state["contract"])
                close_size = abs(_integer(_num(_position_value(close_position, "size", default=0), Decimal(0)) or Decimal(0))) if close_position is not None else -1
                if close_size == 0:
                    filled = int(state.get("filled_size") or state.get("pending_reduce_size") or 0)
            if filled <= 0:
                terminal = order_status in {"finished", "cancelled", "canceled", "expired", "failed"}
                if terminal and phase in {"pending_entry", "pending_add"}:
                    state["pending_order_id"] = None
                    state["status"] = "closed" if phase == "pending_entry" and not state.get("filled_size") else "open"
                    state["state"] = "entry_cancelled" if phase == "pending_entry" else "add_cancelled"
                    if phase == "pending_entry":
                        state["entry_filled_size"] = 0
                    state["error"] = "限价订单终止且未成交"
                    self._save(state)
                elif terminal and phase == "pending_reduce":
                    state["pending_order_id"] = None
                    state["pending_action"] = None
                    state["pending_reduce_size"] = None
                    state["status"] = "open"
                    state["state"] = "open"
                    self._save(state)
                return
            pos = await self._live_position(state["contract"])
            if pos is None:
                return
            actual = _num(_position_value(pos, "size", default=0), Decimal(0)) or Decimal(0)
            actual_size = abs(_integer(actual))
            if phase == "pending_reduce":
                old_size = int(state.get("filled_size") or 0)
                expected = max(0, old_size - filled)
                if actual_size != expected:
                    return
                if left > 0 and order_status in {"open", "new", "put", "pending"}:
                    cancel_status, _ = await self._operation(
                        f"{state['fingerprint']}:cancel-reduce-rest:{order_id}", "cancel_order", state["contract"], {"order_id": str(order_id)},
                        lambda: self._client_call("cancel_order", str(order_id), _contract=state["contract"]),
                    )
                    if cancel_status != "success":
                        state["status"] = "unknown"
                        state["state"] = "unknown"
                        state["error"] = "部分减仓有成交，但余量撤单状态未知"
                        self._save(state)
                        return
                state["filled_size"] = actual_size
                state["pending_order_id"] = None
                state["status"] = "closed" if actual_size == 0 else "open"
                state["state"] = "closed" if actual_size == 0 else "open"
                if actual_size == 0:
                    await self._cancel_if_present(state, "tp1_order_id")
                    await self._cancel_if_present(state, "stop_order_id")
                    if state.get("tp1_order_id") or state.get("stop_order_id"):
                        state["status"] = "review"
                        state["state"] = "review"
                        state["error"] = "仓位已平，但剩余保护委托撤销未确认"
                else:
                    # Rebuild full-position stop protection at the new actual size.
                    stop = _num(state.get("stop_price"))
                    if state.pop("pending_move_sl_to_entry", False):
                        entry_after_reduce = _num(_position_value(pos, "entry_price", "entry_price_avg", "average_entry_price"))
                        if entry_after_reduce is None or entry_after_reduce <= 0:
                            state["status"] = "review"
                            state["state"] = "review"
                            state["error"] = "减仓成交后无法确认均价，未移动保本止损"
                            self._save(state)
                            return
                        stop = entry_after_reduce
                        state["tp1_filled"] = True
                        state["state"] = "manual_reduce_be"
                    if stop is not None and not await self._replace_stop_order(state, actual_size, stop, f"{state['fingerprint']}:reduce:{order_id}"):
                        state["status"] = "review"
                        state["state"] = "review"
                        state["error"] = "减仓后止损保护未能同步实际仓位"
                    else:
                        tp = _num(state.get("tp1_price"))
                        if tp is not None and not state.get("tp1_filled") and not await self._replace_tp1_order(state, actual_size, tp, f"{state['fingerprint']}:reduce-tp1:{order_id}"):
                            state["status"] = "review"
                            state["state"] = "review"
                            state["error"] = "减仓后 TP1 保护未能同步实际仓位"
                self._save(state)
                return

            expected_live = filled if phase == "pending_entry" else int(state.get("previous_size") or state.get("filled_size") or 0) + filled
            if actual_size != expected_live:
                state["status"] = "review"
                state["state"] = "review"
                state["error"] = f"订单确认成交数量与实时仓位不符: expected={expected_live}, actual={actual_size}"
                self._save(state)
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
                tp = _num(state.get("tp1_price"))
                if tp is not None and not await self._replace_tp1_order(state, actual_size, tp, f"{state['fingerprint']}:add-fill-tp1:{order_id}"):
                    state["status"] = "review"
                    state["state"] = "review"
                    state["error"] = "加仓后 TP1 保护未能同步实际仓位"
                    self._save(state)
                return
            state["filled_size"] = actual_size
            state["entry_filled_size"] = actual_size
            state["status"] = "open"
            state["state"] = "open"
            self._save(state)
            await self._protect_actual(state)
            return

        position = await self._live_position(state["contract"])
        if position is None:
            return
        actual = _num(_position_value(position, "size", default=0), Decimal(0)) or Decimal(0)
        live_size = abs(_integer(actual))
        stop_trigger_filled = False
        if state.get("stop_order_id"):
            stop_order = await self._client_call("get_price_order", str(state["stop_order_id"]), _contract=state["contract"])
            finish = str(_row_value(stop_order, "finish_as", default="")).lower()
            stop_status = str(_row_value(stop_order, "status", default="")).lower()
            if finish in {"expired", "cancelled", "canceled", "failed"} or stop_status in {"cancelled", "canceled", "expired"}:
                self._review(state, f"保护性止损已失效: {finish or stop_status}")
                return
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
        price_order_id = state.get("tp1_order_id")
        if not price_order_id or state.get("tp1_filled"):
            if state.get("filled_size") and live_size != int(state["filled_size"]):
                self._review(state, "实时持仓数量发生未经托管操作确认的变化")
            return
        conditional = await self._client_call("get_price_order", str(price_order_id), _contract=state["contract"])
        if str(_row_value(conditional, "finish_as", default="")).lower() != "succeeded":
            if state.get("filled_size") and live_size != int(state["filled_size"]):
                self._review(state, "实时持仓数量变化尚无已成功 TP1 触发记录")
            return
        trade_id = _row_value(conditional, "trade_id")
        if not trade_id:
            return
        # A successful trigger only creates a normal order; it is not a fill.
        tp_order = await self._client_call("get_order", str(trade_id), _contract=state["contract"])
        tp_size = abs(_integer(_num(_row_value(tp_order, "size", default=0), Decimal(0)) or Decimal(0)))
        tp_left_value = _num(_row_value(tp_order, "left", "remaining", default=tp_size))
        tp_left = abs(_integer(tp_left_value if tp_left_value is not None else Decimal(tp_size)))
        tp_status = str(_row_value(tp_order, "status", default="")).lower()
        if tp_size <= 0 or tp_left != 0 or tp_status not in {"finished", "closed"}:
            return
        expected_remaining = max(0, int(state.get("filled_size") or 0) - tp_size)
        if expected_remaining <= 0 or live_size != expected_remaining:
            self._review(state, "TP1 成交后剩余持仓与预期不一致")
            return
        entry = _num(_position_value(position, "entry_price", "entry_price_avg", "average_entry_price"))
        if entry is None or entry <= 0:
            self._review(state, "TP1 后无法读取真实入场均价，未移动止损")
            return
        state["tp1_filled"] = True
        state["tp1_trade_id"] = str(trade_id)
        state["filled_size"] = live_size
        state["entry_price"] = float(entry)
        if not await self._replace_stop_order(state, live_size, entry, f"{state['fingerprint']}:tp1-be:{trade_id}"):
            self._review(state, "TP1 已成交但剩余仓位保本止损未能安全切换")
            return
        state["stop_price"] = float(entry)
        state["status"] = "open"
        state["state"] = "tp1_filled_be"
        self._save(state)


    async def _replace_stop_order(self, state: dict, size: int, price: Decimal, operation_key: str) -> bool:
        rule = 2 if state["direction"] == "long" else 1
        result, response = await self._operation(
            f"{operation_key}:new", "protect_sl", state["contract"], {"size": size, "price": float(price)},
            lambda: self._price_order(state["contract"], -_signed(state["direction"], size), price, rule, close=True),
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

    async def _replace_tp1_order(self, state: dict, size: int, price: Decimal, operation_key: str) -> bool:
        pct = Decimal(str(self._setting("auto_trade_tp1_reduce_pct", 80)))
        if pct <= 0 or pct >= 100:
            state["error"] = "TP1 reduce percentage must be between 0 and 100"
            self._save(state)
            return False
        tp_size = _integer(Decimal(size) * pct / Decimal(100))
        if tp_size <= 0 or tp_size >= size:
            state["error"] = "TP1 contract count cannot preserve a positive remainder"
            self._save(state)
            return False
        rule = 1 if state["direction"] == "long" else 2
        result, response = await self._operation(
            f"{operation_key}:new", "protect_tp1", state["contract"], {"size": tp_size, "price": float(price)},
            lambda: self._price_order(state["contract"], -_signed(state["direction"], tp_size), price, rule),
        )
        if result != "success":
            state["error"] = f"replacement TP1 {result}: {response}"
            self._save(state)
            return False
        new_id = _row_value(response, "id", "order_id")
        if not new_id:
            state["error"] = "replacement TP1 response missing order id"
            self._save(state)
            return False
        old_id = state.get("tp1_order_id")
        state["replacement_tp1_order_id"] = str(new_id)
        self._save(state)
        if old_id and str(old_id) != str(new_id):
            cancel_status, cancel_response = await self._operation(
                f"{operation_key}:cancel-old:{old_id}", "cancel_price", state["contract"], {"order_id": str(old_id)},
                lambda: self._client_call("cancel_price_order", str(old_id), _contract=state["contract"]),
            )
            if cancel_status != "success":
                state["error"] = f"replacement TP1 active; old TP1 cancellation {cancel_status}: {cancel_response}"
                self._save(state)
                return False
        state["tp1_order_id"] = str(new_id)
        state["tp1_size"] = tp_size
        state.pop("replacement_tp1_order_id", None)
        state["tp1_price"] = float(price)
        self._save(state)
        return True

    async def _protect_actual(self, state: dict) -> None:
        position = await self._live_position(state["contract"])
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
        rule = 2 if state["direction"] == "long" else 1
        result, response = await self._operation(
            f"{state['fingerprint']}:protect:sl:{size}", "protect_sl", state["contract"], {"size": size, "price": state["stop_price"]},
            lambda: self._price_order(state["contract"], -_signed(state["direction"], size), _num(state["stop_price"]) or Decimal(0), rule, close=True),
        )
        if result == "success":
            state["stop_order_id"] = str(_row_value(response, "id", "order_id", default=""))
        else:
            state["state"] = "protection_error"
            state["status"] = "review" if result != "unknown" else "unknown"
            state["error"] = str(response)
            self._save(state)
            return
        tp = _num(state.get("tp1_price"))
        if tp is not None:
            if not await self._replace_tp1_order(state, size, tp, f"{state['fingerprint']}:protect:tp1:{size}"):
                state["status"] = "review"
                state["state"] = "protection_error"
                self._save(state)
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

    async def context(self, chat_id: int) -> dict:
        """Return reconciled, active managed trades and live positions for one TG channel."""
        await self.reconcile()
        rows = self.store.managed_trades(self.env, chat_id=int(chat_id))
        active: list[dict] = []
        positions: list[dict] = []
        for state in rows:
            if state.get("status") in {"closed", "error"}:
                continue
            try:
                position = await self._live_position(state["contract"])
            except Exception as exc:
                position = {"error": f"{type(exc).__name__}: {exc}"}
            active.append({**state, "live_position": position})
            if position is not None:
                positions.append(position)
        return {
            "env": self.env,
            "chat_id": int(chat_id),
            "managed_trades": active,
            "positions": positions,
        }
