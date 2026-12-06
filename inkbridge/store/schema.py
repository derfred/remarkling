"""The database schema: a baseline, and the migrations applied to it on start."""

from __future__ import annotations

import logging
from typing import Any, Callable, Sequence

log = logging.getLogger(__name__)

# The schema as of v0.2.1, the baseline every database starts from. Do not edit it: change the
# schema by appending to MIGRATIONS. {float} is REAL on SQLite (8 bytes) and DOUBLE PRECISION on
# Postgres (whose REAL is 4 bytes, too coarse for epoch timestamps). Steps may also use {blob}:
# BLOB on SQLite, BYTEA on Postgres.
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
    # 8: the pen items themselves, kept for good, with when they were first seen. A .rm file carries
    # the order of a page's items (the item ID's counter counts up as the tablet writes) but not
    # their time, so each item is stamped with `at`, the observation it was first seen in. Points
    # are stored in the tablet's own 14-byte layout ({blob}); a highlight's rectangles likewise, with
    # their text in `text`. `origin` says how the item was learned: "sync" from the change feed,
    # "import" for ink that was already on the tablet (dated to the import's start, see
    # stroke_import). An erased or undone item stays, with `removed_at`; an undo clears it.
    # stroke_pages tracks what was last recorded of each page, so the importer can find the pages
    # never recorded. None of it is pruned: the cloud's .rm files stay the geometry of record, this
    # adds the ordering and the timing.
    """
    CREATE TABLE IF NOT EXISTS strokes (
      rm_uuid    TEXT NOT NULL,
      page_id    TEXT NOT NULL,
      item_id    TEXT NOT NULL,                                            -- "<author>:<counter>", stable across syncs
      author     INTEGER NOT NULL,
      counter    INTEGER NOT NULL,                                         -- order of writing, by the tablet
      kind       TEXT NOT NULL,                                            -- stroke | highlight
      tool       INTEGER NOT NULL,                                         -- rmscene Pen; 0 for a highlight
      color      INTEGER NOT NULL,                                         -- rmscene PenColor
      rgba       INTEGER,                                                  -- 0xRRGGBBAA, if the page gives one
      thickness  {float} NOT NULL,                                         -- the pen's thickness setting
      anchor     TEXT,                                                     -- text character its group hangs from
      hidden     INTEGER NOT NULL DEFAULT 0,                               -- 1: on a hidden layer
      x0         {float} NOT NULL,                                         -- bounding box, .rm units
      y0         {float} NOT NULL,
      x1         {float} NOT NULL,
      y1         {float} NOT NULL,
      n_points   INTEGER NOT NULL,                                         -- POINT records (rects for a highlight)
      points     {blob} NOT NULL,                                          -- scene.POINT per sample; scene.RECT per rect
      text       TEXT,                                                     -- the highlighted text
      ink        TEXT NOT NULL,                                            -- the .rm hash it was first seen in
      origin     TEXT NOT NULL,                                            -- sync | import
      at         {float} NOT NULL,                                         -- when the bridge first saw it (not pen time)
      removed_at {float},                                                  -- seen gone (erased, undone, document deleted)
      PRIMARY KEY (rm_uuid, page_id, item_id)
    );
    CREATE INDEX IF NOT EXISTS strokes_doc ON strokes(rm_uuid, at, counter, author);
    CREATE TABLE IF NOT EXISTS stroke_pages (
      rm_uuid     TEXT NOT NULL,
      page_id     TEXT NOT NULL,
      ink         TEXT NOT NULL,                                           -- .rm hash last recorded; "": none
      recorded_at {float} NOT NULL,
      PRIMARY KEY (rm_uuid, page_id)
    );
    CREATE TABLE IF NOT EXISTS stroke_import (
      id         INTEGER PRIMARY KEY,                                      -- one row: 1
      started_at {float} NOT NULL                                          -- ink already there is dated to this
    )
    """,
]
# The numbers (1-based) of the steps that releases without them cannot run with.
BREAKING: set[int] = set()


def migrate(execute: Callable[[str], Any], float_type: str, migrations: Sequence[str] | None = None,
            breaking: set[int] | None = None, blob_type: str = "BLOB") -> int:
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
        for stmt in statements(step.format(float=float_type, blob=blob_type)):
            execute(stmt)
        execute(f"UPDATE schema_version SET version = {version}")
        if version in breaking:
            execute(f"UPDATE schema_version SET compatible = {version}")
    return max(current, len(migrations))


def statements(script: str) -> list[str]:
    lines = [line.split("--")[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
