"""SQLite map between Unity Connection messages and Stalwart emails.

`read` and `deleted` hold the last state both sides agreed on. Comparing each
side with it tells which side changed, so a write made by the bridge never
bounces back.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS link (
    user_id    TEXT NOT NULL,
    key        TEXT NOT NULL,
    msg_id     TEXT NOT NULL,
    account_id TEXT NOT NULL,
    email_id   TEXT,
    read       INTEGER NOT NULL DEFAULT 0,
    deleted    INTEGER NOT NULL DEFAULT 0,
    missing    INTEGER NOT NULL DEFAULT 0,
    unlisted   INTEGER NOT NULL DEFAULT 0,
    detached   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS link_email ON link (account_id, email_id);
CREATE TABLE IF NOT EXISTS account (
    account_id  TEXT PRIMARY KEY,
    email_state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS setting (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass
class Link:
    user_id: str
    key: str
    msg_id: str
    account_id: str
    email_id: str | None
    read: bool
    deleted: bool
    missing: int  # Passes in a row the email was gone from the mailbox.
    unlisted: int  # Passes in a row the listing disagreed with the stored state.
    detached: bool


class Store:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _run(self, sql: str, *args) -> list:
        with self._lock, self._db:
            return self._db.execute(sql, args).fetchall()

    @staticmethod
    def _link(row) -> Link:
        return Link(
            user_id=row["user_id"],
            key=row["key"],
            msg_id=row["msg_id"],
            account_id=row["account_id"],
            email_id=row["email_id"],
            read=bool(row["read"]),
            deleted=bool(row["deleted"]),
            missing=row["missing"],
            unlisted=row["unlisted"],
            detached=bool(row["detached"]),
        )

    def links(self, user_id: str) -> dict:
        rows = self._run("SELECT * FROM link WHERE user_id = ?", user_id)
        return {row["key"]: self._link(row) for row in rows}

    def begin_import(self, user_id: str, key: str, msg_id: str, account_id: str) -> None:
        """Record the intent first, so a crash mid-import cannot cause a duplicate."""
        self._run(
            "INSERT OR REPLACE INTO link (user_id, key, msg_id, account_id, email_id)"
            " VALUES (?, ?, ?, ?, NULL)",
            user_id,
            key,
            msg_id,
            account_id,
        )

    def finish_import(self, user_id: str, key: str, email_id: str, read: bool) -> None:
        self._run(
            "UPDATE link SET email_id = ?, read = ? WHERE user_id = ? AND key = ?",
            email_id,
            int(read),
            user_id,
            key,
        )

    def add_recovered(
        self,
        user_id: str,
        key: str,
        msg_id: str,
        account_id: str,
        email_id: str,
        read: bool,
        deleted: bool,
    ) -> None:
        self._run(
            "INSERT OR REPLACE INTO link"
            " (user_id, key, msg_id, account_id, email_id, read, deleted)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            user_id,
            key,
            msg_id,
            account_id,
            email_id,
            int(read),
            int(deleted),
        )

    def forget(self, user_id: str, key: str) -> None:
        self._run("DELETE FROM link WHERE user_id = ? AND key = ?", user_id, key)

    def update(self, link: Link) -> None:
        self._run(
            "UPDATE link SET msg_id = ?, email_id = ?, read = ?, deleted = ?, missing = ?,"
            " unlisted = ?, detached = ? WHERE user_id = ? AND key = ?",
            link.msg_id,
            link.email_id,
            int(link.read),
            int(link.deleted),
            link.missing,
            link.unlisted,
            int(link.detached),
            link.user_id,
            link.key,
        )

    def email_state(self, account_id: str) -> str | None:
        rows = self._run(
            "SELECT email_state FROM account WHERE account_id = ?", account_id
        )
        return rows[0]["email_state"] if rows else None

    def set_email_state(self, account_id: str, state: str) -> None:
        self._run(
            "INSERT OR REPLACE INTO account (account_id, email_state) VALUES (?, ?)",
            account_id,
            state,
        )

    def forget_email_state(self, account_id: str) -> None:
        self._run("DELETE FROM account WHERE account_id = ?", account_id)

    def setting(self, name: str) -> str | None:
        rows = self._run("SELECT value FROM setting WHERE name = ?", name)
        return rows[0]["value"] if rows else None

    def set_setting(self, name: str, value: str) -> None:
        self._run("INSERT OR REPLACE INTO setting (name, value) VALUES (?, ?)", name, value)
