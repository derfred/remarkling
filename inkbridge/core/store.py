"""Document state: doc ID -> source, reMarkable UUID, status, Trilium note ID, feedback; plus a
key-value cache the cloud client uses for immutable data (see `Store.cache_get_many`).

`Store` is the interface the pipeline uses. Two backends implement it with the same SQL:
`SQLiteStore` (a file under DATA_DIR; the default, and what tests use) and `PostgresStore`
(selected by a postgres:// DATABASE_URL). `open_store()` picks one from the settings.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Sequence

if TYPE_CHECKING:
    from ..config import Settings

BASE32 = "abcdefghijklmnopqrstuvwxyz234567"

# The schema as of v0.2.1, the baseline every database starts from. Do not edit it: change the
# schema by appending to MIGRATIONS. {float} is REAL on SQLite (8 bytes) and DOUBLE PRECISION on
# Postgres (whose REAL is 4 bytes, too coarse for epoch timestamps).
SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
  doc_id          TEXT PRIMARY KEY,   -- rm-xxxxxx, rm-xxxxxx.2 for split parts, ext-... for unknown docs
  base_id         TEXT NOT NULL,      -- rm-xxxxxx shared by all parts
  title           TEXT NOT NULL,
  source_kind     TEXT NOT NULL,      -- html | markdown | pdf | url | artifact | external
  source_ref      TEXT,
  rm_uuid         TEXT,
  rm_hash         TEXT,               -- cloud index hash of the last processed download
  status          TEXT NOT NULL,      -- pushed | pulled | external
  trilium_note_id TEXT,
  trilium_url     TEXT,
  pushed_at       {float},
  pulled_at       {float},
  feedback        TEXT,               -- feedback JSON
  dir             TEXT                -- working dir with original.pdf, annotated.pdf, annotated.png
);
CREATE INDEX IF NOT EXISTS docs_rm_uuid ON docs(rm_uuid);
CREATE INDEX IF NOT EXISTS docs_base_id ON docs(base_id);
CREATE TABLE IF NOT EXISTS cache (
  key        TEXT PRIMARY KEY,         -- "<namespace>:<id>", e.g. cloud.doc:<doc index hash>
  value      TEXT NOT NULL,            -- JSON
  created_at {float} NOT NULL
);
CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER NOT NULL            -- how many MIGRATIONS have been applied; one row
);
"""

# Schema changes after the baseline, applied in order on start, each once and in its own
# transaction (see `migrate`). Append only: never edit or reorder a step that has shipped. A step
# is one or more `;`-separated statements and may use {float}. Keep `--` out of string literals.
MIGRATIONS: list[str] = [
    # 1: pull failures and interpretation state on the doc. docs.status gains "failed". A pull
    # failure stays until a later pull of the doc succeeds; interpretation (handwriting -> marks)
    # runs after the pull and keeps its own status.
    """
    ALTER TABLE docs ADD COLUMN error TEXT;                                -- last pull failure, "<type>: <message>"
    ALTER TABLE docs ADD COLUMN error_stage TEXT;                          -- download | render | save
    ALTER TABLE docs ADD COLUMN error_version TEXT;                        -- the rm_hash that failed
    ALTER TABLE docs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;       -- consecutive failures of it
    ALTER TABLE docs ADD COLUMN failed_at {float};
    ALTER TABLE docs ADD COLUMN interpret_status TEXT;                     -- pending | done | failed | off
    ALTER TABLE docs ADD COLUMN interpret_error TEXT;
    ALTER TABLE docs ADD COLUMN interpret_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE docs ADD COLUMN interpret_failed_at {float}
    """,
    # 2: tracked documents. A pushed doc is followed wherever it is on the tablet: each check
    # records its ink (page ID -> .rm hash) and folder, so new ink shows without the Outbox.
    """
    ALTER TABLE docs ADD COLUMN ink_seen TEXT;                             -- JSON page ID -> .rm hash, at the last check
    ALTER TABLE docs ADD COLUMN ink_pulled TEXT;                           -- JSON page ID -> .rm hash, of the last pull
    ALTER TABLE docs ADD COLUMN ink_changed_at {float};                    -- when ink_seen last changed
    ALTER TABLE docs ADD COLUMN location TEXT;                             -- folder on the tablet at the last check
    ALTER TABLE docs ADD COLUMN removed_at {float}                         -- trashed or deleted; no longer checked
    """,
    # 3: upload grants (create_upload). The URL's token is a random secret; only its SHA-256 is
    # stored. Claiming one is a conditional UPDATE, so it is single-use across containers and
    # restarts. Rows are kept a while after they expire, as a record of what was uploaded.
    """
    CREATE TABLE IF NOT EXISTS uploads (
      token_hash     TEXT PRIMARY KEY,                                     -- sha256 hex of the URL's token
      title          TEXT NOT NULL,
      kind           TEXT,                                                 -- pdf | html | markdown
      ready_selector TEXT,
      created_at     {float} NOT NULL,
      expires_at     {float} NOT NULL,
      claimed_at     {float},                                              -- an upload is running or done
      doc_id         TEXT                                                  -- the doc it pushed
    )
    """,
    # 4: an upload's result, returned again when its URL is used again (a retry after a timeout).
    # uploads.kind gains "rmdoc"; docs.status gains "pushing" (recorded, not yet on the tablet) and
    # docs.source_kind "rmdoc".
    """
    ALTER TABLE uploads ADD COLUMN result TEXT                             -- push_document's JSON
    """,
    # 5: an upload's push options (sources.Options, as JSON), e.g. layout. They replace
    # ready_selector, which is still read for grants made before.
    """
    ALTER TABLE uploads ADD COLUMN options TEXT                            -- JSON: the options given
    """,
]

# Rows per IN (...) list; far below SQLite's and Postgres's parameter limits.
_CHUNK = 500


@dataclass
class Doc:
    doc_id: str
    base_id: str
    title: str
    source_kind: str
    source_ref: str | None = None
    rm_uuid: str | None = None
    rm_hash: str | None = None
    status: str = "pushed"
    trilium_note_id: str | None = None
    trilium_url: str | None = None
    pushed_at: float | None = None
    pulled_at: float | None = None
    feedback: dict[str, Any] | None = None
    dir: str | None = None
    error: str | None = None
    error_stage: str | None = None
    error_version: str | None = None
    attempts: int = 0
    failed_at: float | None = None
    interpret_status: str | None = None
    interpret_error: str | None = None
    interpret_attempts: int = 0
    interpret_failed_at: float | None = None
    ink_seen: dict[str, str] | None = None
    ink_pulled: dict[str, str] | None = None
    ink_changed_at: float | None = None
    location: str | None = None
    removed_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def path(self) -> Path | None:
        return Path(self.dir) if self.dir else None


_COLUMNS = [
    "doc_id", "base_id", "title", "source_kind", "source_ref", "rm_uuid", "rm_hash", "status",
    "trilium_note_id", "trilium_url", "pushed_at", "pulled_at", "feedback", "dir",
    # migration 1
    "error", "error_stage", "error_version", "attempts", "failed_at",
    "interpret_status", "interpret_error", "interpret_attempts", "interpret_failed_at",
    # migration 2
    "ink_seen", "ink_pulled", "ink_changed_at", "location", "removed_at",
]
_JSON_COLUMNS = {"feedback", "ink_seen", "ink_pulled"}


class Store(ABC):
    """Persistence for `Doc`s. Queries are written once, with `?` placeholders; a backend
    supplies `_fetch` and `_execute` (and translates placeholders if its driver needs to)."""

    @abstractmethod
    def _fetch(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...

    @abstractmethod
    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run one write statement in its own transaction; return the number of rows it changed."""

    @abstractmethod
    def _execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        """Run one write statement per row, all in one transaction."""

    @abstractmethod
    def close(self) -> None: ...

    def mint_id(self) -> str:
        while True:
            doc_id = "rm-" + "".join(secrets.choice(BASE32) for _ in range(6))
            if not self._fetch("SELECT 1 FROM docs WHERE base_id = ?", (doc_id,)):
                return doc_id

    def upsert(self, doc: Doc) -> Doc:
        values = [_to_column(c, getattr(doc, c)) for c in _COLUMNS]
        placeholders = ", ".join("?" for _ in _COLUMNS)
        updates = ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS[1:])
        self._execute(
            f"INSERT INTO docs ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT(doc_id) DO UPDATE SET {updates}",
            values,
        )
        return doc

    def get(self, doc_id: str) -> Doc | None:
        return self._one("SELECT * FROM docs WHERE doc_id = ?", (doc_id,))

    def parts(self, base_id: str) -> list[Doc]:
        return self._many("SELECT * FROM docs WHERE base_id = ? ORDER BY doc_id", (base_id,))

    def by_rm_uuid(self, rm_uuid: str) -> Doc | None:
        return self._one("SELECT * FROM docs WHERE rm_uuid = ?", (rm_uuid,))

    def update(self, doc_id: str, **fields: Any) -> None:
        """Set some columns of one doc, leaving the rest as they are (unlike `upsert`)."""
        unknown = set(fields) - set(_COLUMNS[1:])
        if unknown:
            raise ValueError(f"unknown columns {sorted(unknown)}")
        if fields:
            sets = ", ".join(f"{c} = ?" for c in fields)
            self._execute(f"UPDATE docs SET {sets} WHERE doc_id = ?",
                          [_to_column(c, v) for c, v in fields.items()] + [doc_id])

    def tracked(self) -> list[Doc]:
        """Docs on the tablet as far as we know: uploaded or pulled, and not removed since."""
        return self._many("SELECT * FROM docs WHERE rm_uuid IS NOT NULL AND removed_at IS NULL ORDER BY doc_id", ())

    def recent(self, limit: int = 20) -> list[Doc]:
        """Tracked docs, the most recently active first (new ink, a pull or the push)."""
        return self._many(
            "SELECT * FROM docs WHERE rm_uuid IS NOT NULL AND removed_at IS NULL "
            "ORDER BY COALESCE(ink_changed_at, pulled_at, pushed_at, 0) DESC, doc_id LIMIT ?",
            (limit,),
        )

    def delete(self, doc_id: str) -> None:
        self._execute("DELETE FROM docs WHERE doc_id = ?", (doc_id,))

    def returned(self, since: float | None = None, limit: int = 20) -> list[Doc]:
        """Docs pulled, or failed to pull, since `since`; the most recent event first."""
        return self._many(
            "SELECT * FROM docs WHERE (pulled_at IS NOT NULL AND pulled_at >= ?) "
            "OR (failed_at IS NOT NULL AND failed_at >= ?) "
            "ORDER BY COALESCE(failed_at, pulled_at) DESC LIMIT ?",
            (since or 0, since or 0, limit),
        )

    def interpret_due(self) -> list[Doc]:
        """Pulled docs whose interpretation has not run or failed, and whose files are still there.

        The caller applies the retry backoff to the failed ones."""
        return self._many(
            "SELECT * FROM docs WHERE dir IS NOT NULL AND interpret_status IN ('pending', 'failed') "
            "ORDER BY pulled_at",
            (),
        )

    def older_than(self, cutoff: float) -> list[Doc]:
        return self._many(
            "SELECT * FROM docs WHERE dir IS NOT NULL AND COALESCE(pulled_at, pushed_at, 0) < ?", (cutoff,)
        )

    # --- cache ------------------------------------------------------------------------------
    # For values that never change once written (content-addressed blobs), so there is no
    # invalidation: entries are only added, and dropped by `cache_retain` once unused.

    def cache_get_many(self, keys: Sequence[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        keys = list(dict.fromkeys(keys))
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i:i + _CHUNK]
            marks = ", ".join("?" for _ in chunk)
            for row in self._fetch(f"SELECT key, value FROM cache WHERE key IN ({marks})", chunk):
                out[row["key"]] = json.loads(row["value"])
        return out

    def cache_put_many(self, items: dict[str, Any]) -> None:
        if items:
            self._execute_many(
                "INSERT INTO cache (key, value, created_at) VALUES (?, ?, ?) ON CONFLICT (key) DO NOTHING",
                [(k, json.dumps(v), now()) for k, v in items.items()],
            )

    def cache_retain(self, prefix: str, keep: Iterable[str]) -> int:
        """Delete the entries under `prefix` that are not in `keep`; return how many."""
        keep = set(keep)
        stale = [r["key"] for r in self._fetch("SELECT key FROM cache WHERE key LIKE ?", (prefix + "%",))
                 if r["key"] not in keep]
        for i in range(0, len(stale), _CHUNK):
            chunk = stale[i:i + _CHUNK]
            self._execute(f"DELETE FROM cache WHERE key IN ({', '.join('?' for _ in chunk)})", chunk)
        return len(stale)

    def cache_rows(self, prefix: str = "") -> list[dict[str, Any]]:
        """Every entry under `prefix` as {key, value (raw JSON text), created_at}, for inspection."""
        return self._fetch("SELECT key, value, created_at FROM cache WHERE key LIKE ? ORDER BY key", (prefix + "%",))

    # --- upload grants ----------------------------------------------------------------------

    def upload_create(self, token_hash: str, title: str, kind: str | None, options: str | None,
                      created_at: float, expires_at: float) -> None:
        self._execute(
            "INSERT INTO uploads (token_hash, title, kind, options, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash, title, kind, options, created_at, expires_at),
        )

    def upload_get(self, token_hash: str) -> dict[str, Any] | None:
        rows = self._fetch("SELECT * FROM uploads WHERE token_hash = ?", (token_hash,))
        return rows[0] if rows else None

    def upload_claim(self, token_hash: str, at: float, stale_before: float) -> bool:
        """Mark an unexpired grant claimed; False if it is missing, expired, done, or claimed since
        `stale_before` (an older claim that never finished was cut short, e.g. by a restart)."""
        return self._execute(
            "UPDATE uploads SET claimed_at = ? WHERE token_hash = ? AND expires_at > ? AND doc_id IS NULL "
            "AND (claimed_at IS NULL OR claimed_at < ?)",
            (at, token_hash, at, stale_before),
        ) == 1

    def upload_release(self, token_hash: str) -> None:
        """Unclaim a grant whose upload failed before it pushed anything."""
        self._execute("UPDATE uploads SET claimed_at = NULL WHERE token_hash = ? AND doc_id IS NULL", (token_hash,))

    def upload_done(self, token_hash: str, doc_id: str, result: dict[str, Any] | None = None) -> None:
        self._execute("UPDATE uploads SET doc_id = ?, result = ? WHERE token_hash = ?",
                      (doc_id, json.dumps(result) if result is not None else None, token_hash))

    def upload_prune(self, before: float) -> int:
        """Delete grants that expired before `before`."""
        return self._execute("DELETE FROM uploads WHERE expires_at < ?", (before,))

    def with_rm_uuid(self) -> list[Doc]:
        return self._many("SELECT * FROM docs WHERE rm_uuid IS NOT NULL ORDER BY doc_id", ())

    def _one(self, sql: str, params: Sequence[Any]) -> Doc | None:
        rows = self._fetch(sql, params)
        return _row_to_doc(rows[0]) if rows else None

    def _many(self, sql: str, params: Sequence[Any]) -> list[Doc]:
        return [_row_to_doc(r) for r in self._fetch(sql, params)]


class SQLiteStore(Store):
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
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
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._conn:
            return self._conn.execute(sql, params).rowcount

    def _execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        with self._conn:
            self._conn.executemany(sql, rows)

    def close(self) -> None:
        self._conn.close()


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
            for stmt in _statements(SCHEMA.format(float="DOUBLE PRECISION")):
                self._conn.execute(stmt)
            migrate(self._conn.execute, "DOUBLE PRECISION")

    def _connect(self):
        return self._psycopg.connect(self._url, autocommit=True, row_factory=self._row_factory)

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

    def close(self) -> None:
        self._conn.close()


def open_store(settings: Settings) -> Store:
    """The store DATABASE_URL names; unset or empty means SQLite at DATA_DIR/inkbridge.sqlite3.

    postgres://... or postgresql://...  Postgres (any libpq URL)
    sqlite:///relative/path.db           SQLite, relative to the working directory
    sqlite:////absolute/path.db          SQLite, absolute path (four slashes)
    sqlite:// or sqlite:///:memory:      SQLite in memory (lost on exit; for tests)
    """
    url = settings.database_url
    if not url:
        return SQLiteStore(settings.db_path)
    if url.startswith(("postgres://", "postgresql://")):
        return PostgresStore(url)
    if url.startswith("sqlite://"):
        return SQLiteStore(sqlite_path(url))
    raise ValueError(
        f"DATABASE_URL must be a postgres://, postgresql:// or sqlite:// URL, got {url.split(':')[0]}:"
    )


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


def migrate(execute: Callable[[str], Any], float_type: str, migrations: Sequence[str] | None = None) -> int:
    """Apply the migrations not yet recorded in schema_version; return the resulting version.

    `execute` runs one statement on a connection the caller holds a transaction (and, on Postgres,
    the schema lock) on, so the steps and the version bump commit or roll back together.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    rows = execute("SELECT version FROM schema_version").fetchall()
    if not rows:
        execute("INSERT INTO schema_version (version) VALUES (0)")
    current = rows[0]["version"] if rows else 0
    if current > len(migrations):
        raise RuntimeError(
            f"database schema is at version {current}, newer than this release knows ({len(migrations)})"
        )
    for version, step in enumerate(migrations[current:], start=current + 1):
        for stmt in _statements(step.format(float=float_type)):
            execute(stmt)
        execute(f"UPDATE schema_version SET version = {version}")
    return len(migrations)


def _statements(script: str) -> list[str]:
    lines = [line.split("--")[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def _to_column(name: str, value: Any) -> Any:
    return json.dumps(value) if name in _JSON_COLUMNS and value is not None else value


def _row_to_doc(row: dict[str, Any]) -> Doc:
    data = dict(row)
    for c in _JSON_COLUMNS:
        if data.get(c):
            data[c] = json.loads(data[c])
    return Doc(**data)


def now() -> float:
    return time.time()
