from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .exchange import MarketDataError
from .message import build_signal_message
from .replay import parse_utc, replay_from_market
from .scanner import LiveScanner
from .storage import SignalStore


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ict-signal", description="ICT ordered Telegram signal scanner"
    )
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    subparsers = parser.add_subparsers(dest="command", required=True)
    live = subparsers.add_parser("live", help="Run the live scanner")
    live.add_argument("--once", action="store_true", help="Run one polling cycle")
    replay = subparsers.add_parser("replay", help="Replay Binance historical data")
    replay.add_argument("--symbol", required=True)
    replay.add_argument("--start", required=True, help="UTC ISO time")
    replay.add_argument("--end", required=True, help="UTC ISO time")
    signals = subparsers.add_parser("signals", help="Show persisted signals")
    signals.add_argument("--limit", type=int, default=20)
    dashboard = subparsers.add_parser("dashboard", help="Run the monitoring dashboard")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8000)
    login = subparsers.add_parser(
        "tg-login", help="Sign in to Telegram and save the listener session"
    )
    login.add_argument("--phone", default=None, help="Phone number with country code")
    chats = subparsers.add_parser(
        "tg-chats", help="List Telegram groups the signed-in account has joined"
    )
    chats.add_argument("--limit", type=int, default=100)
    return parser


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)


async def _live(settings: Settings, once: bool) -> None:
    scanner = LiveScanner(settings)
    try:
        await scanner.run(once=once)
    finally:
        scanner.close()


async def _replay(settings: Settings, symbol: str, start: str, end: str) -> None:
    result = await replay_from_market(
        settings, symbol.upper(), parse_utc(start), parse_utc(end)
    )
    print(f"Replay {result.symbol}: {len(result.signals)} signal(s)")
    for signal in result.signals:
        moment = datetime.fromtimestamp(signal.signal_ts / 1000, timezone.utc).isoformat()
        print(f"\n[{moment}]\n{build_signal_message(signal)}")


def _signals(settings: Settings, limit: int) -> None:
    with SignalStore(settings.database_path) as store:
        rows = store.recent_signals(limit)
    for row in rows:
        moment = datetime.fromtimestamp(row["signal_ts"] / 1000, timezone.utc).isoformat()
        print(
            f"{moment} {row['symbol']} {row['direction']} "
            f"{row['liquidity_level']} {row['delivery_status']} {row['fingerprint']}"
        )


def _telegram_client(settings: Settings):
    try:
        from telethon import TelegramClient
        from telethon.sessions import SQLiteSession
    except ImportError:
        raise SystemExit(
            "缺少 telethon 依赖，请先执行：pip install telethon \"python-socks[asyncio]\""
        ) from None
    from .tg_listener import parse_proxy, session_file

    if not settings.tg_api_id or not settings.tg_api_hash:
        raise SystemExit("请先在 .env 中配置 TG_API_ID 和 TG_API_HASH")
    path = session_file(settings, Path.cwd())
    return TelegramClient(
        SQLiteSession(str(path.with_suffix(""))),
        settings.tg_api_id,
        settings.tg_api_hash,
        proxy=parse_proxy(settings.tg_proxy),
    )


async def _tg_login(settings: Settings, phone: str | None) -> None:
    client = _telegram_client(settings)
    try:
        await client.connect()
        if await client.is_user_authorized():
            print("该会话已登录，无需重复登录。")
        else:
            number = (phone or input("Telegram 手机号（含国家区号，如 +8613...）：")).strip()
            await client.send_code_request(number)
            code = input("Telegram 验证码：").strip()
            try:
                await client.sign_in(phone=number, code=code)
            except Exception as exc:
                from telethon.errors import SessionPasswordNeededError

                if not isinstance(exc, SessionPasswordNeededError):
                    raise
                password = getpass.getpass("两步验证密码：")
                await client.sign_in(password=password)
        me = await client.get_me()
        name = " ".join(
            part for part in (me.first_name, me.last_name) if part
        ) or me.username or str(me.id)
        print(f"已登录：{name}" + (f" (@{me.username})" if me.username else ""))
        print(f"会话已保存：{client.session.filename}")
    except EOFError:
        raise SystemExit("需要在可交互的终端中运行 tg-login") from None
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - present a readable CLI error
        raise SystemExit(f"登录失败：{type(exc).__name__}: {exc}") from None
    finally:
        await client.disconnect()


async def _tg_chats(settings: Settings, limit: int) -> None:
    client = _telegram_client(settings)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise SystemExit("尚未登录，请先运行：ict-signal tg-login")
        dialogs = await client.get_dialogs(limit=max(1, limit))
    finally:
        await client.disconnect()
    rows = [dialog for dialog in dialogs if dialog.is_group or dialog.is_channel]
    if not rows:
        print("未找到已加入的群组或频道")
        return
    print(f"{'群 ID':<18} {'类型':<6} 标题 / 用户名")
    for dialog in rows:
        kind = "群组" if dialog.is_group else "频道"
        username = getattr(dialog.entity, "username", None)
        suffix = f"  @{username}" if username else ""
        print(f"{dialog.id:<18} {kind:<6} {dialog.title}{suffix}")
    print("\n把上面「群 ID」或 @用户名 填入 .env 的 TG_LISTEN_CHAT")


def main() -> None:
    args = _parser().parse_args()
    settings = Settings.from_env(args.env_file)
    _configure_logging(settings.log_level)
    if args.command == "live":
        try:
            asyncio.run(_live(settings, args.once))
        except MarketDataError as exc:
            print(f"Market data error: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
    elif args.command == "replay":
        try:
            asyncio.run(_replay(settings, args.symbol, args.start, args.end))
        except MarketDataError as exc:
            print(f"Market data error: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
    elif args.command == "signals":
        _signals(settings, args.limit)
    elif args.command == "dashboard":
        from .dashboard import run_dashboard

        run_dashboard(settings, args.host, args.port)
    elif args.command == "tg-login":
        asyncio.run(_tg_login(settings, args.phone))
    elif args.command == "tg-chats":
        asyncio.run(_tg_chats(settings, args.limit))


if __name__ == "__main__":
    main()

