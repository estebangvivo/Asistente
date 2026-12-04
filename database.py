"""Acceso asíncrono a SQLite con WAL, índices y consultas parametrizadas."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiosqlite

from config import (
    CHAT_HISTORY_LIMIT,
    DB_PATH,
    DEFAULT_BRIEFING_TIME,
    NOTIFICATION_RETENTION_DAYS,
)
from timefmt import iso, like_pattern, now, start_of_day

logger = logging.getLogger("jarvis.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'personal'
        CHECK (category IN ('personal', 'trabajo', 'desarrollo', 'hogar')),
    due_datetime TEXT,
    recurrence TEXT NOT NULL DEFAULT 'none'
        CHECK (recurrence IN ('none', 'daily', 'weekly', 'monthly')),
    priority TEXT NOT NULL DEFAULT 'media'
        CHECK (priority IN ('alta', 'media', 'baja')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'completed', 'cancelled')),
    google_task_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_due ON tasks(status, due_datetime);
CREATE INDEX IF NOT EXISTS idx_tasks_category ON tasks(category);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notes_created ON notes(created_at);

CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    payload TEXT,
    sent_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notification_kind_payload
    ON notification_log(kind, payload, sent_at);

CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL CHECK (role IN ('user', 'model')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    relation_or_company TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    amount REAL NOT NULL,
    currency TEXT NOT NULL CHECK (currency IN ('ARS', 'USD')),
    category TEXT NOT NULL CHECK (
        category IN ('comida', 'servicios', 'auto', 'hogar', 'software', 'varios')
    ),
    description TEXT NOT NULL DEFAULT '',
    spent_on TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_expenses_spent ON expenses(spent_on);

CREATE TABLE IF NOT EXISTS projects (
    alias TEXT PRIMARY KEY,
    repo_url TEXT NOT NULL,
    base_branch TEXT NOT NULL DEFAULT 'main',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cursor_tasks (
    agent_id TEXT PRIMARY KEY,
    project_alias TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,
    pr_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cursor_tasks_status ON cursor_tasks(status);
"""

_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    content,
    tags,
    tokenize = "unicode61 remove_diacritics 2"
);
"""

_FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, content, tags)
    VALUES (new.id, new.content, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid) VALUES ('delete', old.id);
END;

CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid) VALUES ('delete', old.id);
    INSERT INTO notes_fts(rowid, content, tags)
    VALUES (new.id, new.content, new.tags);
END;
"""


class Database:
    def __init__(self) -> None:
        self._conn: aiosqlite.Connection | None = None
        self.fts_enabled = False
        self._lock = asyncio.Lock()

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("La base todavía no está conectada.")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(DB_PATH)
        self._conn.row_factory = aiosqlite.Row
        cursor = await self._conn.execute("PRAGMA journal_mode=WAL")
        mode = await cursor.fetchone()
        await cursor.close()
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._migrate()
        logger.info("SQLite lista en %s (journal_mode=%s)", DB_PATH, mode[0] if mode else "?")

    async def close(self) -> None:
        if self._conn is None:
            return
        await self._conn.close()
        self._conn = None
        logger.info("SQLite cerrada")

    async def checkpoint(self) -> None:
        async with self._lock:
            await self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await self.connection.commit()

    async def _migrate(self) -> None:
        async with self._lock:
            await self.connection.executescript(_SCHEMA)
            try:
                await self.connection.executescript(_FTS)
                await self.connection.executescript(_FTS_TRIGGERS)
                self.fts_enabled = True
            except Exception:
                logger.warning("FTS5 no está disponible. La búsqueda de notas usa LIKE.")
                self.fts_enabled = False
            await self.connection.commit()
        await self.seed_preferences()

    async def seed_preferences(self) -> None:
        defaults = {
            "dnd": "0",
            "briefing_time": DEFAULT_BRIEFING_TIME,
            "schema_version": "1",
        }
        stamp = iso(now())
        async with self._lock:
            for key, value in defaults.items():
                await self.connection.execute(
                    """
                    INSERT OR IGNORE INTO user_preferences (key, value, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (key, value, stamp),
                )
            await self.connection.commit()

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with self._lock:
            cursor = await self.connection.execute(sql, params)
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row) for row in rows]

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        async with self._lock:
            cursor = await self.connection.execute(sql, params)
            row = await cursor.fetchone()
            await cursor.close()
            return dict(row) if row else None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        async with self._lock:
            cursor = await self.connection.execute(sql, params)
            await self.connection.commit()
            last_id = cursor.lastrowid or 0
            await cursor.close()
            return int(last_id)

    async def insert_task(
        self,
        *,
        title: str,
        category: str,
        due_datetime: str | None,
        recurrence: str,
        priority: str,
        google_task_id: str | None = None,
    ) -> int:
        stamp = iso(now())
        return await self.execute(
            """
            INSERT INTO tasks (
                title, category, due_datetime, recurrence, priority, status,
                google_task_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (title, category, due_datetime, recurrence, priority, google_task_id, stamp, stamp),
        )

    async def set_google_task_id(self, task_id: int, google_task_id: str) -> None:
        await self.execute(
            "UPDATE tasks SET google_task_id = ?, updated_at = ? WHERE id = ?",
            (google_task_id, iso(now()), task_id),
        )

    async def get_task(self, task_id: int) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))

    async def get_tasks_by_ids(self, task_ids: list[int]) -> list[dict[str, Any]]:
        if not task_ids:
            return []
        placeholders = ",".join("?" for _ in task_ids)
        return await self.fetchall(
            f"SELECT * FROM tasks WHERE id IN ({placeholders}) ORDER BY id ASC",
            tuple(task_ids),
        )

    async def list_tasks(
        self,
        *,
        status: str | None = "pending",
        category: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            if status == "overdue":
                clauses.append("status = 'pending'")
                clauses.append("due_datetime IS NOT NULL")
                clauses.append("due_datetime < ?")
                params.append(iso(now()))
            else:
                clauses.append("status = ?")
                params.append(status)
        if category:
            clauses.append("category = ?")
            params.append(category)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return await self.fetchall(
            f"""
            SELECT * FROM tasks
            {where}
            ORDER BY
                CASE priority WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END,
                CASE WHEN due_datetime IS NULL THEN 1 ELSE 0 END,
                due_datetime ASC,
                id ASC
            LIMIT ?
            """,
            tuple(params),
        )

    async def count_pending(self) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) AS total FROM tasks WHERE status = 'pending'"
        )
        return int(row["total"]) if row else 0

    async def mark_task_completed(self, task_id: int) -> None:
        stamp = iso(now())
        await self.execute(
            """
            UPDATE tasks
            SET status = 'completed', completed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (stamp, stamp, task_id),
        )

    async def cancel_tasks(self, task_ids: list[int]) -> list[dict[str, Any]]:
        found = await self.get_tasks_by_ids(task_ids)
        pending = [task for task in found if task["status"] == "pending"]
        if not pending:
            return []
        stamp = iso(now())
        placeholders = ",".join("?" for _ in pending)
        ids = [task["id"] for task in pending]
        await self.execute(
            f"""
            UPDATE tasks
            SET status = 'cancelled', updated_at = ?
            WHERE id IN ({placeholders}) AND status = 'pending'
            """,
            (stamp, *ids),
        )
        return pending

    async def reschedule_task(self, task_id: int, due_datetime: str) -> None:
        await self.execute(
            """
            UPDATE tasks
            SET due_datetime = ?, updated_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (due_datetime, iso(now()), task_id),
        )

    async def tasks_in_window(self, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM tasks
            WHERE status = 'pending'
              AND due_datetime IS NOT NULL
              AND due_datetime >= ?
              AND due_datetime <= ?
            ORDER BY due_datetime ASC
            """,
            (start_iso, end_iso),
        )

    async def tasks_open_until(self, end_iso: str) -> list[dict[str, Any]]:
        """Pendientes con vencimiento hasta end_iso, incluidas las vencidas."""
        return await self.fetchall(
            """
            SELECT * FROM tasks
            WHERE status = 'pending'
              AND due_datetime IS NOT NULL
              AND due_datetime <= ?
            ORDER BY due_datetime ASC
            """,
            (end_iso,),
        )

    async def add_note(self, content: str, tags: str) -> int:
        return await self.execute(
            "INSERT INTO notes (content, tags, created_at) VALUES (?, ?, ?)",
            (content, tags, iso(now())),
        )

    async def list_recent_notes(self, limit: int = 10) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM notes
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )

    async def count_notes(self) -> int:
        row = await self.fetchone("SELECT COUNT(*) AS total FROM notes")
        return int(row["total"]) if row else 0

    async def find_contact_by_name(self, name: str) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM contacts WHERE name = ? COLLATE NOCASE ORDER BY id DESC LIMIT 1",
            (name.strip(),),
        )

    async def insert_contact(
        self,
        *,
        name: str,
        relation_or_company: str,
        phone: str,
        email: str,
        notes: str,
    ) -> int:
        stamp = iso(now())
        return await self.execute(
            """
            INSERT INTO contacts (
                name, relation_or_company, phone, email, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, relation_or_company, phone, email, notes, stamp, stamp),
        )

    async def update_contact(self, contact_id: int, fields: dict[str, str]) -> None:
        allowed = {"name", "relation_or_company", "phone", "email", "notes"}
        fields = {key: value for key, value in fields.items() if key in allowed}
        if not fields:
            return
        columns = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [iso(now()), contact_id]
        await self.execute(
            f"UPDATE contacts SET {columns}, updated_at = ? WHERE id = ?",
            tuple(params),
        )

    async def search_contacts(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        pattern = like_pattern(query.strip())
        digits = "".join(character for character in query if character.isdigit())
        digit_pattern = like_pattern(digits) if len(digits) >= 4 else pattern
        return await self.fetchall(
            """
            SELECT * FROM contacts
            WHERE name LIKE ? ESCAPE '\\'
               OR relation_or_company LIKE ? ESCAPE '\\'
               OR phone LIKE ? ESCAPE '\\'
               OR email LIKE ? ESCAPE '\\'
               OR notes LIKE ? ESCAPE '\\'
               OR REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') LIKE ? ESCAPE '\\'
            ORDER BY name COLLATE NOCASE, id DESC
            LIMIT ?
            """,
            (pattern, pattern, pattern, pattern, pattern, digit_pattern, limit),
        )

    async def count_contacts(self) -> int:
        row = await self.fetchone("SELECT COUNT(*) AS total FROM contacts")
        return int(row["total"]) if row else 0

    async def insert_expense(
        self,
        *,
        amount: float,
        currency: str,
        category: str,
        description: str,
        spent_on: str,
    ) -> int:
        return await self.execute(
            """
            INSERT INTO expenses (amount, currency, category, description, spent_on, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (amount, currency, category, description, spent_on, iso(now())),
        )

    async def expense_rows_between(self, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT category, currency, SUM(amount) AS total, COUNT(*) AS n
            FROM expenses
            WHERE spent_on >= ? AND spent_on < ?
            GROUP BY category, currency
            """,
            (start_iso, end_iso),
        )

    async def upsert_project(self, alias: str, repo_url: str, base_branch: str) -> None:
        await self.execute(
            """
            INSERT INTO projects (alias, repo_url, base_branch, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(alias) DO UPDATE SET
                repo_url = excluded.repo_url,
                base_branch = excluded.base_branch
            """,
            (alias, repo_url, base_branch, iso(now())),
        )

    async def list_projects(self) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT alias, repo_url, base_branch, created_at FROM projects ORDER BY alias COLLATE NOCASE"
        )

    async def get_project(self, alias: str) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM projects WHERE alias = ? COLLATE NOCASE", (alias,))

    async def insert_cursor_task(
        self,
        *,
        agent_id: str,
        project_alias: str,
        prompt: str,
        status: str,
        pr_url: str = "",
    ) -> None:
        await self.execute(
            """
            INSERT INTO cursor_tasks (agent_id, project_alias, prompt, status, pr_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (agent_id, project_alias, prompt, status, pr_url, iso(now())),
        )

    async def list_open_cursor_tasks(self) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM cursor_tasks
            WHERE UPPER(status) NOT IN ('FINISHED', 'ERROR', 'FAILED', 'CANCELLED', 'CANCELED', 'EXPIRED')
            ORDER BY created_at ASC
            """
        )

    async def update_cursor_task(self, agent_id: str, status: str, pr_url: str) -> None:
        await self.execute(
            "UPDATE cursor_tasks SET status = ?, pr_url = ? WHERE agent_id = ?",
            (status, pr_url, agent_id),
        )

    async def count_expenses_between(self, start_iso: str, end_iso: str) -> int:
        row = await self.fetchone(
            """
            SELECT COUNT(*) AS total FROM expenses
            WHERE spent_on >= ? AND spent_on < ?
            """,
            (start_iso, end_iso),
        )
        return int(row["total"]) if row else 0

    async def search_notes(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        from timefmt import fts_query

        match = fts_query(query)
        if self.fts_enabled and match:
            try:
                rows = await self.fetchall(
                    """
                    SELECT n.id, n.content, n.tags, n.created_at
                    FROM notes_fts AS f
                    JOIN notes AS n ON n.id = f.rowid
                    WHERE notes_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (match, limit),
                )
                if rows:
                    return rows
            except Exception:
                logger.warning("La búsqueda FTS falló. Uso LIKE.", exc_info=True)

        pattern = like_pattern(query.strip())
        return await self.fetchall(
            """
            SELECT id, content, tags, created_at
            FROM notes
            WHERE content LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\'
            ORDER BY id DESC
            LIMIT ?
            """,
            (pattern, pattern, limit),
        )

    async def claim_notification(self, dedupe_key: str, kind: str, payload: str = "") -> bool:
        async with self._lock:
            await self.connection.execute(
                """
                INSERT OR IGNORE INTO notification_log (dedupe_key, kind, payload, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (dedupe_key, kind, payload, iso(now())),
            )
            cursor = await self.connection.execute("SELECT changes()")
            row = await cursor.fetchone()
            await cursor.close()
            await self.connection.commit()
            return bool(row and row[0] == 1)

    async def release_notification(self, dedupe_key: str) -> None:
        await self.execute(
            "DELETE FROM notification_log WHERE dedupe_key = ?",
            (dedupe_key,),
        )

    async def last_notification_at(self, kind: str, payload: str) -> str | None:
        row = await self.fetchone(
            """
            SELECT sent_at FROM notification_log
            WHERE kind = ? AND payload = ?
            ORDER BY sent_at DESC
            LIMIT 1
            """,
            (kind, payload),
        )
        return row["sent_at"] if row else None

    async def purge_notifications(self, older_than_days: int = NOTIFICATION_RETENTION_DAYS) -> int:
        from datetime import timedelta

        cutoff = iso(now() - timedelta(days=older_than_days))
        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM notification_log WHERE sent_at < ?",
                (cutoff,),
            )
            await self.connection.commit()
            deleted = cursor.rowcount
            await cursor.close()
            return int(deleted)

    async def add_chat(self, role: str, content: str) -> None:
        text = content.strip()
        if role not in {"user", "model"} or not text:
            return
        if len(text) > 4000:
            text = text[:4000] + "…"
        async with self._lock:
            await self.connection.execute(
                "INSERT INTO chat_history (role, content, created_at) VALUES (?, ?, ?)",
                (role, text, iso(now())),
            )
            await self.connection.execute(
                """
                DELETE FROM chat_history
                WHERE id NOT IN (
                    SELECT id FROM chat_history ORDER BY id DESC LIMIT ?
                )
                """,
                (CHAT_HISTORY_LIMIT,),
            )
            await self.connection.commit()

    async def get_chat(self, limit: int = CHAT_HISTORY_LIMIT) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT role, content, created_at
            FROM chat_history
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows.reverse()
        return rows

    async def get_preference(self, key: str, default: str | None = None) -> str | None:
        row = await self.fetchone(
            "SELECT value FROM user_preferences WHERE key = ?",
            (key,),
        )
        if row is None:
            return default
        return str(row["value"])

    async def set_preference(self, key: str, value: str) -> None:
        stamp = iso(now())
        await self.execute(
            """
            INSERT INTO user_preferences (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, stamp),
        )

    async def delete_preference(self, key: str) -> None:
        await self.execute("DELETE FROM user_preferences WHERE key = ?", (key,))

    async def pop_preference(self, key: str) -> str | None:
        async with self._lock:
            cursor = await self.connection.execute(
                "SELECT value FROM user_preferences WHERE key = ?",
                (key,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            await self.connection.execute(
                "DELETE FROM user_preferences WHERE key = ?",
                (key,),
            )
            await self.connection.commit()
            return str(row["value"])

    async def delete_preferences_with_prefix(self, prefix: str) -> None:
        await self.execute(
            "DELETE FROM user_preferences WHERE key LIKE ?",
            (prefix + "%",),
        )

    async def purge_ephemeral_preferences(self, older_than_days: int = 2) -> None:
        from datetime import timedelta

        cutoff = iso(now() - timedelta(days=older_than_days))
        await self.execute(
            """
            DELETE FROM user_preferences
            WHERE (key LIKE 'cb:%' OR key LIKE 'pending:%')
              AND updated_at < ?
            """,
            (cutoff,),
        )

    async def open_tasks_for_close(self) -> list[dict[str, Any]]:
        """Tareas de hoy todavía abiertas, más las vencidas de días anteriores."""
        end = iso(start_of_day().replace(hour=23, minute=59, second=59))
        return await self.tasks_open_until(end)


db = Database()
