"""Persistence: every query, written once for both backends."""

from __future__ import annotations

import json
import secrets
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, fields
from typing import Any, Callable, Iterable, Sequence

BASE32 = "abcdefghijklmnopqrstuvwxyz234567"

# Rows per IN (...) list; far below SQLite's and Postgres's parameter limits.
_CHUNK = 500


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

    # --- strokes --------------------------------------------------------------------------------
    # The pen items of pages as they were first seen, each with the time of that observation. Kept
    # for good: `prune` leaves them alone.

    _STROKE_COLUMNS = ("item_id", "author", "counter", "kind", "tool", "color", "rgba", "thickness",
                       "anchor", "hidden", "x0", "y0", "x1", "y1", "n_points", "points", "text")

    def strokes_record(self, rm_uuid: str, page_id: str, ink: str, origin: str, at: float,
                       added: Sequence[dict[str, Any]], removed: Iterable[str], back: Iterable[str]) -> None:
        """One page as of its strokes file `ink` ("" for none), in one transaction: the items
        `added` (dicts of the columns in _STROKE_COLUMNS), those seen gone `removed`, and those
        `back` (an undone erase, cleared). An added item already known keeps its first `at`: the
        first sighting wins."""
        def op(execute) -> None:
            for r in added:
                columns = ", ".join(("rm_uuid", "page_id", "ink", "origin", "at", *self._STROKE_COLUMNS))
                marks = ", ".join("?" for _ in range(len(self._STROKE_COLUMNS) + 5))
                execute(f"INSERT INTO strokes ({columns}) VALUES ({marks}) "
                        "ON CONFLICT (rm_uuid, page_id, item_id) DO NOTHING",
                        (rm_uuid, page_id, ink, origin, at, *[r[c] for c in self._STROKE_COLUMNS]))
            for item_id in removed:
                execute("UPDATE strokes SET removed_at = ? WHERE rm_uuid = ? AND page_id = ? AND item_id = ? "
                        "AND removed_at IS NULL", (at, rm_uuid, page_id, item_id))
            for item_id in back:
                execute("UPDATE strokes SET removed_at = NULL WHERE rm_uuid = ? AND page_id = ? AND item_id = ?",
                        (rm_uuid, page_id, item_id))
            execute("INSERT INTO stroke_pages (rm_uuid, page_id, ink, recorded_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (rm_uuid, page_id) DO UPDATE SET ink = excluded.ink, "
                    "recorded_at = excluded.recorded_at", (rm_uuid, page_id, ink, at))

        self._transaction(op)

    def stroke_states(self, rm_uuid: str, page_id: str) -> dict[str, float | None]:
        """Stroke ID -> when it was seen gone (None: still there), for one page."""
        return {r["item_id"]: r["removed_at"] for r in self._fetch(
            "SELECT item_id, removed_at FROM strokes WHERE rm_uuid = ? AND page_id = ?", (rm_uuid, page_id))}

    def stroke_pages(self, rm_uuid: str | None = None) -> dict[tuple[str, str], dict[str, Any]]:
        """(rm_uuid, page ID) -> {ink, recorded_at}: what was last recorded of each page."""
        sql, params = "SELECT * FROM stroke_pages", ()
        if rm_uuid is not None:
            sql, params = sql + " WHERE rm_uuid = ?", (rm_uuid,)
        return {(r["rm_uuid"], r["page_id"]): r for r in self._fetch(sql, params)}

    def stroke_import_start(self, at: float) -> float:
        """When the import of the ink already on the tablet started: `at`, unless it started before."""
        self._execute("INSERT INTO stroke_import (id, started_at) VALUES (1, ?) ON CONFLICT (id) DO NOTHING", (at,))
        return self._fetch("SELECT started_at FROM stroke_import WHERE id = 1")[0]["started_at"]

    def strokes_gone(self, rm_uuid: str, at: float) -> int:
        """Mark the strokes of a document deleted for good as gone."""
        return self._execute("UPDATE strokes SET removed_at = ? WHERE rm_uuid = ? AND removed_at IS NULL",
                             (at, rm_uuid))

    def strokes_get(self, rm_uuid: str, page_id: str | None = None, since: float | None = None, *,
                    removed: bool = False, limit: int = 2000) -> list[dict[str, Any]]:
        """A document's stored pen items, by first-seen time then write order (counter, author).
        `since` leaves out those first seen before that time; with `removed`, the ones seen gone come
        too. `points` comes back as bytes, `hidden` as a bool."""
        where, params = ["rm_uuid = ?"], [rm_uuid]
        if page_id is not None:
            where.append("page_id = ?")
            params.append(page_id)
        if since is not None:
            where.append("at >= ?")
            params.append(since)
        if not removed:
            where.append("removed_at IS NULL")
        rows = self._fetch(f"SELECT * FROM strokes WHERE {' AND '.join(where)} "
                           "ORDER BY at, counter, author LIMIT ?", [*params, limit])
        return [{**r, "points": bytes(r["points"]), "hidden": bool(r["hidden"])} for r in rows]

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

    def transcript_inks(self, kinds: Sequence[str]) -> dict[tuple[str, str, str], tuple[str, float]]:
        """(rm_uuid, page_id, kind) -> (ink, updated_at) of the newest transcript row of each of these
        kinds: the ink each page's kinds were last read at."""
        if not kinds:
            return {}
        marks = ", ".join("?" for _ in kinds)
        newest: dict[tuple[str, str, str], tuple[str, float]] = {}
        for r in self._fetch(f"SELECT rm_uuid, page_id, kind, ink, updated_at FROM transcripts "
                             f"WHERE kind IN ({marks})", kinds):
            key = (r["rm_uuid"], r["page_id"], r["kind"])
            if key not in newest or r["updated_at"] > newest[key][1]:
                newest[key] = (r["ink"], r["updated_at"])
        return newest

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
