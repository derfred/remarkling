from inkbridge.reading import textindex
from rmfixtures import line, notebook, page_text, rm_page, sample_pdf
from rmscene import scene_items as si


async def run(bridge):
    n = 0
    while await bridge.text_index.step():
        n += 1
    return n


def rows(bridge, u):
    return {(r["kind"], r["page"]): r["text"] for r in
            bridge.store._fetch("SELECT * FROM texts WHERE rm_uuid = ?", (u,))}


async def test_indexes_print_typed_text_and_highlights_once(bridge, tablet):
    pdf = await tablet.t.upload_pdf(sample_pdf(text="The blast radius"), "Spec", "Inbox")
    text = page_text([(si.ParagraphStyle.PLAIN, "typed words")])
    note = await tablet.upload(notebook([rm_page([], text=text), rm_page([line([(0, 1), (2, 3)])])]), "Notes")
    assert await run(bridge) == 2 and await run(bridge) == 0
    assert "blast radius" in rows(bridge, pdf)["print", "0"]
    assert [t for (k, _), t in rows(bridge, note).items()] == ["typed words"]

    # New ink: only that page is fetched again, not the PDF.
    page = await tablet.ink(pdf, rm_page([], highlights=[("blast radius", (0, 0, 10, 10))]))
    await bridge.library.nodes()
    before = bridge.transport.blob_fetches
    assert await run(bridge) == 1
    assert bridge.transport.blob_fetches - before <= 2
    assert rows(bridge, pdf)["highlight", page] == "blast radius" and ("print", "0") in rows(bridge, pdf)
    await tablet.ink(pdf, rm_page([line([(0, 1), (2, 3)])]))
    await run(bridge)
    assert ("highlight", page) not in rows(bridge, pdf)


async def test_unreadable_and_large_files_are_recorded_and_not_retried(bridge, tablet):
    bad = await tablet.t.upload_document({".content": b'{"fileType": "pdf", "pageCount": 1}', ".pdf": b"nope"}, "Bad", "/")
    inked = await tablet.upload(notebook([b"not strokes"]), "Odd")
    bridge.text_index.max_bytes = 10
    await tablet.t.upload_pdf(sample_pdf(), "Big", "/")
    assert await run(bridge) == 3 and await run(bridge) == 0
    errors = {r["rm_uuid"]: r["error"] for r in bridge.store._fetch("SELECT * FROM text_state WHERE error IS NOT NULL")}
    assert "page" in errors[inked] and bad in errors and any("too large" in e for e in errors.values())


async def test_a_cloud_error_does_not_hold_up_the_rest(bridge, tablet, monkeypatch):
    first = await tablet.t.upload_pdf(sample_pdf(text="one"), "One", "/")
    await tablet.t.upload_pdf(sample_pdf(text="two"), "Two", "/")
    await tablet.edit(first)  # newest, so first in line
    original = bridge.transport.get_blob

    async def failing(h, name):
        if name == f"{first}.pdf":
            raise RuntimeError("cloud down")
        return await original(h, name)

    monkeypatch.setattr(bridge.transport, "get_blob", failing)
    await run(bridge)
    assert [n.name for n in await bridge.text_index.pending()] == ["One"]
    monkeypatch.setattr(bridge.transport, "get_blob", original)
    monkeypatch.setattr(textindex, "RETRY_S", 0)
    bridge.text_index._retry_at.clear()
    assert await run(bridge) == 1


async def test_removed_documents_leave_the_index(bridge, tablet, cloud_fake):
    from inkbridge.tablet.cloud import Index

    u = await tablet.t.upload_pdf(sample_pdf(), "Spec", "/")
    await run(bridge)
    await bridge.feed.observe()

    async def drop(root: Index):
        root.entries = [e for e in root.entries if e.id != u]

    await tablet.t._commit(drop)
    [event] = await bridge.feed.observe()
    assert event["kind"] == "removed" and rows(bridge, u) == {}


def test_snippet():
    text = "x " * 300 + "the blast radius of it\n" + "y " * 300
    out = textindex.snippet(text, ["Blast"])
    assert out.startswith("…") and out.endswith("…") and "the blast radius of it" in out
    assert textindex.snippet("short", ["nope"]) == "short"
