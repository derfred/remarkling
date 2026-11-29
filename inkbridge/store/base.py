"""Persistence: every query, written once for both backends."""

from __future__ import annotations

import json
import secrets
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

BASE32 = "abcdefghijklmnopqrstuvwxyz234567"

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
