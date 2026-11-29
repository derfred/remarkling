"""What the bridge remembers: pushed documents (doc ID -> reMarkable UUID, source), the change feed
and the library state it is computed against, ink versions, agents' transcripts and notes on
documents, the text index, upload grants, and a key-value cache the cloud client uses for
immutable data (see `Store.cache_get_many`).

`Store` is the interface the pipeline uses. Two backends implement it with the same SQL:
`SQLiteStore` (a file under DATA_DIR; the default, and what tests use) and `PostgresStore`
(selected by a postgres:// DATABASE_URL). `open_store()` picks one from the settings.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Sequence

if TYPE_CHECKING:
    from ..config import Settings

log = logging.getLogger(__name__)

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
# is one or more `;`-separated statements and may use {float}. Keep `--` and `;` out of string literals.
#
# Releases run next to each other during a rollout, and a rollback starts an older one on the newer
# schema. So a step should only add things the older release can ignore: tables, and columns that are
# nullable or have a default. One that cannot (a dropped or renamed column, a changed meaning) goes
# into BREAKING, and from then on releases that do not know it refuse to start.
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
    # 6: the bridge as a bridge. The change feed, ink versions, transcripts, notes on documents and
    # the text index. Interpretation, Trilium filing and the Outbox flow are gone: their columns in
    # docs stay, unused, with what they held, and so do rows of external (never pushed) documents.
    """
    CREATE TABLE IF NOT EXISTS feed_state (
      id       INTEGER PRIMARY KEY,                                        -- one row: 1
      root     TEXT NOT NULL,                                              -- the root hash doc_state describes
      last_seq INTEGER NOT NULL                                            -- of the newest event ever recorded
    );
    CREATE TABLE IF NOT EXISTS doc_state (
      rm_uuid TEXT PRIMARY KEY,
      state   TEXT NOT NULL                                                -- JSON, see changes.State
    );
    CREATE TABLE IF NOT EXISTS events (
      seq     INTEGER PRIMARY KEY,                                         -- the cursor
      at      {float} NOT NULL,
      rm_uuid TEXT NOT NULL,
      kind    TEXT NOT NULL,                                               -- see changes.KINDS
      own     INTEGER NOT NULL,                                            -- 1: written through the bridge
      data    TEXT NOT NULL                                                -- JSON
    );
    CREATE INDEX IF NOT EXISTS events_doc ON events(rm_uuid, seq);
    CREATE TABLE IF NOT EXISTS own_writes (
      hash    TEXT PRIMARY KEY,                                            -- doc index hash the bridge wrote
      at      {float} NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ink_versions (
      rm_uuid TEXT NOT NULL,
      version TEXT NOT NULL,                                               -- see ink.version_of
      pages   TEXT NOT NULL,                                               -- JSON page ID -> .rm hash
      at      {float} NOT NULL,                                            -- last reported
      PRIMARY KEY (rm_uuid, version)
    );
    CREATE TABLE IF NOT EXISTS page_items (
      hash    TEXT PRIMARY KEY,                                            -- .rm hash
      items   TEXT NOT NULL,                                               -- JSON, see scene.item_ids
      at      {float} NOT NULL
    );
    CREATE TABLE IF NOT EXISTS transcripts (
      rm_uuid    TEXT NOT NULL,
      page_id    TEXT NOT NULL,
      kind       TEXT NOT NULL,                                            -- "text" by default; free-form
      ink        TEXT NOT NULL,                                            -- .rm hash it was read from
      text       TEXT NOT NULL,
      data       TEXT,                                                     -- JSON, whatever the author adds
      author     TEXT,
      updated_at {float} NOT NULL,
      PRIMARY KEY (rm_uuid, page_id, kind, ink)
    );
    CREATE TABLE IF NOT EXISTS doc_info (
      rm_uuid    TEXT PRIMARY KEY,
      context    TEXT,                                                     -- JSON, free-form, from agents
      replaces   TEXT,                                                     -- rm_uuid of the earlier version
      areas      TEXT,                                                     -- JSON: named answer areas
      updated_at {float} NOT NULL
    );
    CREATE INDEX IF NOT EXISTS doc_info_replaces ON doc_info(replaces);
    CREATE TABLE IF NOT EXISTS texts (
      rm_uuid TEXT NOT NULL,
      kind    TEXT NOT NULL,                                               -- print | typed | highlight
      page    TEXT NOT NULL,                                               -- PDF page index, or page ID
      text    TEXT NOT NULL,
      PRIMARY KEY (rm_uuid, kind, page)
    );
    CREATE TABLE IF NOT EXISTS text_state (
      rm_uuid    TEXT NOT NULL,
      part       TEXT NOT NULL,                                            -- print | marks (typed, highlight)
      source     TEXT NOT NULL,                                            -- what it was read from, see textindex
      indexed_at {float} NOT NULL,
      error      TEXT,
      PRIMARY KEY (rm_uuid, part)
    )
    """,
    # 7: which releases may still use the database after a rollback.
    """
    ALTER TABLE schema_version ADD COLUMN compatible INTEGER NOT NULL DEFAULT 0 -- newest BREAKING step applied
    """,
]
# The numbers (1-based) of the steps that releases without them cannot run with.
BREAKING: set[int] = set()

# Rows per IN (...) list; far below SQLite's and Postgres's parameter limits.
_CHUNK = 500
CONNECT_TIMEOUT_S = 5


@dataclass
class Doc:
    """A pushed document. Long ones were once split into parts: rm-xxxxxx.1, .2, with one base_id."""

    doc_id: str
    base_id: str
    title: str
    source_kind: str
    source_ref: str | None = None
    rm_uuid: str | None = None
    status: str = "pushed"  # pushing | pushed; anything but pushing means it was uploaded
    pushed_at: float | None = None


_COLUMNS = [f.name for f in fields(Doc)]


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
    def _transaction(self, op: Callable[[Callable[..., int]], Any]) -> Any:
        """Run `op(execute)` in one transaction, where execute(sql, params) returns the rows changed.
        An exception rolls it back."""

    @abstractmethod
    def close(self) -> None: ...

    def ping(self) -> None:
        """Raises if the database does not answer."""
        self._fetch("SELECT 1")

    def mint_id(self) -> str:
        while True:
            doc_id = "rm-" + "".join(secrets.choice(BASE32) for _ in range(6))
            if not self._fetch("SELECT 1 FROM docs WHERE base_id = ?", (doc_id,)):
                return doc_id

    def upsert(self, doc: Doc) -> Doc:
        values = [getattr(doc, c) for c in _COLUMNS]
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

    def doc_ids(self) -> dict[str, str]:
        """rm_uuid -> doc ID of everything pushed."""
        return {r["rm_uuid"]: r["doc_id"] for r in
                self._fetch("SELECT rm_uuid, doc_id FROM docs WHERE rm_uuid IS NOT NULL AND source_kind <> 'external' ORDER BY doc_id")}

    def update(self, doc_id: str, **fields: Any) -> None:
        """Set some columns of one doc, leaving the rest as they are (unlike `upsert`)."""
        unknown = set(fields) - set(_COLUMNS[1:])
        if unknown:
            raise ValueError(f"unknown columns {sorted(unknown)}")
        if fields:
            sets = ", ".join(f"{c} = ?" for c in fields)
            self._execute(f"UPDATE docs SET {sets} WHERE doc_id = ?",
                          [*fields.values(), doc_id])

    def delete(self, doc_id: str) -> None:
        self._execute("DELETE FROM docs WHERE doc_id = ?", (doc_id,))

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

    # --- change feed --------------------------------------------------------------------------
    # One writer at a time: `feed_advance` is a compare-and-swap on the root the state describes.

    def feed_root(self) -> str | None:
        rows = self._fetch("SELECT root FROM feed_state WHERE id = 1")
        return rows[0]["root"] if rows else None

    def feed_seq(self) -> int:
        """The newest event's seq: the cursor for "from now on"."""
        rows = self._fetch("SELECT last_seq FROM feed_state WHERE id = 1")
        return rows[0]["last_seq"] if rows else 0

    def feed_states(self) -> dict[str, dict[str, Any]]:
        return {r["rm_uuid"]: json.loads(r["state"]) for r in self._fetch("SELECT rm_uuid, state FROM doc_state")}

    def feed_advance(self, old_root: str | None, new_root: str, states: dict[str, dict[str, Any]],
                     gone: Iterable[str], events: Sequence[dict[str, Any]], at: float) -> bool:
        """Move the feed from `old_root` to `new_root`: store the changed `states`, drop the `gone`
        ones and append `events` ({rm_uuid, kind, own, data}). False, and nothing done, if another
        writer moved it first."""
        gone = list(gone)

        def op(execute) -> bool:
            if old_root is None:
                if not execute("INSERT INTO feed_state (id, root, last_seq) VALUES (1, ?, 0) "
                               "ON CONFLICT (id) DO NOTHING", (new_root,)):
                    return False
                seq = 0
            else:
                if not execute("UPDATE feed_state SET root = ?, last_seq = last_seq + ? WHERE id = 1 AND root = ?",
                               (new_root, len(events), old_root)):
                    return False
                seq = None
            for uuid, state in states.items():
                execute("INSERT INTO doc_state (rm_uuid, state) VALUES (?, ?) "
                        "ON CONFLICT (rm_uuid) DO UPDATE SET state = excluded.state", (uuid, json.dumps(state)))
            for uuid in gone:
                execute("DELETE FROM doc_state WHERE rm_uuid = ?", (uuid,))
            for i, e in enumerate(events):
                assert seq is None, "no events on the first state"
                execute("INSERT INTO events (seq, at, rm_uuid, kind, own, data) "
                        "SELECT last_seq - ?, ?, ?, ?, ?, ? FROM feed_state WHERE id = 1",
                        (len(events) - 1 - i, at, e["rm_uuid"], e["kind"], int(e["own"]), json.dumps(e["data"])))
            return True

        return self._transaction(op)

    def events_after(self, seq: int, limit: int = 5000) -> list[dict[str, Any]]:
        return self._events("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (seq, limit))

    def events_before(self, rm_uuid: str, kind: str, seq: int, limit: int = 500) -> list[dict[str, Any]]:
        """A document's events of one kind up to `seq`, newest first."""
        return self._events("SELECT * FROM events WHERE rm_uuid = ? AND kind = ? AND seq <= ? "
                            "ORDER BY seq DESC LIMIT ?", (rm_uuid, kind, seq, limit))

    def events_floor(self) -> int:
        """The oldest event kept, less one: cursors below it miss events. 0 if none were dropped."""
        rows = self._fetch("SELECT MIN(seq) AS seq FROM events")
        seq = rows[0]["seq"]
        return (seq - 1) if seq is not None else self.feed_seq()

    def _events(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        return [{**r, "own": bool(r["own"]), "data": json.loads(r["data"])} for r in self._fetch(sql, params)]

    def own_write(self, h: str) -> None:
        """Note a document index the bridge is about to write, so the feed can tell it from the user's."""
        self._execute("INSERT INTO own_writes (hash, at) VALUES (?, ?) ON CONFLICT (hash) DO NOTHING", (h, now()))

    def own_writes(self, hashes: Iterable[str]) -> set[str]:
        hashes, found = list(hashes), set()
        for i in range(0, len(hashes), _CHUNK):
            chunk = hashes[i:i + _CHUNK]
            found |= {r["hash"] for r in self._fetch(
                f"SELECT hash FROM own_writes WHERE hash IN ({', '.join('?' for _ in chunk)})", chunk)}
        return found

    def prune(self, before: float) -> int:
        """Drop events, ink versions and stroke lists older than `before`; return how many rows.
        Stroke lists a kept ink version names stay."""
        count = self._execute("DELETE FROM events WHERE at < ?", (before,))
        count += self._execute("DELETE FROM own_writes WHERE at < ?", (before,))
        count += self._execute("DELETE FROM ink_versions WHERE at < ?", (before,))
        live: set[str] = set()
        for r in self._fetch("SELECT pages FROM ink_versions"):
            live |= set(json.loads(r["pages"]).values())
        old = [r["hash"] for r in self._fetch("SELECT hash FROM page_items WHERE at < ?", (before,))
               if r["hash"] not in live]
        for i in range(0, len(old), _CHUNK):
            chunk = old[i:i + _CHUNK]
            count += self._execute(f"DELETE FROM page_items WHERE hash IN ({', '.join('?' for _ in chunk)})", chunk)
        return count

    # --- ink ----------------------------------------------------------------------------------

    def ink_version_put(self, rm_uuid: str, version: str, pages: dict[str, str]) -> None:
        self._execute("INSERT INTO ink_versions (rm_uuid, version, pages, at) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT (rm_uuid, version) DO UPDATE SET at = excluded.at",
                      (rm_uuid, version, json.dumps(pages), now()))

    def ink_version_get(self, rm_uuid: str, version: str) -> dict[str, str] | None:
        rows = self._fetch("SELECT pages FROM ink_versions WHERE rm_uuid = ? AND version = ?", (rm_uuid, version))
        return json.loads(rows[0]["pages"]) if rows else None

    def page_items_put(self, h: str, items: dict[str, list[str]]) -> None:
        self._execute("INSERT INTO page_items (hash, items, at) VALUES (?, ?, ?) ON CONFLICT (hash) DO NOTHING",
                      (h, json.dumps(items), now()))

    def page_items_get(self, h: str) -> dict[str, list[str]] | None:
        rows = self._fetch("SELECT items FROM page_items WHERE hash = ?", (h,))
        return json.loads(rows[0]["items"]) if rows else None

    # --- transcripts --------------------------------------------------------------------------

    def transcript_put(self, rm_uuid: str, page_id: str, kind: str, ink: str, text: str,
                       data: Any = None, author: str | None = None) -> None:
        self._execute(
            "INSERT INTO transcripts (rm_uuid, page_id, kind, ink, text, data, author, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (rm_uuid, page_id, kind, ink) DO UPDATE SET "
            "text = excluded.text, data = excluded.data, author = excluded.author, updated_at = excluded.updated_at",
            (rm_uuid, page_id, kind, ink, clean_text(text), json.dumps(data) if data is not None else None,
             author, now()))

    def transcripts(self, rm_uuid: str, page_id: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        """A document's transcripts, every ink version, newest first."""
        where, params = ["rm_uuid = ?"], [rm_uuid]
        for column, value in (("page_id", page_id), ("kind", kind)):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        rows = self._fetch(f"SELECT * FROM transcripts WHERE {' AND '.join(where)} ORDER BY updated_at DESC", params)
        return [{**r, "data": json.loads(r["data"]) if r["data"] else None} for r in rows]

    def transcript_delete(self, rm_uuid: str, page_id: str, kind: str) -> int:
        return self._execute("DELETE FROM transcripts WHERE rm_uuid = ? AND page_id = ? AND kind = ?",
                             (rm_uuid, page_id, kind))

    # --- notes on documents -------------------------------------------------------------------

    def info_get(self, rm_uuid: str) -> dict[str, Any]:
        rows = self._fetch("SELECT * FROM doc_info WHERE rm_uuid = ?", (rm_uuid,))
        return _info(rows[0]) if rows else {"context": None, "replaces": None, "areas": None}

    def infos(self) -> dict[str, dict[str, Any]]:
        return {r["rm_uuid"]: _info(r) for r in self._fetch("SELECT * FROM doc_info")}

    def info_set(self, rm_uuid: str, **values: Any) -> None:
        """Set some of context, replaces and areas."""
        info = {**self.info_get(rm_uuid), **values}
        self._execute(
            "INSERT INTO doc_info (rm_uuid, context, replaces, areas, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (rm_uuid) DO UPDATE SET context = excluded.context, replaces = excluded.replaces, "
            "areas = excluded.areas, updated_at = excluded.updated_at",
            (rm_uuid, json.dumps(info["context"]) if info["context"] is not None else None, info["replaces"],
             json.dumps(info["areas"]) if info["areas"] is not None else None, now()))

    # --- text index ---------------------------------------------------------------------------

    def text_sources(self) -> dict[tuple[str, str], str]:
        """(rm_uuid, part) -> the source its indexed text came from."""
        return {(r["rm_uuid"], r["part"]): r["source"] for r in
                self._fetch("SELECT rm_uuid, part, source FROM text_state")}

    def text_put(self, rm_uuid: str, part: str, source: str, texts: Iterable[tuple[str, str, str]],
                 pages: Sequence[str] | None = None, error: str | None = None) -> None:
        """Replace a part ("print" or "marks") of a document's indexed text, or only that of `pages`,
        with (kind, page, text) rows; empty ones are left out."""
        rows = [(rm_uuid, k, p, t) for k, p, t in ((k, p, clean_text(t)) for k, p, t in texts) if t.strip()]
        kinds = ("print",) if part == "print" else ("typed", "highlight")

        def op(execute):
            for kind in kinds:
                if pages is None:
                    execute("DELETE FROM texts WHERE rm_uuid = ? AND kind = ?", (rm_uuid, kind))
                for page in pages or ():
                    execute("DELETE FROM texts WHERE rm_uuid = ? AND kind = ? AND page = ?", (rm_uuid, kind, page))
            for row in rows:
                execute("INSERT INTO texts (rm_uuid, kind, page, text) VALUES (?, ?, ?, ?)", row)
            execute("INSERT INTO text_state (rm_uuid, part, source, indexed_at, error) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (rm_uuid, part) DO UPDATE SET source = excluded.source, "
                    "indexed_at = excluded.indexed_at, error = excluded.error", (rm_uuid, part, source, now(), error))

        self._transaction(op)

    def text_rows(self, rm_uuid: str, kind: str) -> dict[str, str]:
        return {r["page"]: r["text"] for r in
                self._fetch("SELECT page, text FROM texts WHERE rm_uuid = ? AND kind = ?", (rm_uuid, kind))}

    def text_delete(self, rm_uuid: str) -> None:
        def op(execute):
            execute("DELETE FROM texts WHERE rm_uuid = ?", (rm_uuid,))
            execute("DELETE FROM text_state WHERE rm_uuid = ?", (rm_uuid,))

        self._transaction(op)

    def text_search(self, terms: Sequence[str], kinds: Sequence[str], limit: int = 2000) -> list[dict[str, Any]]:
        """Pages whose text has every term (case-insensitive): {rm_uuid, kind, page, text}. Kinds are
        print, typed, highlight and transcript; with no terms, every page of those kinds."""
        out: list[dict[str, Any]] = []
        match = "".join(" AND LOWER(text) LIKE ? ESCAPE '!'" for _ in terms)
        params = [f"%{_like(t.lower())}%" for t in terms]
        indexed = [k for k in kinds if k != "transcript"]
        if indexed:
            marks = ", ".join("?" for _ in indexed)
            out += self._fetch(f"SELECT rm_uuid, kind, page, text FROM texts WHERE kind IN ({marks}){match} "
                               "ORDER BY rm_uuid, kind, page LIMIT ?", [*indexed, *params, limit])
        if "transcript" in kinds:
            rows = self._fetch(f"SELECT rm_uuid, page_id, text, ink, kind, updated_at FROM transcripts WHERE 1 = 1{match} "
                               "ORDER BY updated_at DESC LIMIT ?", [*params, limit])
            out += [{"rm_uuid": r["rm_uuid"], "kind": "transcript", "page": r["page_id"], "text": r["text"],
                     "ink": r["ink"]} for r in rows]
        return out

    def uploaded(self) -> list[Doc]:
        return self._many("SELECT * FROM docs WHERE rm_uuid IS NOT NULL AND source_kind <> 'external' ORDER BY doc_id", ())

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


def migrate(execute: Callable[[str], Any], float_type: str, migrations: Sequence[str] | None = None,
            breaking: set[int] | None = None) -> int:
    """Apply the migrations not yet recorded in schema_version; return the resulting version.

    `execute` runs one statement on a connection the caller holds a transaction (and, on Postgres,
    the schema lock) on, so the steps and the version bump commit or roll back together. A database
    a newer release migrated is left as it is, and refused only if one of its steps breaks this release.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    breaking = BREAKING if breaking is None else breaking
    rows = [dict(r) for r in execute("SELECT * FROM schema_version").fetchall()]
    if not rows:
        execute("INSERT INTO schema_version (version) VALUES (0)")
    current = rows[0]["version"] if rows else 0
    compatible = rows[0].get("compatible", 0) if rows else 0  # the column came with migration 7
    if compatible > len(migrations):
        raise RuntimeError(f"database schema is at version {current} and needs a release that knows {compatible}; "
                           f"this one knows {len(migrations)}")
    if current > len(migrations):
        log.warning("the database was migrated by a newer release; using it as it is",
                    extra={"schema_version": current, "known": len(migrations)})
    for version, step in enumerate(migrations[current:], start=current + 1):
        for stmt in _statements(step.format(float=float_type)):
            execute(stmt)
        execute(f"UPDATE schema_version SET version = {version}")
        if version in breaking:
            execute(f"UPDATE schema_version SET compatible = {version}")
    return max(current, len(migrations))


def _statements(script: str) -> list[str]:
    lines = [line.split("--")[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def _row_to_doc(row: dict[str, Any]) -> Doc:
    return Doc(**{c: row[c] for c in _COLUMNS})


def _info(row: dict[str, Any]) -> dict[str, Any]:
    return {"context": json.loads(row["context"]) if row["context"] else None, "replaces": row["replaces"],
            "areas": json.loads(row["areas"]) if row["areas"] else None}


def _like(term: str) -> str:
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def clean_text(text: str) -> str:
    """Text Postgres can hold: no NULs, and no lone surrogates (PDF text layers have both)."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode()


def now() -> float:
    return time.time()
