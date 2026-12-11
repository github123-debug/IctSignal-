"""Guarded local-data maintenance. No exchange APIs or filesystem deletion."""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

BUSINESS_TABLES = (
    'tg_messages', 'tg_state', 'trade_log',
    'auto_trades', 'managed_trades', 'agent_decisions', 'channel_trade_records', 'trade_operations',
    'deleted_channel_trade_records', 'channel_inbox', 'automation_alerts',
)


class MaintenanceError(RuntimeError):
    pass


def reset_blockers(connection: sqlite3.Connection) -> list[str]:
    blockers = []
    for table, label in (('managed_trades', '受管订单'), ('auto_trades', '旧版自动订单')):
        count = connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE status NOT IN ('closed','error','cancelled','missed')"
        ).fetchone()[0]
        if count:
            blockers.append(f'存在 {count} 条未结束或待核对的{label}')
    count = connection.execute(
        "SELECT COUNT(*) FROM trade_operations WHERE status IN ('submitting','unknown')"
    ).fetchone()[0]
    if count:
        blockers.append(f'存在 {count} 条提交中或结果未知的交易操作')
    return blockers


def backup_database(connection: sqlite3.Connection, database_path: Path) -> Path:
    folder = database_path.resolve().parent / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    target = folder / f'{database_path.stem}-{stamp}-{uuid4().hex[:8]}.sqlite3'
    with sqlite3.connect(target) as backup:
        connection.backup(backup)
    return target


def _remember_cleared_messages(connection: sqlite3.Connection, chat_id: int | None) -> None:
    # Preserve boundaries OUTSIDE resettable tables. Includes decision-only messages.
    for table in ('tg_messages', 'agent_decisions', 'channel_trade_records', 'managed_trades',
                  'channel_inbox', 'deleted_channel_trade_records'):
        query = f'SELECT chat_id,MAX(message_id) FROM {table}'
        params = ()
        if chat_id is not None:
            query += ' WHERE chat_id=?'
            params = (chat_id,)
        query += ' GROUP BY chat_id'
        for current_chat, highest in connection.execute(query, params).fetchall():
            if highest is None:
                continue
            connection.execute(
                'INSERT INTO maintenance_message_floors(chat_id,message_id) VALUES (?,?) '
                'ON CONFLICT(chat_id) DO UPDATE SET message_id=MAX(message_id,excluded.message_id)',
                (current_chat, highest),
            )
    connection.execute(
        "INSERT INTO maintenance_meta(key,value) VALUES ('last_clear_at',?) "
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (str(time.time()),),
    )


def clear_history(store, chat_id: int) -> dict:
    if type(chat_id) is not int:
        raise MaintenanceError('无法确定当前频道，未清空任何消息')
    connection = store.connection
    backup = backup_database(connection, store.path)  # fail closed if backup fails
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        _remember_cleared_messages(connection, chat_id)
        count = connection.execute('DELETE FROM tg_messages WHERE chat_id=?', (chat_id,)).rowcount
    return {'deleted_counts': {'tg_messages': count}, 'backup_file': backup.name}


def reset_database(store) -> dict:
    connection = store.connection
    blockers = reset_blockers(connection)
    if blockers:
        raise MaintenanceError('；'.join(blockers))
    backup = backup_database(connection, store.path)
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        # Recheck under the write lock before changing anything.
        blockers = reset_blockers(connection)
        if blockers:
            raise MaintenanceError('；'.join(blockers))
        _remember_cleared_messages(connection, None)
        deleted = {table: connection.execute(f'DELETE FROM {table}').rowcount for table in BUSINESS_TABLES}
    return {'deleted_counts': deleted, 'backup_file': backup.name}
