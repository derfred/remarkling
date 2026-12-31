import asyncio

import pytest

from inkbridge.document.scene import unpack_points, unpack_rects
from inkbridge.tablet import changes as changes_module
from inkbridge.tablet import ink
from inkbridge.tablet import strokes as strokes_module
from inkbridge.errors import BadRequest
from rmfixtures import line, notebook, rm_page, sample_pdf


def strokes(n):
    return rm_page([line([(0, 10 * i), (10, 10 * i)]) for i in range(n)])


@pytest.fixture
def clock(monkeypatch):
    """The feed's and the strokes' clock."""
    class Clock:
        t = 1_000_000.0

    for module in (changes_module, strokes_module):
        monkeypatch.setattr(module, "now", lambda: Clock.t)
    return Clock


def seen(result):
    return [(e["kind"], e["name"]) for e in result["events"]]


async def test_events_per_change(bridge, tablet, caplog):
    u = await tablet.upload(notebook([strokes(2), None]), "Notes")
    assert await bridge.feed.observe() == []  # the first only records the state
    start = (await bridge.changes())["cursor"]
    assert await bridge.feed.observe() == []  # nothing changed

    caplog.set_level("INFO", logger="inkbridge.tablet.changes")
    page = await tablet.ink(u, strokes(3))
    await tablet.edit(u, visibleName="Minutes")
    await bridge.feed.observe()
    found = await bridge.changes(start)
    assert sorted(seen(found)) == [("ink", "Minutes"), ("renamed", "Minutes")]
    event = next(e for e in found["events"] if e["kind"] == "ink")
    assert event["pages"] == [{"id": page, "number": 1, "added": 1, "removed": 0}]
    node = await bridge.library.get(u)
    assert event["to"] == node.ink_version
    # "from" is what to read the new ink with, though that version was never asked for.
    new = await bridge.reader.ink(node, since=event["from"])
    assert [p["added"] for p in new["pages"]] == [1]
    [record] = [r for r in caplog.records if r.msg == "doc synced"]
    assert (record.strokes_added, record.strokes_removed, record.pages_changed) == (1, 0, 1)
    assert record.renamed_from == "Notes" and record.change == "changed"

    cursor = found["cursor"]
    assert (await bridge.changes(cursor))["events"] == []
    await tablet.t.move(u, "Work")
    other = await tablet.upload(notebook([None]), "New")
    await bridge.feed.observe()
    found = await bridge.changes(cursor)
    assert sorted(seen(found)) == [("created", "New"), ("created", "Work"), ("moved", "Minutes")]
    moved = next(e for e in found["events"] if e["kind"] == "moved")
    assert (moved["from"], moved["to"], moved["uuid"]) == ("/", "/Work", u)

    cursor = found["cursor"]
    content = await tablet.content(u)
    content["tags"] = [{"name": "Read", "timestamp": 1}]
    content["cPages"]["pages"].append({"id": "p-new"})
    await tablet.edit(u, content=content)
    await tablet.t.trash(other)
    await bridge.feed.observe()
    found = {e["kind"]: e for e in (await bridge.changes(cursor))["events"]}
    assert set(found) == {"tags", "pages", "trashed"}
    assert found["tags"]["added"] == ["Read"] and found["pages"]["added"] == ["p-new"]


async def test_new_strokes_are_stored_with_the_time_first_seen(bridge, tablet, clock):
    u = await tablet.upload(notebook([strokes(2)]), "Notes")
    await bridge.feed.observe()  # the first only records the state: the ink already there is imported, not "new"
    assert bridge.store.strokes_get(u) == []

    clock.t += 10
    page = await tablet.ink(u, rm_page([line([(0, 10 * i), (10, 10 * i)]) for i in range(3)],
                                       highlights=[("hey", (1, 2, 30, 4))]))
    await bridge.feed.observe()
    node = await bridge.library.get(u)
    rows = bridge.store.strokes_get(u)  # by first-seen time, then write order
    # the ink that was already on the page was imported first, the new strokes recorded as sync
    assert [(r["item_id"], r["kind"], r["origin"]) for r in rows] == [
        ("1:100", "stroke", "import"), ("1:101", "stroke", "import"),
        ("1:102", "stroke", "sync"), ("1:500", "highlight", "sync")]
    assert all(r["at"] == clock.t and r["page_id"] == page for r in rows)  # the import started with this observation
    assert rows[2]["counter"] == 102 and rows[2]["ink"] == node.ink[page]
    assert unpack_points(rows[2]["points"]) == [(0, 20, 0, 0, 8, 100), (10, 20, 0, 0, 8, 100)]
    assert rows[2]["tool"] == 17 and rows[2]["hidden"] is False  # FINELINER_2
    assert rows[3]["kind"] == "highlight" and rows[3]["text"] == "hey"
    assert unpack_rects(rows[3]["points"]) == [(1, 2, 30, 4)]

    clock.t += 5
    await tablet.ink(u, rm_page([line([(0, 0), (10, 0)]), line([(0, 10), (10, 10)])],
                                highlights=[("hey", (1, 2, 30, 4))]))  # 1:102 erased: it stays, marked gone
    await bridge.feed.observe()
    assert [r["item_id"] for r in bridge.store.strokes_get(u)] == ["1:100", "1:101", "1:500"]
    assert bridge.store.stroke_states(u, page) == {"1:100": None, "1:101": None, "1:102": clock.t, "1:500": None}

    clock.t += 5
    await tablet.ink(u, rm_page([line([(0, 10 * i), (10, 10 * i)]) for i in range(4)],
                                highlights=[("hey", (1, 2, 30, 4))]))  # 1:102 back (undo) plus 1:103
    await bridge.feed.observe()
    rows = bridge.store.strokes_get(u)
    assert [r["item_id"] for r in rows] == ["1:100", "1:101", "1:102", "1:500", "1:103"]
    assert [r["at"] for r in rows] == [clock.t - 10] * 4 + [clock.t]  # the first sighting keeps its time
    assert bridge.store.stroke_states(u, page)["1:102"] is None  # the mark was cleared


async def test_a_new_document_records_all_its_strokes(bridge, tablet, clock):
    await tablet.upload(notebook([None]), "A")
    await bridge.feed.observe()
    clock.t += 7
    other = await tablet.upload(notebook([strokes(3)]), "B")  # created with ink already on it
    await bridge.feed.observe()
    rows = bridge.store.strokes_get(other)
    assert [r["item_id"] for r in rows] == ["1:100", "1:101", "1:102"]  # in write order (the counter)
    assert all(r["at"] == clock.t and r["origin"] == "sync" for r in rows)
    assert (await bridge.changes(0))["events"][0]["kind"] == "created"  # and its ink event was recorded too


async def test_opening_is_not_ink_and_only_told_on_request(bridge, tablet):
    u = await tablet.t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    await bridge.feed.observe()
    await tablet.open(u)
    await bridge.feed.observe()
    assert (await bridge.changes(0))["events"] == []  # no "pages" either: they just got their IDs
    assert [(e["kind"], e["page"]) for e in (await bridge.changes(0, kinds=["opened"]))["events"]] == [("opened", 1)]


async def test_own_writes_are_left_out(bridge, tablet):
    await bridge.feed.observe()
    pushed = await bridge.pusher.push("Spec", pdf=sample_pdf())
    await bridge.update(pushed.uuid, folder="/Work")
    await bridge.feed.observe()
    assert (await bridge.changes(0))["events"] == []
    own = (await bridge.changes(0, own=True))["events"]
    assert {e["kind"] for e in own} == {"created"} and all(e["own"] for e in own)
    assert next(e for e in own if e["name"].startswith("Spec"))["doc_id"] == pushed.doc_id
    await tablet.ink(pushed.uuid, strokes(1))
    await bridge.feed.observe()
    [event] = (await bridge.changes(0))["events"]
    assert event["kind"] == "ink" and event["from"] == pushed.ink_version == ink.NO_INK


async def test_a_restart_misses_nothing_and_two_observers_record_once(bridge, tablet, cloud_fake):
    from inkbridge.bridge import InkBridge
    from fakes import transport

    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    await tablet.ink(u, strokes(2))
    other = InkBridge(bridge.settings, bridge.store, transport(cloud_fake, bridge.store))
    results = await asyncio.gather(bridge.feed.observe(), other.feed.observe())
    assert sorted(len([e for e in r if e["kind"] == "ink"]) for r in results) == [0, 1]
    assert [e["kind"] for e in (await bridge.changes(0))["events"]] == ["ink"]


async def test_filters_pass_over_other_events(bridge, tablet):
    a = await tablet.upload(notebook([None]), "A", "Work/Deep")
    b = await tablet.upload(notebook([None]), "B", "Workshop")
    await bridge.feed.observe()
    await tablet.ink(a, strokes(1))
    await tablet.ink(b, strokes(1))
    await bridge.feed.observe()
    assert seen(await bridge.changes(0, folder="/Work")) == [("ink", "A")]
    assert len(seen(await bridge.changes(0, folder="/"))) == 2
    found = await bridge.changes(0, doc=b)
    assert seen(found) == [("ink", "B")] and found["cursor"] == bridge.store.feed_seq()
    none = await bridge.changes(0, kinds=["renamed"])
    assert none == {"events": [], "cursor": bridge.store.feed_seq()}
    one = await bridge.changes(0, limit=1)
    two = await bridge.changes(one["cursor"], limit=1)
    assert len(one["events"]) == len(two["events"]) == 1 and one["events"] != two["events"]
    for bad in ({"kinds": ["nope"]}, {"quiet": -1}):
        with pytest.raises(BadRequest):
            await bridge.changes(0, **bad)
    with pytest.raises(BadRequest, match="future"):
        await bridge.changes(99)


async def test_wait_returns_when_something_happens(bridge, tablet, monkeypatch):
    monkeypatch.setattr(changes_module, "WAIT_STEP_S", 0.01)
    u = await tablet.upload(notebook([None]), "Notes")
    await bridge.feed.observe()
    waiting = asyncio.create_task(bridge.changes(wait=5))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await tablet.ink(u, strokes(1))
    await bridge.feed.observe()
    assert seen(await asyncio.wait_for(waiting, 1)) == [("ink", "Notes")]
    assert (await bridge.changes(wait=0.03))["events"] == []


async def test_quiet_waits_for_finished_writing_and_joins_it(bridge, tablet, clock):
    a = await tablet.upload(notebook([None, None]), "A")
    b = await tablet.upload(notebook([None]), "B")
    await bridge.feed.observe()
    base = (await bridge.library.get(a)).ink_version

    async def write(u, n, page=0, after=30):
        clock.t += after
        await tablet.ink(u, strokes(n), page)
        await bridge.feed.observe()

    await write(a, 1)
    await write(a, 3)
    await write(b, 1)
    await write(a, 2, page=1)
    clock.t += 100  # A was written on 100 s ago, B 130 s ago
    assert len((await bridge.changes(0))["events"]) == 4  # without quiet, each
    first = await bridge.changes(0, quiet=120)
    assert seen(first) == [("ink", "B")]
    clock.t += 60
    second = await bridge.changes(first["cursor"], quiet=120)
    # All of A's writing, though part of it is older than the cursor.
    [event] = second["events"]
    assert event["name"] == "A" and event["from"] == base
    assert [(p["number"], p["added"]) for p in event["pages"]] == [(1, 3), (2, 2)]
    assert event["to"] == (await bridge.library.get(a)).ink_version
    assert (await bridge.changes(second["cursor"], quiet=120))["events"] == []

    # A pause longer than that starts a new stretch, reported on its own.
    await write(a, 4, after=500)
    clock.t += 121
    [event] = (await bridge.changes(second["cursor"], quiet=120))["events"]
    assert [(p["number"], p["added"]) for p in event["pages"]] == [(1, 1)]
    # A reader that comes late gets both stretches of A.
    assert [e["name"] for e in (await bridge.changes(0, quiet=120))["events"]] == ["B", "A", "A"]


async def test_quiet_loses_nothing_whenever_it_is_read(bridge, tablet, clock):
    """Every stroke is reported exactly once, however polls and writing interleave."""
    import random

    rng = random.Random(7)
    docs = [await tablet.upload(notebook([None]), n) for n in "ABC"]
    await bridge.feed.observe()
    count = dict.fromkeys(docs, 0)
    reported = dict.fromkeys(docs, 0)
    cursor = 0

    async def poll():
        nonlocal cursor
        found = await bridge.changes(cursor, quiet=120)
        assert found["cursor"] >= cursor
        cursor = found["cursor"]
        for e in found["events"]:
            reported[e["uuid"]] += sum(p["added"] for p in e["pages"])

    for _ in range(40):
        clock.t += rng.choice([5, 40, 90, 119, 121, 300])
        if rng.random() < 0.7:
            u = rng.choice(docs)
            count[u] += 1
            await tablet.ink(u, strokes(count[u]))
            await bridge.feed.observe()
        if rng.random() < 0.6:
            await poll()
    clock.t += 1000
    await poll()
    assert reported == count and sum(count.values()) > 20


async def test_dropped_events_are_said(bridge, tablet, clock):
    u = await tablet.upload(notebook([None]), "A")
    await bridge.feed.observe()
    for n in (1, 2, 3):
        await tablet.ink(u, strokes(n))
        await bridge.feed.observe()
        clock.t += 1000
    bridge.store.prune(clock.t - 1500)
    floor = bridge.store.events_floor()
    assert floor > 1 and "missed" in await bridge.changes(floor - 1)
    assert "missed" not in await bridge.changes(floor)


async def test_what_the_feed_reported_can_be_read_at_once(bridge, tablet, cloud_fake):
    """The server remembers the root for some seconds, but the poller may have seen a newer one."""
    from fakes import transport
    from inkbridge.bridge import InkBridge

    poller = InkBridge(bridge.settings, bridge.store, transport(cloud_fake, bridge.store))
    poller.transport.root_max_age = bridge.transport.root_max_age = 10
    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await poller.feed.observe()
    cursor = (await bridge.changes())["cursor"]
    old = (await bridge.library.get(u)).ink_version
    await tablet.ink(u, strokes(2))
    assert (await bridge.library.get(u)).ink_version == old  # remembered
    await poller.feed.observe()  # asks, however recent the root it remembers
    [event] = (await bridge.changes(cursor))["events"]
    asked = cloud_fake.root_gets
    assert (await bridge.library.get(u)).ink_version == event["to"] != old
    await bridge.library.get(u)
    assert cloud_fake.root_gets == asked + 1


async def test_observing_does_not_go_by_an_older_state(bridge, tablet, cloud_fake):
    from inkbridge.tablet.cloud import RateLimited

    await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    cloud_fake.serve_root = [False]
    with pytest.raises(RateLimited):  # the poller tries again
        await bridge.feed.observe()
