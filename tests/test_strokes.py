import pytest
from rmscene import scene_items as si

from inkbridge.document.scene import stroke_records, unpack_points
from inkbridge.errors import BadRequest
from inkbridge.tablet import changes as changes_module
from inkbridge.tablet import strokes as strokes_module
from inkbridge.tablet import timing
from inkbridge.tablet.strokes import retime
from rmfixtures import line, notebook, page_text, rm_page, text_char

LINES = [line([(0, 10 * i), (10, 10 * i + 5)]) for i in range(4)]


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = 2_000_000.0

    for module in (changes_module, strokes_module):
        monkeypatch.setattr(module, "now", lambda: Clock.t)
    return Clock


async def write(tablet, u, page_id, lines, modified_s):
    """The tablet writes a page and notes when (its own clock) in .content."""
    content = await tablet.content(u)
    for p in content["cPages"]["pages"]:
        if p["id"] == page_id:
            p["modifed"] = str(int(modified_s * 1000))
    await tablet.edit(u, {f"/{page_id}.rm": rm_page(lines)}, content=content)


async def import_all(bridge):
    while await bridge.strokes.step():
        pass


def test_stroke_records():
    hidden = line([(5, 5), (6, 6)])
    anchored = line([(1, 2), (3, 4)])
    eraser = line([(0, 0), (1, 1)], tool=si.Pen.ERASER)
    text = page_text([(si.ParagraphStyle.PLAIN, "hello")])
    data = rm_page([LINES[0], eraser, LINES[1]], text=text, hidden=[hidden],
                   anchored=[(text_char(2), 100.0, [anchored])])
    found = stroke_records(data)
    assert [r.id for r in found[:2]] == ["1:100", "1:102"]  # in order, the eraser left out
    assert len(found) == 4 and sum(r.hidden for r in found) == 1
    [a] = [r for r in found if r.anchor]
    assert a.anchor == "1:18" and a.bbox == (101, 2, 103, 4)  # moved by its group's origin
    first = unpack_points(found[0].points)
    assert first[0][:2] == (0, 0) and first[1][:2] == (10, 5) and found[0].n_points == 2


def test_uniform_spreads_a_batch_over_its_window():
    records = stroke_records(rm_page(LINES))
    est = timing.strategy("uniform").estimate(timing.Batch(100.0, 140.0, records))
    assert est == [(100, 110), (110, 120), (120, 130), (130, 140)]
    assert timing.Uniform().estimate(timing.Batch(5.0, 5.0, records[:2])) == [(5, 5), (5, 5)]
    with pytest.raises(BadRequest):
        timing.strategy("psychic")


async def test_import_then_sync_windows(bridge, tablet, clock):
    nb = notebook([rm_page(LINES[:2]), None])
    u = await tablet.upload(nb, "Notes")
    page, other = [p["id"] for p in (await tablet.content(u))["cPages"]["pages"]]
    await bridge.feed.observe()  # the feed starts; the import follows it
    clock.t = 2_000_100.0
    await import_all(bridge)
    rows = bridge.store.strokes(u)
    assert [(r["stroke_id"], r["origin"], r["t_start"], r["t_end"]) for r in rows] == [
        ("1:100", "import", 2_000_100.0, 2_000_100.0), ("1:101", "import", 2_000_100.0, 2_000_100.0)]
    assert not await bridge.strokes.step()

    # Two strokes more, the last change at 2_000_300 by the tablet; the sync is seen at 2_000_400.
    await write(tablet, u, page, LINES[:2], 2_000_200.0)  # only touches the page: no new strokes
    clock.t = 2_000_250.0
    await bridge.feed.observe()
    await write(tablet, u, page, LINES, 2_000_300.0)
    clock.t = 2_000_400.0
    await bridge.feed.observe()
    new = [r for r in bridge.store.strokes(u) if r["origin"] == "sync"]
    assert [(r["stroke_id"], r["window_start"], r["window_end"], r["t_start"], r["t_end"], r["timing"]) for r in new] == [
        ("1:102", 2_000_200.0, 2_000_300.0, 2_000_200.0, 2_000_250.0, "uniform"),
        ("1:103", 2_000_200.0, 2_000_300.0, 2_000_250.0, 2_000_300.0, "uniform")]
    assert new[0]["seen_at"] == 2_000_400.0

    # A new page starts after the latest change of the others.
    await write(tablet, u, other, LINES[:1], 2_000_500.0)
    clock.t = 2_000_600.0
    await bridge.feed.observe()
    [r] = bridge.store.strokes(u, other)
    assert (r["window_start"], r["window_end"]) == (2_000_300.0, 2_000_500.0)

    # Erased, then undone: the stroke stays, marked gone meanwhile.
    await write(tablet, u, page, LINES[:3], 2_000_700.0)
    clock.t = 2_000_800.0
    await bridge.feed.observe()
    assert [r["stroke_id"] for r in bridge.store.strokes(u, page)] == ["1:100", "1:101", "1:102"]
    gone = [r for r in bridge.store.strokes(u, page, removed=True) if r["removed_at"]]
    assert [(r["stroke_id"], r["removed_at"]) for r in gone] == [("1:103", 2_000_800.0)]
    await write(tablet, u, page, LINES, 2_000_900.0)
    clock.t = 2_001_000.0
    await bridge.feed.observe()
    assert len(bridge.store.strokes(u, page)) == 4


async def test_a_page_that_changes_before_the_import_gets_there(bridge, tablet, clock):
    u = await tablet.upload(notebook([rm_page(LINES[:2])]), "Notes")
    page = (await tablet.content(u))["cPages"]["pages"][0]["id"]
    await bridge.feed.observe()
    await write(tablet, u, page, LINES[:3], 2_000_050.0)
    clock.t = 2_000_100.0
    await bridge.feed.observe()  # the earlier ink is imported first, then the new stroke is a batch
    rows = bridge.store.strokes(u)
    assert [(r["stroke_id"], r["origin"]) for r in rows] == [("1:100", "import"), ("1:101", "import"), ("1:102", "sync")]
    assert rows[0]["t_start"] == 2_000_100.0
    await import_all(bridge)
    assert len(bridge.store.strokes(u)) == 3


async def test_retime_and_removed_documents(bridge, tablet, clock):
    u = await tablet.upload(notebook([rm_page(LINES[:1])]), "Notes")
    page = (await tablet.content(u))["cPages"]["pages"][0]["id"]
    await bridge.feed.observe()
    await import_all(bridge)
    await write(tablet, u, page, LINES, 2_000_090.0)
    clock.t = 2_000_100.0
    await bridge.feed.observe()
    bridge.store.stroke_times_set(u, page, [(r["stroke_id"], 0.0, 0.0) for r in bridge.store.strokes(u)], "x")
    assert retime(bridge.store, "uniform") == 4
    rows = bridge.store.strokes(u)
    assert all(r["timing"] == "uniform" for r in rows) and rows[1]["t_start"] > 0

    bridge.strokes.gone(u, 2_000_200.0)  # deleted for good: kept, marked gone
    assert bridge.store.strokes(u) == [] and len(bridge.store.strokes(u, removed=True)) == 4
