from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
from pathlib import Path

from .config import Settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Telegram listener and automated trading dashboard"
    )
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    parser.add_argument("--host", default="127.0.0.1", help="Dashboard bind address")
    parser.add_argument("--port", type=int, default=8000, help="Dashboard port")
    subparsers = parser.add_subparsers(dest="command")
    dashboard = subparsers.add_parser("dashboard", help="Run the monitoring dashboard")
    dashboard.add_argument("--host", default=argparse.SUPPRESS)
    dashboard.add_argument("--port", type=int, default=argparse.SUPPRESS)
    login = subparsers.add_parser(
        "tg-login", help="Sign in to Telegram and save the listener session"
    )
    login.add_argument("--phone", default=None, help="Phone number with country code")
    chats = subparsers.add_parser(
        "tg-chats", help="List Telegram groups the signed-in account has joined"
    )
    chats.add_argument("--limit", type=int, default=100)
    parser.set_defaults(command="dashboard")
    return parser


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def _telegram_client(settings: Settings):
    try:
        from telethon import TelegramClient
        from telethon.sessions import SQLiteSession
    except ImportError:
        raise SystemExit(
            "缺少 telethon 依赖，请先执行：python -m pip install -r requirements.txt"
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
            raise SystemExit("尚未登录，请先运行：python main.py tg-login")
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
    if args.command == "dashboard":
        from .dashboard import run_dashboard

        run_dashboard(settings, args.host, args.port)
    elif args.command == "tg-login":
        asyncio.run(_tg_login(settings, args.phone))
    elif args.command == "tg-chats":
        asyncio.run(_tg_chats(settings, args.limit))


if __name__ == "__main__":
    main()

