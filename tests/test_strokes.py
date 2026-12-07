"""The stored strokes: the binary records, and the importer of ink that was on the tablet before."""

import pytest
from rmscene import scene_items as si

from inkbridge.document.scene import ink_records, unpack_points, unpack_rects
from inkbridge.tablet import changes as changes_module
from inkbridge.tablet import strokes as strokes_module
from rmfixtures import line, notebook, page_text, rm_page, text_char


def test_ink_records_binary_round_trip():
    hidden = line([(5, 5), (6, 6)])
    anchored = line([(1, 2), (3, 4)])
    eraser = line([(0, 0), (1, 1)], tool=si.Pen.ERASER)
    text = page_text([(si.ParagraphStyle.PLAIN, "hello")])
    data = rm_page([line([(0, 0), (10, 5)]), eraser, line([(0, 10), (10, 15)])],
                   highlights=[("hey", (1, 2, 30, 4))], text=text, hidden=[hidden],
                   anchored=[(text_char(2), 100.0, [anchored])])
    found = ink_records(data)
    # in write order (counter, author), the eraser left out; the hidden and anchored lines included
    assert [r.id for r in found] == ["1:100", "1:102", "1:500", "2:1003", "2:1004"]
    assert [r.kind for r in found] == ["stroke", "stroke", "highlight", "stroke", "stroke"]
    assert sum(r.hidden for r in found) == 1 and [r for r in found if r.hidden][0].id == "2:1003"
    [a] = [r for r in found if r.anchor]
    assert a.anchor == "1:18" and a.bbox == (101, 2, 103, 4)  # moved by its group's origin
    assert unpack_points(found[0].payload) == [(0, 0, 0, 0, 8, 100), (10, 5, 0, 0, 8, 100)]
    assert found[0].n_points == 2 and found[0].bbox == (0, 0, 10, 5)
    assert found[2].text == "hey" and unpack_rects(found[2].payload) == [(1, 2, 30, 4)]
    assert found[2].n_points == 1 and found[2].tool == 0


def strokes(n):
    return rm_page([line([(0, 10 * i), (10, 10 * i)]) for i in range(n)])


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = 3_000_000.0

    for module in (changes_module, strokes_module):
        monkeypatch.setattr(module, "now", lambda: Clock.t)
    return Clock


async def import_all(bridge):
    while await bridge.strokes.step():
        pass


async def test_the_importer_records_ink_that_was_already_there(bridge, tablet, clock):
    u = await tablet.upload(notebook([strokes(2), strokes(1)]), "Notes")
    await bridge.feed.observe()  # the feed has started; nothing recorded yet
    assert bridge.store.stroke_pages() == {}
    node = await bridge.library.get(u)
    assert [(d, sorted(p)) for d, p in bridge.strokes.pending()] == [(u, sorted(node.ink))]

    clock.t += 100
    assert await bridge.strokes.step() is True
    rows = bridge.store.strokes_get(u)
    assert [r["item_id"] for r in rows] == ["1:100", "1:100", "1:101"]  # by write order; page 2's counter starts over
    assert all(r["origin"] == "import" for r in rows)
    started = bridge.store.stroke_import_start(0)  # already started: the first start wins
    assert started == clock.t and all(r["at"] == started for r in rows)
    assert set(bridge.store.stroke_pages()) == {(u, p) for p in node.ink}
    assert await bridge.strokes.step() is False  # nothing left to import


async def test_nothing_is_imported_before_the_feed_has_started(bridge, tablet):
    await tablet.upload(notebook([strokes(1)]), "Notes")
    assert bridge.strokes.pending() == []  # no feed state yet
    assert await bridge.strokes.step() is False


async def test_a_changed_page_imports_its_earlier_ink_first(bridge, tablet, clock):
    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    clock.t += 10
    await tablet.ink(u, strokes(3))
    await bridge.feed.observe()
    rows = bridge.store.strokes_get(u)
    # 1:100 was imported (the page had never been recorded), 1:101 and 1:102 came with the sync
    assert [(r["item_id"], r["origin"]) for r in rows] == [("1:100", "import"), ("1:101", "sync"), ("1:102", "sync")]
    assert rows[0]["at"] == bridge.store.stroke_import_start(0) == clock.t


async def test_the_feed_and_the_importer_do_not_record_a_page_twice(bridge, tablet, clock):
    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    clock.t += 10
    await tablet.ink(u, strokes(2))  # the feed records the page, importing its earlier ink first
    await bridge.feed.observe()
    await import_all(bridge)  # the importer finds nothing left
    rows = bridge.store.strokes_get(u)
    assert [r["item_id"] for r in rows] == ["1:100", "1:101"]
    assert [r["origin"] for r in rows] == ["import", "sync"]


async def test_a_deleted_document_keeps_its_strokes_marked_gone(bridge, tablet, clock):
    u = await tablet.upload(notebook([strokes(2)]), "Notes")
    await bridge.feed.observe()
    await import_all(bridge)
    clock.t += 50

    async def drop(root):
        root.entries = [e for e in root.entries if e.id != u]

    await tablet.t._commit(drop)  # deleted for good, not trashed
    await bridge.feed.observe()
    assert bridge.store.strokes_get(u) == []  # gone ones are left out by default
    rows = bridge.store.strokes_get(u, removed=True)
    assert [r["item_id"] for r in rows] == ["1:100", "1:101"]
    assert all(r["removed_at"] == clock.t for r in rows)
