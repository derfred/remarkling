"""The transcription process: a deployment's recognizer reads pages whose ink is new, and its
readings are kept as transcripts. The recognizer itself is an addon (TRANSCRIBER); these tests use
a fake."""

import sys
import types

import pytest

from inkbridge.reading.recognizer import Reading
from inkbridge.reading.transcribe import Transcriber, load_recognizer
from rmfixtures import line, notebook, rm_page


def strokes(n):
    return rm_page([line([(0, 10 * i), (10, 10 * i)]) for i in range(n)])


class FakeRecognizer:
    name = "fake"
    kinds = ("text",)

    def __init__(self):
        self.jobs = []
        self.fail = False

    async def read(self, job):
        self.jobs.append(job)
        if self.fail:
            raise RuntimeError("the model is down")
        return [Reading(kind="text", text=f"page {job.page}: {len(job.strokes)} strokes",
                        data={"strokes": len(job.strokes)})]


@pytest.fixture
def fake():
    return FakeRecognizer()


@pytest.fixture
def transcriber(bridge, fake):
    return Transcriber(bridge.library, bridge.reader, bridge.store, fake)


async def import_all(bridge):
    while await bridge.strokes.step():
        pass


async def transcribe_all(transcriber):
    while await transcriber.step():
        pass


async def test_pages_are_transcribed_once_their_strokes_are_recorded(bridge, tablet, transcriber, fake):
    u = await tablet.upload(notebook([strokes(2), strokes(1)]), "Notes")
    await bridge.feed.observe()  # the feed has started; no strokes recorded yet
    assert transcriber.pending() == []
    await import_all(bridge)
    node = await bridge.library.get(u)
    assert sorted(transcriber.pending()) == sorted((u, p, h) for p, h in node.ink.items())

    assert await transcriber.step() is True
    assert await transcriber.step() is True
    assert await transcriber.step() is False  # both pages done
    assert len(fake.jobs) == 2
    numbers = {p: i for i, (p, _) in enumerate(node.content.pages, start=1)}
    for job in fake.jobs:
        assert job.rm_uuid == u and job.page == numbers[job.page_id] and job.ink == node.ink[job.page_id]
        assert job.since_ink is None and job.image.startswith(b"\x89PNG")
        assert job.unit_scale > 0 and job.width > 0 and job.height > 0
        assert all(s.kind == "stroke" for s in job.strokes)
        assert job.strokes[0].bbox == (0.0, 0.0, 10.0, 0.0) and job.strokes[0].points[0][:2] == (0.0, 0.0)
    rows = bridge.store.transcripts(u)
    assert {(r["page_id"], r["ink"], r["kind"], r["author"]) for r in rows} == \
           {(p, h, "text", "fake") for p, h in node.ink.items()}
    for r in rows:
        n = len(bridge.store.strokes_get(u, r["page_id"]))
        assert r["text"] == f"page {numbers[r['page_id']]}: {n} strokes" and r["data"] == {"strokes": n}


async def test_new_ink_is_read_again_and_the_old_transcript_goes_stale(bridge, tablet, transcriber, fake):
    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    await import_all(bridge)
    await transcribe_all(transcriber)
    node = await bridge.library.get(u)
    page = next(iter(node.ink))
    old_ink = node.ink[page]
    assert bridge.store.transcripts(u)[0]["ink"] == old_ink

    await tablet.ink(u, strokes(3))  # more writing on the page
    await bridge.feed.observe()
    node = await bridge.library.get(u)
    new_ink = node.ink[page]
    assert new_ink != old_ink
    assert transcriber.pending() == [(u, page, new_ink)]

    await transcribe_all(transcriber)
    job = fake.jobs[-1]
    assert job.ink == new_ink and job.since_ink == old_ink and len(job.strokes) == 3
    rows = bridge.store.transcripts(u)
    assert {r["ink"] for r in rows} == {old_ink, new_ink}  # the old one is kept, marked stale for readers
    listed = await bridge.transcripts.list(u)
    assert [(t["ink"], t["stale"]) for t in listed["transcripts"]] == [(new_ink, False), (old_ink, True)]


async def test_a_failing_recognizer_leaves_the_page_due_and_backs_off(bridge, tablet, transcriber, fake):
    u = await tablet.upload(notebook([strokes(1)]), "Notes")
    await bridge.feed.observe()
    await import_all(bridge)
    fake.fail = True
    assert await transcriber.step() is True  # attempted, failed
    assert bridge.store.transcripts(u) == []
    assert transcriber.pending() != []  # still due
    assert await transcriber.step() is False  # but backed off for a while
    transcriber._retry_at.clear()
    fake.fail = False
    assert await transcriber.step() is True
    assert len(bridge.store.transcripts(u)) == 1


async def test_a_page_with_no_strokes_is_marked_done_without_a_model_call(bridge, tablet, transcriber, fake):
    u = await tablet.upload(notebook([rm_page([]), strokes(1)]), "Notes")
    await bridge.feed.observe()
    await import_all(bridge)
    await transcribe_all(transcriber)
    assert len(fake.jobs) == 1  # only the page with strokes was read
    node = await bridge.library.get(u)
    empty = next(p for p in node.ink if not bridge.store.strokes_get(u, p))
    rows = {(r["page_id"], r["text"], r["author"]) for r in bridge.store.transcripts(u)}
    assert (empty, "", "fake") in rows


def test_load_recognizer(monkeypatch):
    module = types.ModuleType("fake_addon")
    module.recognizer = FakeRecognizer()
    module.make = FakeRecognizer  # a class to instantiate
    module.build = lambda: FakeRecognizer()  # a factory

    class NoKinds:
        name = "e"
        kinds = ()

        async def read(self, job):
            return []

    module.empty = NoKinds
    module.bad = object()
    monkeypatch.setitem(sys.modules, "fake_addon", module)
    assert isinstance(load_recognizer("fake_addon:recognizer"), FakeRecognizer)
    assert isinstance(load_recognizer("fake_addon:make"), FakeRecognizer)
    assert isinstance(load_recognizer("fake_addon:build"), FakeRecognizer)
    with pytest.raises(ValueError):
        load_recognizer("fake_addon")  # no attribute
    with pytest.raises(ValueError):
        load_recognizer("fake_addon:missing")
    with pytest.raises(ValueError):
        load_recognizer("fake_addon:bad")  # not a Recognizer
    with pytest.raises(ValueError):
        load_recognizer("fake_addon:empty")  # declares no kinds


def test_the_bridge_has_no_transcriber_without_a_setting(bridge):
    assert bridge.transcriber is None


def test_the_bridge_loads_the_transcriber_from_the_setting(bridge, cloud_fake, monkeypatch):
    from fakes import transport
    from inkbridge.bridge import InkBridge
    from inkbridge.config import Settings

    module = types.ModuleType("fake_addon2")
    module.recognizer = FakeRecognizer()
    monkeypatch.setitem(sys.modules, "fake_addon2", module)
    monkeypatch.setenv("TRANSCRIBER", "fake_addon2:recognizer")
    b = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    assert isinstance(b.transcriber, Transcriber) and isinstance(b.transcriber.recognizer, FakeRecognizer)

    monkeypatch.setenv("TRANSCRIBER", "no_such_module:recognizer")
    b2 = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    assert b2.transcriber is None  # a broken addon is logged, not fatal to the rest
