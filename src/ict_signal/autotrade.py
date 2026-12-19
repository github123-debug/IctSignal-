from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import asdict, replace
from typing import Any

from .config import Settings
from .llm import LLMError
from .trade_records import explicit_reentry
from .trading import explain_trading_error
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
        if not self.enabled:
            return
        async with self._execution_lock:
            if self._monitor_task is not None:
                return
            await self.executor.check_open_stops()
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
                             message_id: int, message_text: str = "") -> None:
        context["reply_to_message_id"] = reply_id
        context["reply"] = self.store.tg_message(chat_id, reply_id) if reply_id < message_id else None
        if context["reply"] is not None:
            context["reply"] = dict(context["reply"])
        original = context["reply"]
        seen = {message_id}
        trades = context.get("managed_trades", [])
        targets = {}
        for row in trades:
            for alias in row.get("alias_message_ids", [row.get("message_id")]):
                if type(alias) is int:
                    targets.setdefault(alias, row)
        target = targets.get(reply_id)
        chain_text: list[str] = [message_text]
        for _ in range(16):
            if not original or original["message_id"] in seen:
                break
            parent_text = str(original.get("text") or "")
            chain_text.append(parent_text)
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
                context["reply_context_complete"] = False
                return
            refresh = getattr(getattr(self, "executor", None), "refresh_reply_target", None)
            if callable(refresh):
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
        if not self.enabled:
            return
        async with self._lock:
            async with self._execution_lock:
                for message_id in message_ids:
                    result = await self.executor.cancel_deleted_message(chat_id, message_id)
                    if result and result.get("status") == "cancelled":
                        self._last_error = None

    async def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled and not self.recognize_only:
            return {"status": "disabled"}
        text = str(message.get("text") or "").strip()
        chat_id, message_id = message.get("chat_id"), message.get("message_id")
        sent_ts = message.get("sent_ts")
        if not text or type(chat_id) is not int or type(message_id) is not int or not sent_ts:
            return {"status": "skipped", "reason": "invalid_message"}
        event_ts = message.get("edited_ts") or sent_ts
        if event_ts < self._baseline_ms or _expired(event_ts):
            return {"status": "skipped", "reason": "historical_or_stale"}
        if message.get("edited_ts") and not message.get("reply_to_message_id"):
            return {"status": "skipped", "reason": "edited_opening"}
        if self.settings.tg_listen_chat.lstrip("-").isdigit():
            if chat_id != int(self.settings.tg_listen_chat):
                return {"status": "skipped", "reason": "other_channel"}
        async with self._lock:
            if _expired(event_ts):
                return {"status": "skipped", "reason": "historical_or_stale"}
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
                reply_id = message.get("reply_to_message_id")
                if self.enabled:
                    async with self._execution_lock:
                        if reply_id:
                            context = await self.executor.context(chat_id, reconcile=False)
                        else:
                            await self.executor.reconcile()
                            context = await self.executor.context(chat_id)
                else:
                    context = {'env': env, 'chat_id': chat_id,
                               'managed_trades': self.store.managed_trades(env, chat_id)}
                history = [dict(row) for row in self.store.tg_messages(
                    limit=20, before_id=message_id, chat_id=chat_id)]
                context["history"] = list(reversed(history))
                if reply_id:
                    await self._reply_context(context, chat_id, reply_id, message_id, text)
                    if not context["reply_context_complete"]:
                        raise LLMError("Reply context incomplete: original signal or exchange position unavailable")
                model_called = True
                intent = await self.llm.classify(text, context=context)
                if message.get("edited_ts") and intent.action in {"open", "reopen", "add"}:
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
                        if _expired(event_ts):
                            result = {"status": "review", "reason": "消息在等待识别或账户核对期间已过期，未执行"}
                        else:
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
