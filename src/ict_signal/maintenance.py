"""Guarded local-data maintenance with read-only exchange verification."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

BUSINESS_TABLES = (
    'tg_messages', 'tg_state', 'trade_log',
    'auto_trades', 'managed_trades', 'agent_decisions', 'channel_trade_records', 'trade_operations',
    'deleted_channel_trade_records', 'channel_inbox', 'automation_alerts', 'history_settings',
    'trade_executions', 'trade_cashflows', 'history_sync_state', 'history_key_scopes',
    'history_source_bindings', 'history_source_snapshots', 'history_raw_events',
    'managed_trade_message_aliases', 'managed_trade_album_groups',
)
TERMINAL_TRADE_STATUSES = {'closed', 'error', 'cancelled', 'missed'}
REVIEW_CONFIRMATION = '确认无持仓及挂单'


class MaintenanceError(RuntimeError):
    pass


def pending_managed_reviews(store) -> list[dict]:
    rows = store.connection.execute(
        "SELECT env,fingerprint,chat_id,message_id,contract,direction,status,state FROM managed_trades "
        "WHERE status NOT IN ('closed','error','cancelled','missed') ORDER BY updated_at DESC"
    ).fetchall()
    return [{**{key: row[key] for key in ('env', 'fingerprint', 'chat_id', 'message_id',
                                        'contract', 'direction', 'status')},
             'reason': json.loads(row['state']).get('error') or ''} for row in rows]


def _managed_review_target(store, env: str, fingerprint: str):
    row = store.connection.execute(
        'SELECT * FROM managed_trades WHERE env=? AND fingerprint=?', (env, fingerprint),
    ).fetchone()
    if row is None:
        raise MaintenanceError('找不到当前环境的受管订单')
    if row['status'] in TERMINAL_TRADE_STATUSES:
        raise MaintenanceError('该订单已结束，无需重复结案')
    return row


def _uncertain_review_operations(store, env: str, fingerprint: str, contract: str) -> list[dict]:
    rows = store.connection.execute(
        "SELECT * FROM trade_operations WHERE env=? AND contract=? AND status IN ('submitting','unknown')",
        (env, contract),
    ).fetchall()
    related = []
    for row in rows:
        # Follow-up operation keys may embed the original target after their own fingerprint.
        belongs = f':{fingerprint}:' in f":{row['operation_key']}:"
        if belongs:
            related.append(dict(row))
    return related


async def check_managed_review(store, client, env: str, fingerprint: str) -> dict:
    target = _managed_review_target(store, env, fingerprint)
    contract = target['contract']
    positions, orders, price_orders = await asyncio.gather(
        client.get_positions(), client.get_orders('open', contract, 100),
        client.get_price_orders('open', contract, 100),
    )
    if any(not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
           for rows in (positions, orders, price_orders)):
        raise MaintenanceError('交易所返回不完整，无法确认持仓或挂单，请稍后重新核对')
    exposure = Decimal(0)
    for position in positions:
        if not position.get('contract'):
            raise MaintenanceError('交易所持仓缺少合约信息，无法确认结案')
        if position['contract'] != contract:
            continue
        try:
            size = Decimal(str(position['size']))
            if not size.is_finite():
                raise ValueError
        except (KeyError, InvalidOperation, ValueError):
            raise MaintenanceError('交易所持仓数量无效，无法确认结案') from None
        # Sum gross exposure so hedge-mode long and short positions cannot cancel out.
        exposure += abs(size)
    related = _uncertain_review_operations(store, env, fingerprint, contract)
    blockers = []
    if exposure:
        blockers.append(f'{contract} 仍有 {exposure} 张持仓，请先在交易所处理后重新核对')
    if orders:
        blockers.append(f'{contract} 仍有普通挂单，请先在交易所撤单后重新核对')
    if price_orders:
        blockers.append(f'{contract} 仍有止盈止损/条件委托，请先在交易所撤单后重新核对')
    return {
        'env': env, 'fingerprint': fingerprint, 'contract': contract,
        'position_size': str(exposure), 'open_order_count': len(orders),
        'price_order_count': len(price_orders), 'uncertain_operation_count': len(related),
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'can_resolve': not blockers, 'blockers': blockers,
    }


async def resolve_managed_review(store, client, env: str, fingerprint: str, note: str) -> dict:
    snapshot = await check_managed_review(store, client, env, fingerprint)
    if snapshot['blockers']:
        raise MaintenanceError('；'.join(snapshot['blockers']))
    connection = store.connection
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        target = _managed_review_target(store, env, fingerprint)
        related = _uncertain_review_operations(store, env, fingerprint, target['contract'])
        state = json.loads(target['state'])
        review = {'note': note, 'snapshot': snapshot, 'previous_status': target['status'],
                  'previous_state': dict(state), 'previous_error': state.get('error'),
                  'operations': related}
        if 'filled_size' in state:
            state.setdefault('entry_filled_size', state['filled_size'])
        state.update(status='closed', state='manually_closed', filled_size=0,
                     error=None, manual_review=review)
        connection.execute(
            'UPDATE managed_trades SET status=?,state=?,updated_at=CURRENT_TIMESTAMP '
            'WHERE env=? AND fingerprint=?', ('closed', json.dumps(state, ensure_ascii=False), env, fingerprint),
        )
        for operation in related:
            # Keep the original response and the operation key for audit and deduplication.
            connection.execute(
                "UPDATE trade_operations SET status='manually_resolved',updated_at=CURRENT_TIMESTAMP "
                'WHERE env=? AND operation_key=?', (env, operation['operation_key']),
            )
        connection.execute(
            'INSERT INTO trade_log(env,action,contract,payload,status,message) VALUES (?,?,?,?,?,?)',
            (env, 'manual_review_close', target['contract'],
             json.dumps({'fingerprint': fingerprint, **review}, ensure_ascii=False), 'success', note),
        )
    return {'status': 'closed', 'snapshot': snapshot, 'message': '已记录人工核对结案，交易所账户未作修改'}


def pending_trade_warnings(connection: sqlite3.Connection) -> list[str]:
    blockers = []
    for table, label in (('managed_trades', '受管订单'), ('auto_trades', '旧版自动订单')):
        terminal = "'closed','error','cancelled','missed'" if table == 'managed_trades' else "'closed','error','missed'"
        count = connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE status NOT IN ({terminal})"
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
    backup = backup_database(connection, store.path)
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        _remember_cleared_messages(connection, None)
        deleted = {table: connection.execute(f'DELETE FROM {table}').rowcount for table in BUSINESS_TABLES}
    return {'deleted_counts': deleted, 'backup_file': backup.name}
