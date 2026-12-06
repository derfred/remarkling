"""The store in Postgres: what deployments run on."""

from __future__ import annotations

import threading
from typing import Any, Sequence

from .base import Store
from .schema import SCHEMA, migrate, statements

CONNECT_TIMEOUT_S = 5


class PostgresStore(Store):
    """One connection per process (server, poller), reconnected if Postgres drops it."""

    def __init__(self, url: str):
        import psycopg
        from psycopg.rows import dict_row

        self._psycopg = psycopg
        self._url = url
        self._row_factory = dict_row
        self._lock = threading.Lock()
        self._conn = self._connect()
        with self._lock, self._conn.transaction():
            # Serialise schema creation between containers starting at the same time.
            self._conn.execute("SELECT pg_advisory_xact_lock(hashtext('inkbridge.schema'))")
            for stmt in statements(SCHEMA.format(float="DOUBLE PRECISION")):
                self._conn.execute(stmt)
            migrate(self._conn.execute, "DOUBLE PRECISION", blob_type="BYTEA")

    def _connect(self):
        return self._psycopg.connect(self._url, autocommit=True, row_factory=self._row_factory,
                                     connect_timeout=CONNECT_TIMEOUT_S)

    def _run(self, op):
        with self._lock:
            if self._conn.closed:
                self._conn = self._connect()
            try:
                return op(self._conn)
            except self._psycopg.OperationalError:
                # Stale connection (Postgres restarted, idle timeout): retry once on a fresh one.
                # Each op is one autocommit statement or one transaction, so a retry cannot apply
                # half a write.
                self._conn.close()
                self._conn = self._connect()
                return op(self._conn)

    def _fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        sql = sql.replace("?", "%s")
        return self._run(lambda conn: conn.execute(sql, params).fetchall())

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        sql = sql.replace("?", "%s")
        return self._run(lambda conn: conn.execute(sql, params).rowcount)

    def _execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        sql = sql.replace("?", "%s")

        def op(conn):
            with conn.transaction(), conn.cursor() as cur:
                cur.executemany(sql, rows)

        self._run(op)

    def _transaction(self, op):
        def run(conn):
            with conn.transaction():
                return op(lambda sql, params=(): conn.execute(sql.replace("?", "%s"), params).rowcount)

        return self._run(run)

    def close(self) -> None:
        self._conn.close()
