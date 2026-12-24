from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import asdict, replace
from typing import Any

from .config import Settings
from .llm import LLMClient, LLMError
from .trade_records import explicit_reentry, signal_preview_issues
from .rules import classify_rule
from .trading import SignalDeadline, TradeIntent, signal_deadline
from .storage import SignalStore

STALE_MESSAGE_WINDOW_MS = 300_000


def _expired(event_ts: int) -> bool:
    now = int(time.time() * 1000)
    return now - event_ts > STALE_MESSAGE_WINDOW_MS or event_ts > now + 60_000


class MessageTrader:
    """A contextual message Agent proposes intents; local code authorizes execution."""

    def __init__(self, settings: Settings, store: SignalStore, llm: Any, executor: Any,
                 *, recognize_only: bool = False) -> None:
        self.settings, self.store, self.llm, self.executor = settings, store, llm, executor
        self.env = getattr(settings, "trading_scope", getattr(settings, "trading_env", "demo"))
        self.enabled = settings.auto_trade_enabled and settings.trading_enabled and not recognize_only
        self.recognize_only = recognize_only
        self._execution_lock = asyncio.Lock()
        self._processed = self._traded = 0
        self._last_error: str | None = None
        self._last_intent = None
        self._monitor_task: asyncio.Task | None = None
        self._worker_task = None
        self._jobs = set()
        self._last_usage = {}
        self.on_execution = None
        self._baseline_ms = int(time.time() * 1000)

    def status(self) -> dict[str, Any]:
        runtime_info = getattr(self.llm, "runtime_info", None)
        return {
            "enabled": self.enabled, "trading_env": self.settings.trading_env,
            "trading_exchange": getattr(self.settings, "trading_exchange", "gate"),
            "processed": self._processed, "traded": self._traded,
            "last_error": self._last_error,
            "last_intent": asdict(self._last_intent) if self._last_intent else None,
            "llm_usage": self._last_usage,
            "llm_runtime": runtime_info() if callable(runtime_info) else {},
        }

    async def start(self) -> None:
        if getattr(self.store, 'automation', None) is not None and self._worker_task is None:
            self.store.automation.recover_interrupted(self.env)
            self._worker_task = asyncio.create_task(self._consume(), name="channel-inbox-worker")
        if not self.enabled or self.executor is None:
            return
        async with self._execution_lock:
            if self._monitor_task is not None:
                return
            await self.executor.check_open_stops()
            self._monitor_task = asyncio.create_task(self._monitor(), name="managed-trade-monitor")

    async def _consume(self) -> None:
        # Admission follows inbox order. Independent recognition prevents one slow
        # model call from holding up a later local close/reduce instruction.
        while True:
            if len(self._jobs) < 8:
                item = self.store.automation.next_message(self.env)
                if item:
                    job = asyncio.create_task(self._process(item['payload'], item['id']))
                    self._jobs.add(job)
                    job.add_done_callback(self._job_finished)
                    await asyncio.sleep(0)
                    continue
            await asyncio.sleep(0.05)

    def _job_finished(self, job: asyncio.Task) -> None:
        self._jobs.discard(job)
        if not job.cancelled() and job.exception():
            self._last_error = f"收件箱处理异常 {type(job.exception()).__name__}，请核对持仓"

    async def reclassify(self, inbox_id: int) -> dict:
        row = self.store.connection.execute('SELECT * FROM channel_inbox WHERE id=? AND env=?',
            (inbox_id, self.settings.trading_scope)).fetchone()
        if row is None:
            raise ValueError('消息记录不存在')
        if row['status'] in {'queued', 'processing'}:
            raise ValueError('消息正在处理中')
        return await self._process(json.loads(row['payload']), inbox_id, manual=True)

    async def stop(self) -> None:
        if self._worker_task:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        self._jobs.clear()
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None

    async def _monitor(self) -> None:
        while True:
            try:
                async with self._execution_lock:
                    await self.executor.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"Trade monitor: {type(exc).__name__}"
            await asyncio.sleep(max(3, min(5, self.settings.auto_trade_monitor_seconds)))

    @staticmethod
    def _signal_code(text: str) -> str | None:
        match = re.search(r"(?<![A-Za-z0-9])(\d{4}-\d{2})(?!\d)", text)
        return match.group(1) if match else None

    @staticmethod
    def _trade_source(store: Any, trade: dict) -> dict:
        source = store.tg_message(int(trade["chat_id"]), int(trade["message_id"]))
        if source:
            source = dict(source)
        else:
            source = {"chat_id": trade["chat_id"], "message_id": trade["message_id"],
                      "text": trade.get("source_text") or "", "sent_ts": trade.get("submitted_at")}
        if not source.get("text"):
            source["text"] = trade.get("source_text") or ""
        return source

    async def _reply_context(self, context: dict, chat_id: int, reply_id: int,
                             message_id: int, message_text: str = "", *, refresh_live: bool = True) -> None:
        context["reply_to_message_id"] = reply_id
        context["reply"] = self.store.tg_message(chat_id, reply_id) if reply_id < message_id else None
        if context["reply"] is not None:
            context["reply"] = dict(context["reply"])
        original = context["reply"]
        seen = {message_id}
        trades = context.get("managed_trades", [])
        targets, ambiguous = {}, set()
        for row in trades:
            for alias in row.get("alias_message_ids", [row.get("message_id")]):
                if type(alias) is int:
                    previous = targets.setdefault(alias, row)
                    if previous.get("fingerprint") != row.get("fingerprint"):
                        ambiguous.add(alias)
        if reply_id <= 0 or reply_id >= message_id or reply_id in ambiguous:
            context["reply_ambiguous"] = True
            context["reply_context_complete"] = False
            return
        target = targets.get(reply_id)
        chain_text: list[str] = [message_text]
        for _ in range(16):
            if not original or original["message_id"] in seen:
                break
            parent_text = str(original.get("text") or "")
            chain_text.append(parent_text)
            if original["message_id"] in ambiguous:
                context["reply_ambiguous"] = True
                context["reply_context_complete"] = False
                return
            target = target or targets.get(int(original["message_id"]))
            # A numbered signal can itself reply to an older trade. Never inherit
            # that ancestor's position if the nearer signal was not executed.
            if target is not None or self._signal_code(parent_text):
                break
            seen.add(original["message_id"])
            parent = original.get("reply_to_message_id")
            if not parent:
                break
            if parent >= original["message_id"]:
                context["reply_ambiguous"] = True
                break
            parent_message = self.store.tg_message(chat_id, int(parent))
            original = dict(parent_message) if parent_message else None

        active = [row for row in trades if row.get("status") not in {"closed", "cancelled", "error", "missed"}]
        if target is None:
            reference = "\n".join(text for text in chain_text if text)
            code = self._signal_code(reference)
            if code:
                code_matches = [row for row in active
                                if row.get("signal_code") == code
                                or code in str(row.get("source_text") or "")]
                if len(code_matches) == 1:
                    target = code_matches[0]
            if target is None and not code:
                symbols = set()
                for row in active:
                    base = str(row.get("contract") or "").replace("_USDT", "").replace("USDT", "")
                    if base and re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?:_?USDT)?(?![A-Za-z0-9])",
                                          reference, re.IGNORECASE):
                        live = row.get("live_position")
                        try:
                            size = float(live.get("size")) if isinstance(live, dict) else 0
                        except (TypeError, ValueError):
                            size = 0
                        if math.isfinite(size) and size != 0:
                            symbols.add(row["fingerprint"])
                symbol_matches = [row for row in active if row.get("fingerprint") in symbols]
                if len(symbol_matches) == 1:
                    target = symbol_matches[0]

        if target is not None:
            current_code = self._signal_code(message_text)
            target_code = target.get("signal_code") or self._signal_code(str(target.get("source_text") or ""))
            if current_code and current_code != target_code and not explicit_reentry(message_text):
                context["original_signal"] = original
                context["reply_context_complete"] = False
                return
            refresh = getattr(getattr(self, "executor", None), "refresh_reply_target", None)
            if refresh_live and callable(refresh):
                try:
                    refreshed = await refresh(target["fingerprint"])
                except Exception:
                    refreshed = None
                if isinstance(refreshed, dict) and refreshed.get("state"):
                    target = refreshed["state"]
                    target["live_position"] = refreshed.get("position")
                    context["managed_trades"] = [
                        target if row.get("fingerprint") == target.get("fingerprint") else row
                        for row in trades
                    ]
                elif refreshed is None:
                    target = {**target, "live_position": {"error": "Target position refresh failed"}}
            context["reply_target_fingerprint"] = target.get("fingerprint")
            original = self._trade_source(self.store, target)
        context["original_signal"] = original
        live = target.get("live_position") if target else None
        try:
            live_size = float(live.get("size")) if isinstance(live, dict) else 0
        except (TypeError, ValueError):
            live_size = 0
        has_live_truth = isinstance(live, dict) and "size" in live and not live.get("error")
        context["reply_position_available"] = has_live_truth
        context["reply_context_complete"] = bool(
            target and str((original or {}).get("text") or "").strip()
            and self.enabled and has_live_truth and math.isfinite(live_size)
        )

    async def handle_deleted_messages(self, chat_id: int, message_ids: tuple[int, ...]) -> None:
        if not self.enabled or self.executor is None:
            return
        async with self._execution_lock:
            for message_id in message_ids:
                result = await self.executor.cancel_deleted_message(chat_id, message_id)
                if result and result.get("status") == "cancelled":
                    self._last_error = None

    async def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        """Process a direct submission using the same claim and safety gates as the worker."""
        message = dict(message)
        legacy = message.pop("_legacy_callback", False)
        if any(type(message.get(key)) is not int for key in ("chat_id", "message_id")):
            return {"status": "skipped", "reason": "invalid_message"}
        item_id = self.store.automation.claim_revision(self.env, message)
        if item_id is None:
            return {"status": "duplicate"}
        return await self._process(message, item_id, legacy=legacy)

    async def _context(self, message: dict, *, live: bool) -> dict:
        chat, mid = message["chat_id"], message["message_id"]
        if live:
            context = await self.executor.context(chat, reconcile=False)
        else:
            context = {"env": self.env, "chat_id": chat, "managed_trades": self.store.managed_trades(self.env, chat)}
        history = self.store.tg_messages(limit=20, before_id=mid, chat_id=chat)
        context["history"] = [dict(row) for row in reversed(history)]
        if message.get("reply_to_message_id"):
            await self._reply_context(context, chat, message["reply_to_message_id"], mid,
                                      message.get("text") or "", refresh_live=live)
        return context

    @staticmethod
    def _validate_intent(intent: TradeIntent, context: dict, message: dict, *, from_rule: bool = False) -> TradeIntent:
        issues = []
        if message.get("edited_ts") and intent.action in {"open", "reopen", "add"}:
            issues.append("编辑消息禁止开仓或加仓")
        if intent.action in {"open", "reopen"}:
            if intent.contract.split("_")[0] in {"XAU", "XAG", "XAUUSD", "XAGUSD", "GOLD", "SILVER"}:
                issues.append("黄金白银禁止自动开仓")
            payload = asdict(intent)
            payload["entry_min"] = intent.entry_min or intent.price
            payload["entry_max"] = intent.entry_max or intent.price
            payload["take_profits"] = intent.take_profits or ([intent.tp] if intent.tp else [])
            if payload["entry_min"] and payload["entry_max"] and intent.sl:
                issues.extend(signal_preview_issues(payload))
        if intent.is_trading and intent.action not in {"ignore", "review", "open"}:
            matches = [row for row in context.get("managed_trades", [])
                       if intent.target_fingerprint and row.get("fingerprint") == intent.target_fingerprint]
            if len(matches) != 1 or matches[0].get("contract") != intent.contract:
                issues.append("无法定位唯一目标或合约不符")
        if context.get("reply_to_message_id") and intent.is_trading and intent.action != "review":
            if intent.action == "open":
                if not from_rule or intent.target_fingerprint or intent.reply_target_fingerprint:
                    issues.append("回复开仓需由本地规则确认独立的新信号")
            elif (not context.get("reply_context_complete")
                    or intent.target_fingerprint != context.get("reply_target_fingerprint")):
                issues.append("回复链或目标持仓不完整")
        if issues:
            return replace(intent, action="review", requires_review=True,
                           reason="；".join(filter(None, [intent.reason, *issues])))
        return intent

    def _withdrawn(self, message: dict) -> bool:
        chat, mid = message["chat_id"], message["message_id"]
        if self.store.tg_get_state(f"deleted:{chat}:{mid}") or self.store.message_was_cleared(chat, mid):
            return True
        current = self.store.tg_message(chat, mid)
        if current and current.get("edited_ts") and (
                not message.get("edited_ts") or current.get("text") != message.get("text")):
            return True
        if message.get("grouped_id"):
            return bool(self.store.connection.execute(
                "SELECT 1 FROM tg_messages m JOIN tg_state s ON s.key='deleted:'||m.chat_id||':'||m.message_id "
                "WHERE m.chat_id=? AND m.grouped_id=? LIMIT 1", (chat, message["grouped_id"])).fetchone())
        return False

    @staticmethod
    def _expiry(text: str, intent: TradeIntent | None) -> dict:
        reason = "消息已超过五分钟有效期或时间异常，未执行"
        if (intent and intent.action in {"close", "close_all", "reduce", "early_reduce", "take_profit_step",
                                         "move_stop", "update_params"}) or re.search(
                r"全平|清仓|平仓|平掉|出局|离场|减仓|减持|先吃|止损|止盈|保本|保护|tp\s*\d|close|reduce|stop", text, re.I):
            reason += "，需人工核对持仓"
        return {"status": "expired", "reason": reason}

    async def _decide(self, message: dict, intent: TradeIntent, *, manual: bool) -> dict:
        if _expired(message["sent_ts"]):
            return self._expiry(message.get("text") or "", intent)
        if not intent.is_trading or intent.action == "ignore":
            return {"status": "ignored", "reason": intent.reason or "无交易指令"}
        if intent.requires_review or intent.action == "review" or intent.confidence < self.settings.auto_trade_min_confidence:
            return {"status": "review", "reason": intent.reason or "置信度不足或指令不完整"}
        if manual or not self.enabled or self.executor is None:
            return {"status": "identified", "reason": "仅识别并记录，未提交交易所"}
        async with self._execution_lock:
            if _expired(message["sent_ts"]):
                return self._expiry(message.get("text") or "", intent)
            await self.executor.reconcile()
            if self._withdrawn(message):
                return {"status": "review", "reason": "原消息已删除或变更，未执行"}
            if _expired(message["sent_ts"]):
                return self._expiry(message.get("text") or "", intent)
            deadline = SignalDeadline(message["sent_ts"] + STALE_MESSAGE_WINDOW_MS)
            token = signal_deadline.set(deadline)
            try:
                result = await self.executor.execute(f"tg:{message['chat_id']}:{message['message_id']}", intent)
                return self._expiry(message.get("text") or "", intent) if deadline.rejected else result
            except Exception as exc:
                if deadline.rejected:
                    return self._expiry(message.get("text") or "", intent)
                return {"status": "unknown", "reason": f"提交结果未知 ({type(exc).__name__})，需人工核对持仓"}
            finally:
                signal_deadline.reset(token)
                if self.on_execution:
                    self.on_execution()

    async def _process(self, message: dict, item_id: int, *, manual: bool = False, legacy: bool = False) -> dict:
        text = str(message.get("text") or "").strip()
        chat, mid = message["chat_id"], message["message_id"]
        sent = message.get("sent_ts") or 0
        metadata = {"source": "rule", "attempts": 0, "elapsed_ms": 0}
        intent = None
        model_called = False
        try:
            target = self.settings.tg_listen_chat
            if target.lstrip("-").isdigit() and chat != int(target):
                result = {"status": "ignored", "reason": "非当前监听频道"}
            elif _expired(sent) and not manual:
                intent = classify_rule(text)
                result = self._expiry(text, intent)
            elif not manual and self._withdrawn(message):
                result = {"status": "review", "reason": "原消息已删除或变更，未执行"}
            else:
                # Manual review must not call reconcile or refresh_reply_target. Both
                # may change managed orders, even without a call to execute().
                live = self.enabled and self.executor is not None and not manual
                context = await self._context(message, live=live)
                intent = classify_rule(text, context)
                # Explicit legacy callbacks retain their configured model for
                # entries and compound notices. Dashboard admission never uses it.
                if (legacy and self.llm and intent and intent.action in {"open", "early_reduce"}
                        and not (intent.action == "open" and message.get("reply_to_message_id"))
                        and (not message.get("reply_to_message_id") or context.get("reply_context_complete"))):
                    intent = None
                if intent is None and message.get("reply_to_message_id") and not context.get("reply_context_complete"):
                    intent = TradeIntent(True, "review", "", requires_review=True, reason="无法唯一核实回复目标或持仓")
                if intent is None:
                    if not self.llm:
                        metadata["source"] = None
                        raise LLMError("LLM 未配置，规则无法确定，未执行")
                    remaining = (sent + STALE_MESSAGE_WINDOW_MS) / 1000 - time.time()
                    budget = 90 if manual else min(90, remaining)
                    if budget <= 0:
                        raise LLMError("消息已过期")
                    model_called = True
                    if isinstance(self.llm, LLMClient):
                        intent = await self.llm.classify(text, context=context, budget_seconds=budget)
                    else:
                        async with asyncio.timeout(budget):
                            intent = await self.llm.classify(text, context=context)
                intent = self._validate_intent(intent, context, message, from_rule=not model_called)
                result = await self._decide(message, intent, manual=manual)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
            result = self._expiry(text, intent) if _expired(sent) and not manual else {"status": "error", "error": reason}
        if model_called:
            metadata = {"source": "llm", "attempts": 1, "elapsed_ms": 0, **getattr(self.llm, "last_usage", {})}
            self._last_usage = metadata
        payload = asdict(intent) if intent else None
        if manual:
            self.store.automation.save_reclassification(item_id, result, payload, metadata)
            return result
        self._processed += 1
        self._last_intent = intent
        status = result["status"]
        reason = str(result.get("reason") or result.get("error") or "")
        if status == "success":
            self._traded += 1
        self._last_error = reason if status in {"error", "unknown", "review"} else None
        if status in {"error", "unknown"} or "需人工核对持仓" in reason:
            self.store.automation.alert(self.env, f"message:{item_id}", f"#{mid} {reason}")
        self.store.automation.finish(item_id, result, payload, metadata=metadata)
        # Keep the legacy decision view for existing dashboards. The inbox is
        # authoritative for revision history, processing state and expiry.
        self.store.claim_agent_message(self.env, chat, mid)
        decision_status = "review" if legacy and status == "expired" else status
        self.store.finish_agent_message(self.env, chat, mid, decision_status, payload, result, llm_metadata=metadata)
        self.store.save_channel_trade_record(
            self.env, message, payload or {},
            recognition_status="error" if intent is None else "review" if intent.requires_review else "identified",
            execution_status="not_submitted" if status in {"ignored", "identified", "expired"} else status,
            reason=reason)
        self.store.record_trade_log(self.env, "agent_decision", intent.contract if intent else "",
            {"chat_id": chat, "message_id": mid, "intent": payload}, status=status, message=reason)
        return result
