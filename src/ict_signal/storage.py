from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .models import Signal
from .state_machine import RuntimeState


class SignalStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self._migrate()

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
            CREATE TABLE IF NOT EXISTS runtime_state (
                symbol TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS signals (
                fingerprint TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                fvg_id TEXT NOT NULL,
                liquidity_level TEXT NOT NULL,
                signal_ts INTEGER NOT NULL,
                signal_price REAL NOT NULL,
                message TEXT NOT NULL,
                delivery_status TEXT NOT NULL DEFAULT 'pending',
                delivery_error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_signals_symbol_fvg
                ON signals(symbol, fvg_id);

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
            """
        )
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(agent_decisions)")}
        if "llm_metadata" not in columns:
            self.connection.execute("ALTER TABLE agent_decisions ADD COLUMN llm_metadata TEXT")
        self.connection.commit()

    def load_runtime(self, symbol: str) -> RuntimeState | None:
        row = self.connection.execute(
            "SELECT payload FROM runtime_state WHERE symbol = ?", (symbol,)
        ).fetchone()
        return RuntimeState.from_dict(json.loads(row["payload"])) if row else None

    def save_runtime(self, runtime: RuntimeState) -> None:
        payload = json.dumps(runtime.to_dict(), ensure_ascii=False, separators=(",", ":"))
        self.connection.execute(
            """
            INSERT INTO runtime_state(symbol, payload) VALUES (?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                payload = excluded.payload,
                updated_at = CURRENT_TIMESTAMP
            """,
            (runtime.symbol, payload),
        )
        self.connection.commit()

    def emitted_fvg_ids(self, symbol: str) -> set[str]:
        rows = self.connection.execute(
            "SELECT DISTINCT fvg_id FROM signals WHERE symbol = ?", (symbol,)
        ).fetchall()
        return {row["fvg_id"] for row in rows}

    def record_signal(self, signal: Signal, message: str) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO signals(
                fingerprint, symbol, direction, fvg_id, liquidity_level,
                signal_ts, signal_price, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal.fingerprint,
                signal.symbol,
                signal.direction.value,
                signal.fvg.fvg_id,
                signal.liquidity_level,
                signal.signal_ts,
                signal.signal_price,
                message,
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def set_delivery(self, fingerprint: str, status: str, error: str | None = None) -> None:
        self.connection.execute(
            "UPDATE signals SET delivery_status = ?, delivery_error = ? WHERE fingerprint = ?",
            (status, error, fingerprint),
        )
        self.connection.commit()

    def recent_signals(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM signals ORDER BY signal_ts DESC LIMIT ?", (limit,)
        ).fetchall()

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
                sent_ts, text, media_type, media_name, reply_to_message_id,
                edited_ts, is_outgoing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                message.get("edited_ts"),
                int(bool(message.get("is_outgoing"))),
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def update_tg_message(self, message: dict) -> bool:
        if self.message_was_cleared(message['chat_id'], message['message_id']):
            return False
        cursor = self.connection.execute(
            """
            UPDATE tg_messages SET
                text = ?, media_type = ?, media_name = ?, edited_ts = ?
            WHERE chat_id = ? AND message_id = ?
            """,
            (
                message.get("text") or "",
                message.get("media_type"),
                message.get("media_name"),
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
        return dict(row) if row else None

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
                WHERE excluded.recognition_status <> 'pending_model'""",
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
            view = trade_record_view(dict(row), dict(decision) if decision else None,
                                     json.loads(state['state']) if state else None)
            view['can_delete'] = (
                row['execution_status'] in {'not_submitted', 'error'}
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
            AND execution_status IN ('not_submitted','error')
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
        return [json.loads(row["state"]) for row in self.connection.execute(query, params)]

    def save_managed_trade(self, env: str, state: dict) -> None:
        self.connection.execute(
            """INSERT INTO managed_trades(env, fingerprint, chat_id, message_id,
                contract, direction, status, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(env, fingerprint) DO UPDATE SET status=excluded.status,
                state=excluded.state, updated_at=CURRENT_TIMESTAMP""",
            (env, state["fingerprint"], state["chat_id"], state["message_id"],
             state["contract"], state["direction"], state["status"],
             json.dumps(state, ensure_ascii=False)),
        )
        self.connection.commit()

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

    def recent_agent_decisions(self, env: str, limit: int = 100) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM agent_decisions WHERE env=? ORDER BY updated_at DESC LIMIT ?",
            (env, limit),
        )]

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

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SignalStore":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

