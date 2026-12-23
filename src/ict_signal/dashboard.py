from __future__ import annotations

import asyncio
import inspect
import hashlib
import json
import logging
import mimetypes
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .storage import SignalStore
from .tg_listener import TelegramGroupListener, session_file
from .trading import GateFuturesClient, TradingError, contract_name, symbol_name, explain_trading_error
from .managed_execution import ManagedTradeExecutor
from .llm import LLMClient
from .autotrade import MessageTrader
from .trade_history import csv_content, fetch_history, history_summary, sync_history
from .maintenance import (
    MaintenanceError, REVIEW_CONFIRMATION, check_managed_review, clear_history,
    pending_managed_reviews, pending_trade_warnings, reset_database, resolve_managed_review,
)


UTC = timezone.utc
WEB_DIR = Path(__file__).with_name("web")
LOGGER = logging.getLogger(__name__)


def _ts_iso(value: int | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(value / 1000, UTC).isoformat().replace("+00:00", "Z")


class DashboardData:
    def __init__(self, settings: Settings, workspace: Path) -> None:
        self.settings = settings
        self.workspace = workspace
        self.database = (
            settings.database_path
            if settings.database_path.is_absolute()
            else workspace / settings.database_path
        )
        self.listener: TelegramGroupListener | None = None
        self.store: SignalStore | None = None
        self.trade_client: GateFuturesClient | None = None
        self.trader: MessageTrader | None = None
        self._maintenance_lock = asyncio.Lock()
        self.history_wake = asyncio.Event()
        self.history_task = None
        self.history_error: str | None = None
        self._history_lock = asyncio.Lock()

    def history_key(self) -> str:
        return hashlib.sha256(self.settings.trading_api_key.encode()).hexdigest()

    def history_scope(self) -> str | None:
        return self.store.history_scope_for_key(self.settings.trading_scope, self.history_key()) if self.store else None

    def _sync_local_history(self) -> dict:
        # Create both the HTTP transport and its event loop in this thread.
        async def synchronize(store: SignalStore) -> dict:
            settings = self.settings
            env, key = settings.trading_scope, self.history_key()
            scope = store.history_scope_for_key(env, key)
            owns_client = bool(settings.trading_api_key and settings.trading_api_secret)
            client = GateFuturesClient(
                settings.trading_base_url, settings.trading_api_key, settings.trading_api_secret,
                read_only=True, proxy=settings.trading_proxy or None) if owns_client else self.trade_client
            try:
                account = await client.get_account()
                if account.get("user") in (None, ""):
                    raise ValueError("Account identity unavailable")
                scope = f'{settings.trading_exchange}:{settings.trading_env}:{account["user"]}'
                store.bind_history_key(env, key, scope)
                result = await sync_history(store, client, env=env, account_scope=scope)
                return {**result, "account_scope": scope}
            except Exception as exc:
                error = f"历史同步失败 ({type(exc).__name__})"
                if scope:
                    store.save_trade_history_sync_state(scope, status="failed", error=error)
                return {"status": "failed", "error": error}
            finally:
                if owns_client:
                    await client.close()

        with SignalStore(self.database) as store:
            return asyncio.run(synchronize(store))

    async def sync_history_once(self) -> dict:
        async with self._history_lock:
            job = asyncio.create_task(asyncio.to_thread(self._sync_local_history))
            try:
                result = await asyncio.shield(job)
            except asyncio.CancelledError:
                await asyncio.gather(job, return_exceptions=True)
                raise
            except Exception as exc:
                result = {"status": "failed", "error": f"历史同步失败 ({type(exc).__name__})"}
            self.history_error = result.get("error")
            return result

    async def history_loop(self):
        while True:
            await self.history_wake.wait()
            self.history_wake.clear()
            await self.sync_history_once()
            try:
                await asyncio.wait_for(self.history_wake.wait(), timeout=60)
            except TimeoutError:
                self.history_wake.set()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def config(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "tg_listen_enabled": settings.tg_listen_enabled,
            "tg_chat": settings.tg_listen_chat or "未指定",
            "tg_api_configured": bool(settings.tg_api_id and settings.tg_api_hash),
            "tg_session_configured": session_file(
                settings, self.workspace
            ).exists(),
            "tg_proxy_configured": bool(settings.tg_proxy),
            "trading_enabled": settings.trading_enabled,
            "trading_exchange": settings.trading_exchange,
            "trading_env": settings.trading_env,
            "trading_api_configured": bool(settings.trading_api_key and settings.trading_api_secret),
            "trading_proxy_configured": bool(settings.trading_proxy),
            "llm_configured": settings.llm_configured,
            "auto_trade_enabled": settings.auto_trade_enabled,
            "auto_trade_real_enabled": settings.auto_trade_real_enabled,
            "auto_trade_size_mode": settings.auto_trade_size_mode,
            "auto_trade_fixed_margin_usdt": settings.auto_trade_fixed_margin_usdt,
            "auto_trade_size": settings.auto_trade_size,
            "auto_trade_leverage": settings.auto_trade_leverage,
            "auto_trade_default_margin_usdt": settings.auto_trade_default_margin_usdt,
            "auto_trade_max_leverage": settings.auto_trade_max_leverage,
            "auto_trade_max_total_risk_pct": settings.auto_trade_max_total_risk_pct,
            "auto_trade_max_daily_loss_pct": settings.auto_trade_max_daily_loss_pct,
        }

    def trade_status(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "enabled": settings.trading_enabled,
            "exchange": settings.trading_exchange,
            "env": settings.trading_env,
            "margin_mode": "cross",
            "base_url": settings.trading_base_url,
            "key_configured": bool(settings.trading_api_key and settings.trading_api_secret),
            "proxy_configured": bool(settings.trading_proxy),
            "account_read_enabled": bool(settings.trading_api_key and settings.trading_api_secret),
            "read_only": not settings.trading_enabled,
            "auto_trade_enabled": settings.auto_trade_enabled,
            "auto_trade_real_enabled": settings.auto_trade_real_enabled,
            "llm_configured": settings.llm_configured,
            "llm_model": settings.llm_model or "",
            "auto_trade": {
                "size_mode": settings.auto_trade_size_mode,
                "fixed_margin_usdt": settings.auto_trade_fixed_margin_usdt,
                "size": settings.auto_trade_size,
                "leverage": settings.auto_trade_leverage,
                "default_margin_usdt": settings.auto_trade_default_margin_usdt,
                "tp_pct": settings.auto_trade_tp_pct,
                "sl_pct": settings.auto_trade_sl_pct,
                "max_positions": settings.auto_trade_max_positions,
                "max_total_risk_pct": settings.auto_trade_max_total_risk_pct,
                "max_daily_loss_pct": settings.auto_trade_max_daily_loss_pct,
            },
        }

    def trade_auto(self) -> dict[str, Any]:
        settings = self.settings
        scope = settings.trading_scope
        rows = self.store.managed_trades(scope) if self.store else []
        for row in rows:
            if row.get("error"):
                row["error"] = explain_trading_error(row["error"])
        configured_chat = settings.tg_listen_chat.strip()
        chat_id = int(configured_chat) if configured_chat.lstrip("-").isdigit() else None
        if chat_id is None and self.listener is not None:
            chat_id = self.listener.status().get("chat_id")
        decisions = self.store.recent_agent_decisions(scope, chat_id=chat_id) if self.store else []
        managed_by_message = {(row.get("chat_id"), row.get("message_id")): row for row in rows}
        trader_status = self.trader.status() if self.trader else None
        if trader_status and trader_status.get("last_error"):
            trader_status["last_error"] = explain_trading_error(trader_status["last_error"])
        for decision in decisions:
            try:
                result = json.loads(decision.get("result") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(result, dict):
                continue
            managed = managed_by_message.get((decision.get("chat_id"), decision.get("message_id")))
            if managed is not None:
                decision["initial_status"] = decision["status"]
                decision["status"] = managed["status"]
                result.update(status=managed["status"], state=managed)
                result.pop("error", None)
                result.pop("reason", None)
                if managed.get("error"):
                    result["reason"] = managed["error"]
                decision["result"] = json.dumps(result, ensure_ascii=False)
            if isinstance(result, dict) and (result.get("error") or result.get("reason")):
                key = "error" if result.get("error") else "reason"
                result[key] = explain_trading_error(result[key])
                decision["result"] = json.dumps(result, ensure_ascii=False)
        if trader_status is not None and not trader_status.get("last_error"):
            for decision in decisions:
                if decision.get("status") in {"ignored", "processing"}:
                    continue
                if decision.get("status") not in {"error", "review", "unknown"}:
                    break
                try:
                    result = json.loads(decision.get("result") or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(result, dict) and (result.get("error") or result.get("reason")):
                    trader_status["last_error"] = f"#{decision['message_id']} · " + explain_trading_error(
                        result.get("error") or result.get("reason")
                    )
                    break
        return {
            "enabled": settings.auto_trade_enabled,
            "trading_exchange": settings.trading_exchange,
            "trading_env": settings.trading_env,
            "llm_configured": settings.llm_configured,
            "trader": trader_status,
            "open_trades": [row for row in rows if row["status"] not in {"closed", "cancelled", "missed"}],
            "decisions": decisions,
        }

    def trade_log(self, limit: int = 100) -> list[dict[str, Any]]:
        if self.store is None:
            return []
        return [dict(row) for row in self.store.recent_trade_log(limit)]

    def tg_status(self) -> dict[str, Any]:
        if self.listener is None:
            return {
                "enabled": self.settings.tg_listen_enabled,
                "configured": False,
                "session_present": False,
                "state": "disabled"
                if not self.settings.tg_listen_enabled
                else "stopped",
                "connected": False,
                "authorized": False,
                "running": False,
                "chat": self.settings.tg_listen_chat,
                "chat_id": None,
                "chat_title": "",
                "proxy_configured": bool(self.settings.tg_proxy),
                "last_error": None,
                "last_message_at": None,
                "message_count": 0,
                "today_count": 0,
                "started_at": None,
            }
        return self.listener.status()

    def tg_messages(
        self,
        limit: int = 200,
        before_id: int | None = None,
        chat_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        with self._connect() as connection:
            query = "SELECT * FROM tg_messages"
            clauses: list[str] = []
            params: list[object] = []
            if chat_id is not None:
                clauses.append("chat_id = ?")
                params.append(chat_id)
            if before_id is not None:
                clauses.append("message_id < ?")
                params.append(before_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY message_id DESC LIMIT ?"
            params.append(limit)
            try:
                rows = connection.execute(query, params).fetchall()
            except sqlite3.OperationalError:
                return []
        return [
            {
                "chat_id": row["chat_id"],
                "message_id": row["message_id"],
                "sender_id": row["sender_id"],
                "sender_name": row["sender_name"],
                "sender_username": row["sender_username"],
                "sent_at": _ts_iso(row["sent_ts"]),
                "text": row["text"],
                "media_type": row["media_type"],
                "media_name": row["media_name"],
                "media_url": (
                    f"/api/tg/media/{int(row['chat_id'])}/{int(row['message_id'])}"
                    if row["media_type"] in {"photo", "sticker", "gif"} else None
                ),
                "reply_to": row["reply_to_message_id"],
                "edited_at": _ts_iso(row["edited_ts"]),
                "is_outgoing": bool(row["is_outgoing"]),
            }
            for row in rows
        ]

    async def tg_media_file(self, chat_id: int, message_id: int) -> Path | None:
        """Return a cached Telegram attachment, fetching it when the listener is live."""
        listener = self.listener
        if listener is None:
            return None
        return await listener.ensure_media(int(chat_id), int(message_id))

def create_app(settings: Settings, workspace: Path | None = None) -> FastAPI:
    root = (workspace or Path.cwd()).resolve()
    data = DashboardData(settings, root)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logging.getLogger("telethon").setLevel(logging.WARNING)
        store = SignalStore(data.database)
        if settings.trading_api_key:
            store.history_source_key = (settings.trading_scope, data.history_key())
        data.store = store
        listener = TelegramGroupListener(settings, store, root)
        data.listener = listener
        await listener.start_media_cleanup()
        llm_client: LLMClient | None = None
        if settings.trading_api_key and settings.trading_api_secret:
            data.trade_client = GateFuturesClient(
                settings.trading_base_url, settings.trading_api_key,
                settings.trading_api_secret, read_only=not settings.trading_enabled,
                proxy=settings.trading_proxy or None,
            )
        if settings.llm_configured:
            llm_client = LLMClient(
                settings.llm_base_url, settings.llm_api_key, settings.llm_model,
                timeout=settings.llm_timeout_seconds, total_budget_seconds=settings.llm_total_budget_seconds,
                proxy=settings.llm_proxy or None,
                fallback_base_url=settings.llm_fallback_base_url,
                fallback_api_key=settings.llm_fallback_api_key,
                fallback_model=settings.llm_fallback_model,
            )
        executor = ManagedTradeExecutor(settings, store, data.trade_client) if data.trade_client else None
        data.trader = MessageTrader(settings, store, llm_client, executor,
                                    recognize_only=not settings.auto_trade_enabled or not settings.trading_enabled)
        listener.set_deleted_handler(data.trader.handle_deleted_messages)
        await data.trader.start()
        if settings.trading_api_key and settings.trading_api_secret:
            data.trader.on_execution = data.history_wake.set
            data.history_wake.set()
            data.history_task = asyncio.create_task(data.history_loop(), name='exchange-history-sync')
        # Existing messages are journaled for display only, never replayed into execution.
        from .trade_records import record_channel_signal
        configured_chat = settings.tg_listen_chat.strip()
        chat_id = int(configured_chat) if configured_chat.lstrip('-').isdigit() else None
        for saved_message in store.tg_messages(limit=500, chat_id=chat_id):
            record_channel_signal(store, settings.trading_scope, dict(saved_message), historical=True)
        if settings.tg_listen_enabled:
            try:
                await listener.start()
            except Exception:  # noqa: BLE001 - never block dashboard startup
                LOGGER.exception("Failed to start the Telegram group listener")
        try:
            yield
        finally:
            try:
                await listener.stop()
            except Exception:  # noqa: BLE001
                LOGGER.debug("Telegram listener shutdown failed", exc_info=True)
            await listener.stop_media_cleanup()
            if data.trader is not None:
                await data.trader.stop()
            if llm_client is not None:
                try:
                    await llm_client.close()
                except Exception:  # noqa: BLE001
                    LOGGER.debug("LLM client shutdown failed", exc_info=True)
            if data.history_task:
                data.history_task.cancel()
                await asyncio.gather(data.history_task, return_exceptions=True)
            if data.trade_client is not None:
                try:
                    await data.trade_client.close()
                except Exception:  # noqa: BLE001
                    LOGGER.debug("Trading client shutdown failed", exc_info=True)
            store.close()

    app = FastAPI(
        title="Telegram Auto Trade",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.dashboard = data
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        return data.config()

    @app.get("/api/tg/status")
    async def tg_status() -> dict[str, Any]:
        return data.tg_status()

    @app.get("/api/tg/messages")
    async def tg_messages(
        limit: int = Query(200, ge=1, le=500),
        before_id: int | None = Query(None),
    ) -> list[dict[str, Any]]:
        chat_id = data.tg_status().get("chat_id")
        return await asyncio.to_thread(data.tg_messages, limit, before_id, chat_id)

    @app.get("/api/tg/media/{chat_id}/{message_id}")
    async def tg_media(chat_id: int, message_id: int) -> FileResponse:
        path = await data.tg_media_file(chat_id, message_id)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="Telegram media is unavailable")
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=media_type)

    @app.post("/api/tg/listener/{action}")
    async def tg_listener_action(action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise HTTPException(status_code=404, detail="Unknown listener action")
        if data.listener is None:
            raise HTTPException(status_code=503, detail="监听器尚未初始化")
        async with data._maintenance_lock:
            method = getattr(data.listener, action)
            result = await method()
            if action in {'start', 'restart'} and data.listener.running and data.trader:
                await data.trader.start()
            return result

    # ------------------------------------------------------------- maintenance
    def _maintenance_status() -> dict[str, Any]:
        chat_id = data.tg_status().get('chat_id')
        if chat_id is None and settings.tg_listen_chat.lstrip('-').isdigit():
            chat_id = int(settings.tg_listen_chat)
        clear_allowed = (not (settings.trading_enabled or settings.auto_trade_enabled)
                         and chat_id is not None and data.store is not None)
        return {
            'trading_enabled': settings.trading_enabled,
            'auto_trade_enabled': settings.auto_trade_enabled,
            'listener_running': bool(data.listener and data.listener.running),
            'chat_id': chat_id,
            'history_count': data.store.tg_message_count(chat_id) if data.store and chat_id is not None else 0,
            'can_clear': clear_allowed,
            'can_reset': data.store is not None,
            'reset_blockers': [] if data.store else ['数据库尚未初始化'],
            'reset_warnings': pending_trade_warnings(data.store.connection) if data.store else [],
            'managed_reviews': pending_managed_reviews(data.store) if data.store else [],
            'can_review': not (settings.trading_enabled or settings.auto_trade_enabled)
                          and data.store is not None and data.trade_client is not None,
            'review_env': settings.trading_scope,
        }

    @app.get('/api/maintenance/status')
    async def maintenance_status() -> dict[str, Any]:
        return _maintenance_status()

    def _require_local_maintenance(request: Request) -> None:
        host = request.client.host if request.client else ''
        origin = request.headers.get('origin')
        if host not in {'127.0.0.1', '::1', 'testclient'} or (origin and origin.rstrip('/') != str(request.base_url).rstrip('/')):
            raise HTTPException(status_code=403, detail='数据清理仅允许本机同源操作')

    @app.post('/api/maintenance/managed-trades/{action}')
    async def maintenance_managed_review(action: str, request: Request, payload: dict = Body(...)) -> dict[str, Any]:
        _require_local_maintenance(request)
        if action not in {'check', 'resolve'}:
            raise HTTPException(status_code=404, detail='Unknown review action')
        fingerprint = payload.get('fingerprint')
        if not isinstance(fingerprint, str) or not fingerprint:
            raise HTTPException(status_code=400, detail='请选择受管订单')
        if payload.get('env') != settings.trading_scope:
            raise HTTPException(status_code=409, detail='请切换至该订单所属的交易环境后重启监控台')
        note = payload.get('note')
        if action == 'resolve' and (payload.get('confirmation') != REVIEW_CONFIRMATION
                                   or not isinstance(note, str) or not 1 <= len(note.strip()) <= 1000):
            raise HTTPException(status_code=400, detail='请填写核对说明并输入完整确认文字：' + REVIEW_CONFIRMATION)
        async with data._maintenance_lock:
            if settings.trading_enabled or settings.auto_trade_enabled:
                raise HTTPException(status_code=409, detail='请先关闭 TRADING_ENABLED 和 AUTO_TRADE_ENABLED 并重启监控台')
            if data.store is None or data.trade_client is None:
                raise HTTPException(status_code=503, detail='请配置当前环境的交易所只读 API 凭据后重新核对')
            try:
                if action == 'check':
                    return await check_managed_review(data.store, data.trade_client, settings.trading_scope, fingerprint)
                return await resolve_managed_review(data.store, data.trade_client, settings.trading_scope,
                                                    fingerprint, note.strip())
            except MaintenanceError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except TradingError as exc:
                raise HTTPException(status_code=502, detail=explain_trading_error(exc)) from exc

    async def _maintain(action: str, request: Request, payload: dict) -> dict[str, Any]:
        _require_local_maintenance(request)
        phrase = '清空历史消息' if action == 'clear-history' else '重置数据库'
        if payload.get('confirmation') != phrase:
            raise HTTPException(status_code=400, detail=f'请输入完整确认文字：{phrase}')
        async with data._maintenance_lock, data._history_lock:
            status = _maintenance_status()
            if action == 'clear-history' and (settings.trading_enabled or settings.auto_trade_enabled):
                raise HTTPException(status_code=409, detail='请先关闭交易和自动跟单开关并重启监控台')
            if data.store is None:
                raise HTTPException(status_code=503, detail='数据库尚未初始化')
            if action == 'clear-history' and not status['can_clear']:
                raise HTTPException(status_code=409, detail='无法确认当前频道，未清空消息')
            was_running = bool(data.listener and data.listener.running)
            monitor_running = bool(data.trader and data.trader._monitor_task is not None)
            succeeded = False
            result = {}
            try:
                if data.listener:
                    await asyncio.wait_for(data.listener.stop(), timeout=15)
                if data.trader:
                    await data.trader.stop()
                if action == 'reset':
                    result = reset_database(data.store)
                else:
                    result = clear_history(data.store, status['chat_id'])
                if data.trader:
                    data.trader._processed = data.trader._traded = 0
                    data.trader._last_error = data.trader._last_intent = None
                    data.trader._baseline_ms = int(time.time() * 1000)
                succeeded = True
            except asyncio.TimeoutError as exc:
                raise HTTPException(status_code=409, detail='后台任务未能及时停止，未执行数据清理') from exc
            except (MaintenanceError, sqlite3.Error, OSError) as exc:
                LOGGER.warning('Data maintenance aborted: %s', type(exc).__name__)
                raise HTTPException(status_code=409, detail='备份或安全检查失败，数据清理未完成；请检查日志和备份目录') from exc
            finally:
                if data.trader and (action == 'clear-history' or not succeeded):
                    await data.trader.start()
                if was_running and data.listener and (action == 'clear-history' or not succeeded):
                    try:
                        await data.listener.start()
                    except Exception:
                        LOGGER.exception('Listener restart failed after maintenance')
            return {
                'action': action, **result,
                'listener_restarted': bool(data.listener and data.listener.running),
                'message': '频道历史消息已清空，交易记录与防重记录保留' if action == 'clear-history'
                           else '数据库业务数据已重置，监听器保持停止；配置与登录会话保留',
            }

    @app.post('/api/maintenance/clear-history')
    async def maintenance_clear_history(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
        return await _maintain('clear-history', request, payload)

    @app.post('/api/maintenance/reset')
    async def maintenance_reset(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
        return await _maintain('reset', request, payload)

    # ------------------------------------------------------------- trading
    def _require_trade_client() -> Any:
        if data.trade_client is None:
            raise HTTPException(status_code=503, detail=f"当前 {settings.trading_exchange} 环境未配置完整的 API Key/Secret")
        return data.trade_client

    async def _require_real_trade_confirmation(request: Request) -> None:
        if not settings.trading_enabled:
            raise HTTPException(status_code=403, detail='账户只读模式：交易开关关闭，禁止任何交易写操作')
        if settings.auto_trade_enabled:
            raise HTTPException(status_code=409, detail="Agent 自动交易开启时禁止手动写操作，请先停用自动交易并核对受管仓位")
        if settings.trading_env != "real":
            return
        client_host = request.client.host if request.client else ""
        if client_host not in {"127.0.0.1", "::1", "testclient"}:
            raise HTTPException(status_code=403, detail="真实环境写操作仅允许本机调用")
        if request.headers.get("X-Real-Trade-Confirm") != "I CONFIRM REAL TRADING":
            raise HTTPException(status_code=403, detail="真实环境写操作需要逐次确认")

    def _trade_error(exc: Exception) -> HTTPException:
        return HTTPException(status_code=502, detail=str(exc))

    def _validate_split_margin(account: dict, margin_mode: str | None) -> None:
        if margin_mode is None:
            return
        if margin_mode not in ("cross", "isolated"):
            raise HTTPException(status_code=400, detail="仓位保证金模式无效")
        if not GateFuturesClient._account_uses_split_mode(account):
            raise HTTPException(status_code=409, detail="当前账户持仓模式已变更，请刷新后重试")

    async def _select_dual_position(client: GateFuturesClient, account: dict, contract: str,
                                    direction: str, margin_mode: str | None) -> tuple[Decimal, dict]:
        split = GateFuturesClient._account_uses_split_mode(account)
        positions = await client.get_position(contract)
        active = []
        for row in positions if isinstance(positions, list) else [positions]:
            if not isinstance(row, dict) or row.get("mode") != f"dual_{direction}":
                continue
            try:
                quantity = abs(Decimal(str(row["size"])))
                if not quantity.is_finite():
                    raise ValueError
            except (KeyError, InvalidOperation, TypeError, ValueError):
                raise HTTPException(status_code=409, detail="无法确认选中仓位的数量")
            if quantity == 0:
                continue
            mode = row.get("pos_margin_mode")
            if split and mode not in ("cross", "isolated"):
                raise HTTPException(status_code=409, detail="无法确认选中仓位的保证金模式")
            if not split or margin_mode is None or mode == margin_mode:
                active.append((quantity, {"pos_margin_mode": mode} if split else {}))
        if len(active) != 1:
            raise HTTPException(status_code=409, detail="无法唯一匹配选中的仓位，请刷新持仓后重试")
        return active[0]

    def _audit(action: str, contract: str, payload: dict, order_id=None, status="success", message=None) -> None:
        data.history_wake.set()
        if data.store is not None:
            data.store.record_trade_log(
                settings.trading_scope, action, contract, payload,
                order_id=order_id, status=status, message=message,
            )

    @app.get("/api/trade/status")
    async def trade_status() -> dict[str, Any]:
        return data.trade_status()

    @app.get("/api/trade/account")
    async def trade_account() -> Any:
        client = _require_trade_client()
        try:
            return await client.get_account()
        except TradingError as exc:
            raise _trade_error(exc) from exc

    @app.get("/api/trade/positions")
    async def trade_positions(contract: str | None = Query(None)) -> Any:
        client = _require_trade_client()
        try:
            return await client.get_positions(contract)
        except TradingError as exc:
            raise _trade_error(exc) from exc

    @app.get("/api/trade/orders")
    async def trade_orders(
        status: str = Query("open"),
        contract: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ) -> Any:
        client = _require_trade_client()
        try:
            return await client.get_orders(status, contract, limit)
        except TradingError as exc:
            raise _trade_error(exc) from exc

    @app.get("/api/trade/price_orders")
    async def trade_price_orders(
        status: str = Query("open"),
        contract: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ) -> Any:
        client = _require_trade_client()
        try:
            return await client.get_price_orders(status, contract, limit)
        except TradingError as exc:
            raise _trade_error(exc) from exc

    @app.post("/api/trade/orders")
    async def trade_place_order(
        payload: dict = Body(...),
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        contract = contract_name(str(payload.get("contract", "")))
        try:
            size = float(payload.get("size", 0))
            reduce_only = bool(payload.get("reduce_only", False))
            close = bool(payload.get("close", False))
            margin_mode = payload.get("pos_margin_mode")
            if margin_mode is not None:
                _validate_split_margin(await client.get_account(), margin_mode)
            if not reduce_only and not close:
                if margin_mode == "isolated":
                    raise ValueError("手动开仓和加仓使用全仓，请选择全仓仓位")
                leverage = payload.get("leverage", settings.auto_trade_leverage)
                if type(leverage) is not int or not 1 <= leverage <= settings.auto_trade_max_leverage:
                    raise ValueError("杠杆必须为本地上限内的正整数")
                await client.set_leverage(contract, leverage)
            result = await client.place_order(
                contract,
                size,
                price=payload.get("price", "0"),
                tif=payload.get("tif", "ioc"),
                reduce_only=reduce_only,
                close=close,
                text=payload.get("text", "t-ict"),
                pos_margin_mode=margin_mode,
            )
        except TradingError as exc:
            raise _trade_error(exc) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"参数错误: {exc}") from exc
        _audit("place_order", contract, payload, order_id=str(result.get("id")) if isinstance(result, dict) else None)
        return result

    @app.delete("/api/trade/orders/{order_id}")
    async def trade_cancel_order(
        order_id: str,
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        try:
            result = await client.cancel_order(order_id)
        except TradingError as exc:
            raise _trade_error(exc) from exc
        _audit("cancel_order", "", {"order_id": order_id}, order_id=order_id)
        return result

    @app.put("/api/trade/orders/{order_id}")
    async def trade_amend_order(
        order_id: str,
        payload: dict = Body(...),
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        try:
            result = await client.amend_order(
                order_id,
                size=payload.get("size"),
                price=payload.get("price"),
            )
        except TradingError as exc:
            raise _trade_error(exc) from exc
        _audit("amend_order", "", {"order_id": order_id, **payload}, order_id=order_id)
        return result

    @app.post("/api/trade/positions/{contract}/close")
    async def trade_close_position(
        contract: str,
        payload: dict = Body(default={}),
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        name = contract_name(contract)
        try:
            account = await client.get_account()
            _validate_split_margin(account, payload.get("pos_margin_mode"))
            if GateFuturesClient._account_uses_dual_mode(account):
                direction = str(payload.get("direction") or "").lower()
                if direction not in {"long", "short"}:
                    raise HTTPException(status_code=400, detail="双向持仓平仓必须指定 direction=long 或 short")
                actual_size, margin_params = await _select_dual_position(
                    client, account, name, direction, payload.get("pos_margin_mode"))
                requested_size = payload.get("size")
                if requested_size is None:
                    result = await client.close_position(
                        name, price=payload.get("price"),
                        auto_size="close_long" if direction == "long" else "close_short",
                        **margin_params,
                    )
                else:
                    try:
                        quantity = abs(Decimal(str(requested_size)))
                    except (InvalidOperation, TypeError, ValueError):
                        raise HTTPException(status_code=400, detail="平仓张数无效")
                    if not quantity.is_finite() or quantity <= 0 or quantity > actual_size:
                        raise HTTPException(status_code=400, detail="平仓张数超出该方向实时持仓")
                    signed_size = -quantity if direction == "long" else quantity
                    result = await client.close_position(
                        name, size=float(signed_size), price=payload.get("price"), **margin_params,
                    )
            else:
                result = await client.close_position(
                    name,
                    size=payload.get("size"),
                    price=payload.get("price"),
                )
        except TradingError as exc:
            raise _trade_error(exc) from exc
        _audit("close_position", name, payload)
        return result

    @app.post("/api/trade/positions/{contract}/leverage")
    async def trade_set_leverage(
        contract: str,
        payload: dict = Body(...),
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        name = contract_name(contract)
        try:
            result = await client.set_leverage(name, int(payload.get("leverage", 0)))
        except TradingError as exc:
            raise _trade_error(exc) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"参数错误: {exc}") from exc
        _audit("set_leverage", name, payload)
        return result

    @app.post("/api/trade/price_orders")
    async def trade_place_price_order(
        payload: dict = Body(...),
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        name = contract_name(str(payload.get("contract", "")))
        try:
            size = float(payload.get("size", 0))
            close = bool(payload.get("close", True))
            account = await client.get_account()
            _validate_split_margin(account, payload.get("pos_margin_mode"))
            auto_size = payload.get("auto_size")
            margin_params = {"pos_margin_mode": payload["pos_margin_mode"]} if "pos_margin_mode" in payload else {}
            if GateFuturesClient._account_uses_dual_mode(account) and close:
                if size == 0 and auto_size not in ("close_long", "close_short"):
                    raise HTTPException(status_code=400, detail="双向持仓全平触发单必须指定持仓方向")
                direction = "long" if (size < 0 or auto_size == "close_long") else "short"
                _, margin_params = await _select_dual_position(
                    client, account, name, direction, payload.get("pos_margin_mode"))
            result = await client.place_price_order(
                name,
                size,
                float(payload.get("trigger_price", 0)),
                int(payload.get("rule", 1)),
                close=close,
                order_price=payload.get("order_price", "0"),
                auto_size=auto_size,
                **margin_params,
            )
        except TradingError as exc:
            raise _trade_error(exc) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"参数错误: {exc}") from exc
        _audit("place_price_order", name, payload, order_id=str(result.get("id")) if isinstance(result, dict) else None)
        return result

    @app.delete("/api/trade/price_orders/{order_id}")
    async def trade_cancel_price_order(
        order_id: str,
        _confirm: None = Depends(_require_real_trade_confirmation),
    ) -> Any:
        client = _require_trade_client()
        try:
            result = await client.cancel_price_order(order_id)
        except TradingError as exc:
            raise _trade_error(exc) from exc
        _audit("cancel_price_order", "", {"order_id": order_id}, order_id=order_id)
        return result

    @app.get("/api/trade/records")
    async def trade_records(limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        if data.store is None:
            return []
        return data.store.channel_trade_records(settings.trading_scope, limit)

    @app.get("/api/trade/records/page")
    async def trade_records_page(
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
        search: str = Query("", max_length=500), status: str = Query("", max_length=32),
    ) -> dict[str, Any]:
        if not data.store:
            return {"items": [], "total": 0, "page": 1, "page_size": page_size}
        result = data.store.automation.records_page(settings.trading_scope, page, page_size, search, status)
        result["alerts"] = data.store.automation.alerts(settings.trading_scope, limit=5)
        return result

    @app.post('/api/trade/records/{record_id}/recognize')
    async def reclassify_record(record_id: int, request: Request):
        _require_local_maintenance(request)
        if not data.trader or not data.store:
            raise HTTPException(status_code=503, detail='处理队列尚未初始化')
        row = data.store.connection.execute(
            'SELECT i.id FROM channel_inbox i JOIN channel_trade_records r '
            'ON r.env=i.env AND r.chat_id=i.chat_id AND r.message_id=i.message_id '
            'WHERE r.env=? AND r.id=? ORDER BY i.id DESC LIMIT 1', (settings.trading_scope, record_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail='找不到原始收件箱消息')
        try:
            return await data.trader.reclassify(row['id'])
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/trade/records/batch-delete")
    async def delete_trade_records(payload: dict = Body(...)) -> dict[str, Any]:
        ids = payload.get("ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 500
                or any(type(record_id) is not int or record_id <= 0 for record_id in ids)):
            raise HTTPException(status_code=400, detail="请选择 1 至 500 条有效的消息处理记录")
        if data.store is None:
            raise HTTPException(status_code=503, detail="交易记录尚未初始化")
        ids = list(dict.fromkeys(ids))
        deleted = data.store.delete_unsubmitted_channel_trade_records(settings.trading_scope, ids)
        deleted_set = set(deleted)
        return {"ok": True, "deleted_ids": deleted,
                "skipped_ids": [record_id for record_id in ids if record_id not in deleted_set]}

    @app.delete("/api/trade/records/{record_id}")
    async def delete_trade_record(record_id: int) -> dict[str, Any]:
        if data.store is None:
            raise HTTPException(status_code=503, detail="交易记录尚未初始化")
        deleted = data.store.delete_unsubmitted_channel_trade_record(
            settings.trading_scope,
            record_id,
        )
        if not deleted:
            raise HTTPException(
                status_code=409,
                detail="只能删除未提交、明确失败或尚无受管订单的复核记录",
            )
        return {"ok": True, "id": record_id}

    def _history_dates(start_date: str | None, end_date: str | None) -> tuple[int, int]:
        tz = timezone(timedelta(hours=8))
        today = datetime.now(tz).date()
        try:
            first = datetime.fromisoformat(start_date).date() if start_date else today - timedelta(days=179)
            last = datetime.fromisoformat(end_date).date() if end_date else today
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="日期格式需为 YYYY-MM-DD") from exc
        if last < first or (last - first).days > 3650:
            raise HTTPException(status_code=400, detail="日期范围无效或超过10年")
        return (int(datetime.combine(first, datetime.min.time(), tzinfo=tz).timestamp()),
                int(datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=tz).timestamp()))

    async def _live_account_scope(client: GateFuturesClient) -> str:
        try:
            account = await client.get_account()
        except TradingError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize unexpected client failures
            raise HTTPException(status_code=502, detail=f"读取 Gate 账户失败：{type(exc).__name__}") from exc
        user_id = account.get("user") if isinstance(account, dict) else None
        if user_id in (None, ""):
            raise HTTPException(status_code=502, detail="Gate 未返回账户标识，无法读取历史盈亏")
        return f"{settings.trading_exchange}:{settings.trading_env}:{user_id}"

    def _filter_history_rows(
        executions: list[dict], cashflows: list[dict], *, contract: str, direction: str,
        action: str, status: str,
    ) -> tuple[list[dict], list[dict]]:
        def matches(row: dict, *, include_action: bool = True) -> bool:
            if contract and row.get("contract") != contract:
                return False
            if direction and row.get("direction") != direction:
                return False
            if status and row.get("status") != status:
                return False
            if include_action and action and row.get("action") != action:
                return False
            return True

        filtered_executions = [row for row in executions if matches(row)]
        # Funding/fee rows have no execution action. Match the existing API's
        # behaviour: an action filter limits the table to executions only.
        filtered_cashflows = [] if action else [
            row for row in cashflows
            if matches(row, include_action=False) and row.get("flow_type") == "fund"
        ]
        return filtered_executions, filtered_cashflows

    async def _history_payload(start_ts: int, end_ts: int, contract: str, direction: str,
                               action: str, status: str, channel_only: bool = False) -> tuple[list, list, dict]:
        scope = data.history_scope()
        if data.store is None or not scope:
            return [], [], {"status": "uninitialized", "principal": None,
                            "sync": {"status": "uninitialized", "error": data.history_error or "等待首次成功同步并确认账户身份"}}
        payload = await fetch_history(None, data.store, env=settings.trading_scope,
            start_ts=start_ts, end_ts=end_ts, account_scope=scope)
        executions, cashflows = _filter_history_rows(
            payload["executions"], payload["cashflows"], contract=contract,
            direction=direction, action=action, status=status,
        )
        settings_row = data.store.trade_history_settings(scope)
        principal = None
        try:
            principal = Decimal(settings_row["principal"]) if settings_row.get("principal") else None
        except (InvalidOperation, TypeError):
            principal = None
        summary = history_summary(
            executions, cashflows, principal, channel_only=channel_only,
            sources=data.store.history_source_snapshots(scope), ledger=(data.store, scope, start_ts, end_ts),
            include_unfilled=not (action or status), contract=contract, direction=direction)
        if channel_only:
            executions = [row for row in executions if row.get('fingerprint')]
            cashflows = [row for row in cashflows if row.get('fingerprint')]
        summary["sync"] = {**payload.get('sync', {}), 'complete': payload['complete'],
                           'covered_from': payload['covered_from'], 'covered_to': payload['covered_to']}
        summary["account_scope"] = scope
        return executions, cashflows, summary

    @app.get("/api/trade/history/status")
    async def trade_history_status() -> dict[str, Any]:
        scope = data.history_scope()
        return {"configured": bool(data.trade_client), "account_scope": scope,
                "sync": data.store.trade_history_sync_state(scope) if scope else {"status": "uninitialized"},
                "settings": data.store.trade_history_settings(scope) if scope else {"principal": None}}

    @app.post("/api/trade/history/sync")
    async def trade_history_sync(request: Request) -> dict[str, Any]:
        _require_local_maintenance(request)
        _require_trade_client()
        return await data.sync_history_once()

    @app.post("/api/trade/history/clear")
    async def trade_history_clear(request: Request, payload: dict = Body(...)) -> dict:
        _require_local_maintenance(request)
        async with data._history_lock:
            scope = data.history_scope()
            if not scope or payload.get("confirm") is not True:
                raise HTTPException(409, detail="请确认只清除当前账户本地缓存")
            data.store.clear_trade_history(scope)
            return {"ok": True, "account_scope": scope}

    @app.put("/api/trade/history/settings")
    async def trade_history_settings(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
        _require_local_maintenance(request)
        if data.store is None or data.trade_client is None:
            raise HTTPException(status_code=409, detail="请先配置 Gate API Key/Secret")
        scope = data.history_scope()
        if not scope:
            raise HTTPException(status_code=409, detail='请先同步账户身份')
        raw_principal = payload.get("principal")
        try:
            principal = Decimal(str(raw_principal)) if raw_principal not in (None, "") else None
        except InvalidOperation as exc:
            raise HTTPException(status_code=400, detail="统计本金必须为有效数字") from exc
        if principal is not None and (not principal.is_finite() or principal <= 0 or principal > Decimal("1e15")):
            raise HTTPException(status_code=400, detail="统计本金须大于0且不超过1e15 USDT")
        raw_start = payload.get("start_date")
        start_ts = None
        if raw_start:
            try:
                start_ts = _history_dates(str(raw_start), str(raw_start))[0]
            except HTTPException:
                raise
        data.store.save_trade_history_settings(scope, str(principal) if principal is not None else None, start_ts)
        return data.store.trade_history_settings(scope)

    @app.get("/api/trade/history")
    async def trade_history(
        start_date: str | None = Query(None), end_date: str | None = Query(None),
        contract: str = Query("", max_length=40), direction: str = Query("", pattern="^(|long|short)$"),
        action: str = Query("", pattern="^(|open|add|reduce|close|external)$"),
        status: str = Query("", max_length=32), kind: str = Query("executions", pattern="^(executions|funding)$"),
        page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
        channel_only: bool = Query(False),
    ) -> dict[str, Any]:
        start_ts, end_ts = _history_dates(start_date, end_date)
        executions, cashflows, summary = await _history_payload(
            start_ts, end_ts, contract, direction, action, status, channel_only,
        )
        rows = cashflows if kind == "funding" else executions
        rows = sorted(rows, key=lambda row: (float(row.get("event_ts") or 0),
                                             str(row.get("trade_id") or row.get("record_id") or "")),
                      reverse=True)
        total = len(rows)
        offset = (page - 1) * page_size
        items = rows[offset:offset + page_size]
        return {"items": items, "total": total, "page": page, "page_size": page_size,
                "summary": summary}

    @app.get("/api/trade/history/summary")
    async def trade_history_summary(
        start_date: str | None = Query(None), end_date: str | None = Query(None),
        contract: str = Query("", max_length=40), direction: str = Query("", pattern="^(|long|short)$"),
        action: str = Query("", pattern="^(|open|add|reduce|close|external)$"), status: str = Query("", max_length=32), channel_only: bool = Query(False),
    ) -> dict[str, Any]:
        start_ts,end_ts=_history_dates(start_date,end_date)
        return (await _history_payload(start_ts, end_ts, contract, direction, action, status, channel_only))[2]

    @app.get("/api/trade/history/export")
    async def trade_history_export(
        start_date: str | None = Query(None), end_date: str | None = Query(None),
        contract: str = Query("", max_length=40), direction: str = Query("", pattern="^(|long|short)$"),
        action: str = Query("", pattern="^(|open|add|reduce|close|external)$"), status: str = Query("", max_length=32), channel_only: bool = Query(False),
    ) -> Response:
        start_ts,end_ts=_history_dates(start_date,end_date)
        executions, cashflows, _ = await _history_payload(
            start_ts, end_ts, contract, direction, action, status, channel_only,
        )
        content=csv_content(executions,cashflows)
        return Response(content=content,media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="channel-trade-history.csv"'})

    @app.get("/api/trade/history/detail/{trade_id}")
    async def trade_history_detail(trade_id: str, event_ts: float | None = Query(None)) -> dict[str, Any]:
        if data.store is None or not data.history_scope():
            raise HTTPException(status_code=404, detail="找不到成交记录")
        if event_ts is None:
            start_ts, end_ts = _history_dates(None, None)
        else:
            start_ts = max(0, int(event_ts) - 2 * 86400)
            end_ts = int(event_ts) + 2 * 86400
        executions, _, _ = await _history_payload(start_ts, end_ts, "", "", "", "")
        result = next((row for row in executions if str(row.get("trade_id")) == str(trade_id)), None)
        if result is None:
            raise HTTPException(status_code=404, detail="找不到成交记录")
        result = dict(result)
        result["source_message"] = None
        if result.get("chat_id") is not None and result.get("message_id") is not None:
            source = data.store.connection.execute(
                '''SELECT raw_text FROM channel_trade_records WHERE env=? AND chat_id=? AND message_id=?''',
                (settings.trading_scope,result["chat_id"],result["message_id"]),
            ).fetchone()
            if source:
                result["source_message"] = source["raw_text"]
        try:
            result["exchange_data"] = json.loads(result.pop("raw"))
        except (TypeError,ValueError):
            result["exchange_data"]={}
        return result

    @app.get("/api/trade/auto")
    async def trade_auto() -> dict[str, Any]:
        return data.trade_auto()

    @app.get("/api/trade/log")
    async def trade_log(limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        return data.trade_log(limit)

    return app


def run_dashboard(settings: Settings, host: str, port: int) -> None:
    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_level=settings.log_level.lower())

