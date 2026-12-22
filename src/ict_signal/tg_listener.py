from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .config import Settings
from .storage import SignalStore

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


class SessionUnauthorized(RuntimeError):
    """Raised when the saved Telethon session is missing or no longer valid."""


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
        self._message_handler = handler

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
        backoff = 5
        try:
            while not self._stop_event.is_set():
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
                    if "Unauthorized" in name or "AuthKey" in name:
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
                    wait = getattr(exc, "seconds", 0) or 0
                    if wait:
                        backoff = max(backoff, min(int(wait) + 1, 900))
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
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=backoff
                    )
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60)
        finally:
            if self._state not in {STATE_UNAUTHORIZED, STATE_DISABLED}:
                self._state = STATE_STOPPED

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

        client.add_event_handler(self._on_new_message, events.NewMessage(chats=entity))
        client.add_event_handler(
            self._on_edit_message, events.MessageEdited(chats=entity)
        )
        client.add_event_handler(
            self._on_deleted_message, events.MessageDeleted(chats=entity)
        )

        self._state = STATE_CONNECTED
        self._last_error = None
        LOGGER.info(
            "Telegram group listener connected to %s (%s)",
            self._chat_title,
            self._chat_id,
        )
        await client.run_until_disconnected()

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
            try:
                async for dialog in client.iter_dialogs(limit=300):
                    entity = dialog.entity
                    if isinstance(target, int):
                        if dialog.id == target and self._peer_id(entity) == target:
                            return entity
                    elif getattr(entity, "title", None) == raw:
                        return entity
            except Exception:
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
        except Exception:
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
            except Exception:
                sender = None
        data = normalize_message(message, chat_id, sender)
        if data is None:
            return
        self.store.insert_tg_message(data)
        from .trade_records import record_channel_signal
        record_channel_signal(
            self.store, getattr(self.settings, "trading_scope", self.settings.trading_env), data
        )

    async def _on_new_message(self, event: Any) -> None:
        try:
            if self._chat_id is not None and event.chat_id != self._chat_id:
                return
            sent_ts = _to_ms(getattr(event.message, "date", None))
            started_ts = _to_ms(self._started_at)
            if sent_ts is not None and started_ts is not None and sent_ts < started_ts:
                return
            sender = None
            try:
                sender = await event.get_sender()
            except Exception:
                sender = getattr(event.message, "sender", None)
            data = normalize_message(event.message, event.chat_id, sender)
            if data is None:
                return
            await self._cache_reply_target(event.chat_id, data.get("reply_to_message_id"))
            stored = self.store.insert_tg_message(data)
            from .trade_records import record_channel_signal
            record_channel_signal(
                self.store, getattr(self.settings, "trading_scope", self.settings.trading_env), data
            )
            if stored and self._message_handler is not None and self._state == STATE_CONNECTED:
                task = asyncio.create_task(self._run_handler(data), name="tg-message-agent")
                self._handler_tasks.add(task)
                task.add_done_callback(self._handler_tasks.discard)
        except Exception:  # noqa: BLE001 - never kill the update loop
            LOGGER.exception("Failed to store Telegram group message")

    async def _run_handler(self, message: dict[str, Any]) -> None:
        try:
            await self._message_handler(message)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            LOGGER.exception("Telegram message handler failed")

    async def _on_edit_message(self, event: Any) -> None:
        try:
            if self._chat_id is not None and event.chat_id != self._chat_id:
                return
            sender = None
            try:
                sender = await event.get_sender()
            except Exception:
                sender = getattr(event.message, "sender", None)
            data = normalize_message(event.message, event.chat_id, sender)
            if data is None:
                return
            await self._cache_reply_target(event.chat_id, data.get("reply_to_message_id"))
            stored = self.store.update_tg_message(data)
            if (stored and data.get("reply_to_message_id") and self._message_handler is not None
                    and self._state == STATE_CONNECTED):
                task = asyncio.create_task(self._run_handler(data), name="tg-edited-reply-agent")
                self._handler_tasks.add(task)
                task.add_done_callback(self._handler_tasks.discard)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to update edited Telegram message")

    async def _on_deleted_message(self, event: Any) -> None:
        chat_id = getattr(event, "chat_id", None)
        # Delete updates for basic groups can omit the peer entirely. In that
        # case we cannot safely associate globally-scoped message IDs with the
        # configured chat, so leave the managed order untouched.
        if chat_id is None or (self._chat_id is not None and int(chat_id) != self._chat_id):
            return
        handler = self._message_handler
        callback = getattr(handler, "__self__", None)
        deleted_handler = getattr(callback, "handle_deleted_messages", None)
        if not callable(deleted_handler):
            return
        deleted_ids = tuple(int(value) for value in (getattr(event, "deleted_ids", None) or ()))
        if not deleted_ids:
            return
        task = asyncio.create_task(
            deleted_handler(int(chat_id), deleted_ids), name="tg-deleted-message-agent"
        )
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)
