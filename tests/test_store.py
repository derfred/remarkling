"""Both Store backends against the same expectations. Postgres runs when TEST_DATABASE_URL is set
(see conftest.empty_postgres)."""

import os
import threading

import pytest

from conftest import empty_postgres
from inkbridge.config import Settings
from inkbridge.document.scene import pack_points, pack_rects, unpack_points, unpack_rects
from inkbridge.store import Doc, PostgresStore, SQLiteStore, open_store, schema, sqlite_path
from inkbridge.store.schema import MIGRATIONS

PG_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(params=["sqlite", "postgres"])
def reopen(request, tmp_path):
    """Opens the test's database, as a process starting on it would; every call another store."""
    if request.param == "postgres" and not PG_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    url = empty_postgres(PG_URL) if request.param == "postgres" else None
    opened = []

    def open_():
        opened.append(PostgresStore(url) if url else SQLiteStore(tmp_path / "test.sqlite3"))
        return opened[-1]

    yield open_
    for s in opened:
        s.close()


@pytest.fixture
def store(reopen):
    return reopen()


def test_round_trip_and_upsert(store):
    doc = Doc("rm-aaaaaa", "rm-aaaaaa", "Title", "html", pushed_at=1_700_000_000.123456)
    store.upsert(doc)
    assert store.get("rm-aaaaaa") == doc  # float timestamps keep full precision

    doc.status, doc.rm_uuid = "pushed", "uuid-1"
    store.upsert(doc)
    assert store.doc_ids() == {"uuid-1": "rm-aaaaaa"}
    assert store.get("missing") is None
    store.update("rm-aaaaaa", title="New")
    assert store.get("rm-aaaaaa").title == "New" and store.get("rm-aaaaaa").rm_uuid == "uuid-1"
    with pytest.raises(ValueError):
        store.update("rm-aaaaaa", nope=1)


def test_parts(store):
    store.upsert(Doc("rm-bbbbbb.2", "rm-bbbbbb", "B2", "html"))
    store.upsert(Doc("rm-bbbbbb.1", "rm-bbbbbb", "B1", "html"))
    assert [d.doc_id for d in store.parts("rm-bbbbbb")] == ["rm-bbbbbb.1", "rm-bbbbbb.2"]
    store.delete("rm-bbbbbb.1")
    assert store.get("rm-bbbbbb.1") is None
    assert store.mint_id() != "rm-bbbbbb"


def event(uuid="u", kind="ink", own=False, **data):
    return {"rm_uuid": uuid, "kind": kind, "own": own, "data": data}


def test_feed_advances_once_per_root(store):
    assert store.feed_root() is None and store.feed_seq() == 0 and store.events_floor() == 0
    assert store.feed_advance(None, "r1", {"u": {"a": 1}}, (), (), 1.0)
    assert not store.feed_advance(None, "r1", {}, (), (), 1.0)  # a second starter
    assert store.feed_advance("r1", "r2", {"u": {"a": 2}, "v": {}}, (), [event(x=1), event("v", "created", True)], 2.0)
    assert not store.feed_advance("r1", "r2b", {"u": {"a": 9}}, (), [event()], 2.0)  # a second observer
    assert store.feed_states() == {"u": {"a": 2}, "v": {}} and store.feed_root() == "r2"
    assert [(e["seq"], e["rm_uuid"], e["own"], e["data"]) for e in store.events_after(0)] == [
        (1, "u", False, {"x": 1}), (2, "v", True, {})]
    assert store.feed_advance("r2", "r3", {}, ["v"], [event("v", "removed"), event()], 3.0)
    assert [e["seq"] for e in store.events_after(1)] == [2, 3, 4] and store.feed_seq() == 4
    assert [e["seq"] for e in store.events_before("u", "ink", 4)] == [4, 1]
    assert set(store.feed_states()) == {"u"}

    assert store.prune(2.5) == 2 and store.events_floor() == 2
    store.prune(9.0)
    assert store.events_after(0) == [] and store.feed_seq() == 4 and store.events_floor() == 4
    assert store.feed_advance("r3", "r4", {}, (), [event()], 10.0)
    assert [e["seq"] for e in store.events_after(4)] == [5]  # cursors never go back


def test_a_failed_feed_step_leaves_nothing(store):
    store.feed_advance(None, "r1", {}, (), (), 1.0)
    with pytest.raises(TypeError):
        store.feed_advance("r1", "r2", {"u": {}}, (), [event(), event(bad=object())], 2.0)
    assert store.feed_root() == "r1" and store.feed_states() == {} and store.events_after(0) == []


def test_own_writes_and_ink(store):
    store.own_write("h1")
    store.own_write("h1")
    assert store.own_writes(["h1", "h2"]) == {"h1"} and store.own_writes([]) == set()
    store.ink_version_put("u", "v1", {"p": "h"})
    store.ink_version_put("u", "v1", {"p": "h"})
    assert store.ink_version_get("u", "v1") == {"p": "h"} and store.ink_version_get("w", "v1") is None
    store.page_items_put("h", {"strokes": ["1:2"], "highlights": []})
    store.page_items_put("old", {"strokes": [], "highlights": []})
    assert store.page_items_get("h")["strokes"] == ["1:2"] and store.page_items_get("x") is None
    import time
    later = time.time() + 1
    store.ink_version_put("u", "v1", {"p": "h"})
    store._execute("UPDATE ink_versions SET at = ?", (later + 1,))
    store.prune(later)
    assert store.page_items_get("h") and store.page_items_get("old") is None  # a kept version still names h


def stroke(c, kind="stroke", **over):
    r = {"item_id": f"1:{c}", "author": 1, "counter": c, "kind": kind, "tool": 17, "color": 0,
         "rgba": None, "thickness": 1.0, "anchor": None, "hidden": 0,
         "x0": 0.0, "y0": 0.0, "x1": 10.0, "y1": 5.0, "n_points": 2,
         "points": pack_points([(0, 0, 0, 0, 8, 100), (10, 5, 0, 0, 8, 100)]), "text": None}
    return {**r, **over}


def highlight(c, text="hi", **over):
    return stroke(c, "highlight", tool=0, color=3, n_points=1, points=pack_rects([(1, 2, 30, 4)]),
                  text=text, **over)


def test_strokes(store):
    store.strokes_record("u", "p1", "h1", "sync", 10.0, [stroke(100), highlight(500)], [], [])
    store.strokes_record("u", "p1", "h1", "sync", 99.0, [stroke(100)], [], [])  # first sighting wins
    store.strokes_record("u", "p2", "h2", "import", 20.0, [stroke(100)], [], [])
    got = store.strokes_get("u")
    assert [(r["page_id"], r["item_id"], r["kind"], r["author"], r["counter"], r["origin"], r["ink"], r["at"])
            for r in got] == [("p1", "1:100", "stroke", 1, 100, "sync", "h1", 10.0),
                              ("p1", "1:500", "highlight", 1, 500, "sync", "h1", 10.0),
                              ("p2", "1:100", "stroke", 1, 100, "import", "h2", 20.0)]
    assert unpack_points(got[0]["points"]) == [(0, 0, 0, 0, 8, 100), (10, 5, 0, 0, 8, 100)]
    assert got[0]["removed_at"] is None and got[0]["hidden"] is False
    assert got[1]["text"] == "hi" and unpack_rects(got[1]["points"]) == [(1, 2, 30, 4)]
    assert [r["item_id"] for r in store.strokes_get("u", page_id="p2")] == ["1:100"]
    assert [(r["page_id"], r["item_id"]) for r in store.strokes_get("u", since=15.0)] == [("p2", "1:100")]
    assert len(store.strokes_get("u", since=10.0, limit=2)) == 2
    assert store.strokes_get("v") == []
    assert store.stroke_states("u", "p1") == {"1:100": None, "1:500": None}
    pages = store.stroke_pages("u")
    assert set(pages) == {("u", "p1"), ("u", "p2")} and pages[("u", "p1")]["ink"] == "h1" and \
        pages[("u", "p2")]["ink"] == "h2"

    # erased, then undone: marked gone, then cleared
    store.strokes_record("u", "p1", "h2", "sync", 30.0, [stroke(101)], ["1:100"], [])
    assert store.stroke_states("u", "p1") == {"1:100": 30.0, "1:500": None, "1:101": None}
    assert [r["item_id"] for r in store.strokes_get("u", page_id="p1")] == ["1:500", "1:101"]  # gone ones left out
    [gone] = [r for r in store.strokes_get("u", removed=True, page_id="p1") if r["removed_at"] is not None]
    assert gone["item_id"] == "1:100" and gone["removed_at"] == 30.0
    store.strokes_record("u", "p1", "h3", "sync", 40.0, [], [], ["1:100"])  # the erase was undone
    assert store.stroke_states("u", "p1")["1:100"] is None
    assert store.strokes_get("u", removed=True, page_id="p1")[0]["item_id"] == "1:100"

    assert store.strokes_gone("u", 50.0) == 4  # a deleted document: all marked gone
    assert set(store.stroke_states("u", "p1").values()) == {50.0}
    assert store.stroke_import_start(5.0) == 5.0 and store.stroke_import_start(9.0) == 5.0
    store.prune(1000.0)  # strokes are the record, not pruned
    assert len(store.strokes_get("u", removed=True)) == 4


def test_transcripts_and_info(store):
    store.transcript_put("u", "p1", "text", "h1", "caf\x00é \ud800", {"n": [1]}, "claude")
    store.transcript_put("u", "p1", "text", "h1", "second", None, None)
    store.transcript_put("u", "p2", "todo", "h2", "x")
    assert [t["text"] for t in store.transcripts("u", "p1")] == ["second"]
    assert len(store.transcripts("u")) == 2 and len(store.transcripts("u", kind="todo")) == 1
    assert store.transcript_delete("u", "p2", "todo") == 1

    assert store.info_get("u") == {"context": None, "replaces": None, "areas": None}
    store.info_set("u", context={"a": 1})
    store.info_set("u", replaces="v", areas=[{"name": "F1"}])
    assert store.info_get("u") == {"context": {"a": 1}, "replaces": "v", "areas": [{"name": "F1"}]}
    assert store.infos()["u"]["replaces"] == "v"


def test_transcript_inks(store, monkeypatch):
    ticks = iter(range(1, 100))
    monkeypatch.setattr("inkbridge.store.base.now", lambda: next(ticks))
    store.transcript_put("u", "p1", "text", "h1", "one", author="a")
    store.transcript_put("u", "p1", "text", "h2", "two", author="a")
    store.transcript_put("u", "p1", "todo", "h1", "x")
    store.transcript_put("u", "p2", "text", "h3", "y")
    inks = store.transcript_inks(("text", "todo"))
    # the newest row per (doc, page, kind): h2 was written after h1
    assert {k: v[0] for k, v in inks.items()} == {("u", "p1", "text"): "h2", ("u", "p1", "todo"): "h1",
                                                   ("u", "p2", "text"): "h3"}
    assert all(v[1] > 0 for v in inks.values())
    assert store.transcript_inks(()) == {}
    assert store.transcript_inks(("nope",)) == {}


def test_text_index(store):
    store.text_put("u", "print", "h1", [("print", "0", "The Blast radius\x00 is 50% small"), ("print", "1", "  ")])
    store.text_put("u", "marks", "{}", [("typed", "p1", "typed note"), ("highlight", "p1", "a_b")])
    found = lambda terms, kinds=("print", "typed", "highlight"): {(r["kind"], r["page"]) for r in store.text_search(terms, kinds)}  # noqa: E731
    assert found(["blast", "SMALL"]) == {("print", "0")} and found(["blast", "nope"]) == set()
    assert found(["50%"]) == {("print", "0")} and found(["5%small"]) == set()  # no wildcards
    assert found(["a_b"]) == {("highlight", "p1")} and found(["axb"]) == set()
    assert found([], ["highlight"]) == {("highlight", "p1")}
    store.transcript_put("u", "p9", "text", "h", "handwritten blast")
    assert found(["blast"], ["transcript"]) == {("transcript", "p9")}
    store.text_put("u", "marks", "{2}", [("typed", "p2", "new")], pages=["p2"])
    assert found(["typed"]) == {("typed", "p1")} and found(["new"]) == {("typed", "p2")}
    store.text_put("u", "marks", "{3}", [], pages=["p1"])
    assert found(["typed"]) == set() and store.text_sources() == {("u", "print"): "h1", ("u", "marks"): "{3}"}
    assert store.text_rows("u", "print") == {"0": "The Blast radius is 50% small"}
    store.text_delete("u")
    assert found(["blast"]) == set() and store.text_sources() == {}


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
    assert old.title == "Old"
    old.source_ref = "x"
    store.upsert(old)
    store.close()
    assert SQLiteStore(path).get("rm-old000").source_ref == "x"  # reopening does not migrate twice


def test_schema_version_is_recorded(store):
    assert versions(store) == (len(MIGRATIONS), 0)


ALL = list(MIGRATIONS)


def versions(store):
    [row] = store._fetch("SELECT version, compatible FROM schema_version")
    return row["version"], row["compatible"]


def release(monkeypatch, migrations, breaking=()):
    """Stand in for a release that knows these migrations."""
    monkeypatch.setattr(schema, "MIGRATIONS", list(migrations))
    monkeypatch.setattr(schema, "BREAKING", set(breaking))


def test_the_live_schema_is_upgraded_with_its_rows(reopen, monkeypatch):
    """From 5, what main ran before the bridge (no `compatible` then): every row and column stays."""
    release(monkeypatch, ALL[:5])
    old = reopen()
    old._execute("INSERT INTO docs (doc_id, base_id, title, source_kind, status, rm_uuid, feedback) "
                 "VALUES ('rm-old000', 'rm-old000', 'Old', 'pdf', 'pulled', 'u', '{}')")
    release(monkeypatch, ALL)
    s = reopen()
    assert s.get("rm-old000").title == "Old" and versions(s) == (len(ALL), 0)
    doc = s.get("rm-old000")
    doc.title = "New"
    s.upsert(doc)
    again = reopen()  # reopening does not migrate twice
    assert again._fetch("SELECT title, feedback FROM docs") == [{"title": "New", "feedback": "{}"}]


def test_migrations_apply_once_in_order(reopen, monkeypatch):
    one = ALL + ["CREATE TABLE t (a {float})"]
    two = one + ["ALTER TABLE t ADD COLUMN b TEXT; INSERT INTO t (a, b) VALUES (1.5, 'x')"]
    for steps in (one, two, two):
        release(monkeypatch, steps)
        store = reopen()
    assert store._fetch("SELECT a, b FROM t") == [{"a": 1.5, "b": "x"}]
    assert versions(store) == (len(two), 0)


def test_a_failed_migration_rolls_back(reopen, store, monkeypatch):
    release(monkeypatch, ALL + ["CREATE TABLE extra (a TEXT); SELECT nope FROM missing"])
    with pytest.raises(Exception, match="missing"):
        reopen()
    release(monkeypatch, ALL)
    assert versions(reopen()) == (len(ALL), 0)
    release(monkeypatch, ALL + ["CREATE TABLE extra (a TEXT)"])
    assert versions(reopen()) == (len(ALL) + 1, 0)  # nothing of the failed step was left


def test_an_older_release_runs_on_a_schema_that_only_added_things(reopen, store, monkeypatch, caplog):
    store.upsert(Doc("rm-aaaaaa", "rm-aaaaaa", "Kept", "pdf"))
    newer = ALL + ["ALTER TABLE docs ADD COLUMN extra TEXT", "CREATE TABLE more (a TEXT)"]
    release(monkeypatch, newer)
    reopen()

    release(monkeypatch, ALL)  # rolled back
    old = reopen()
    assert "newer release" in caplog.text
    assert old.get("rm-aaaaaa").title == "Kept"
    old.upsert(Doc("rm-bbbbbb", "rm-bbbbbb", "Written", "pdf"))
    assert versions(old) == (len(newer), 0)  # not set back: rolling forward again applies nothing twice
    release(monkeypatch, newer)
    assert reopen().get("rm-bbbbbb").title == "Written"


def test_an_older_release_refuses_a_schema_that_breaks_it(reopen, store, monkeypatch):
    n = len(ALL)
    newer = ALL + ["CREATE TABLE a1 (a TEXT)", "ALTER TABLE docs DROP COLUMN pulled_at", "CREATE TABLE a2 (a TEXT)"]
    release(monkeypatch, newer, {n + 2})
    assert versions(reopen()) == (n + 3, n + 2)
    release(monkeypatch, ALL)
    with pytest.raises(RuntimeError, match=f"needs a release that knows {n + 2}; this one knows {n}"):
        reopen()
    release(monkeypatch, newer[:-1], {n + 2})  # knows the breaking step, not the harmless one after it
    reopen()


def test_processes_starting_together_migrate_once(reopen):
    errors, stores = [], []

    def start():
        try:
            stores.append(reopen())
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len(stores) == 6 and versions(stores[0]) == (len(ALL), 0)


def test_a_dropped_connection_is_reopened(store):
    if isinstance(store, SQLiteStore):
        pytest.skip("SQLite has no connection to lose")
    store.upsert(Doc("rm-aaaaaa", "rm-aaaaaa", "A", "pdf"))
    store._conn.close()
    assert store.get("rm-aaaaaa").title == "A"
    store.ping()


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
