from __future__ import annotations

import asyncio
import json
import math
import re
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .trading import TradeIntent
from .trade_records import explicit_reentry, parse_entry_range
from .agent_skill import MESSAGE_LIMIT, compact_context, load_channel_skill, skill_version

SYSTEM_PROMPT = load_channel_skill()

_ACTIONS = {"open", "reopen", "add", "reduce", "close", "cancel", "move_stop", "ignore", "review",
            "early_reduce", "partial_and_breakeven", "take_profit_step", "update_params", "close_all"}
_FIELDS = {
    "is_trading", "action", "contract", "direction", "size", "price", "tp", "sl",
    "confidence", "leverage", "position_pct", "position_pct_max", "order_type",
    "take_profits", "reduce_pct", "move_sl_to_entry", "target_fingerprint",
    "target_message_id", "price_tolerance", "requires_review", "reason", "entry_min", "entry_max",
    "tp_level_reached", "close_ratio", "move_sl_to",
}
_FENCE = re.compile(r"\A```(?:json)?\s*\n?(.*?)\n?```\Z", re.DOTALL)


class LLMError(RuntimeError):
    pass


def _reject_constant(value: str) -> None:
    raise LLMError("Non-finite JSON number is not allowed")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LLMError("Duplicate JSON field is not allowed")
        result[key] = value
    return result


def _extract_json(content: str) -> dict[str, Any]:
    if not isinstance(content, str):
        raise LLMError("Model content must be a JSON string")
    text = content.strip()
    if text.startswith("```"):
        match = _FENCE.fullmatch(text)
        if not match:
            raise LLMError("Invalid JSON code fence")
        text = match.group(1).strip()
    try:
        value = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (ValueError, TypeError) as exc:
        raise LLMError("Model output must contain only one JSON object") from exc
    if not isinstance(value, dict):
        raise LLMError("Model output must be a JSON object")
    return value


def _number(value: Any, field: str = "number", *, maximum: float | None = None) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        raise LLMError(f"{field} must be a JSON number")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise LLMError(f"{field} must be finite") from exc
    if not math.isfinite(number):
        raise LLMError(f"{field} must be finite")
    minimum = 0 if maximum is not None else 0.0
    if number < minimum or (maximum is None and number == 0):
        raise LLMError(f"{field} is outside its valid range")
    if maximum is not None and number > maximum:
        raise LLMError(f"{field} is outside its valid range")
    return number


def _boolean(data: dict[str, Any], field: str, default: bool = False) -> bool:
    value = data.get(field, default)
    if type(value) is not bool:
        raise LLMError(f"{field} must be a JSON boolean")
    return value


def _optional_string(data: dict[str, Any], field: str) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise LLMError(f"{field} must be a string or null")
    return value.strip() or None


def _targets(context: dict[str, Any] | None) -> dict[str, set[int]]:
    targets: dict[str, set[int]] = {}

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            fingerprint = value.get("fingerprint")
            if isinstance(fingerprint, str) and fingerprint:
                ids = targets.setdefault(fingerprint, set())
                for field in ("message_id", "source_message_id", "target_message_id"):
                    message_id = value.get(field)
                    if type(message_id) is int and message_id > 0:
                        ids.add(message_id)
                aliases = value.get("alias_message_ids") or []
                if isinstance(aliases, (list, tuple)):
                    ids.update(message_id for message_id in aliases if type(message_id) is int and message_id > 0)
            for child in value.values():
                visit(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child)

    visit(context)
    return targets


def _normalize_contract(value: str | None) -> str:
    if value is None:
        return ""
    raw = value.strip().upper().replace("/", "").replace("-", "").replace("_", "")
    base = raw[:-4] if raw.endswith("USDT") else raw
    if not re.fullmatch(r"[A-Z0-9]{2,24}", base):
        raise LLMError("Invalid USDT contract")
    return f"{base}_USDT"


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 30.0,
                 *, proxy: str | None = None, total_budget_seconds: float = 90.0,
                 fallback_base_url: str = "", fallback_api_key: str = "",
                 fallback_model: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = float(timeout)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("LLM timeout must be positive")
        self.total_budget_seconds = float(total_budget_seconds)
        if not math.isfinite(self.total_budget_seconds) or not 0 < self.total_budget_seconds <= 90:
            raise ValueError("LLM total budget must be positive and at most 90 seconds")
        fallback = (fallback_base_url, fallback_api_key, fallback_model)
        if any(fallback) and not all(fallback):
            raise ValueError("LLM fallback requires base URL, API key and model")
        self.fallback = ((fallback_base_url.rstrip("/"), fallback_api_key, fallback_model)
                         if all(fallback) else None)
        self.proxy = proxy or None
        request_timeout = httpx.Timeout(
            self.timeout,
            connect=min(15.0, self.timeout),
        )
        self.client = httpx.AsyncClient(timeout=request_timeout, proxy=self.proxy)
        self._usage_context: ContextVar[dict[str, Any] | None] = ContextVar(
            f"llm_usage_{id(self)}", default=None)

    @property
    def last_usage(self) -> dict[str, Any]:
        usage = self._usage_context.get()
        if usage is None:
            usage = {}
            self._usage_context.set(usage)
        return usage

    @last_usage.setter
    def last_usage(self, usage: dict[str, Any]) -> None:
        self._usage_context.set(usage)

    async def close(self) -> None:
        await self.client.aclose()

    def runtime_info(self) -> dict[str, Any]:
        return {
            "skill_version": skill_version(),
            "supported_actions": sorted(_ACTIONS),
            "timeout_seconds": self.timeout,
            "total_budget_seconds": self.total_budget_seconds,
            "fallback_configured": self.fallback is not None,
            "proxy_configured": bool(self.proxy),
        }

    async def classify(self, text: str, context: dict[str, Any] | None = None,
                       *, budget_seconds: float | None = None) -> TradeIntent:
        started = time.monotonic()
        self.last_usage = {"skill_version": skill_version(), "model": self.model,
                           "source": "llm", "attempts": 0, "elapsed_ms": 0}
        budget = self.total_budget_seconds
        if budget_seconds is not None:
            if not math.isfinite(budget_seconds):
                raise LLMError("LLM recognition budget must be finite")
            budget = min(budget, budget_seconds)
        try:
            if budget <= 0:
                raise LLMError("LLM recognition budget exhausted (timeout)")
            async with asyncio.timeout(budget):
                return await self._classify(text, context, started + budget)
        except TimeoutError:
            raise LLMError("LLM recognition budget exhausted (timeout)") from None
        finally:
            self.last_usage["elapsed_ms"] = max(0, int((time.monotonic() - started) * 1000))

    async def _classify(self, text: str, context: dict[str, Any] | None,
                        deadline: float) -> TradeIntent:
        if not isinstance(text, str) or (context is not None and not isinstance(context, dict)):
            raise LLMError("Message must be text and context must be an object")
        if len(text) > MESSAGE_LIMIT:
            raise LLMError("Message is too long for automatic processing; manual review required")
        try:
            request_context = compact_context(context)
            if request_context.get("reply_to_message_id") and not request_context.get("reply_context_complete"):
                raise LLMError("Reply requires the original signal and current exchange position")
            original = json.dumps({"message": text, "context": context or {}}, ensure_ascii=False, allow_nan=False)
            envelope = json.dumps({"message": text, "context": request_context}, ensure_ascii=False,
                                  allow_nan=False, separators=(",", ":"))
        except (ValueError, TypeError, OverflowError) as exc:
            raise LLMError("Context must be finite JSON data") from exc
        self.last_usage.update(input_chars=len(SYSTEM_PROMPT) + len(envelope),
                               original_context_chars=len(original), sent_context_chars=len(envelope))
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": envelope},
            ],
        }
        response = await self._request(payload, deadline)
        try:
            response_data = response.json()
            content = response_data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("LLM response format unexpected") from None
        self._record_usage(response_data.get("usage"))
        intent = self._to_intent(_extract_json(content), text, request_context)
        if request_context.get("targets_truncated") and intent.is_trading:
            from dataclasses import replace
            intent = replace(intent, action="review", requires_review=True,
                             reason="Too many candidate orders for a complete context")
        return intent

    @staticmethod
    def _retry_after(response: httpx.Response) -> float:
        raw = response.headers.get("Retry-After", "")
        try:
            seconds = float(raw)
            return max(0.0, seconds) if math.isfinite(seconds) else 0.0
        except ValueError:
            try:
                until = parsedate_to_datetime(raw)
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return 0.0

    async def _request(self, payload: dict, deadline: float) -> httpx.Response:
        endpoints = [(self.base_url, self.api_key, self.model)]
        if self.fallback:
            endpoints.append(self.fallback)
        error = "LLM recognition budget exhausted (timeout)"
        for index, (base_url, api_key, model) in enumerate(endpoints):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Reserve half of the remaining recognition budget for the backup.
            endpoint_deadline = time.monotonic() + remaining / (len(endpoints) - index)
            self.last_usage.update(model=model, source="fallback_llm" if index else "llm")
            for attempt in range(3):
                remaining = endpoint_deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.last_usage["attempts"] += 1
                retry_after = 0.0
                attempt_timeout = min(self.timeout, remaining)
                try:
                    async with asyncio.timeout(attempt_timeout):
                        response = await self.client.post(
                            base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions",
                            json={**payload, "model": model},
                            headers={"Authorization": f"Bearer {api_key}"},
                            timeout=httpx.Timeout(attempt_timeout, connect=min(15.0, attempt_timeout)),
                        )
                except (httpx.TimeoutException, TimeoutError):
                    error = "LLM request timeout"
                except (httpx.NetworkError, httpx.RemoteProtocolError):
                    error = "LLM connection error"
                except httpx.HTTPError:
                    raise LLMError("LLM request failed (transport)") from None
                else:
                    if response.status_code < 400:
                        return response
                    # Never retain response bodies, request URLs or credentials.
                    error = f"LLM HTTP {response.status_code}"
                    if response.status_code != 429 and not 500 <= response.status_code < 600:
                        raise LLMError(error)
                    if response.status_code == 429:
                        retry_after = self._retry_after(response)
                if attempt == 2:
                    break
                delay = max(2.0 ** attempt, retry_after)
                if delay >= endpoint_deadline - time.monotonic():
                    break
                await asyncio.sleep(delay)
        raise LLMError(error)

    def _record_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        for field in ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens"):
            value = usage.get(field)
            if type(value) is int and value >= 0:
                self.last_usage[field] = value
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            value = details.get("cached_tokens")
            if type(value) is int and value >= 0:
                self.last_usage["cached_tokens"] = value

    @staticmethod
    def _to_intent(data: dict[str, Any], raw: str, context: dict[str, Any] | None = None) -> TradeIntent:
        if set(data) - _FIELDS:
            raise LLMError("Unexpected model output field")
        is_trading = _boolean(data, "is_trading")
        review = _boolean(data, "requires_review")
        move_to_entry = _boolean(data, "move_sl_to_entry")
        action = (_optional_string(data, "action") or "ignore").lower()
        if action not in _ACTIONS:
            raise LLMError("Invalid trading action")
        if action == "open" and explicit_reentry(raw):
            action = "reopen"
        direction = _optional_string(data, "direction") or ""
        if direction not in {"", "long", "short"}:
            raise LLMError("Invalid direction")
        contract_raw = _optional_string(data, "contract")
        contract = _normalize_contract(contract_raw) if contract_raw else ""
        order_type = _optional_string(data, "order_type")
        if order_type not in {None, "market", "limit"}:
            raise LLMError("Invalid order type")
        numbers = {field: _number(data.get(field), field) for field in ("size", "price", "tp", "sl", "price_tolerance", "entry_min", "entry_max")}
        percentages = {field: _number(data.get(field), field, maximum=100) for field in ("position_pct", "position_pct_max", "reduce_pct")}
        ratio = _number(data.get("close_ratio"), "close_ratio", maximum=1)
        level = data.get("tp_level_reached")
        if level is not None and (type(level) is not int or not 1 <= level <= 100):
            raise LLMError("tp_level_reached must be a positive integer or null")
        move_sl_to = _optional_string(data, "move_sl_to") or "NONE"
        if move_sl_to not in {"BREAKEVEN", "TP1", "NONE"}:
            raise LLMError("Invalid stop destination")
        move_to_entry = move_to_entry or move_sl_to == "BREAKEVEN"
        if action in {"early_reduce", "partial_and_breakeven"}:
            # Stage quantities are a local policy, never model-proposed percentages.
            action = "early_reduce"
            ratio, percentages["reduce_pct"] = 0.7, 70.0
            move_to_entry, move_sl_to = True, "BREAKEVEN"
        if action in {"open", "reopen"}:
            lower, upper = parse_entry_range(raw)
            if lower is not None and upper is not None:
                if lower <= 0 or not math.isfinite(lower) or not math.isfinite(upper):
                    raise LLMError("Entry range must contain finite positive prices")
                numbers.update(entry_min=lower, entry_max=upper, price=(lower + upper) / 2)
        confidence = _number(data.get("confidence", 0), "confidence", maximum=1)
        leverage = data.get("leverage")
        if leverage is not None and (type(leverage) is not int or leverage < 1):
            raise LLMError("leverage must be a positive integer")
        message_id = data.get("target_message_id")
        if message_id is not None and (type(message_id) is not int or message_id < 1):
            raise LLMError("target_message_id must be a positive integer")
        targets = data.get("take_profits", [])
        if targets is None:
            targets = []
        if not isinstance(targets, list) or any(value is None for value in targets):
            raise LLMError("take_profits must be an array of positive JSON numbers")
        take_profits = tuple(_number(value, "take_profits") for value in targets)
        fingerprint = _optional_string(data, "target_fingerprint")
        reason = _optional_string(data, "reason") or ""
        allowed = _targets(context)
        issues: list[str] = []
        if context and context.get("reply_to_message_id") and action == "open":
            issues.append("A reply cannot reopen the original signal")
        reentry_confirmed = action == "reopen" and explicit_reentry(raw)
        if action == "reopen" and not reentry_confirmed:
            issues.append("Re-entry requires an explicit affirmative instruction in the current message")
        if fingerprint is not None and fingerprint not in allowed:
            issues.append("Target fingerprint was not supplied in context")
            fingerprint = None
            message_id = None
        if message_id is not None and (fingerprint is None or message_id not in allowed.get(fingerprint, set())):
            issues.append("Target message ID does not identify the supplied trade")
            message_id = None
        reply_target = (context or {}).get("reply_target_fingerprint")
        if reply_target and action not in {"ignore", "review", "open"} and fingerprint != reply_target:
            issues.append("Reply must target the trade identified by its reply chain")
        if action == "reopen" and re.search(r"回到|回落到|反弹到|反彈到|回归|回歸", raw):
            if numbers["entry_min"] is None and numbers["price"] is None:
                original_range = re.search(
                    r"(?:回到|回归|回歸)\s*(?:原(?:来|先)?(?:的)?(?:入场|进场|進場)?|入场|进场|進場)?区间",
                    raw,
                )
                target = next((row for row in (context or {}).get("managed_trades", [])
                               if row.get("fingerprint") == fingerprint), {})
                if original_range and target.get("entry_min") is not None and target.get("entry_max") is not None:
                    numbers.update(entry_min=target["entry_min"], entry_max=target["entry_max"])
                else:
                    issues.append("Conditional re-entry requires a confirmed entry price or range")
            order_type = "limit"
        if is_trading and action not in {"ignore", "review"}:
            if action in {"open", "reopen", "add"} and contract in {
                    "GOLD_USDT", "SILVER_USDT", "XAU_USDT", "XAG_USDT", "XAUUSD_USDT", "XAGUSD_USDT"}:
                issues.append("Gold and silver cannot open exposure automatically")
            if not contract:
                issues.append("Contract is missing")
            if action == "open" and not direction:
                issues.append("Opening direction is missing")
            if action in _ACTIONS - {"open", "ignore", "review"} and fingerprint is None:
                issues.append("Follow-up target is unresolved")
            if action == "reduce" and numbers["size"] is None and percentages["reduce_pct"] is None:
                issues.append("Reduction amount is missing")
            if action == "move_stop" and numbers["sl"] is None and not move_to_entry:
                issues.append("Stop destination is missing")
            if order_type == "limit" and numbers["price"] is None and numbers['entry_min'] is None:
                issues.append("Limit price is missing")
        lower, upper = numbers['entry_min'], numbers['entry_max']
        if (lower is None) != (upper is None) or (lower is not None and lower > upper):
            raise LLMError('Entry range must have ordered lower and upper bounds')
        if is_trading and action in {"open", "reopen"} and lower is not None:
            # Use one limit at the stated price or the range midpoint.
            numbers["price"] = (lower + upper) / 2
            if order_type is None:
                order_type = "limit"
        minimum, maximum = percentages["position_pct"], percentages["position_pct_max"]
        if minimum is not None and maximum is not None and minimum > maximum:
            raise LLMError("Position percentage range is inverted")
        if not is_trading:
            action, review = "ignore", False
        elif review or issues or action == "review":
            action, review = "review", True
            reason = "; ".join(filter(None, [reason, *issues]))
        return TradeIntent(
            is_trading=is_trading, action=action, contract=contract, direction=direction,
            confidence=confidence or 0.0, leverage=leverage, order_type=order_type,
            take_profits=take_profits, move_sl_to_entry=move_to_entry,
            target_fingerprint=fingerprint, target_message_id=message_id,
            requires_review=review, reason=reason, **numbers, **percentages,
            tp_level_reached=level, close_ratio=ratio, move_sl_to=move_sl_to,
            reentry_confirmed=reentry_confirmed,
            reply_target_fingerprint=reply_target,
        )
