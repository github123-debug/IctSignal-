from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sqlite3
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
    subparsers.add_parser(
        "reset-local-data", help="Back up and reset local channel and trading records"
    )
    parser.set_defaults(command="dashboard")
    return parser


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def _reset_local_data(settings: Settings) -> None:
    """Run the same guarded SQLite reset used by the local dashboard."""
    from .maintenance import MaintenanceError, reset_blockers, reset_database
    from .storage import SignalStore

    if settings.trading_enabled or settings.auto_trade_enabled:
        raise SystemExit("重置已阻止：请先关闭 TRADING_ENABLED 和 AUTO_TRADE_ENABLED。")
    try:
        store = SignalStore(settings.database_path)
    except (sqlite3.Error, OSError) as exc:
        raise SystemExit(f"无法打开本地数据库：{type(exc).__name__}") from None
    try:
        blockers = reset_blockers(store.connection)
        if blockers:
            raise SystemExit("重置已阻止：" + "；".join(blockers))
        print(f"本地数据库：{store.path.resolve()}")
        print("此操作会清空本地频道消息、Agent 决策、交易信号/日志、受管订单和操作记录。")
        print("不会操作交易所，不会撤单或平仓，也不会删除 .env、密钥或 Telegram 登录会话。")
        print("先停止正在运行的监控台，并自行确认交易所没有需要继续跟踪的订单或持仓。")
        confirmation = input("输入“我已停止监控台并确认重置数据库”继续：").strip()
        if confirmation != "我已停止监控台并确认重置数据库":
            raise SystemExit("确认文字不匹配，未执行重置。")
        result = reset_database(store)
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("未完成确认，未执行重置。") from None
    except MaintenanceError as exc:
        raise SystemExit(f"重置已阻止：{exc}") from None
    except (sqlite3.Error, OSError) as exc:
        raise SystemExit(f"备份或数据库操作失败，未完成重置：{type(exc).__name__}") from None
    finally:
        store.close()

    print("本地业务数据已清空：")
    for table, count in result["deleted_counts"].items():
        print(f"  {table}: {count}")
    print(f"备份文件：{(settings.database_path.resolve().parent / 'backups' / result['backup_file'])}")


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
    elif args.command == "reset-local-data":
        _reset_local_data(settings)


if __name__ == "__main__":
    main()

