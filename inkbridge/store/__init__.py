"""What the bridge remembers: pushed documents (doc ID -> reMarkable UUID, source), the change feed
and the library state it is computed against, ink versions, the strokes the feed has seen with their
first-seen time, agents' transcripts and notes on documents, the text index, upload grants, and a
key-value cache the cloud client uses for immutable data (see `Store.cache_get_many`).

`Store` (base.py) has every query. Two backends run the same SQL:
`SQLiteStore` (a file under DATA_DIR; the default, and what tests use) and `PostgresStore`
(selected by a postgres:// DATABASE_URL). `open_store()` picks one from the settings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Doc, Store, now
from .postgres import PostgresStore
from .sqlite import SQLiteStore, sqlite_path

if TYPE_CHECKING:
    from ..config import Settings

__all__ = ["Doc", "PostgresStore", "SQLiteStore", "Store", "now", "open_store", "sqlite_path"]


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
