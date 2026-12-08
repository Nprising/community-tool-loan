from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    deposit_cents INTEGER NOT NULL DEFAULT 0 CHECK (deposit_cents >= 0),
    requires_review INTEGER NOT NULL DEFAULT 1 CHECK (requires_review IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    item_name_snapshot TEXT NOT NULL,
    deposit_cents_snapshot INTEGER NOT NULL,
    borrower_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    requested_quantity INTEGER NOT NULL CHECK (requested_quantity > 0),
    expected_return_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'approved', 'returned', 'rejected')
    ),
    borrowed_at TEXT,
    returned_at TEXT,
    rejection_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    from_status TEXT,
    to_status TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_loans_item_status
    ON loans(item_id, status);
CREATE INDEX IF NOT EXISTS idx_loans_status_due
    ON loans(status, expected_return_at);
CREATE INDEX IF NOT EXISTS idx_loans_created
    ON loans(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_loans_borrower
    ON loans(borrower_name, phone);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


class Database:
    def __init__(self, path: str | Path, *, seed_examples: bool = False) -> None:
        self.path = Path(path)
        self.seed_examples = seed_examples

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(SCHEMA)

            if self.seed_examples:
                count = connection.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                if count == 0:
                    now = utc_iso(utc_now())
                    connection.executemany(
                        """
                        INSERT INTO items (
                            name, quantity, deposit_cents, requires_review,
                            active, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 1, ?, ?)
                        """,
                        [
                            ("冲击电钻", 2, 10000, 1, now, now),
                            ("家用折叠梯", 3, 5000, 0, now, now),
                            ("便携投影仪", 1, 30000, 1, now, now),
                        ],
                    )

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

