from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .autotrade import STALE_MESSAGE_WINDOW_MS
from .config import Settings
from .storage import SignalStore
from .trade_records import record_channel_signal

LOGGER = logging.getLogger(__name__)

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
NUMERIC_CHAT = re.compile(r"^-?\d+$")

STATE_DISABLED = "disabled"
STATE_UNCONFIGURED = "unconfigured"
STATE_NO_SESSION = "no_session"
STATE_CONNECTING = "connecting"
STATE_CONNECTED = "connected"
STATE_UNAUTHORIZED = "unauthorized"
STATE_ERROR = "error"
STATE_STOPPED = "stopped"
IMAGE_MEDIA_TYPES = frozenset({"photo", "sticker", "gif"})
MEDIA_RETENTION = timedelta(days=2)
MEDIA_CLEANUP_INTERVAL = timedelta(days=2)
HISTORY_CHECK_SECONDS = 60


class SessionUnauthorized(RuntimeError):
    """Raised when the saved Telethon session is missing or no longer valid."""


def _session_rejected(exc: Exception) -> bool:
    return any(base.__name__ in {
        "UnauthorizedError", "AuthKeyError", "AuthKeyNotFound", "AuthKeyInvalidError",
        "AuthKeyUnregisteredError", "AuthKeyDuplicatedError", "SessionRevokedError",
        "SessionExpiredError", "UserDeactivatedError", "UserDeactivatedBanError",
    } for base in type(exc).__mro__)


def _connection_error(exc: Exception) -> bool:
    return _session_rejected(exc) or "FloodWait" in type(exc).__name__


def _to_ms(value: Any) -> int | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def parse_proxy(url: str | None) -> dict[str, Any] | None:
    if not url:
        return None
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "socks5", "socks4"}:
        raise ValueError("TG_PROXY must use the http, socks5 or socks4 scheme")
    if not parsed.hostname:
        raise ValueError("TG_PROXY must include a host")
    default_port = 1080 if scheme.startswith("socks") else 8080
    return {
        "proxy_type": scheme,
        "addr": parsed.hostname,
        "port": parsed.port or default_port,
        "username": unquote(parsed.username) if parsed.username else None,
        "password": unquote(parsed.password) if parsed.password else None,
        "rdns": True,
    }


def _media_type(message: Any) -> str | None:
    for attribute, name in (
        ("photo", "photo"),
        ("video", "video"),
        ("video_note", "video_note"),
        ("voice", "voice"),
        ("audio", "audio"),
        ("sticker", "sticker"),
        ("gif", "gif"),
        ("poll", "poll"),
        ("document", "document"),
    ):
        try:
            if getattr(message, attribute, None) is not None:
                return name
        except Exception:
            continue
    return None


def _media_name(message: Any) -> str | None:
    try:
        file = getattr(message, "file", None)
        name = getattr(file, "name", None)
    except Exception:
        return None
    return str(name) if name else None


def _sender_fields(sender: Any, message: Any) -> dict[str, Any]:
    if sender is None:
        try:
            sender = getattr(message, "sender", None)
        except Exception:
            sender = None
    if sender is None:
        author = getattr(message, "post_author", None)
        return {
            "sender_id": getattr(message, "sender_id", None),
            "sender_name": str(author) if author else "匿名",
            "sender_username": None,
        }
    first = (getattr(sender, "first_name", None) or "").strip()
    last = (getattr(sender, "last_name", None) or "").strip()
    title = (getattr(sender, "title", None) or "").strip()
    username = getattr(sender, "username", None)
    name = " ".join(part for part in (first, last) if part) or title or (
        f"@{username}" if username else "匿名"
    )
    return {
        "sender_id": getattr(sender, "id", None),
        "sender_name": name,
        "sender_username": username,
    }


def normalize_message(
    message: Any, chat_id: int, sender: Any = None
) -> dict[str, Any] | None:
    """Convert a Telethon message-like object into a storable dict."""
    if message is None:
        return None
    if getattr(message, "action", None) is not None:
        return None
    text = str(getattr(message, "message", None) or getattr(message, "raw_text", "") or "")
    media_type = _media_type(message)
    if not text and not media_type:
        return None
    message_id = getattr(message, "id", None)
    sent_ts = _to_ms(getattr(message, "date", None))
    if message_id is None or sent_ts is None:
        return None
    reply_to = getattr(message, "reply_to_msg_id", None)
    if reply_to is None:
        reply_to_obj = getattr(message, "reply_to", None)
        reply_to = getattr(reply_to_obj, "reply_to_msg_id", None)
    fields = _sender_fields(sender, message)
    return {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "sent_ts": sent_ts,
        "text": text,
        "media_type": media_type,
        "media_name": _media_name(message),
        "reply_to_message_id": int(reply_to) if reply_to else None,
        "grouped_id": int(getattr(message, "grouped_id", 0) or 0) or None,
        "edited_ts": _to_ms(getattr(message, "edit_date", None)),
        "is_outgoing": bool(getattr(message, "out", False)),
        **fields,
    }


def beijing_day_start_ms(now: datetime | None = None) -> int:
    moment = (now or datetime.now(timezone.utc)).astimezone(BEIJING)
    start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)


def session_file(settings: Settings, workspace: Path) -> Path:
    path = settings.tg_session_path
    if not path.is_absolute():
        path = workspace / path
    if path.suffix != ".session":
        path = path.with_name(f"{path.name}.session")
    return path


def _iso_utc(ms: int | None) -> str | None:
    if not ms:
        return None
    return (
        datetime.fromtimestamp(ms / 1000, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


class TelegramGroupListener:
    def __init__(
        self,
        settings: Settings,
        store: SignalStore,
        workspace: Path,
        client_factory: Callable[[Settings], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.workspace = workspace
        self._client_factory = client_factory
        self._client: Any = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._message_handler: Callable[[dict[str, Any]], Any] | None = None
        self._handler_tasks: set[asyncio.Task] = set()
        self._deleted_handler: Callable[[int, tuple[int, ...]], Any] | None = None
        self._live_queue: asyncio.Queue | None = None
        self._first_live_id: int | None = None
        self._pending_edits: dict[int, Any] = {}
        self._backoff = 5.0
        self._state = STATE_DISABLED if not settings.tg_listen_enabled else STATE_STOPPED
        self._authorized = False
        self._last_error: str | None = None
        self._chat_id: int | None = None
        self._chat_title = ""
        self._started_at: datetime | None = None
        self._media_lock = asyncio.Lock()
        self._media_cleanup_task: asyncio.Task[None] | None = None
        self._media_cleanup_stop = asyncio.Event()

    def set_message_handler(self, handler: Callable[[dict[str, Any]], Any]) -> None:
        """Compatibility hook for embedded callers. Production uses the inbox worker."""
        self._message_handler = handler

    def set_deleted_handler(self, handler: Callable[[int, tuple[int, ...]], Any]) -> None:
        self._deleted_handler = handler

    def _cursor_key(self, chat_id: int) -> str:
        return f"message_cursor:{int(chat_id)}"

    def _cursor(self, chat_id: int) -> int | None:
        value = self.store.tg_get_state(self._cursor_key(chat_id))
        return int(value) if value is not None else None

    def _advance_cursor(self, chat_id: int, message_id: int) -> None:
        current = self._cursor(chat_id)
        if current is None or message_id > current:
            self.store.tg_set_state(self._cursor_key(chat_id), str(message_id))

    # ------------------------------------------------------------------ paths
    def session_path(self) -> Path:
        return session_file(self.settings, self.workspace)

    def media_directory(self) -> Path:
        """Return the private cache directory for Telegram media previews."""
        database = self.settings.database_path
        if not database.is_absolute():
            database = self.workspace / database
        return database.parent / "tg_media"

    def media_file(self, chat_id: int, message_id: int) -> Path | None:
        directory = self.media_directory()
        stem = f"{int(chat_id)}_{int(message_id)}"
        if not directory.exists():
            return None
        plain = directory / stem
        if plain.is_file():
            return plain
        for path in directory.glob(f"{stem}.*"):
            if path.is_file():
                return path
        return None

    def cleanup_media(self, now: datetime | None = None) -> int:
        """Remove cached Telegram previews older than the two-day retention."""
        directory = self.media_directory()
        if not directory.is_dir():
            return 0
        cutoff = (now or datetime.now(BEIJING)).timestamp() - MEDIA_RETENTION.total_seconds()
        removed = 0
        for path in directory.iterdir():
            try:
                if not path.is_file() or path.is_symlink() or path.stat().st_mtime >= cutoff:
                    continue
                path.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except OSError:
                LOGGER.warning("Could not remove expired Telegram media %s", path, exc_info=True)
        return removed

    async def start_media_cleanup(self) -> None:
        if self._media_cleanup_task is not None and not self._media_cleanup_task.done():
            return
        self._media_cleanup_stop = asyncio.Event()
        self._media_cleanup_task = asyncio.create_task(
            self._media_cleanup_loop(), name="tg-media-cleanup"
        )

    async def stop_media_cleanup(self) -> None:
        task = self._media_cleanup_task
        if task is None:
            return
        self._media_cleanup_stop.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
        self._media_cleanup_task = None

    async def _media_cleanup_loop(self) -> None:
        try:
            while not self._media_cleanup_stop.is_set():
                now = datetime.now(BEIJING)
                next_midnight = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                wait_seconds = max(1.0, (next_midnight - now).total_seconds())
                try:
                    await asyncio.wait_for(
                        self._media_cleanup_stop.wait(), timeout=wait_seconds
                    )
                    continue
                except asyncio.TimeoutError:
                    pass
                removed = self.cleanup_media(next_midnight)
                if removed:
                    LOGGER.info("Removed %d expired Telegram media previews", removed)
                try:
                    await asyncio.wait_for(
                        self._media_cleanup_stop.wait(),
                        timeout=MEDIA_CLEANUP_INTERVAL.total_seconds(),
                    )
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    async def _cache_media(self, message: Any, chat_id: int, message_id: int) -> Path | None:
        """Cache a Telegram attachment so the dashboard can display it later."""
        if _media_type(message) not in IMAGE_MEDIA_TYPES:
            return None
        existing = self.media_file(chat_id, message_id)
        if existing is not None:
            return existing
        downloader = getattr(message, "download_media", None)
        if not callable(downloader):
            return None
        directory = self.media_directory()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            media_kind = _media_type(message)
            extension = {"photo": ".jpg", "sticker": ".webp", "gif": ".gif"}.get(media_kind, "")
            target = directory / f"{int(chat_id)}_{int(message_id)}{extension}"
            result = await downloader(file=str(target))
        except Exception:
            LOGGER.debug("Could not cache Telegram media %s/%s", chat_id, message_id, exc_info=True)
            return None
        if result:
            path = Path(str(result))
            if path.is_file() and path.parent.resolve() == directory.resolve():
                return path
        return self.media_file(chat_id, message_id)

    async def ensure_media(self, chat_id: int, message_id: int) -> Path | None:
        """Fetch and cache a media attachment on demand for an older message."""
        existing = self.media_file(chat_id, message_id)
        if existing is not None:
            return existing
        client = self._client
        if client is None:
            return None
        async with self._media_lock:
            existing = self.media_file(chat_id, message_id)
            if existing is not None:
                return existing
            try:
                message = await client.get_messages(chat_id, ids=int(message_id))
            except Exception:
                LOGGER.debug("Could not fetch Telegram media %s/%s", chat_id, message_id, exc_info=True)
                return None
            if isinstance(message, (list, tuple)):
                message = message[0] if message else None
            if message is None or _media_type(message) not in IMAGE_MEDIA_TYPES:
                return None
            return await self._cache_media(message, chat_id, message_id)

    @property
    def configured(self) -> bool:
        settings = self.settings
        return bool(
            settings.tg_api_id and settings.tg_api_hash and settings.tg_listen_chat
        )

    @property
    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    # ----------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        chat_id = self._chat_id
        if chat_id is None:
            stored = self.store.tg_get_state("chat_id")
            chat_id = int(stored) if stored and stored.lstrip("-").isdigit() else None
        title = self._chat_title or (self.store.tg_get_state("chat_title") or "")
        return {
            "enabled": self.settings.tg_listen_enabled,
            "configured": self.configured,
            "session_present": self.session_path().exists(),
            "state": self._state,
            "connected": self._is_connected(),
            "authorized": self._authorized,
            "running": self.running,
            "chat": self.settings.tg_listen_chat,
            "chat_id": chat_id,
            "message_cursor": self._cursor(chat_id) if chat_id is not None else None,
            "chat_title": title,
            "proxy_configured": bool(self.settings.tg_proxy),
            "last_error": self._last_error,
            "last_message_at": _iso_utc(self.store.tg_last_message_at(chat_id)),
            "message_count": self.store.tg_message_count(chat_id),
            "today_count": self.store.tg_today_count(beijing_day_start_ms(), chat_id),
            "started_at": (
                self._started_at.isoformat().replace("+00:00", "Z")
                if self._started_at
                else None
            ),
        }

    def _is_connected(self) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            return bool(client.is_connected())
        except Exception:
            return False

    # ---------------------------------------------------------------- control
    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self.running:
                return self.status()
            if not self.settings.tg_listen_enabled:
                self._state = STATE_DISABLED
                return self.status()
            if not self.configured:
                self._state = STATE_UNCONFIGURED
                self._last_error = "缺少 TG_API_ID / TG_API_HASH / TG_LISTEN_CHAT 配置"
                return self.status()
            if not self.session_path().exists():
                self._state = STATE_NO_SESSION
                self._last_error = (
                    "尚未登录 Telegram，请先在终端运行 python main.py tg-login"
                )
                return self.status()
            self._stop_event = asyncio.Event()
            self._last_error = None
            self._state = STATE_CONNECTING
            self._task = asyncio.create_task(self._run(), name="tg-listener")
            return self.status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._stop_event.set()
            task = self._task
            if task is not None and not task.done():
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=5)
                if not done:
                    client = self._client
                    if client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            LOGGER.debug("Telegram disconnect failed", exc_info=True)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                else:
                    await asyncio.gather(task, return_exceptions=True)
            elif self._client is not None:
                try:
                    await self._client.disconnect()
                except Exception:
                    LOGGER.debug("Telegram disconnect failed", exc_info=True)
            self._task = None
            pending = list(self._handler_tasks)
            for handler_task in pending:
                handler_task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._client = None
            self._authorized = False
            self._state = STATE_STOPPED
            return self.status()

    async def restart(self) -> dict[str, Any]:
        await self.stop()
        return await self.start()

    # ------------------------------------------------------------ main loop
    async def _run(self) -> None:
        self._backoff = 5
        try:
            while not self._stop_event.is_set():
                flood_wait = 0.0
                try:
                    await self._connect_and_listen()
                    self._last_error = "连接已断开"
                    self._state = STATE_ERROR
                except SessionUnauthorized as exc:
                    self._authorized = False
                    self._last_error = str(exc)
                    self._state = STATE_UNAUTHORIZED
                    LOGGER.warning("Telegram session is not authorized: %s", exc)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - surface any client failure
                    name = type(exc).__name__
                    if _session_rejected(exc):
                        self._authorized = False
                        self._last_error = (
                            "Telegram 会话已失效，请重新运行 python main.py tg-login"
                        )
                        self._state = STATE_UNAUTHORIZED
                        LOGGER.warning("Telegram session rejected: %s", name)
                        return
                    self._last_error = f"{name}: {exc}"
                    self._state = STATE_ERROR
                    LOGGER.warning("Telegram listener error: %s", self._last_error)
                    if "FloodWait" in name:
                        flood_wait = float(getattr(exc, "seconds", 0) or 0) + 1
                finally:
                    client, self._client = self._client, None
                    self._authorized = False
                    if client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            LOGGER.debug("disconnect failed", exc_info=True)
                if self._stop_event.is_set():
                    break
                self._state = STATE_CONNECTING
                await self._wait_reconnect(max(self._backoff, flood_wait))
                self._backoff = min(self._backoff * 2, 60)
        finally:
            if self._state not in {STATE_UNAUTHORIZED, STATE_DISABLED}:
                self._state = STATE_STOPPED

    async def _wait_reconnect(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _connect_and_listen(self) -> None:
        if self.settings.tg_proxy:
            parse_proxy(self.settings.tg_proxy)  # fail fast on a bad proxy URL
        client = self._make_client()
        self._client = client
        # Telegram message timestamps have second precision.
        self._started_at = datetime.now(timezone.utc).replace(microsecond=0)
        await client.connect()
        if not await client.is_user_authorized():
            raise SessionUnauthorized(
                "Telegram 会话未授权或已失效，请重新运行 python main.py tg-login"
            )
        self._authorized = True
        entity = await self._resolve_entity(client)
        self._chat_id = self._peer_id(entity)
        self._chat_title = (
            getattr(entity, "title", None)
            or getattr(entity, "username", None)
            or str(self._chat_id)
        )
        self.store.tg_set_state("chat_id", str(self._chat_id))
        self.store.tg_set_state("chat_title", str(self._chat_title))

        from telethon import events  # lazy import: dashboard stays usable without it

        self._live_queue = asyncio.Queue()
        self._first_live_id = None
        client.add_event_handler(self._on_new_message, events.NewMessage(chats=entity))
        client.add_event_handler(
            self._on_edit_message, events.MessageEdited(chats=entity)
        )
        client.add_event_handler(
            self._on_deleted_message, events.MessageDeleted(chats=entity)
        )

        # Event handlers enqueue immediately. The consumer starts only after the
        # durable cursor has been read, keeping pushes received during backfill.
        self._state = STATE_CONNECTED
        self._backoff = 5
        self._last_error = None
        LOGGER.info(
            "Telegram group listener connected to %s (%s)",
            self._chat_title,
            self._chat_id,
        )
        # Keep the existing read-only dashboard archive separate from the inbox.
        history = asyncio.create_task(
            self._history_loop(client, entity, self._chat_id, self._started_at),
            name="tg-history",
        )
        consumer = asyncio.create_task(
            self._consume_updates(client, entity, self._chat_id), name="tg-inbox-ingest"
        )
        disconnected = asyncio.create_task(client.run_until_disconnected(), name="tg-disconnect")
        stopped = asyncio.create_task(self._stop_event.wait(), name="tg-stop")
        try:
            done, _ = await asyncio.wait(
                {history, consumer, disconnected, stopped}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is not stopped:
                    task.result()
        finally:
            self._live_queue = None
            self._pending_edits.clear()
            for task in (history, consumer, disconnected, stopped):
                task.cancel()
            await asyncio.gather(history, consumer, disconnected, stopped, return_exceptions=True)

    async def _consume_updates(self, client: Any, entity: Any, chat_id: int) -> None:
        cursor = self._cursor(chat_id)
        if cursor is None:
            latest = await client.get_messages(entity, limit=1)
            if not isinstance(latest, (list, tuple)):
                latest = [latest] if latest is not None else []
            cursor = int(latest[0].id) if latest else 0
            # The baseline request can already include a live push that has
            # not reached the inbox. Leave it recoverable after a crash.
            if self._first_live_id is not None:
                cursor = min(cursor, self._first_live_id - 1)
            self.store.tg_set_state(self._cursor_key(chat_id), str(cursor))
        async for message in client.iter_messages(entity, min_id=cursor, reverse=True):
            if getattr(message, "chat_id", chat_id) != chat_id:
                continue
            await self._persist_message(message, chat_id)
        queue = self._live_queue
        if queue is None:
            return
        while not self._stop_event.is_set():
            event, edited = await queue.get()
            try:
                if not edited and int(event.message.id) <= cursor:
                    # A replayed push can predate the first-run baseline even
                    # though there was intentionally no inbox entry for it.
                    continue
                await self._store_event(event, edited=edited)
            finally:
                if edited and self._pending_edits.get(event.message.id) is event.message:
                    self._pending_edits.pop(event.message.id)
                queue.task_done()

    async def _history_loop(
        self, client: Any, entity: Any, chat_id: int, started_at: datetime
    ) -> None:
        since_ms = beijing_day_start_ms(started_at)
        while not self._stop_event.is_set():
            # This optional archive only supplies dashboard history. It must
            # never claim an inbox revision ahead of the cursor scan.
            now = datetime.now(timezone.utc).replace(microsecond=0)
            before = max(started_at, now - timedelta(milliseconds=STALE_MESSAGE_WINDOW_MS))
            delay = HISTORY_CHECK_SECONDS
            try:
                count = await self._recover_history(client, entity, chat_id, since_ms, before)
            except Exception as exc:
                if _connection_error(exc):
                    raise
                delay = max(delay, getattr(exc, "seconds", 0) or 0)
                LOGGER.warning("Telegram history check failed for %s, retrying in %ss: %s",
                               chat_id, delay, type(exc).__name__)
            else:
                if count:
                    LOGGER.info("Recovered %d Telegram messages for %s (history only)", count, chat_id)
                # Advance only after a complete scan. Overlap a minute for late
                # arrivals, regardless of newer IDs already received by push.
                since_ms = max(since_ms, int(before.timestamp() * 1000) - HISTORY_CHECK_SECONDS * 1000)
            await asyncio.sleep(delay)

    async def _recover_history(
        self, client: Any, entity: Any, chat_id: int, since_ms: int, before: datetime
    ) -> int:
        """Fill gaps newest first, without replaying messages into the trader."""
        before_ms = int(before.timestamp() * 1000)
        recovered = 0
        async for message in client.iter_messages(entity, offset_date=before):
            if getattr(message, "chat_id", chat_id) != chat_id:
                continue
            sent_ts = _to_ms(getattr(message, "date", None))
            if sent_ts is None or sent_ts >= before_ms:
                continue
            if sent_ts < since_ms:
                break
            data = normalize_message(message, chat_id)
            if data is None:
                continue
            if self._persist_historical(data):
                recovered += 1
        return recovered

    def _persist_historical(self, data: dict[str, Any]) -> bool:
        if not self.store.insert_tg_message(data):
            return False
        env = getattr(self.settings, "trading_scope", self.settings.trading_env)
        record_channel_signal(self.store, env, data, historical=True)
        return True

    def _make_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self.settings)
        try:
            from telethon import TelegramClient
            from telethon.sessions import SQLiteSession
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise RuntimeError(
                "缺少 telethon 依赖，请执行 python -m pip install -r requirements.txt"
            ) from exc
        return TelegramClient(
            SQLiteSession(str(self.session_path().with_suffix(""))),
            self.settings.tg_api_id,
            self.settings.tg_api_hash,
            proxy=parse_proxy(self.settings.tg_proxy),
            catch_up=False,
            connection_retries=3,
            retry_delay=2,
            auto_reconnect=False,
            request_retries=3,
        )

    @staticmethod
    def _peer_id(entity: Any) -> int:
        try:
            from telethon import utils

            return int(utils.get_peer_id(entity))
        except Exception:
            return int(getattr(entity, "id"))

    async def _resolve_entity(self, client: Any) -> Any:
        raw = self.settings.tg_listen_chat.strip()
        target: Any = int(raw) if NUMERIC_CHAT.match(raw) else raw
        try:
            resolved = await client.get_entity(target)
            if not isinstance(target, int) or self._peer_id(resolved) == target:
                return resolved
            raise ValueError("Telegram 返回的会话 ID 与监听目标不一致")
        except Exception as direct_error:
            if _connection_error(direct_error):
                raise
            try:
                async for dialog in client.iter_dialogs(limit=300):
                    entity = dialog.entity
                    if isinstance(target, int):
                        if dialog.id == target and self._peer_id(entity) == target:
                            return entity
                    elif getattr(entity, "title", None) == raw:
                        return entity
            except Exception as exc:
                if _connection_error(exc):
                    raise
                LOGGER.debug("dialog scan failed", exc_info=True)
            raise ValueError(
                f"无法解析群 {raw}，请确认账号已加入该群，或用 tg-chats 复制群 id"
            ) from direct_error

    # -------------------------------------------------------------- handlers
    async def _cache_reply_target(self, chat_id: int, reply_id: int | None) -> None:
        if not reply_id or self.store.tg_message(chat_id, int(reply_id)) is not None:
            return
        client = self._client
        if client is None:
            return
        try:
            # Fetch the full Telegram object when the reply target was missed
            # locally (albums and media replies can arrive out of order).
            message = await client.get_messages(chat_id, ids=int(reply_id))
        except Exception as exc:
            if _connection_error(exc):
                raise
            LOGGER.debug("Could not fetch replied Telegram message %s", reply_id, exc_info=True)
            return
        if isinstance(message, (list, tuple)):
            message = message[0] if message else None
        if message is None:
            return
        sender = getattr(message, "sender", None)
        if sender is None:
            try:
                sender = await client.get_entity(getattr(message, "sender_id", None))
            except Exception as exc:
                if _connection_error(exc):
                    raise
                sender = None
        data = normalize_message(message, chat_id, sender)
        if data is None:
            return
        self._persist_historical(data)

    async def _on_new_message(self, event: Any) -> None:
        try:
            if self._chat_id is not None and event.chat_id != self._chat_id:
                return
            if self._live_queue is not None:
                mid = int(event.message.id)
                if self._first_live_id is None or mid < self._first_live_id:
                    self._first_live_id = mid
                self._live_queue.put_nowait((event, False))
                return
            await self._store_event(event)
        except Exception:  # noqa: BLE001 - never kill the update loop
            LOGGER.exception("Failed to store Telegram group message")

    async def _store_event(self, event: Any, *, edited: bool = False) -> bool:
        try:
            sender = await event.get_sender()
        except Exception as exc:
            if _connection_error(exc):
                raise
            sender = getattr(event.message, "sender", None)
        return await self._persist_message(event.message, event.chat_id, sender, edited=edited)

    async def _persist_message(
        self, message: Any, chat_id: int, sender: Any = None, *, edited: bool = False
    ) -> bool:
        data = normalize_message(message, chat_id, sender)
        if data is None:
            return False
        await self._cache_reply_target(chat_id, data.get("reply_to_message_id"))
        # A later push may already supersede the page fetched from Telegram.
        # Never enqueue a stale opening while its edit waits behind backfill.
        pending = self._pending_edits.get(data["message_id"])
        if pending is not None and not edited:
            newer = normalize_message(pending, chat_id)
            if newer and (newer.get("edited_ts") or 0) >= (data.get("edited_ts") or 0):
                data = newer
        if (edited or pending is not None) and not data.get("edited_ts"):
            data["edited_ts"] = int(datetime.now(timezone.utc).timestamp() * 1000)
        existing = self.store.tg_message(chat_id, data["message_id"])
        # An edit can be delivered before its original during catch-up. Never
        # reconstruct an executable original revision after the edited version.
        if existing and (existing.get("edited_ts") or 0) > (data.get("edited_ts") or 0):
            # Even the newest version may only be a dashboard archive or an
            # interrupted write. Repair its inbox entry before acknowledging.
            data = existing
        if data.get("edited_ts") and existing:
            self.store.update_tg_message(data)
        else:
            self.store.insert_tg_message(data)
        # tg_messages may already exist after a crash between its write and the
        # inbox write. Always repair the inbox before acknowledging the cursor.
        env = getattr(self.settings, "trading_scope", self.settings.trading_env)
        accepted = self.store.automation.enqueue(env, data)
        if not edited and (accepted or self.store.connection.execute(
            "SELECT 1 FROM channel_inbox WHERE env=? AND chat_id=? AND message_id=? LIMIT 1",
            (env, chat_id, data["message_id"]),
        ).fetchone()):
            self._advance_cursor(chat_id, data["message_id"])
        if accepted and self._message_handler is not None and self._state == STATE_CONNECTED:
            task = asyncio.create_task(self._run_handler(data), name="tg-message-agent")
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)
        return accepted

    async def _run_handler(self, message: dict[str, Any]) -> None:
        try:
            if self._message_handler is not None:
                await self._message_handler({**message, "_legacy_callback": True})
        except Exception:  # noqa: BLE001
            LOGGER.exception("Telegram message handler failed")

    async def _on_edit_message(self, event: Any) -> None:
        try:
            if self._chat_id is not None and event.chat_id != self._chat_id:
                return
            if self._live_queue is not None:
                previous = self._pending_edits.get(event.message.id)
                if ((_to_ms(getattr(event.message, "edit_date", None)) or 0)
                        >= (_to_ms(getattr(previous, "edit_date", None)) or 0)):
                    self._pending_edits[event.message.id] = event.message
                self._live_queue.put_nowait((event, True))
                return
            await self._store_event(event, edited=True)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to update edited Telegram message")

    async def _on_deleted_message(self, event: Any) -> None:
        chat_id = getattr(event, "chat_id", None)
        # Delete updates for basic groups can omit the peer entirely. In that
        # case we cannot safely associate globally-scoped message IDs with the
        # configured chat, so leave the managed order untouched.
        if chat_id is None or (self._chat_id is not None and int(chat_id) != self._chat_id):
            return
        deleted_handler = self._deleted_handler
        if deleted_handler is None:
            callback = getattr(self._message_handler, "__self__", None)
            deleted_handler = getattr(callback, "handle_deleted_messages", None)
        deleted_ids = tuple(int(value) for value in (getattr(event, "deleted_ids", None) or ()))
        if not deleted_ids:
            return
        # A queued or currently classified opening may not have an order yet.
        # Mark it synchronously before requesting cancellation of pending orders.
        for message_id in deleted_ids:
            self.store.tg_set_state(f"deleted:{chat_id}:{message_id}", "1")
        if not callable(deleted_handler):
            return
        task = asyncio.create_task(
            deleted_handler(int(chat_id), deleted_ids), name="tg-deleted-message-agent"
        )
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)
