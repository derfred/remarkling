"""The store in a SQLite file: local runs, and tests."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Sequence

from .base import Store
from .schema import SCHEMA, migrate


class SQLiteStore(Store):
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()  # request threads share the connection, and so its transaction
        self._conn.executescript(SCHEMA.format(float="REAL"))
        # BEGIN IMMEDIATE takes the write lock up front, so a server and poller starting on the same
        # file migrate one after the other; SQLite DDL is transactional, so a failed step rolls back.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            migrate(self._conn.execute, "REAL")
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    def _fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock, self._conn:
            return self._conn.execute(sql, params).rowcount

    def _execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(sql, rows)

    def _transaction(self, op):
        with self._lock, self._conn:
            return op(lambda sql, params=(): self._conn.execute(sql, params).rowcount)

    def close(self) -> None:
        self._conn.close()


def sqlite_path(url: str) -> str:
    """The file path in a sqlite:// URL (SQLAlchemy's convention), or ":memory:"."""
    rest = url.removeprefix("sqlite://")
    if rest in ("", "/:memory:"):
        return ":memory:"
    if not rest.startswith("/") or rest == "/":
        raise ValueError("a sqlite URL is sqlite:///relative/path or sqlite:////absolute/path")
    if "?" in rest:
        raise ValueError("sqlite URLs take no query parameters")
    return rest[1:]
