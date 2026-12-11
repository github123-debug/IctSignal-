from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, replace
from typing import Any

from .config import Settings
from .llm import LLMError
from .trading import explain_trading_error
from .storage import SignalStore

STALE_MESSAGE_WINDOW_MS = 300_000


class MessageTrader:
    """A contextual message Agent proposes intents; local code authorizes execution."""

    def __init__(self, settings: Settings, store: SignalStore, llm: Any, executor: Any,
                 *, recognize_only: bool = False) -> None:
        self.settings, self.store, self.llm, self.executor = settings, store, llm, executor
        self.enabled = settings.auto_trade_enabled and settings.trading_enabled
        self.recognize_only = recognize_only
        self._lock = asyncio.Lock()
        self._execution_lock = asyncio.Lock()
        self._processed = self._traded = 0
        self._last_error: str | None = None
        self._last_intent = None
        self._monitor_task: asyncio.Task | None = None
        self._baseline_ms = int(time.time() * 1000)

    def status(self) -> dict[str, Any]:
        runtime_info = getattr(self.llm, "runtime_info", None)
        return {
            "enabled": self.enabled, "trading_env": self.settings.trading_env,
            "trading_exchange": getattr(self.settings, "trading_exchange", "gate"),
            "processed": self._processed, "traded": self._traded,
            "last_error": self._last_error,
            "last_intent": asdict(self._last_intent) if self._last_intent else None,
            "llm_usage": getattr(self.llm, "last_usage", {}),
            "llm_runtime": runtime_info() if callable(runtime_info) else {},
        }

    async def start(self) -> None:
        if self.enabled and self._monitor_task is None:
            self._monitor_task = asyncio.create_task(self._monitor(), name="managed-trade-monitor")

    async def stop(self) -> None:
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

    def _reply_context(self, context: dict, chat_id: int, reply_id: int, message_id: int) -> None:
        context["reply_to_message_id"] = reply_id
        context["reply"] = self.store.tg_message(chat_id, reply_id) if reply_id < message_id else None
        original = context["reply"]
        seen = {message_id}
        for _ in range(16):
            if not original or original["message_id"] in seen:
                original = None
                break
            seen.add(original["message_id"])
            parent = original.get("reply_to_message_id")
            if not parent:
                break
            if parent >= original["message_id"]:
                original = None
                break
            original = self.store.tg_message(chat_id, parent)
        else:
            original = None
        context["original_signal"] = original
        context["reply_context_complete"] = bool(
            original and str(original.get("text") or "").strip()
            and self.enabled and context.get("positions_available", False)
        )

    async def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled and not self.recognize_only:
            return {"status": "disabled"}
        text = str(message.get("text") or "").strip()
        chat_id, message_id = message.get("chat_id"), message.get("message_id")
        sent_ts = message.get("sent_ts")
        if not text or type(chat_id) is not int or type(message_id) is not int or not sent_ts:
            return {"status": "skipped", "reason": "invalid_message"}
        now = int(time.time() * 1000)
        event_ts = message.get("edited_ts") or sent_ts
        if event_ts < self._baseline_ms or now - event_ts > STALE_MESSAGE_WINDOW_MS or event_ts > now + 60_000:
            return {"status": "skipped", "reason": "historical_or_stale"}
        if message.get("edited_ts") and not message.get("reply_to_message_id"):
            return {"status": "skipped", "reason": "edited_opening"}
        if self.settings.tg_listen_chat.lstrip("-").isdigit():
            if chat_id != int(self.settings.tg_listen_chat):
                return {"status": "skipped", "reason": "other_channel"}
        async with self._lock:
            env = getattr(self.settings, "trading_scope", self.settings.trading_env)
            claimed = self.store.claim_agent_message(env, chat_id, message_id)
            if not claimed and not message.get("edited_ts"):
                return {"status": "duplicate"}
            revision_id = self.store.automation.claim_revision(env, message)
            if revision_id is None:
                return {"status": "duplicate"}
            intent = None
            model_called = False
            try:
                if self.enabled:
                    async with self._execution_lock:
                        await self.executor.reconcile()
                        context = await self.executor.context(chat_id)
                else:
                    context = {'env': env, 'chat_id': chat_id,
                               'managed_trades': self.store.managed_trades(env, chat_id)}
                history = [dict(row) for row in self.store.tg_messages(
                    limit=20, before_id=message_id, chat_id=chat_id)]
                context["history"] = list(reversed(history))
                reply_id = message.get("reply_to_message_id")
                if reply_id:
                    self._reply_context(context, chat_id, reply_id, message_id)
                    if not context["reply_context_complete"]:
                        raise LLMError("Reply context incomplete: original signal or exchange position unavailable")
                model_called = True
                intent = await self.llm.classify(text, context=context)
                if message.get("edited_ts") and intent.action in {"open", "add"}:
                    intent = replace(intent, action="review", requires_review=True,
                                     reason="Edited replies cannot open or add exposure")
                self._processed += 1
                self._last_intent = intent
                if not intent.is_trading or intent.action == "ignore":
                    result = {"status": "ignored"}
                elif intent.requires_review or intent.confidence < self.settings.auto_trade_min_confidence:
                    result = {"status": "review", "reason": intent.reason or "Low confidence or incomplete instruction"}
                elif not self.enabled:
                    result = {'status': 'identified', 'reason': '交易开关关闭：已识别并记录，未提交交易所'}
                else:
                    async with self._execution_lock:
                        await self.executor.reconcile()
                        result = await self.executor.execute(f"tg:{chat_id}:{message_id}", intent)
                if result.get("status") == "success":
                    self._traded += 1
                if result.get("status") in {"success", "pending", "open", "closed", "cancelled", "identified", "missed"}:
                    self._last_error = None
                if result.get("status") in {"error", "unknown", "review"}:
                    self._last_error = explain_trading_error(
                        result.get("error") or result.get("reason") or result["status"]
                    )
            except asyncio.CancelledError:
                # Persistent 'processing' is intentionally not replayed after a crash.
                raise
            except Exception as exc:
                self._last_error = explain_trading_error(
                    str(exc) if isinstance(exc, LLMError) else type(exc).__name__
                )
                result = {"status": "error", "error": self._last_error}
            if intent is not None and intent.is_trading:
                self.store.save_channel_trade_record(env, message, asdict(intent),
                    recognition_status='review' if intent.requires_review else 'identified',
                    execution_status=result['status'],
                    reason=str(result.get('reason') or result.get('error') or ''))
            self.store.finish_agent_message(env, chat_id, message_id, result["status"],
                                            asdict(intent) if intent else None, result,
                                            llm_metadata=getattr(self.llm, "last_usage", {}) if model_called else {})
            self.store.automation.finish(revision_id, result, asdict(intent) if intent else None)
            self.store.record_trade_log(env, "agent_decision", intent.contract if intent else "",
                {"chat_id": chat_id, "message_id": message_id, "intent": asdict(intent) if intent else None},
                status=result["status"], message=str(result.get("reason") or result.get("error") or ""))
            return result
