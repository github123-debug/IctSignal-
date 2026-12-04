from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import psutil
import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .storage import SignalStore
from .telegram import TelegramSender
from .tg_listener import TelegramGroupListener, session_file
from .trading import GateFuturesClient, TradingError, contract_name, symbol_name
from .managed_execution import ManagedTradeExecutor
from .llm import LLMClient
from .autotrade import MessageTrader
from .maintenance import MaintenanceError, clear_history, reset_database, reset_blockers


UTC = timezone.utc
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
WEB_DIR = Path(__file__).with_name("web")
LOGGER = logging.getLogger(__name__)


def _utc_iso(value: str | None) -> str | None:
    if not value:
        return None
    if value.endswith("Z"):
        return value
    return f"{value.replace(' ', 'T')}Z"


def _ts_iso(value: int | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(value / 1000, UTC).isoformat().replace("+00:00", "Z")


class ProcessController:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.data_dir = workspace / "data"
        self.pid_path = self.data_dir / "scanner.pid"
        self.stdout_path = self.data_dir / "scanner.stdout.log"
        self.stderr_path = self.data_dir / "scanner.stderr.log"
        self._lock = threading.Lock()

    def _pid(self) -> int | None:
        try:
            return int(self.pid_path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def _process(self) -> psutil.Process | None:
        pid = self._pid()
        if not pid:
            return None
        try:
            process = psutil.Process(pid)
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return None
            command = " ".join(process.cmdline()).lower()
            if "ict-signal" not in command and "ict_signal" not in command:
                return None
            return process
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return None

    def status(self) -> dict[str, Any]:
        process = self._process()
        if process is None:
            return {"running": False, "pid": None, "started_at": None, "uptime_seconds": 0}
        try:
            created = process.create_time()
            return {
                "running": True,
                "pid": process.pid,
                "started_at": datetime.fromtimestamp(created, UTC).isoformat().replace(
                    "+00:00", "Z"
                ),
                "uptime_seconds": max(0, int(time.time() - created)),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {"running": False, "pid": None, "started_at": None, "uptime_seconds": 0}

    def assert_stopped(self) -> None:
        """Maintenance must not interpret an access error as a stopped writer."""
        pid = self._pid()
        if pid is None:
            if self.pid_path.exists():
                raise MaintenanceError('扫描器 PID 文件无效或无法读取，无法确认后台已停止')
            return
        try:
            process = psutil.Process(pid)
            if process.is_running():
                raise MaintenanceError('请先停止扫描器；无法在活动进程存在时重置数据库')
        except psutil.NoSuchProcess:
            return
        except (psutil.AccessDenied, OSError) as exc:
            raise MaintenanceError('无法确认扫描器已停止，拒绝重置') from exc

    def start(self) -> dict[str, Any]:
        with self._lock:
            current = self._process()
            if current is not None:
                return self.status()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            stdout = self.stdout_path.open("a", encoding="utf-8")
            stderr = self.stderr_path.open("a", encoding="utf-8")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            environment = os.environ.copy()
            environment["PYTHONIOENCODING"] = "utf-8"
            process = subprocess.Popen(
                [sys.executable, "-m", "ict_signal", "live"],
                cwd=self.workspace,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env=environment,
                creationflags=flags,
                close_fds=True,
            )
            stdout.close()
            stderr.close()
            self.pid_path.write_text(str(process.pid), encoding="ascii")
            time.sleep(0.25)
            if process.poll() is not None:
                raise RuntimeError("扫描进程启动后立即退出，请查看运行日志")
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            process = self._process()
            if process is None:
                return self.status()
            process.terminate()
            try:
                process.wait(timeout=8)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            return self.status()

    def restart(self) -> dict[str, Any]:
        self.stop()
        return self.start()


class DashboardData:
    def __init__(self, settings: Settings, workspace: Path) -> None:
        self.settings = settings
        self.workspace = workspace
        self.database = (
            settings.database_path
            if settings.database_path.is_absolute()
            else workspace / settings.database_path
        )
        self.process = ProcessController(workspace)
        self.listener: TelegramGroupListener | None = None
        self.store: SignalStore | None = None
        self.trade_client: GateFuturesClient | None = None
        self.trader: MessageTrader | None = None
        self._market_cache: tuple[float, dict[str, dict[str, Any]]] = (0, {})
        self._market_lock = asyncio.Lock()
        self._maintenance_lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def states(self) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT symbol, payload, updated_at FROM runtime_state ORDER BY symbol"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload"])
            fvg = payload.get("trigger_fvg") or {}
            result.append(
                {
                    "symbol": row["symbol"],
                    "state": payload.get("state", "IDLE"),
                    "initialized": bool(payload.get("initialized")),
                    "liquidity_level": payload.get("trigger_liquidity_level"),
                    "touch_ts": _ts_iso(payload.get("touch_ts")),
                    "bos_ts": _ts_iso(payload.get("bos_ts")),
                    "liquidity_wait_bars": payload.get("liquidity_wait_bars", 0),
                    "entry_wait_bars": payload.get("entry_wait_bars", 0),
                    "cooldown_bars": payload.get("cooldown_bars_remaining", 0),
                    "day_high": payload.get("day_high"),
                    "day_low": payload.get("day_low"),
                    "last_bar_ts": _ts_iso(payload.get("last_1m_ts")),
                    "updated_at": _utc_iso(row["updated_at"]),
                    "touched_levels": payload.get("touched_levels", []),
                    "invalidated_levels": payload.get("invalidated_levels", []),
                    "fvg": (
                        {
                            "id": fvg.get("fvg_id"),
                            "direction": fvg.get("direction"),
                            "lower": fvg.get("lower"),
                            "upper": fvg.get("upper"),
                            "formed_at": _ts_iso(fvg.get("formed_at")),
                        }
                        if fvg
                        else None
                    ),
                }
            )
        return result

    def signals(self, limit: int) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT fingerprint, symbol, direction, fvg_id, liquidity_level,
                       signal_ts, signal_price, message, delivery_status,
                       delivery_error, created_at
                FROM signals ORDER BY signal_ts DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                **dict(row),
                "signal_at": _ts_iso(row["signal_ts"]),
                "created_at": _utc_iso(row["created_at"]),
            }
            for row in rows
        ]

    def overview(self) -> dict[str, Any]:
        states = self.states()
        state_counts = Counter(item["state"] for item in states)
        cooldown = sum(1 for item in states if item["cooldown_bars"] > 0)
        signals = self.signals(500)
        today = datetime.now(UTC).date()
        signals_today = sum(
            1
            for item in signals
            if item["signal_at"]
            and datetime.fromisoformat(item["signal_at"].replace("Z", "+00:00")).date()
            == today
        )
        updated = max((item["updated_at"] or "" for item in states), default="") or None
        return {
            "scanner": self.process.status(),
            "source": self.settings.market_data_source,
            "telegram_configured": bool(
                self.settings.telegram_enabled
                and self.settings.tg_bot_token
                and self.settings.tg_chat_id
            ),
            "contract_count": len(states),
            "signal_count": len(signals),
            "signals_today": signals_today,
            "last_update": updated,
            "state_counts": {
                "IDLE": state_counts.get("IDLE", 0),
                "LIQUIDITY_TOUCHED": state_counts.get("LIQUIDITY_TOUCHED", 0),
                "BOS_CONFIRMED": state_counts.get("BOS_CONFIRMED", 0),
                "SIGNAL_FIRED": state_counts.get("SIGNAL_FIRED", 0),
                "COOLDOWN": cooldown,
            },
        }

    def config(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "market_data_source": settings.market_data_source,
            "universe": list(settings.symbols) if settings.symbols else "AUTO",
            "top_n": settings.top_n,
            "min_quote_volume_usdt": settings.min_quote_volume_usdt,
            "poll_seconds": settings.poll_seconds,
            "max_concurrency": settings.max_concurrency,
            "fvg_definition": settings.fvg_definition,
            "fvg_max_age_hours": settings.fvg_max_age_hours,
            "mitigation_use_close": settings.mitigation_use_close,
            "liquidity_tolerance_pct": settings.liquidity_tolerance_pct,
            "bos_swing_window": settings.bos_swing_window,
            "bos_atr_period": settings.bos_atr_period,
            "bos_min_atr_mult": settings.bos_min_atr_mult,
            "bos_timeout_bars_15m": settings.bos_timeout_bars_15m,
            "entry_timeout_bars_15m": settings.entry_timeout_bars_15m,
            "cooldown_bars_15m": settings.cooldown_bars_15m,
            "stale_signal_minutes": settings.stale_signal_minutes,
            "telegram_enabled": settings.telegram_enabled,
            "telegram_token_configured": bool(settings.tg_bot_token),
            "telegram_chat_configured": bool(settings.tg_chat_id),
            "tg_listen_enabled": settings.tg_listen_enabled,
            "tg_chat": settings.tg_listen_chat or "未指定",
            "tg_api_configured": bool(settings.tg_api_id and settings.tg_api_hash),
            "tg_session_configured": session_file(
                settings, self.workspace
            ).exists(),
            "tg_proxy_configured": bool(settings.tg_proxy),
            "trading_enabled": settings.trading_enabled,
            "trading_env": settings.trading_env,
            "trading_api_configured": bool(settings.trading_api_key and settings.trading_api_secret),
            "llm_configured": settings.llm_configured,
            "auto_trade_enabled": settings.auto_trade_enabled,
            "auto_trade_real_enabled": settings.auto_trade_real_enabled,
            "auto_trade_size_mode": settings.auto_trade_size_mode,
            "auto_trade_leverage": settings.auto_trade_leverage,
            "auto_trade_default_margin_usdt": settings.auto_trade_default_margin_usdt,
            "auto_trade_max_leverage": settings.auto_trade_max_leverage,
        }

    def trade_status(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "enabled": settings.trading_enabled,
            "env": settings.trading_env,
            "base_url": settings.trading_base_url,
            "key_configured": bool(settings.trading_api_key and settings.trading_api_secret),
            "account_read_enabled": bool(settings.trading_api_key and settings.trading_api_secret),
            "read_only": not settings.trading_enabled,
            "auto_trade_enabled": settings.auto_trade_enabled,
            "auto_trade_real_enabled": settings.auto_trade_real_enabled,
            "llm_configured": settings.llm_configured,
            "llm_model": settings.llm_model or "",
            "auto_trade": {
                "size": settings.auto_trade_size,
                "leverage": settings.auto_trade_leverage,
                "default_margin_usdt": settings.auto_trade_default_margin_usdt,
                "tp_pct": settings.auto_trade_tp_pct,
                "sl_pct": settings.auto_trade_sl_pct,
                "max_positions": settings.auto_trade_max_positions,
            },
        }

    def trade_auto(self) -> dict[str, Any]:
        settings = self.settings
        rows = self.store.managed_trades(settings.trading_env) if self.store else []
        return {
            "enabled": settings.auto_trade_enabled,
            "trading_env": settings.trading_env,
            "llm_configured": settings.llm_configured,
            "trader": self.trader.status() if self.trader else None,
            "open_trades": [row for row in rows if row["status"] != "closed"],
            "decisions": self.store.recent_agent_decisions(settings.trading_env) if self.store else [],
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
                "reply_to": row["reply_to_message_id"],
                "edited_at": _ts_iso(row["edited_ts"]),
                "is_outgoing": bool(row["is_outgoing"]),
            }
            for row in rows
        ]

    async def send_telegram_test(self) -> dict[str, Any]:
        settings = self.settings
        if not settings.telegram_enabled:
            raise ValueError("Telegram 未启用，请检查 TELEGRAM_ENABLED 配置")
        if not settings.tg_bot_token or not settings.tg_chat_id:
            raise ValueError("Telegram 配置不完整，请检查 Bot Token 和 Chat ID")

        overview = await asyncio.to_thread(self.overview)
        sent_at = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        message = "\n".join(
            [
                "🧪 ICT SIGNAL | Telegram 测试",
                "",
                "✅ 消息通道连接正常",
                f"📡 行情源：{str(settings.market_data_source).upper()}",
                f"📊 扫描合约：{overview['contract_count']}",
                f"🕒 时间（北京时间）：{sent_at}",
                "",
                "此消息仅用于连接测试，不是交易信号。",
            ]
        )
        await TelegramSender(settings.tg_bot_token, settings.tg_chat_id).send(message)
        return {"ok": True, "sent_at": sent_at, "message": "Telegram 测试消息已发送"}

    def logs(self, lines: int) -> list[str]:
        path = self.process.stderr_path
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return list(deque(handle, maxlen=lines))

    async def market(self) -> dict[str, dict[str, Any]]:
        expires, cached = self._market_cache
        if time.monotonic() < expires:
            return cached
        async with self._market_lock:
            expires, cached = self._market_cache
            if time.monotonic() < expires:
                return cached
            if self.settings.market_data_source != "gate":
                return {}
            try:
                async with httpx.AsyncClient(
                    base_url=self.settings.gate_base_url, timeout=15
                ) as client:
                    response = await client.get("/api/v4/futures/usdt/tickers")
                    response.raise_for_status()
                    rows = response.json()
            except (httpx.HTTPError, ValueError):
                return cached
            data: dict[str, dict[str, Any]] = {}
            for row in rows:
                symbol = str(row.get("contract", "")).replace("_", "")
                data[symbol] = {
                    "price": _number(row.get("last")),
                    "change_24h": _number(row.get("change_percentage")),
                    "volume_24h": _number(
                        row.get("volume_24h_quote")
                        or row.get("volume_24h_usd")
                        or row.get("volume_24h")
                    ),
                    "high_24h": _number(row.get("high_24h")),
                    "low_24h": _number(row.get("low_24h")),
                }
            self._market_cache = (time.monotonic() + 15, data)
            return data


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def create_app(settings: Settings, workspace: Path | None = None) -> FastAPI:
    root = (workspace or Path.cwd()).resolve()
    data = DashboardData(settings, root)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logging.getLogger("telethon").setLevel(logging.WARNING)
        store = SignalStore(data.database)
        data.store = store
        listener = TelegramGroupListener(settings, store, root)
        data.listener = listener
        llm_client: LLMClient | None = None
        if settings.trading_api_key and settings.trading_api_secret:
            data.trade_client = GateFuturesClient(
                settings.trading_base_url,
                settings.trading_api_key,
                settings.trading_api_secret,
                read_only=not settings.trading_enabled,
            )
        if settings.llm_configured:
            llm_client = LLMClient(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
            executor = ManagedTradeExecutor(settings, store, data.trade_client) if data.trade_client else None
            data.trader = MessageTrader(settings, store, llm_client, executor,
                                        recognize_only=not settings.auto_trade_enabled or not settings.trading_enabled)
            listener.set_message_handler(data.trader.handle)
            await data.trader.start()
        # Existing messages are journaled for display only, never replayed into execution.
        from .trade_records import record_channel_signal
        configured_chat = settings.tg_listen_chat.strip()
        chat_id = int(configured_chat) if configured_chat.lstrip('-').isdigit() else None
        for saved_message in store.tg_messages(limit=500, chat_id=chat_id):
            record_channel_signal(store, settings.trading_env, dict(saved_message))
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
            if data.trader is not None:
                await data.trader.stop()
            if llm_client is not None:
                try:
                    await llm_client.close()
                except Exception:  # noqa: BLE001
                    LOGGER.debug("LLM client shutdown failed", exc_info=True)
            if data.trade_client is not None:
                try:
                    await data.trade_client.close()
                except Exception:  # noqa: BLE001
                    LOGGER.debug("Trading client shutdown failed", exc_info=True)
            store.close()

    app = FastAPI(
        title="ICT Signal Monitor",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.dashboard = data
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        result = await asyncio.to_thread(data.overview)
        result["tg"] = data.tg_status()
        return result

    @app.get("/api/states")
    async def states() -> list[dict[str, Any]]:
        return await asyncio.to_thread(data.states)

    @app.get("/api/signals")
    async def signals(limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        return await asyncio.to_thread(data.signals, limit)

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        return data.config()

    @app.get("/api/logs")
    async def logs(lines: int = Query(200, ge=20, le=1000)) -> dict[str, Any]:
        return {"lines": await asyncio.to_thread(data.logs, lines)}

    @app.get("/api/market")
    async def market() -> dict[str, dict[str, Any]]:
        return await data.market()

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

    @app.post("/api/tg/listener/{action}")
    async def tg_listener_action(action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise HTTPException(status_code=404, detail="Unknown listener action")
        if data.listener is None:
            raise HTTPException(status_code=503, detail="监听器尚未初始化")
        async with data._maintenance_lock:
            method = getattr(data.listener, action)
            return await method()

    # ------------------------------------------------------------- maintenance
    def _maintenance_status() -> dict[str, Any]:
        chat_id = data.tg_status().get('chat_id')
        if chat_id is None and settings.tg_listen_chat.lstrip('-').isdigit():
            chat_id = int(settings.tg_listen_chat)
        blockers = []
        if settings.trading_enabled or settings.auto_trade_enabled:
            blockers.append('请先关闭 TRADING_ENABLED 和 AUTO_TRADE_ENABLED 并重启监控台')
        clear_allowed = not blockers and chat_id is not None and data.store is not None
        try:
            data.process.assert_stopped()
            scanner_running = False
        except MaintenanceError as exc:
            scanner_running = True
            blockers.append(str(exc))
        if data.store:
            blockers.extend(reset_blockers(data.store.connection))
        else:
            blockers.append('数据库尚未初始化')
        return {
            'trading_enabled': settings.trading_enabled,
            'auto_trade_enabled': settings.auto_trade_enabled,
            'scanner_running': scanner_running,
            'listener_running': bool(data.listener and data.listener.running),
            'chat_id': chat_id,
            'history_count': data.store.tg_message_count(chat_id) if data.store and chat_id is not None else 0,
            'can_clear': clear_allowed,
            'can_reset': not blockers,
            'reset_blockers': blockers,
        }

    @app.get('/api/maintenance/status')
    async def maintenance_status() -> dict[str, Any]:
        return _maintenance_status()

    async def _maintain(action: str, request: Request, payload: dict) -> dict[str, Any]:
        host = request.client.host if request.client else ''
        origin = request.headers.get('origin')
        if host not in {'127.0.0.1', '::1', 'testclient'} or (origin and origin.rstrip('/') != str(request.base_url).rstrip('/')):
            raise HTTPException(status_code=403, detail='数据清理仅允许本机同源操作')
        phrase = '清空历史消息' if action == 'clear-history' else '重置数据库'
        if payload.get('confirmation') != phrase:
            raise HTTPException(status_code=400, detail=f'请输入完整确认文字：{phrase}')
        async with data._maintenance_lock:
            status = _maintenance_status()
            if settings.trading_enabled or settings.auto_trade_enabled:
                raise HTTPException(status_code=409, detail='请先关闭交易和自动跟单开关并重启监控台')
            if data.store is None:
                raise HTTPException(status_code=503, detail='数据库尚未初始化')
            if action == 'reset' and not status['can_reset']:
                raise HTTPException(status_code=409, detail='；'.join(status['reset_blockers']))
            if action == 'clear-history' and not status['can_clear']:
                raise HTTPException(status_code=409, detail='无法确认当前频道，未清空消息')
            was_running = bool(data.listener and data.listener.running)
            succeeded = False
            result = {}
            try:
                if data.listener:
                    await asyncio.wait_for(data.listener.stop(), timeout=15)
                if data.trader:
                    await data.trader.stop()
                if action == 'reset':
                    data.process.assert_stopped()
                    result = reset_database(data.store)
                    data._market_cache = (0, {})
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
    def _require_trade_client() -> GateFuturesClient:
        if data.trade_client is None:
            raise HTTPException(status_code=503, detail="当前 Gate 环境未配置完整的 API Key/Secret")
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

    def _audit(action: str, contract: str, payload: dict, order_id=None, status="success", message=None) -> None:
        if data.store is not None:
            data.store.record_trade_log(
                settings.trading_env, action, contract, payload,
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
            result = await client.place_order(
                contract,
                float(payload.get("size", 0)),
                price=payload.get("price", "0"),
                tif=payload.get("tif", "ioc"),
                reduce_only=bool(payload.get("reduce_only", False)),
                close=bool(payload.get("close", False)),
                text=payload.get("text", "t-ict"),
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
            result = await client.place_price_order(
                name,
                float(payload.get("size", 0)),
                float(payload.get("trigger_price", 0)),
                int(payload.get("rule", 1)),
                close=bool(payload.get("close", True)),
                order_price=payload.get("order_price", "0"),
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

    @app.get('/api/trade/range-mode')
    async def trade_range_mode() -> dict[str, str]:
        stored = data.store.get_runtime_setting('auto_trade_range_mode') if data.store else None
        return {'mode': stored or settings.auto_trade_range_mode}

    @app.post('/api/trade/range-mode')
    async def set_trade_range_mode(payload: dict = Body(...)) -> dict[str, str]:
        mode = str(payload.get('mode', '')).lower()
        if mode not in {'first', 'midpoint', 'split_ends'}:
            raise HTTPException(status_code=400, detail='无效的区间入场模式')
        if data.store is None:
            raise HTTPException(status_code=503, detail='数据库尚未初始化')
        data.store.set_runtime_setting('auto_trade_range_mode', mode)
        return {'mode': mode}

    @app.get("/api/trade/records")
    async def trade_records(limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        if data.store is None:
            return []
        return data.store.channel_trade_records(settings.trading_env, limit)

    @app.get("/api/trade/records/page")
    async def trade_records_page(
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        total = data.store.channel_trade_record_count(settings.trading_env) if data.store else 0
        page = min(page, max(1, (total + page_size - 1) // page_size))
        items = data.store.channel_trade_records(
            settings.trading_env, page_size, (page - 1) * page_size,
        ) if data.store else []
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @app.post("/api/trade/records/batch-delete")
    async def delete_trade_records(payload: dict = Body(...)) -> dict[str, Any]:
        ids = payload.get("ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 500
                or any(type(record_id) is not int or record_id <= 0 for record_id in ids)):
            raise HTTPException(status_code=400, detail="请选择 1 至 500 条有效的消息处理记录")
        if data.store is None:
            raise HTTPException(status_code=503, detail="交易记录尚未初始化")
        ids = list(dict.fromkeys(ids))
        deleted = data.store.delete_unsubmitted_channel_trade_records(settings.trading_env, ids)
        deleted_set = set(deleted)
        return {"ok": True, "deleted_ids": deleted,
                "skipped_ids": [record_id for record_id in ids if record_id not in deleted_set]}

    @app.delete("/api/trade/records/{record_id}")
    async def delete_trade_record(record_id: int) -> dict[str, Any]:
        if data.store is None:
            raise HTTPException(status_code=503, detail="交易记录尚未初始化")
        deleted = data.store.delete_unsubmitted_channel_trade_record(
            settings.trading_env,
            record_id,
        )
        if not deleted:
            raise HTTPException(
                status_code=409,
                detail="只能删除未提交或执行失败且没有受管订单的消息处理记录",
            )
        return {"ok": True, "id": record_id}

    @app.get("/api/trade/auto")
    async def trade_auto() -> dict[str, Any]:
        return data.trade_auto()

    @app.get("/api/trade/log")
    async def trade_log(limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        return data.trade_log(limit)

    @app.post("/api/telegram/test")
    async def telegram_test() -> dict[str, Any]:
        try:
            return await data.send_telegram_test()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (httpx.HTTPError, RuntimeError) as exc:
            error_text = str(exc)
            if isinstance(exc, RuntimeError) and error_text.startswith("Telegram API error "):
                if "can't send messages to the bot" in error_text.lower():
                    detail = (
                        "Telegram 拒绝发送：TELEGRAM_CHAT_ID 指向了机器人账号。"
                        "请改为接收消息的个人或群组 Chat ID；个人聊天需先向机器人发送 /start。"
                    )
                else:
                    detail = f"Telegram 发送失败：{error_text}"
            else:
                detail = (
                    "Telegram 发送失败，请检查网络、Bot Token、Chat ID，"
                    "以及机器人是否已在目标聊天中启动"
                )
            raise HTTPException(status_code=502, detail=detail) from exc

    @app.post("/api/scanner/{action}")
    async def scanner_action(action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise HTTPException(status_code=404, detail="Unknown scanner action")
        try:
            async with data._maintenance_lock:
                method = getattr(data.process, action)
                return await asyncio.to_thread(method)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    return app


def run_dashboard(settings: Settings, host: str, port: int) -> None:
    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_level=settings.log_level.lower())

