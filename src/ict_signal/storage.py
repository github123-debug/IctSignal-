from __future__ import annotations

import json
import sqlite3
from pathlib import Path


class SignalStore:
    history_source_key: tuple[str, str] | None = None

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self._migrate()
        from .automation_journal import AutomationJournal
        self.automation = AutomationJournal(self)

    def _migrate(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS maintenance_message_floors (
                chat_id INTEGER PRIMARY KEY,
                message_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS maintenance_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tg_messages (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sender_id INTEGER,
                sender_name TEXT,
                sender_username TEXT,
                sent_ts INTEGER NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                media_type TEXT,
                media_name TEXT,
                reply_to_message_id INTEGER,
                grouped_id INTEGER,
                edited_ts INTEGER,
                is_outgoing INTEGER NOT NULL DEFAULT 0,
                received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_tg_messages_ts
                ON tg_messages(chat_id, sent_ts DESC);

            CREATE TABLE IF NOT EXISTS tg_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS trade_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                env TEXT NOT NULL,
                action TEXT NOT NULL,
                contract TEXT NOT NULL,
                payload TEXT NOT NULL,
                order_id TEXT,
                status TEXT NOT NULL,
                message TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_trade_log_created
                ON trade_log(created_at DESC);

            CREATE TABLE IF NOT EXISTS auto_trades (
                fingerprint TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                contract TEXT NOT NULL,
                size REAL NOT NULL,
                entry_order_id TEXT,
                tp_order_id TEXT,
                sl_order_id TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_auto_trades_status
                ON auto_trades(status);

            CREATE TABLE IF NOT EXISTS managed_trades (
                env TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                contract TEXT NOT NULL,
                direction TEXT NOT NULL,
                status TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(env, fingerprint)
            );
            CREATE INDEX IF NOT EXISTS idx_managed_trades_scope
                ON managed_trades(env, chat_id, status);
            CREATE TABLE IF NOT EXISTS managed_trade_album_groups (
                env TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                grouped_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL,
                PRIMARY KEY(env, chat_id, grouped_id, fingerprint)
            );
            CREATE TABLE IF NOT EXISTS managed_trade_message_aliases (
                env TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL,
                PRIMARY KEY(env, chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_trade_alias_fingerprint
                ON managed_trade_message_aliases(env, fingerprint);
            CREATE TABLE IF NOT EXISTS agent_decisions (
                env TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                intent TEXT,
                result TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(env, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS channel_trade_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                env TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sent_ts INTEGER NOT NULL,
                raw_text TEXT NOT NULL,
                payload TEXT NOT NULL,
                recognition_status TEXT NOT NULL,
                execution_status TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(env, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS deleted_channel_trade_records (
                env TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(env, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS trade_operations (
                env TEXT NOT NULL,
                operation_key TEXT NOT NULL,
                action TEXT NOT NULL,
                contract TEXT NOT NULL,
                status TEXT NOT NULL,
                request TEXT NOT NULL,
                response TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(env, operation_key)
            );
            CREATE TABLE IF NOT EXISTS history_settings (
                account_scope TEXT PRIMARY KEY,
                principal TEXT,
                start_ts INTEGER,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS trade_executions (
                account_scope TEXT NOT NULL,
                trade_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                contract TEXT NOT NULL,
                event_ts REAL NOT NULL,
                signed_size TEXT NOT NULL,
                close_size TEXT NOT NULL,
                price TEXT NOT NULL,
                fee TEXT NOT NULL,
                point_fee TEXT NOT NULL,
                direction TEXT,
                action TEXT,
                chat_id INTEGER,
                message_id INTEGER,
                fingerprint TEXT,
                realized_pnl TEXT,
                status TEXT NOT NULL,
                raw TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(account_scope, trade_id)
            );
            CREATE INDEX IF NOT EXISTS idx_trade_executions_time
                ON trade_executions(account_scope, event_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_trade_executions_signal
                ON trade_executions(account_scope, fingerprint);
            CREATE TABLE IF NOT EXISTS trade_cashflows (
                account_scope TEXT NOT NULL,
                record_id TEXT NOT NULL,
                event_ts REAL NOT NULL,
                contract TEXT,
                trade_id TEXT,
                flow_type TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USDT',
                amount TEXT NOT NULL,
                direction TEXT,
                fingerprint TEXT,
                chat_id INTEGER,
                message_id INTEGER,
                status TEXT NOT NULL,
                raw TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(account_scope, record_id)
            );
            CREATE INDEX IF NOT EXISTS idx_trade_cashflows_time
                ON trade_cashflows(account_scope, event_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_trade_cashflows_signal
                ON trade_cashflows(account_scope, fingerprint, flow_type);
            CREATE TABLE IF NOT EXISTS history_sync_state (
                account_scope TEXT PRIMARY KEY,
                covered_from INTEGER,
                covered_to INTEGER,
                synced_at TEXT,
                status TEXT NOT NULL DEFAULT 'never',
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS history_key_scopes (
                env TEXT NOT NULL,
                key_fingerprint TEXT NOT NULL,
                account_scope TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(env,key_fingerprint)
            );
            CREATE TABLE IF NOT EXISTS history_raw_events (
                account_scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                event_id TEXT NOT NULL,
                event_ts REAL NOT NULL,
                raw TEXT NOT NULL,
                PRIMARY KEY(account_scope,kind,event_id)
            );
            CREATE TABLE IF NOT EXISTS history_source_snapshots (
                account_scope TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY(account_scope,fingerprint)
            );
            CREATE TABLE IF NOT EXISTS history_source_bindings (
                fingerprint TEXT PRIMARY KEY,
                account_scope TEXT NOT NULL,
                bound_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(agent_decisions)")}
        if "llm_metadata" not in columns:
            self.connection.execute("ALTER TABLE agent_decisions ADD COLUMN llm_metadata TEXT")
        cashflow_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(trade_cashflows)")}
        if "direction" not in cashflow_columns:
            self.connection.execute("ALTER TABLE trade_cashflows ADD COLUMN direction TEXT")
        sync_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(history_sync_state)")}
        if "covered_to" not in sync_columns:
            self.connection.execute("ALTER TABLE history_sync_state ADD COLUMN covered_to INTEGER")
        managed_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(managed_trades)")}
        if "history_key" not in managed_columns:
            self.connection.execute("ALTER TABLE managed_trades ADD COLUMN history_key TEXT")
        tg_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(tg_messages)")}
        if "grouped_id" not in tg_columns:
            self.connection.execute("ALTER TABLE tg_messages ADD COLUMN grouped_id INTEGER")
        for row in self.connection.execute("SELECT env,fingerprint,state FROM managed_trades").fetchall():
            state = json.loads(row["state"])
            if "first_reduce_done" not in state or "second_reduce_done" not in state:
                # Legacy TP1 fills must not be reduced a second time after upgrade.
                state.setdefault("first_reduce_done", state.get("tp1_filled") is True)
                state.setdefault("second_reduce_done", False)
                self.connection.execute(
                    "UPDATE managed_trades SET state=? WHERE env=? AND fingerprint=?",
                    (json.dumps(state, ensure_ascii=False), row["env"], row["fingerprint"]),
                )
        self.connection.commit()

    def tg_messages(
        self, limit: int = 200, before_id: int | None = None, chat_id: int | None = None
    ) -> list[sqlite3.Row]:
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
        return self.connection.execute(query, params).fetchall()

    def message_was_cleared(self, chat_id: int, message_id: int) -> bool:
        row = self.connection.execute(
            'SELECT message_id FROM maintenance_message_floors WHERE chat_id=?', (chat_id,)
        ).fetchone()
        return bool(row and message_id <= row['message_id'])

    def insert_tg_message(self, message: dict) -> bool:
        if self.message_was_cleared(message['chat_id'], message['message_id']):
            return False
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO tg_messages(
                chat_id, message_id, sender_id, sender_name, sender_username,
                sent_ts, text, media_type, media_name, reply_to_message_id, grouped_id,
                edited_ts, is_outgoing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message["chat_id"],
                message["message_id"],
                message.get("sender_id"),
                message.get("sender_name"),
                message.get("sender_username"),
                message["sent_ts"],
                message.get("text") or "",
                message.get("media_type"),
                message.get("media_name"),
                message.get("reply_to_message_id"),
                message.get("grouped_id"),
                message.get("edited_ts"),
                int(bool(message.get("is_outgoing"))),
            ),
        )
        grouped_id = message.get("grouped_id")
        if grouped_id:
            mappings = self.connection.execute(
                "SELECT env,fingerprint FROM managed_trade_album_groups WHERE chat_id=? AND grouped_id=?",
                (message["chat_id"], grouped_id),
            ).fetchall()
            self.connection.executemany(
                "INSERT OR IGNORE INTO managed_trade_message_aliases(env,chat_id,message_id,fingerprint) VALUES (?,?,?,?)",
                [(row["env"], message["chat_id"], message["message_id"], row["fingerprint"]) for row in mappings],
            )
        self.connection.commit()
        return cursor.rowcount == 1

    def update_tg_message(self, message: dict) -> bool:
        if self.message_was_cleared(message['chat_id'], message['message_id']):
            return False
        cursor = self.connection.execute(
            """
            UPDATE tg_messages SET
                text = ?, media_type = ?, media_name = ?, grouped_id = COALESCE(?,grouped_id), edited_ts = ?
            WHERE chat_id = ? AND message_id = ?
            """,
            (
                message.get("text") or "",
                message.get("media_type"),
                message.get("media_name"),
                message.get("grouped_id"),
                message.get("edited_ts"),
                message["chat_id"],
                message["message_id"],
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def tg_message(self, chat_id: int, message_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM tg_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id)
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        # Older databases may not yet have the migrated album field.
        result.setdefault("grouped_id", None)
        return result

    def tg_max_message_id(self, chat_id: int) -> int:
        row = self.connection.execute(
            "SELECT MAX(message_id) AS max_id FROM tg_messages WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return int(row["max_id"] or 0) if row else 0

    def tg_message_count(self, chat_id: int | None = None) -> int:
        if chat_id is None:
            row = self.connection.execute(
                "SELECT COUNT(*) AS total FROM tg_messages"
            ).fetchone()
        else:
            row = self.connection.execute(
                "SELECT COUNT(*) AS total FROM tg_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row["total"] or 0) if row else 0

    def tg_today_count(self, day_start_ms: int, chat_id: int | None = None) -> int:
        if chat_id is None:
            row = self.connection.execute(
                "SELECT COUNT(*) AS total FROM tg_messages WHERE sent_ts >= ?",
                (day_start_ms,),
            ).fetchone()
        else:
            row = self.connection.execute(
                "SELECT COUNT(*) AS total FROM tg_messages "
                "WHERE chat_id = ? AND sent_ts >= ?",
                (chat_id, day_start_ms),
            ).fetchone()
        return int(row["total"] or 0) if row else 0

    def tg_last_message_at(self, chat_id: int | None = None) -> int | None:
        if chat_id is None:
            row = self.connection.execute(
                "SELECT MAX(sent_ts) AS latest FROM tg_messages"
            ).fetchone()
        else:
            row = self.connection.execute(
                "SELECT MAX(sent_ts) AS latest FROM tg_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        value = row["latest"] if row else None
        return int(value) if value else None

    def tg_set_state(self, key: str, value: str) -> None:
        self.connection.execute(
            """
            INSERT INTO tg_state(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (key, value),
        )
        self.connection.commit()

    def set_runtime_setting(self, key: str, value: str) -> None:
        self.tg_set_state(f'runtime:{key}', value)

    def get_runtime_setting(self, key: str) -> str | None:
        return self.tg_get_state(f'runtime:{key}')

    def tg_get_state(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM tg_state WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def record_trade_log(
        self,
        env: str,
        action: str,
        contract: str,
        payload: dict,
        order_id: str | None = None,
        status: str = "success",
        message: str | None = None,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO trade_log(env, action, contract, payload, order_id, status, message)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                env,
                action,
                contract,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                order_id,
                status,
                message,
            ),
        )
        self.connection.commit()

    def record_auto_trade(
        self,
        fingerprint: str,
        symbol: str,
        direction: str,
        contract: str,
        size: float,
        entry_order_id: str | None = None,
        tp_order_id: str | None = None,
        sl_order_id: str | None = None,
        status: str = "open",
        error: str | None = None,
    ) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO auto_trades(
                fingerprint, symbol, direction, contract, size,
                entry_order_id, tp_order_id, sl_order_id, status, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fingerprint,
                symbol,
                direction,
                contract,
                size,
                entry_order_id,
                tp_order_id,
                sl_order_id,
                status,
                error,
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def update_auto_trade(self, fingerprint: str, **fields) -> None:
        allowed = {
            "entry_order_id",
            "tp_order_id",
            "sl_order_id",
            "status",
            "error",
            "size",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        assignments += ", updated_at = CURRENT_TIMESTAMP"
        params = [*updates.values(), fingerprint]
        self.connection.execute(
            f"UPDATE auto_trades SET {assignments} WHERE fingerprint = ?", params
        )
        self.connection.commit()

    def auto_trade_by_fingerprint(self, fingerprint: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM auto_trades WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()

    def open_auto_trades(self) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM auto_trades WHERE status = 'open' ORDER BY created_at DESC"
        ).fetchall()

    def recent_trade_log(self, limit: int = 100) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM trade_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def deleted_channel_record(self, env: str, chat_id: int, message_id: int) -> bool:
        return bool(self.connection.execute(
            'SELECT 1 FROM deleted_channel_trade_records WHERE env=? AND chat_id=? AND message_id=?',
            (env, chat_id, message_id)).fetchone())

    def save_channel_trade_record(self, env: str, message: dict, payload: dict, *,
                                  recognition_status: str, execution_status: str,
                                  reason: str = '') -> None:
        from .trade_records import extract_signal_preview
        preview = extract_signal_preview(str(message.get('text') or '')) or {}
        payload = {**preview, **{key: value for key, value in payload.items() if value is not None}}
        deleted = self.connection.execute(
            "SELECT 1 FROM deleted_channel_trade_records WHERE env=? AND chat_id=? AND message_id=?",
            (env, message['chat_id'], message['message_id']),
        ).fetchone()
        if deleted:
            return
        self.connection.execute(
            """INSERT INTO channel_trade_records(env,chat_id,message_id,sent_ts,raw_text,
                payload,recognition_status,execution_status,reason) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(env,chat_id,message_id) DO UPDATE SET
                payload=CASE WHEN excluded.payload='{}' THEN channel_trade_records.payload ELSE excluded.payload END,
                recognition_status=excluded.recognition_status,
                execution_status=excluded.execution_status, reason=excluded.reason
                WHERE excluded.recognition_status <> 'pending_model'
                  AND (excluded.recognition_status <> 'historical_preview'
                       OR channel_trade_records.recognition_status = 'pending_model')""",
            (env, message['chat_id'], message['message_id'], message['sent_ts'],
             message.get('text') or '', json.dumps(payload, ensure_ascii=False),
             recognition_status, execution_status, reason),
        )
        self.connection.commit()

    def channel_trade_record_count(self, env: str) -> int:
        return self.connection.execute(
            'SELECT COUNT(*) FROM channel_trade_records WHERE env=?', (env,),
        ).fetchone()[0]

    def channel_trade_records(self, env: str, limit: int = 100, offset: int = 0) -> list[dict]:
        from .trade_records import trade_record_view
        rows = self.connection.execute(
            '''SELECT r.*, EXISTS(
                   SELECT 1 FROM managed_trades m
                   WHERE m.env=r.env AND m.chat_id=r.chat_id AND m.message_id=r.message_id
               ) AS has_managed_trade
               FROM channel_trade_records r WHERE r.env=?
               ORDER BY r.sent_ts DESC,r.id DESC LIMIT ? OFFSET ?''',
            (env, limit, offset),
        ).fetchall()
        results = []
        for row in rows:
            decision = self.connection.execute(
                'SELECT * FROM agent_decisions WHERE env=? AND chat_id=? AND message_id=?',
                (env, row['chat_id'], row['message_id']),
            ).fetchone()
            state = self.connection.execute(
                'SELECT state FROM managed_trades WHERE env=? AND fingerprint=?',
                (env, f"tg:{row['chat_id']}:{row['message_id']}"),
            ).fetchone()
            managed = json.loads(state['state']) if state else None
            view = trade_record_view(dict(row), dict(decision) if decision else None, managed)
            view['can_review'] = bool(managed and managed.get('status')
                                      not in {'closed', 'error', 'cancelled', 'missed'})
            view['managed_fingerprint'] = f"tg:{row['chat_id']}:{row['message_id']}" if state else None
            view['can_delete'] = (
                (
                    view['execution_status'] in {'not_submitted', 'error'}
                    or (
                        view['execution_status'] == 'review'
                        and view['fill_status'] == 'not_submitted'
                    )
                )
                and not row['has_managed_trade']
            )
            results.append(view)
        return results

    def delete_unsubmitted_channel_trade_record(self, env: str, record_id: int) -> bool:
        """Delete local processing records only before submission or after a definite failure."""
        return bool(self.delete_unsubmitted_channel_trade_records(env, [record_id]))

    def delete_unsubmitted_channel_trade_records(self, env: str, record_ids: list[int]) -> list[int]:
        record_ids = list(dict.fromkeys(record_ids))
        if not record_ids:
            return []
        placeholders = ','.join('?' for _ in record_ids)
        eligible = f'''env=? AND id IN ({placeholders})
            AND NOT EXISTS (SELECT 1 FROM channel_inbox i
                WHERE i.env=channel_trade_records.env AND i.chat_id=channel_trade_records.chat_id
                AND i.message_id=channel_trade_records.message_id
                AND (i.status IN ('queued','processing','uncertain')
                     OR json_extract(i.result,'$.status') IN ('success','open','closed','pending','cancelled')))
            AND (
                execution_status IN ('not_submitted','error')
                OR (
                    execution_status='review'
                    AND EXISTS (SELECT 1 FROM agent_decisions d
                        WHERE d.env=channel_trade_records.env
                        AND d.chat_id=channel_trade_records.chat_id
                        AND d.message_id=channel_trade_records.message_id
                        AND d.status='review')
                )
            )
            AND NOT EXISTS (SELECT 1 FROM managed_trades m
                WHERE m.env=channel_trade_records.env
                AND m.chat_id=channel_trade_records.chat_id
                AND m.message_id=channel_trade_records.message_id)'''
        params = (env, *record_ids)
        with self.connection:
            # Acquire the write lock before reading IDs; tombstones and deletion commit together.
            self.connection.execute(
                f'''INSERT OR IGNORE INTO deleted_channel_trade_records(env,chat_id,message_id)
                    SELECT env,chat_id,message_id FROM channel_trade_records WHERE {eligible}''',
                params,
            )
            deleted = {row['id'] for row in self.connection.execute(
                f'SELECT id FROM channel_trade_records WHERE {eligible}', params,
            )}
            self.connection.execute(
                f'DELETE FROM channel_trade_records WHERE {eligible}', params,
            )
        return [record_id for record_id in record_ids if record_id in deleted]

    def managed_trades(self, env: str, chat_id: int | None = None) -> list[dict]:
        query = "SELECT state FROM managed_trades WHERE env = ?"
        params: list = [env]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        query += " ORDER BY updated_at DESC"
        results = [json.loads(row["state"]) for row in self.connection.execute(query, params)]
        for state in results:
            alias_rows = self.connection.execute(
                "SELECT message_id FROM managed_trade_message_aliases WHERE env=? AND fingerprint=?",
                (env, state["fingerprint"]),
            ).fetchall()
            alias_ids = {int(row["message_id"]) for row in alias_rows}
            alias_ids.add(int(state["message_id"]))
            album_rows = self.connection.execute(
                "SELECT a.grouped_id FROM managed_trade_album_groups a WHERE a.env=? AND a.fingerprint=?",
                (env, state["fingerprint"]),
            ).fetchall()
            for album in album_rows:
                siblings = self.connection.execute(
                    "SELECT message_id FROM tg_messages WHERE chat_id=? AND grouped_id=?",
                    (state["chat_id"], album["grouped_id"]),
                ).fetchall()
                alias_ids.update(int(row["message_id"]) for row in siblings)
            state["alias_message_ids"] = sorted(alias_ids)
            signal = self.connection.execute(
                "SELECT payload,raw_text FROM channel_trade_records WHERE env=? AND chat_id=? AND message_id=?",
                (env, state["chat_id"], state["message_id"]),
            ).fetchone()
            if signal:
                try:
                    payload = json.loads(signal["payload"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                state["signal_code"] = state.get("signal_code") or payload.get("signal_code")
                state["source_text"] = state.get("source_text") or signal["raw_text"] or ""
            if not state.get("source_text"):
                source = self.tg_message(state["chat_id"], state["message_id"])
                if source:
                    state["source_text"] = source.get("text") or ""
        return results

    def save_managed_trade(self, env: str, state: dict) -> None:
        state.setdefault("first_reduce_done", False)
        state.setdefault("second_reduce_done", False)
        # Record provenance once at creation, even when the entry never fills.
        # Reconciliation with a different account cannot rebind existing rows.
        key = self.history_source_key
        self.connection.execute(
            """INSERT INTO managed_trades(env, fingerprint, chat_id, message_id,
                contract, direction, status, state, history_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(env, fingerprint) DO UPDATE SET status=excluded.status,
                state=excluded.state, updated_at=CURRENT_TIMESTAMP""",
            (env, state["fingerprint"], state["chat_id"], state["message_id"],
             state["contract"], state["direction"], state["status"],
             json.dumps(state, ensure_ascii=False), key[1] if key and key[0] == env else None),
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO managed_trade_message_aliases(env,chat_id,message_id,fingerprint) VALUES (?,?,?,?)",
            (env, state["chat_id"], state["message_id"], state["fingerprint"]),
        )
        source = self.connection.execute(
            "SELECT grouped_id FROM tg_messages WHERE chat_id=? AND message_id=?",
            (state["chat_id"], state["message_id"]),
        ).fetchone()
        grouped_id = source["grouped_id"] if source else None
        if grouped_id:
            self.connection.execute(
                "INSERT OR IGNORE INTO managed_trade_album_groups(env,chat_id,grouped_id,fingerprint) VALUES (?,?,?,?)",
                (env, state["chat_id"], grouped_id, state["fingerprint"]),
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO managed_trade_message_aliases(env,chat_id,message_id,fingerprint) "
                "SELECT ?,chat_id,message_id,? FROM tg_messages WHERE chat_id=? AND grouped_id=?",
                (env, state["fingerprint"], state["chat_id"], grouped_id),
            )
        self.connection.commit()

    def managed_trade_for_message(self, env: str, chat_id: int, message_id: int) -> dict | None:
        row = self.connection.execute(
            "SELECT m.state FROM managed_trades m LEFT JOIN managed_trade_message_aliases a "
            "ON a.env=m.env AND a.fingerprint=m.fingerprint "
            "WHERE m.env=? AND m.chat_id=? AND (m.message_id=? OR a.message_id=?) "
            "ORDER BY CASE WHEN m.message_id=? THEN 0 ELSE 1 END LIMIT 1",
            (env, chat_id, message_id, message_id, message_id),
        ).fetchone()
        return json.loads(row["state"]) if row else None

    def claim_agent_message(self, env: str, chat_id: int, message_id: int) -> bool:
        if self.message_was_cleared(chat_id, message_id):
            return False
        cursor = self.connection.execute(
            "INSERT OR IGNORE INTO agent_decisions(env, chat_id, message_id, status) "
            "VALUES (?, ?, ?, 'processing')", (env, chat_id, message_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def finish_agent_message(self, env: str, chat_id: int, message_id: int,
                             status: str, intent: dict | None, result: dict,
                             llm_metadata: dict | None = None) -> None:
        self.connection.execute(
            "UPDATE agent_decisions SET status=?, intent=?, result=?, llm_metadata=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE env=? AND chat_id=? AND message_id=?",
            (status, json.dumps(intent, ensure_ascii=False), json.dumps(result, ensure_ascii=False),
             json.dumps(llm_metadata or {}, ensure_ascii=False), env, chat_id, message_id),
        )
        self.connection.commit()

    def recent_agent_decisions(
        self, env: str, limit: int = 100, *, chat_id: int | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM agent_decisions WHERE env=?"
        params: list = [env]
        if chat_id is not None:
            query += " AND chat_id=?"
            params.append(chat_id)
        query += " ORDER BY updated_at DESC, message_id DESC LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self.connection.execute(query, params)]

    def claim_trade_operation(self, env: str, key: str, action: str,
                              contract: str, request: dict) -> bool:
        cursor = self.connection.execute(
            "INSERT OR IGNORE INTO trade_operations(env, operation_key, action, contract, "
            "status, request) VALUES (?, ?, ?, ?, 'submitting', ?)",
            (env, key, action, contract, json.dumps(request)),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def finish_trade_operation(self, env: str, key: str, status: str, response: dict) -> None:
        self.connection.execute(
            "UPDATE trade_operations SET status=?, response=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE env=? AND operation_key=?", (status, json.dumps(response), env, key),
        )
        self.connection.commit()

    def trade_operation(self, env: str, key: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM trade_operations WHERE env=? AND operation_key=?", (env, key),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["request"] = json.loads(result["request"])
        result["response"] = json.loads(result["response"]) if result["response"] else None
        return result

    def trade_operations_for(self, env: str, fingerprint: str, action: str) -> list[dict]:
        prefix = fingerprint + ":"
        rows = self.connection.execute(
            'SELECT operation_key FROM trade_operations WHERE env=? AND action=? '
            'AND substr(operation_key,1,?)=? ORDER BY rowid DESC',
            (env, action, len(prefix), prefix),
        ).fetchall()
        return [self.trade_operation(env, row['operation_key']) for row in rows]

    def trade_history_sources(self, env: str) -> dict:
        trades = []
        for row in self.connection.execute(
            '''SELECT m.fingerprint,m.chat_id,m.message_id,m.contract,m.direction,m.status,m.state,
                      m.history_key IS NOT NULL AS has_history_key,k.account_scope
                 FROM managed_trades m LEFT JOIN history_key_scopes k
                 ON m.env=k.env AND m.history_key=k.key_fingerprint WHERE m.env=?''', (env,)
        ):
            state = json.loads(row['state'])
            trades.append({**dict(row), 'state': state})
        operations = []
        for row in self.connection.execute(
            'SELECT * FROM trade_operations WHERE env=? AND response IS NOT NULL', (env,)
        ):
            item = dict(row)
            item['request'] = json.loads(item['request'])
            item['response'] = json.loads(item['response'])
            operations.append(item)
        return {'trades': trades, 'operations': operations}

    def has_external_trade_activity(self, account_scope: str, contract: str, start_ts: float,
                                    end_ts: float, fingerprint: str) -> bool:
        row=self.connection.execute(
            '''SELECT 1 FROM trade_executions WHERE account_scope=? AND contract=?
            AND event_ts>=? AND event_ts<=? AND (fingerprint IS NULL OR fingerprint<>?) LIMIT 1''',
            (account_scope,contract,start_ts,end_ts,fingerprint),
        ).fetchone()
        return row is not None

    def bind_history_key(self, env: str, key_fingerprint: str, account_scope: str) -> None:
        self.connection.execute(
            '''INSERT INTO history_key_scopes(env,key_fingerprint,account_scope) VALUES (?,?,?)
            ON CONFLICT(env,key_fingerprint) DO UPDATE SET account_scope=excluded.account_scope,
            updated_at=CURRENT_TIMESTAMP''', (env,key_fingerprint,account_scope),
        )
        self.connection.commit()

    def history_scope_for_key(self, env: str, key_fingerprint: str) -> str | None:
        row=self.connection.execute(
            'SELECT account_scope FROM history_key_scopes WHERE env=? AND key_fingerprint=?',
            (env,key_fingerprint),
        ).fetchone()
        return row['account_scope'] if row else None

    def upsert_trade_execution(self, account_scope: str, item: dict) -> None:
        columns = ('trade_id','order_id','contract','event_ts','signed_size','close_size','price',
                   'fee','point_fee','direction','action','chat_id','message_id','fingerprint',
                   'realized_pnl','status','raw')
        values = [item.get(column) for column in columns]
        # Existing installations require fee NOT NULL. Empty text preserves an
        # unknown fee without fabricating a numeric zero or rebuilding rows.
        if values[columns.index('fee')] is None:
            values[columns.index('fee')] = ''
        self.connection.execute(
            f'''INSERT INTO trade_executions(account_scope,{','.join(columns)})
                VALUES ({','.join('?' for _ in range(len(columns)+1))})
                ON CONFLICT(account_scope,trade_id) DO UPDATE SET
                order_id=excluded.order_id,contract=excluded.contract,event_ts=excluded.event_ts,
                signed_size=excluded.signed_size,close_size=excluded.close_size,price=excluded.price,
                fee=excluded.fee,point_fee=excluded.point_fee,direction=excluded.direction,
                action=excluded.action,chat_id=excluded.chat_id,message_id=excluded.message_id,
                fingerprint=excluded.fingerprint,realized_pnl=excluded.realized_pnl,
                status=excluded.status,raw=excluded.raw,updated_at=CURRENT_TIMESTAMP''',
            [account_scope, *values],
        )

    def upsert_history_raw_event(self, account_scope: str, kind: str, event_id: str,
                                 event_ts: float, raw: dict) -> None:
        self.connection.execute(
            '''INSERT INTO history_raw_events(account_scope,kind,event_id,event_ts,raw) VALUES (?,?,?,?,?)
            ON CONFLICT(account_scope,kind,event_id) DO UPDATE SET
            event_ts=excluded.event_ts,raw=excluded.raw''',
            (account_scope,kind,event_id,event_ts,json.dumps(raw,ensure_ascii=False)),
        )

    def integer_history_fills(self, account_scope: str) -> list[tuple[str, int]]:
        """Gate's old integer responses lost fractional contracts, even on nonzero fills."""
        return [(row["event_id"], int(row["event_ts"])) for row in self.connection.execute(
            """SELECT event_id,event_ts FROM history_raw_events
               WHERE account_scope=? AND kind='fill' AND json_type(raw,'$.size')='integer'
               ORDER BY event_ts""", (account_scope,)
        )]

    def history_raw_events(self, account_scope: str, kind: str) -> list[dict]:
        return [json.loads(row['raw']) for row in self.connection.execute(
            'SELECT raw FROM history_raw_events WHERE account_scope=? AND kind=? ORDER BY event_ts,event_id',
            (account_scope,kind),
        )]

    def save_history_source_snapshot(self, account_scope: str, source: dict) -> None:
        self.connection.execute(
            '''INSERT INTO history_source_snapshots(account_scope,fingerprint,source) VALUES (?,?,?)
            ON CONFLICT(account_scope,fingerprint) DO UPDATE SET source=excluded.source''',
            (account_scope,source['fingerprint'],json.dumps(source,ensure_ascii=False)),
        )

    def bind_history_source(self, account_scope: str, fingerprint: str) -> bool:
        # Telegram fingerprints repeat across demo/real. Keep a legacy source
        # bound to the first positively matched account within that environment.
        fingerprint = account_scope.rsplit(':', 1)[0] + ':' + fingerprint
        row = self.connection.execute(
            'SELECT account_scope FROM history_source_bindings WHERE fingerprint=?', (fingerprint,),
        ).fetchone()
        if row is not None:
            return row['account_scope'] == account_scope
        with self.connection:
            self.connection.execute(
                'INSERT OR IGNORE INTO history_source_bindings(fingerprint,account_scope) VALUES (?,?)',
                (fingerprint,account_scope),
            )
        return self.connection.execute(
            'SELECT account_scope FROM history_source_bindings WHERE fingerprint=?', (fingerprint,),
        ).fetchone()['account_scope'] == account_scope

    def history_source_snapshots(self, account_scope: str) -> list[dict]:
        return [json.loads(row['source']) for row in self.connection.execute(
            'SELECT source FROM history_source_snapshots WHERE account_scope=?', (account_scope,),
        )]

    def whole_signal_history(self, account_scope: str, fingerprints: list[str]) -> tuple[list[dict], list[dict]]:
        executions, funding = [], []
        for offset in range(0, len(fingerprints), 400):
            batch = fingerprints[offset:offset + 400]
            keys = ','.join('?' for _ in batch)
            executions.extend(dict(row) for row in self.connection.execute(
                f'''SELECT * FROM trade_executions WHERE account_scope=? AND fingerprint IN ({keys})
                    ORDER BY event_ts,trade_id''', [account_scope, *batch]))
            funding.extend(dict(row) for row in self.connection.execute(
                f'''SELECT * FROM trade_cashflows WHERE account_scope=? AND fingerprint IN ({keys})
                    AND flow_type='fund' ''', [account_scope, *batch]))
        return executions, funding

    def clear_trade_history(self, account_scope: str) -> None:
        """Remove only this account's local cache, preserving source evidence."""
        with self.connection:
            for table in ('trade_executions','trade_cashflows','history_raw_events','history_sync_state'):
                self.connection.execute(f'DELETE FROM {table} WHERE account_scope=?', (account_scope,))

    def upsert_trade_cashflow(self, account_scope: str, item: dict) -> None:
        columns = ('record_id','event_ts','contract','trade_id','flow_type','currency','amount','direction',
                   'fingerprint','chat_id','message_id','status','raw')
        self.connection.execute(
            f'''INSERT INTO trade_cashflows(account_scope,{','.join(columns)})
                VALUES ({','.join('?' for _ in range(len(columns)+1))})
                ON CONFLICT(account_scope,record_id) DO UPDATE SET
                event_ts=excluded.event_ts,contract=excluded.contract,trade_id=excluded.trade_id,
                flow_type=excluded.flow_type,currency=excluded.currency,amount=excluded.amount,
                direction=excluded.direction,fingerprint=excluded.fingerprint,chat_id=excluded.chat_id,message_id=excluded.message_id,
                status=excluded.status,raw=excluded.raw,updated_at=CURRENT_TIMESTAMP''',
            [account_scope, *(item.get(column) for column in columns)],
        )

    def trade_history_settings(self, account_scope: str) -> dict:
        row = self.connection.execute(
            'SELECT * FROM history_settings WHERE account_scope=?', (account_scope,)
        ).fetchone()
        return dict(row) if row else {'account_scope': account_scope, 'principal': None, 'start_ts': None}

    def save_trade_history_settings(self, account_scope: str, principal: str | None, start_ts: int | None) -> None:
        self.connection.execute(
            '''INSERT INTO history_settings(account_scope,principal,start_ts) VALUES (?,?,?)
            ON CONFLICT(account_scope) DO UPDATE SET principal=excluded.principal,
            start_ts=excluded.start_ts,updated_at=CURRENT_TIMESTAMP''',
            (account_scope, principal, start_ts),
        )
        self.connection.commit()

    def trade_history_sync_state(self, account_scope: str) -> dict:
        row = self.connection.execute(
            'SELECT * FROM history_sync_state WHERE account_scope=?', (account_scope,)
        ).fetchone()
        return dict(row) if row else {'account_scope': account_scope, 'status': 'never', 'covered_to': None}

    def save_trade_history_sync_state(self, account_scope: str, **values) -> None:
        current = self.trade_history_sync_state(account_scope)
        current.update(values)
        self.connection.execute(
            '''INSERT INTO history_sync_state(account_scope,covered_from,covered_to,synced_at,status,error)
            VALUES (?,?,?,?,?,?) ON CONFLICT(account_scope) DO UPDATE SET
            covered_from=excluded.covered_from,synced_at=excluded.synced_at,
            covered_to=COALESCE(excluded.covered_to,history_sync_state.covered_to),
            status=excluded.status,error=excluded.error''',
            (account_scope,current.get('covered_from'),current.get('covered_to'),current.get('synced_at'),
             current.get('status','never'),current.get('error')),
        )
        self.connection.commit()

    def trade_history_page(self, account_scope: str, *, start_ts: int, end_ts: int,
                           contract: str = '', direction: str = '', action: str = '', status: str = '',
                           page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
        clauses = ['account_scope=?','event_ts>=?','event_ts<?']
        params: list = [account_scope,start_ts,end_ts]
        for column,value in (('contract',contract),('direction',direction),('action',action),('status',status)):
            if value:
                clauses.append(f'{column}=?')
                params.append(value)
        where=' AND '.join(clauses)
        total=self.connection.execute(f'SELECT COUNT(*) FROM trade_executions WHERE {where}',params).fetchone()[0]
        rows=self.connection.execute(
            f'SELECT * FROM trade_executions WHERE {where} ORDER BY event_ts DESC,trade_id DESC LIMIT ? OFFSET ?',
            [*params,page_size,(page-1)*page_size],
        ).fetchall()
        return [dict(row) for row in rows],total

    def trade_cashflow_page(self, account_scope: str, *, start_ts: int, end_ts: int,
                            contract: str = '', direction: str = '', flow_type: str = '', status: str = '',
                            page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
        clauses=['account_scope=?','event_ts>=?','event_ts<?']
        params: list=[account_scope,start_ts,end_ts]
        for column,value in (('contract',contract),('direction',direction),('flow_type',flow_type),('status',status)):
            if value:
                clauses.append(f'{column}=?')
                params.append(value)
        where=' AND '.join(clauses)
        total=self.connection.execute(f'SELECT COUNT(*) FROM trade_cashflows WHERE {where}',params).fetchone()[0]
        rows=self.connection.execute(
            f'SELECT * FROM trade_cashflows WHERE {where} ORDER BY event_ts DESC,record_id DESC LIMIT ? OFFSET ?',
            [*params,page_size,(page-1)*page_size],
        ).fetchall()
        return [dict(row) for row in rows],total

    def trade_history_all(self, account_scope: str, *, start_ts: int, end_ts: int,
                          contract: str = '', direction: str = '', action: str = '', status: str = '') -> tuple[list[dict],list[dict]]:
        clauses=['account_scope=?','event_ts>=?','event_ts<?']
        params: list=[account_scope,start_ts,end_ts]
        for column,value in (('contract',contract),('direction',direction),('action',action),('status',status)):
            if value:
                clauses.append(f'{column}=?')
                params.append(value)
        where=' AND '.join(clauses)
        rows=[dict(row) for row in self.connection.execute(
            f'SELECT * FROM trade_executions WHERE {where} ORDER BY event_ts,trade_id',params
        ).fetchall()]
        flow_clauses=['account_scope=?','event_ts>=?','event_ts<?']
        flow_params: list=[account_scope,start_ts,end_ts]
        if contract:
            flow_clauses.append('contract=?')
            flow_params.append(contract)
        flow_where=' AND '.join(flow_clauses)
        flows=[dict(row) for row in self.connection.execute(
            f'SELECT * FROM trade_cashflows WHERE {flow_where} ORDER BY event_ts',flow_params
        ).fetchall()]
        if direction:
            flows=[row for row in flows if row.get('direction') == direction]
        if status:
            flows=[row for row in flows if row.get('status') == status]
        if action:
            flows=[]
        return rows,flows

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SignalStore":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

