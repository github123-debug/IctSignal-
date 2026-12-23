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
            CREATE INDEX IF NOT EXISTS idx_channel_inbox_revision ON channel_inbox(env,chat_id,message_id,id DESC);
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
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(channel_inbox)')}
        if 'llm_metadata' not in columns:
            self.db.execute("ALTER TABLE channel_inbox ADD COLUMN llm_metadata TEXT NOT NULL DEFAULT '{}'")
        if 'reclassification' not in columns:
            self.db.execute("ALTER TABLE channel_inbox ADD COLUMN reclassification TEXT")
        self.db.commit()

    @staticmethod
    def revision(message: dict) -> str:
        raw = json.dumps([message.get('text') or '', message.get('media_type'),
                          message.get('media_name'), message.get('reply_to_message_id')], ensure_ascii=False)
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
        self.db.execute(
            "INSERT OR IGNORE INTO channel_trade_records(env,chat_id,message_id,sent_ts,raw_text,payload,"
            "recognition_status,execution_status,reason) SELECT ?,?,?,?,?,'{}','queued','not_submitted','等待识别' "
            "WHERE NOT EXISTS(SELECT 1 FROM deleted_channel_trade_records WHERE env=? AND chat_id=? AND message_id=?)",
            (env, message['chat_id'], message['message_id'], message.get('sent_ts') or int(time.time()*1000),
             message.get('text') or '', env, message['chat_id'], message['message_id']),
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
            claimed = self.db.execute("UPDATE channel_inbox SET status='processing' WHERE id=? AND status='queued'",
                                      (row['id'],))
            if not claimed.rowcount:
                return None
        result = dict(row)
        result['status'] = 'processing'
        result['payload'] = json.loads(result['payload'])
        return result

    def claim_revision(self, env: str, message: dict) -> int | None:
        self.enqueue(env, message)
        revision = self.revision(message) if message.get('edited_ts') else 'original'
        row = self.db.execute(
            'SELECT id FROM channel_inbox WHERE env=? AND chat_id=? AND message_id=? AND revision=? AND kind=?',
            (env, message['chat_id'], message['message_id'], revision,
             'edit' if message.get('edited_ts') else 'new'),
        ).fetchone()
        claimed = self.db.execute("UPDATE channel_inbox SET status='processing' WHERE id=? AND status='queued'", (row['id'],)) if row else None
        self.db.commit()
        return row['id'] if claimed and claimed.rowcount else None

    def finish(self, item_id: int, result: dict, intent: dict | None = None, *, metadata: dict | None = None) -> None:
        state = {'error': 'failed', 'failed': 'failed', 'expired': 'expired',
                 'unknown': 'uncertain', 'uncertain': 'uncertain'}.get(result.get('status'), 'done')
        self.db.execute(
            'UPDATE channel_inbox SET status=?,intent=?,result=?,completed_ms=?,llm_metadata=? WHERE id=?',
            (state, json.dumps(intent, ensure_ascii=False), json.dumps(result, ensure_ascii=False),
             int(time.time() * 1000), json.dumps(metadata or {}), item_id),
        )
        self.db.commit()

    def save_reclassification(self, item_id: int, result: dict, intent: dict | None, metadata: dict) -> None:
        audit = dict(result=result, intent=intent, metadata=metadata, at_ms=int(time.time() * 1000))
        with self.db:
            self.db.execute("UPDATE channel_inbox SET reclassification=? WHERE id=?",
                            (json.dumps(audit, ensure_ascii=False), item_id))

    def records_page(self, env: str, page: int, page_size: int, search: str = '', status: str = '') -> dict:
        from .trade_records import trade_record_view

        # Resolve the latest revision before filtering, including old rows that
        # pre-date the inbox and records with a separate managed order lifecycle.
        query = """
            WITH records AS (
                SELECT r.*, i.id AS inbox_id, i.status AS inbox_status, i.payload AS message,
                    i.result AS processing_result, i.intent AS current_intent, i.completed_ms,
                    i.llm_metadata, i.reclassification, m.state AS managed,
                    d.status AS decision_status, d.result AS decision_result, d.intent AS decision_intent,
                    CASE WHEN i.status IN ('queued','processing','failed','expired','uncertain') THEN i.status
                         ELSE coalesce(m.status,json_extract(i.result,'$.status'),d.status,r.execution_status) END outcome
                FROM channel_trade_records r
                LEFT JOIN channel_inbox i ON i.id=(
                    SELECT max(j.id) FROM channel_inbox j WHERE j.env=r.env
                    AND j.chat_id=r.chat_id AND j.message_id=r.message_id)
                LEFT JOIN agent_decisions d USING(env,chat_id,message_id)
                LEFT JOIN managed_trades m ON m.env=r.env AND m.chat_id=r.chat_id AND m.message_id=r.message_id
                WHERE r.env=?
            ), categorized AS (
                SELECT *, CASE
                    WHEN outcome IN ('expired') THEN 'expired'
                    WHEN outcome IN ('error','failed') THEN 'failed'
                    WHEN outcome IN ('review','unknown','uncertain') THEN 'review'
                    WHEN outcome IN ('queued','processing') THEN 'processing'
                    WHEN outcome IN ('success','pending','open','closed','cancelled','filled') THEN 'executed'
                    ELSE 'ignored' END record_status
                FROM records
            )
        """
        where = " FROM categorized WHERE 1=1"
        args = [env]
        if search.strip():
            where += """ AND instr(lower(raw_text||' '||message_id||' '||payload||' '||
                        coalesce(message,'')||' '||coalesce(reason,'')), lower(?))>0"""
            args.append(search.strip())
        if status:
            where += " AND record_status=?"
            args.append(status)
        total = self.db.execute(query + "SELECT count(*)" + where, args).fetchone()[0]
        page = min(page, max(1, (total + page_size - 1) // page_size))
        rows = self.db.execute(query + "SELECT *" + where + " ORDER BY sent_ts DESC,id DESC LIMIT ? OFFSET ?",
                               [*args, page_size, (page - 1) * page_size])
        items = []
        for row in rows:
            decision = dict(status=row["decision_status"], result=row["decision_result"],
                            intent=row["decision_intent"]) if row["decision_status"] else None
            managed = json.loads(row["managed"]) if row["managed"] else None
            view = trade_record_view(dict(row), decision, managed)
            view.update(record_status=row["record_status"], inbox_id=row["inbox_id"],
                        inbox_status=row["inbox_status"], processed_ms=row["completed_ms"],
                        managed_fingerprint=managed.get("fingerprint") if managed else None,
                        can_review=bool(managed and managed["status"] not in {"closed","error","cancelled","missed"}))
            view["can_delete"] = not managed and row["execution_status"] in {"not_submitted","error","review"} and not (
                self.db.execute("""SELECT 1 FROM channel_inbox WHERE env=? AND chat_id=? AND message_id=? AND
                    (status IN ('processing','queued','uncertain') OR json_extract(result,'$.status')
                     IN ('success','open','closed','pending','cancelled')) LIMIT 1""",
                    (env, row["chat_id"], row["message_id"])).fetchone())
            if row["inbox_id"]:
                message = json.loads(row["message"])
                result = json.loads(row["processing_result"] or "{}")
                metadata = json.loads(row["llm_metadata"] or "{}")
                manual = json.loads(row["reclassification"] or "{}")
                intent = json.loads(row["current_intent"] or "null") or {}
                reply = message.get("reply_to_message_id")
                view.update(raw_text=message.get("text") or "", reply_to_message_id=reply,
                            message_type="edit" if message.get("edited_ts") else "reply" if reply else "new",
                            recognition_source=metadata.get("source"), llm_attempts=metadata.get("attempts", 0),
                            llm_elapsed_ms=metadata.get("elapsed_ms", 0), action=intent.get("action"),
                            execution_status=row["outcome"], processing_result=result, reclassification=manual)
                if not managed or row["inbox_status"] != "done":
                    view["reason"] = result.get("reason") or result.get("error") or view["reason"]
            revisions = []
            for rev in self.revisions(env, row["chat_id"], row["message_id"], 50):
                meta = json.loads(rev.get("llm_metadata") or "{}")
                revisions.append({
                    "id": rev["id"], "kind": rev["kind"], "status": rev["status"],
                    "text": (rev["payload"] or {}).get("text") or "",
                    "result": rev["result"], "intent": rev["intent"],
                    "source": meta.get("source"), "attempts": meta.get("attempts", 0),
                    "elapsed_ms": meta.get("elapsed_ms", 0), "completed_ms": rev["completed_ms"],
                })
            view["revisions"] = revisions
            items.append(view)
        return dict(items=items, total=total, page=page, page_size=page_size)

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
