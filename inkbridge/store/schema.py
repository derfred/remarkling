"""The database schema: a baseline, and the migrations applied to it on start."""

from __future__ import annotations

from typing import Any, Callable, Sequence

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
        for stmt in statements(step.format(float=float_type)):
            execute(stmt)
        execute(f"UPDATE schema_version SET version = {version}")
    return len(migrations)


def statements(script: str) -> list[str]:
    lines = [line.split("--")[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
