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
            """
        )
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

    def insert_tg_message(self, message: dict) -> bool:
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

    def tg_get_state(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM tg_state WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SignalStore":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

