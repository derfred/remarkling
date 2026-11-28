"""Both Store backends against the same expectations. Postgres runs when TEST_DATABASE_URL is set
(it drops and recreates the `docs`, `cache`, `uploads` and `schema_version` tables there, so point it at a throwaway database)."""

import os

import pytest

from inkbridge.config import Settings
from inkbridge.core.store import MIGRATIONS, Doc, PostgresStore, SQLiteStore, migrate, open_store, sqlite_path

PG_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(params=["sqlite", "postgres"])
def store(request):
    if request.param == "sqlite":
        s = SQLiteStore(":memory:")
    else:
        if not PG_URL:
            pytest.skip("TEST_DATABASE_URL not set")
        import psycopg

        with psycopg.connect(PG_URL, autocommit=True) as conn:
            conn.execute("DROP TABLE IF EXISTS docs, cache, uploads, schema_version")
        s = PostgresStore(PG_URL)
    yield s
    s.close()


def test_round_trip_and_upsert(store):
    doc = Doc("rm-aaaaaa", "rm-aaaaaa", "Title", "html", pushed_at=1_700_000_000.123456, feedback={"a": [1]})
    store.upsert(doc)
    assert store.get("rm-aaaaaa") == doc  # float timestamps keep full precision

    doc.status, doc.rm_uuid, doc.pulled_at = "pulled", "uuid-1", 1_700_000_100.5
    store.upsert(doc)
    assert store.get("rm-aaaaaa").status == "pulled"
    assert store.by_rm_uuid("uuid-1").doc_id == "rm-aaaaaa"
    assert store.get("missing") is None


def test_queries(store):
    store.upsert(Doc("rm-bbbbbb.2", "rm-bbbbbb", "B2", "html", pushed_at=10, dir="/d/2"))
    store.upsert(Doc("rm-bbbbbb.1", "rm-bbbbbb", "B1", "html", pushed_at=10, pulled_at=50, dir="/d/1"))
    store.upsert(Doc("rm-cccccc", "rm-cccccc", "C", "pdf", pushed_at=10, pulled_at=60))

    assert [d.doc_id for d in store.parts("rm-bbbbbb")] == ["rm-bbbbbb.1", "rm-bbbbbb.2"]
    assert [d.doc_id for d in store.returned()] == ["rm-cccccc", "rm-bbbbbb.1"]
    assert [d.doc_id for d in store.returned(since=55)] == ["rm-cccccc"]
    assert [d.doc_id for d in store.returned(limit=1)] == ["rm-cccccc"]
    assert {d.doc_id for d in store.older_than(20)} == {"rm-bbbbbb.2"}
    assert store.mint_id() not in {"rm-bbbbbb", "rm-cccccc"}


def test_failed_and_interpret_queries(store):
    store.upsert(Doc("rm-dddddd", "rm-dddddd", "D", "pdf", pulled_at=50, dir="/d", interpret_status="done"))
    store.upsert(Doc("rm-eeeeee", "rm-eeeeee", "E", "pdf", status="failed", failed_at=70, error="boom", attempts=2))
    store.upsert(Doc("rm-ffffff", "rm-ffffff", "F", "pdf", pulled_at=60, dir="/f", interpret_status="pending"))
    store.upsert(Doc("rm-gggggg", "rm-gggggg", "G", "pdf", pulled_at=40, interpret_status="pending"))  # pruned

    assert [d.doc_id for d in store.returned()] == ["rm-eeeeee", "rm-ffffff", "rm-dddddd", "rm-gggggg"]
    assert store.get("rm-eeeeee").attempts == 2
    assert [d.doc_id for d in store.interpret_due()] == ["rm-ffffff"]
    store.delete("rm-ffffff")
    assert store.get("rm-ffffff") is None


def test_sqlite_adds_columns_to_an_old_table(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE docs (doc_id TEXT PRIMARY KEY, base_id TEXT NOT NULL, title TEXT NOT NULL, "
                     "source_kind TEXT NOT NULL, source_ref TEXT, rm_uuid TEXT, rm_hash TEXT, status TEXT NOT NULL, "
                     "trilium_note_id TEXT, trilium_url TEXT, pushed_at REAL, pulled_at REAL, feedback TEXT, dir TEXT)")
        conn.execute("INSERT INTO docs (doc_id, base_id, title, source_kind, status) "
                     "VALUES ('rm-old000', 'rm-old000', 'Old', 'pdf', 'pulled')")
    store = SQLiteStore(path)
    old = store.get("rm-old000")
    assert old.attempts == 0 and old.interpret_status is None
    old.error = "x"
    store.upsert(old)
    store.close()
    assert SQLiteStore(path).get("rm-old000").error == "x"  # reopening does not migrate twice


def test_schema_version_is_recorded(store):
    assert store._fetch("SELECT version FROM schema_version") == [{"version": len(MIGRATIONS)}]


def test_migrations_apply_once_in_order():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    steps = ["CREATE TABLE t (a {float})", "ALTER TABLE t ADD COLUMN b TEXT; INSERT INTO t (a, b) VALUES (1.5, 'x')"]
    assert migrate(conn.execute, "REAL", steps[:1]) == 1
    assert migrate(conn.execute, "REAL", steps) == 2
    assert migrate(conn.execute, "REAL", steps) == 2  # nothing left to run
    assert [tuple(r) for r in conn.execute("SELECT a, b FROM t")] == [(1.5, "x")]
    assert conn.execute("SELECT version FROM schema_version").fetchall()[0][0] == 2


def test_failed_sqlite_migration_rolls_back(tmp_path, monkeypatch):
    from inkbridge.core import store as store_mod

    path = tmp_path / "x.sqlite3"
    SQLiteStore(path).close()
    monkeypatch.setattr(store_mod, "MIGRATIONS", MIGRATIONS + ["CREATE TABLE extra (a TEXT); SELECT nope FROM missing"])
    with pytest.raises(Exception, match="missing"):
        SQLiteStore(path)
    monkeypatch.setattr(store_mod, "MIGRATIONS", MIGRATIONS)
    s = SQLiteStore(path)
    assert s._fetch("SELECT version FROM schema_version") == [{"version": len(MIGRATIONS)}]
    assert not s._fetch("SELECT name FROM sqlite_master WHERE name = 'extra'")
    s.close()


def test_database_newer_than_code_is_refused(tmp_path):
    path = tmp_path / "x.sqlite3"
    s = SQLiteStore(path)
    s._execute("UPDATE schema_version SET version = ?", (len(MIGRATIONS) + 1,))
    s.close()
    with pytest.raises(RuntimeError, match="newer than this release"):
        SQLiteStore(path)


def test_cache(store):
    assert store.cache_get_many(["x:1"]) == {}
    store.cache_put_many({"x:1": {"a": 1}, "x:2": [2], "y:1": "other"})
    store.cache_put_many({"x:1": {"a": "ignored"}})  # immutable values: first write wins
    assert store.cache_get_many(["x:1", "x:2", "x:3", "x:1"]) == {"x:1": {"a": 1}, "x:2": [2]}

    many = {f"x:{i}": i for i in range(1200)}  # more than one IN (...) chunk
    store.cache_put_many(many)
    assert len(store.cache_get_many(list(many))) == 1200

    assert store.cache_retain("x:", {"x:5"}) == 1199
    assert store.cache_get_many(["x:5", "x:6", "y:1"]) == {"x:5": 5, "y:1": "other"}


def test_schema_creation_is_idempotent(store):
    if isinstance(store, SQLiteStore):
        pytest.skip("in-memory SQLite has nothing to reopen")
    store.upsert(Doc("rm-dddddd", "rm-dddddd", "D", "html"))
    again = PostgresStore(PG_URL)
    assert again.get("rm-dddddd").title == "D"
    again.close()


def test_open_store_selects_backend(tmp_path):
    s = open_store(Settings(data_dir=tmp_path, database_url=""))
    assert isinstance(s, SQLiteStore) and s.path == tmp_path / "inkbridge.sqlite3"
    s.close()
    with pytest.raises(ValueError, match="mysql:") as err:
        open_store(Settings(data_dir=tmp_path, database_url="mysql://u:secret@h/db"))
    assert "secret" not in str(err.value)

    s = open_store(Settings(data_dir=tmp_path, database_url=f"sqlite:///{tmp_path}/sub/x.db"))
    assert isinstance(s, SQLiteStore) and s.path == tmp_path / "sub" / "x.db"
    s.close()


@pytest.mark.parametrize("url, path", [
    ("sqlite:///data/x.db", "data/x.db"),
    ("sqlite:////data/x.db", "/data/x.db"),
    ("sqlite://", ":memory:"),
    ("sqlite:///:memory:", ":memory:"),
])
def test_sqlite_path(url, path):
    assert sqlite_path(url) == path


@pytest.mark.parametrize("url", ["sqlite:/x.db", "sqlite://x.db", "sqlite:///", "sqlite:///x.db?mode=ro"])
def test_sqlite_path_rejects(url):
    with pytest.raises(ValueError):
        open_store(Settings(database_url=url))


def test_update_and_tracked(store):
    store.upsert(Doc("rm-aaaaaa", "rm-aaaaaa", "A", "pdf", rm_uuid="u-a", pushed_at=1.0))
    store.upsert(Doc("rm-bbbbbb", "rm-bbbbbb", "B", "pdf", rm_uuid="u-b", pushed_at=2.0))
    store.upsert(Doc("rm-cccccc", "rm-cccccc", "C", "pdf", pushed_at=3.0))  # never uploaded
    store.update("rm-aaaaaa", ink_seen={"p1": "h1"}, ink_changed_at=5.0, location="/Inbox")
    a = store.get("rm-aaaaaa")
    assert a.ink_seen == {"p1": "h1"} and a.ink_pulled is None and a.location == "/Inbox" and a.title == "A"
    assert [d.doc_id for d in store.recent()] == ["rm-aaaaaa", "rm-bbbbbb"]
    store.update("rm-bbbbbb", removed_at=6.0)
    assert [d.doc_id for d in store.tracked()] == ["rm-aaaaaa"]
    with pytest.raises(ValueError):
        store.update("rm-aaaaaa", nope=1)


def test_upload_grants(store):
    store.upload_create("h1", "Spec", "pdf", None, 1.0, 100.0)
    assert store.upload_claim("h1", 50.0, 0.0) is True
    assert store.upload_claim("h1", 51.0, 0.0) is False  # claimed
    assert store.upload_claim("h1", 51.0, 50.5) is True  # the claim at 50 went stale
    store.upload_release("h1")
    assert store.upload_claim("h1", 101.0, 0.0) is False  # expired
    assert store.upload_claim("h1", 52.0, 0.0) is True
    store.upload_done("h1", "rm-aaaaaa", {"doc_id": "rm-aaaaaa"})
    store.upload_release("h1")  # pushed something: stays claimed
    row = store.upload_get("h1")
    assert row["doc_id"] == "rm-aaaaaa" and row["claimed_at"] == 52.0 and row["result"] == '{"doc_id": "rm-aaaaaa"}'
    assert store.upload_claim("h1", 60.0, 59.0) is False  # done: never claimed again
    assert store.upload_claim("nope", 1.0, 0.0) is False and store.upload_get("nope") is None
    assert store.upload_prune(100.0) == 0 and store.upload_prune(101.0) == 1
