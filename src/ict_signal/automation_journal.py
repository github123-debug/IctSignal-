"""Durable Telegram inbox, immutable revision audit, and alert outbox."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any


class AutomationJournal:
    def __init__(self, store: Any) -> None:
        self.store = store
        self.db = store.connection
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS channel_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, env TEXT NOT NULL,
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                revision TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
                accepted_ms INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                intent TEXT, result TEXT, completed_ms INTEGER,
                UNIQUE(env,chat_id,message_id,kind,revision)
            );
            CREATE INDEX IF NOT EXISTS idx_channel_inbox_pending ON channel_inbox(env,status,id);
            CREATE TABLE IF NOT EXISTS automation_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, env TEXT NOT NULL,
                dedupe_key TEXT NOT NULL, message TEXT NOT NULL,
                created_ms INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt_ms INTEGER NOT NULL DEFAULT 0,
                last_error TEXT, delivered_ms INTEGER, UNIQUE(env,dedupe_key)
            );
            """
        )
        self.db.commit()

    @staticmethod
    def revision(message: dict) -> str:
        raw = f"{message.get('edited_ts') or 0}:{message.get('text') or ''}"
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]

    def enqueue(self, env: str, message: dict, *, commit: bool = True) -> bool:
        if self.store.message_was_cleared(message['chat_id'], message['message_id']):
            return False
        edited = bool(message.get('edited_ts'))
        cursor = self.db.execute(
            'INSERT OR IGNORE INTO channel_inbox(env,chat_id,message_id,revision,kind,payload,accepted_ms) '
            'VALUES (?,?,?,?,?,?,?)',
            (env, message['chat_id'], message['message_id'],
             self.revision(message) if edited else 'original', 'edit' if edited else 'new',
             json.dumps(message, ensure_ascii=False), int(time.time() * 1000)),
        )
        if commit:
            self.db.commit()
        return cursor.rowcount == 1

    def next_message(self, env: str) -> dict | None:
        with self.db:
            row = self.db.execute(
                "SELECT * FROM channel_inbox WHERE env=? AND status='queued' ORDER BY id LIMIT 1",
                (env,),
            ).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE channel_inbox SET status='processing' WHERE id=?", (row['id'],))
        result = dict(row)
        result['payload'] = json.loads(result['payload'])
        return result

    def claim_revision(self, env: str, message: dict) -> int | None:
        if not self.enqueue(env, message):
            return None
        revision = self.revision(message) if message.get('edited_ts') else 'original'
        row = self.db.execute(
            'SELECT id FROM channel_inbox WHERE env=? AND chat_id=? AND message_id=? AND revision=? AND kind=?',
            (env, message['chat_id'], message['message_id'], revision,
             'edit' if message.get('edited_ts') else 'new'),
        ).fetchone()
        self.db.execute("UPDATE channel_inbox SET status='processing' WHERE id=?", (row['id'],))
        self.db.commit()
        return row['id']

    def finish(self, item_id: int, result: dict, intent: dict | None = None) -> None:
        self.db.execute(
            'UPDATE channel_inbox SET status=?,intent=?,result=?,completed_ms=? WHERE id=?',
            ('done', json.dumps(intent, ensure_ascii=False), json.dumps(result, ensure_ascii=False),
             int(time.time() * 1000), item_id),
        )
        self.db.commit()

    def recover_interrupted(self, env: str) -> int:
        # An interrupted worker may already have submitted a mutation. Never replay it.
        cursor = self.db.execute(
            "UPDATE channel_inbox SET status='uncertain', result=? WHERE env=? AND status='processing'",
            (json.dumps({'status': 'unknown', 'reason': 'Worker interrupted; reconcile exchange before further action'}), env),
        )
        self.db.commit()
        if cursor.rowcount:
            self.alert(env, f'interrupted:{time.time_ns()}',
                       f'{cursor.rowcount} 条消息处理被中断；已禁止自动重放，请核对交易记录。')
        return cursor.rowcount

    def revisions(self, env: str, chat_id: int, message_id: int, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            'SELECT * FROM channel_inbox WHERE env=? AND chat_id=? AND message_id=? ORDER BY id DESC LIMIT ?',
            (env, chat_id, message_id, limit),
        ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            for field in ('payload', 'intent', 'result'):
                item[field] = json.loads(item[field]) if item[field] else None
            results.append(item)
        return results

    def counts(self, env: str) -> dict:
        return {row[0]: row[1] for row in self.db.execute(
            'SELECT status,COUNT(*) FROM channel_inbox WHERE env=? GROUP BY status', (env,)
        )}

    def alert(self, env: str, key: str, message: str) -> None:
        self.db.execute(
            'INSERT OR IGNORE INTO automation_alerts(env,dedupe_key,message,created_ms) VALUES (?,?,?,?)',
            (env, key, message[:3500], int(time.time() * 1000)),
        )
        self.db.commit()

    def alerts(self, env: str, limit: int = 50, *, due: bool = False) -> list[dict]:
        if due:
            rows = self.db.execute(
                "SELECT * FROM automation_alerts WHERE env=? AND status='pending' AND next_attempt_ms<=? ORDER BY id LIMIT ?",
                (env, int(time.time() * 1000), limit),
            )
        else:
            rows = self.db.execute(
                'SELECT * FROM automation_alerts WHERE env=? ORDER BY id DESC LIMIT ?', (env, limit)
            )
        return [dict(row) for row in rows]

    def alert_delivered(self, item_id: int) -> None:
        self.db.execute(
            "UPDATE automation_alerts SET status='delivered',delivered_ms=?,last_error=NULL WHERE id=?",
            (int(time.time() * 1000), item_id),
        )
        self.db.commit()

    def alert_failed(self, item_id: int, attempts: int, error: str) -> None:
        self.db.execute(
            'UPDATE automation_alerts SET attempts=?,last_error=?,next_attempt_ms=? WHERE id=?',
            (attempts, error[:200], int(time.time() * 1000) + min(3600, 5 * 2 ** min(attempts, 10)) * 1000, item_id),
        )
        self.db.commit()
