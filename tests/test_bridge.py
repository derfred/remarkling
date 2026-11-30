import pytest

from inkbridge.tablet.cloud import CloudError
from inkbridge.errors import Ambiguous, BadRequest, Conflict, NotFound
from inkbridge.push.pusher import Target
from inkbridge.push.sources import Options, PushError, WrongKind
from inkbridge.store import Doc
from rmfixtures import line, notebook, rm_page, sample_pdf


async def test_push_pdf_uploads_to_inbox(bridge):
    result = await bridge.pusher.push("Spec", pdf=sample_pdf())
    assert result.doc_id.startswith("rm-") and result.tablet_paths == [f"/Inbox/Spec · {result.doc_id}"]
    info = await bridge.info(result.doc_id)
    assert info["uuid"] == result.uuid and info["folder"] == "/Inbox" and info["name"] == "Spec"
    assert info["pushed"]["kind"] == "pdf"


async def test_push_requires_exactly_one_input(bridge):
    with pytest.raises(PushError):
        await bridge.pusher.push("x")
    with pytest.raises(PushError):
        await bridge.pusher.push("x", html="<p>", markdown="x")


async def test_push_to_a_folder_as_a_new_version_with_context(bridge):
    v1 = await bridge.pusher.push("Spec", pdf=sample_pdf())
    v2 = await bridge.pusher.push("Spec v2", pdf=sample_pdf(), target=Target(
        folder="Work/Specs", replaces=v1.doc_id, context={"thread": "t-1", "asks": ["F1"]}))
    assert v2.tablet_paths == [f"/Work/Specs/Spec v2 · {v2.doc_id}"]
    info = await bridge.info(v2.doc_id)
    assert info["context"] == {"thread": "t-1", "asks": ["F1"]}
    assert info["replaces"] == {"uuid": v1.uuid, "name": "Spec", "doc_id": v1.doc_id}
    assert (await bridge.info(v1.doc_id))["replaced_by"][0]["doc_id"] == v2.doc_id
    with pytest.raises(NotFound):
        await bridge.pusher.push("x", pdf=sample_pdf(), target=Target(replaces="rm-zzzzzz"))


async def test_update_renames_moves_tags_and_restores(bridge, tablet):
    u = await tablet.upload(notebook([None]), "Notes")
    content = await tablet.content(u)
    await tablet.edit(u, content={**content, "tags": [{"name": "Old", "timestamp": 1}]})
    info = await bridge.update(u, name="Minutes", folder="/Work/2026", tags=["Old", "New", "New"], pinned=True,
                               context="from the stand-up")
    assert info["path"] == "/Work/2026/Minutes" and info["tags"] == ["Old", "New"] and info["pinned"]
    assert info["context"] == "from the stand-up"
    tags = (await tablet.content(u))["tags"]
    assert tags[0] == {"name": "Old", "timestamp": 1} and isinstance(tags[1]["timestamp"], int)
    assert "cPages" in await tablet.content(u)  # the rest of .content is as it was

    assert await bridge.organiser.trash(u) == {"trashed": u, "name": "Minutes"}
    assert (await bridge.info(u))["trashed"]
    assert (await bridge.update(u, trashed=False))["path"] == "/Minutes"
    assert "context" not in await bridge.update(u, context=None)

    folder = await bridge.library.get("/Work", folders=True)
    assert (await bridge.update(folder.uuid, name="Jobs"))["path"] == "/Jobs"
    with pytest.raises(BadRequest, match="into itself"):
        await bridge.update(folder.uuid, folder="/Jobs/2026")
    with pytest.raises(BadRequest):
        await bridge.update(u, name=" ")
    with pytest.raises(NotFound):
        await bridge.update("nope", name="x")


async def test_transcripts_go_stale_with_new_ink(bridge, tablet):
    u = await tablet.upload(notebook([rm_page([line([(0, 300), (10, 310)])]), None]), "Week 47")
    read = await bridge.reader.ink(await bridge.library.get(u))
    ink = read["pages"][0]["ink"]
    stored = await bridge.transcripts.put(u, 1, "buy milk", ink=ink, author="claude", data={"todo": ["milk"]})
    assert stored == {"uuid": u, "page": 1, "kind": "text", "ink": ink, "stale": False}
    await bridge.transcripts.put(u, 1, "", kind="diagram", data={"d2": "a -> b"})
    page = (await bridge.reader.text(await bridge.library.get(u)))["pages"][0]
    assert page["transcripts"]["text"]["text"] == "buy milk" and not page["transcripts"]["text"]["stale"]
    assert page["transcripts"]["diagram"]["data"] == {"d2": "a -> b"}

    await tablet.ink(u, rm_page([line([(0, 300), (10, 310)]), line([(5, 5), (6, 6)])]))
    assert (await bridge.info(u))["page_list"][0]["transcripts"] == {"text": "stale", "diagram": "stale"}
    late = await bridge.transcripts.put(u, 1, "buy milk (read before)", ink=ink)
    assert late["stale"]
    await bridge.transcripts.put(u, 1, "buy milk and eggs")
    texts = (await bridge.transcripts.list(u, "text"))["transcripts"]
    assert [(t["text"], t["stale"]) for t in texts] == [("buy milk and eggs", False), ("buy milk (read before)", True)]
    page = (await bridge.reader.text(await bridge.library.get(u)))["pages"][0]
    assert page["transcripts"]["text"]["text"] == "buy milk and eggs"

    with pytest.raises(Conflict, match="no ink"):
        await bridge.transcripts.put(u, 2, "x")
    with pytest.raises(BadRequest, match="no such ink"):
        await bridge.transcripts.put(u, 1, "x", ink="abc")
    with pytest.raises(NotFound):
        await bridge.transcripts.put(u, 9, "x")
    assert await bridge.transcripts.delete(u, 1) == 2


async def test_a_push_gone_from_the_tablet_is_still_known(bridge, tablet):
    bridge.store.upsert(Doc("rm-abcdef", "rm-abcdef", "Old spec", "pdf", rm_uuid="gone"))
    assert await bridge.info("rm-abcdef") == {"doc_id": "rm-abcdef", "name": "Old spec", "on_tablet": False}
    with pytest.raises(NotFound):
        await bridge.library.get("rm-abcdef")


async def test_push_pdf_with_layout_tall_joins_its_pages(bridge):
    from test_joinpdf import paged_pdf

    pushed = await bridge.pusher.push("Export", pdf=paged_pdf(4))
    assert pushed.layout == {"layout": "pages"}
    tall = await bridge.pusher.push("Export", pdf=paged_pdf(4), options=Options(layout="tall"))
    assert tall.layout["layout"] == "tall" and tall.layout["joined"] == 4
    assert (await bridge.info(tall.doc_id))["pages"] == 1
    with pytest.raises(PushError, match="layout must be"):
        await bridge.pusher.push("x", pdf=paged_pdf(2), options=Options(layout="wide"))


async def test_push_rmdoc_keeps_pages_and_ink(bridge, tablet):
    from rmfixtures import notebook

    source = notebook([rm_page([line([(0, 300), (10, 310)])]), None])
    result = await bridge.pusher.push("", rmdoc=source.to_zip(), source_ref="notes.rmdoc")
    assert result.title == "Notes" and result.tablet_paths == [f"/Inbox/Notes · {result.doc_id}"]
    doc = bridge.store.get(result.doc_id)
    assert doc.source_kind == "rmdoc" and doc.status == "pushed" and doc.rm_uuid == result.uuid != source.uuid

    node = await bridge.library.get(result.doc_id)
    assert [p for p, _ in node.content.pages] == source.page_ids() and node.ink == source.ink_pages()
    # What it came with is not new; what is written after is.
    assert (await bridge.reader.ink(node, since=result.ink_version))["pages"] == []
    await tablet.edit(result.uuid, {f"/{source.page_ids()[0]}.rm":
                                    rm_page([line([(0, 300), (10, 310)]), line([(50, 400), (90, 420)])])})
    found = await bridge.reader.ink(await bridge.library.get(result.doc_id), since=result.ink_version)
    assert [(p["page"], p["added"], p["removed"]) for p in found["pages"]] == [(1, 1, 0)]


async def test_rmdoc_without_a_title_keeps_its_name_but_not_its_old_id(bridge):
    first = await bridge.pusher.push("Spec", pdf=sample_pdf())
    exported = await bridge.reader.document(await bridge.library.get(first.doc_id))  # named "Spec · <first id>"
    copy = await bridge.pusher.push(None, rmdoc=exported.to_zip())
    assert copy.title == "Spec" and copy.tablet_paths == [f"/Inbox/Spec · {copy.doc_id}"]


async def test_options_are_refused_for_kinds_they_do_not_apply_to(bridge):
    with pytest.raises(PushError, match="ready_selector does not apply to pdf"):
        await bridge.pusher.push("x", pdf=sample_pdf(), options=Options(ready_selector="#done"))
    with pytest.raises(PushError, match="layout does not apply to markdown"):
        await bridge.pusher.push("x", markdown="# x", options=Options(layout="tall"))
    assert bridge.store._fetch("SELECT * FROM docs") == []


async def test_a_failed_push_is_undone(bridge):
    upload, info_set = bridge.transport.upload_document, bridge.store.info_set

    async def fails(*args, **kw):
        raise CloudError("PUT root: 503")

    bridge.transport.upload_document = fails
    with pytest.raises(CloudError, match="503"):
        await bridge.pusher.push("Spec", pdf=sample_pdf())
    assert bridge.store._fetch("SELECT * FROM docs") == []

    # It reached the tablet, but could not be recorded.
    def broken(*args, **kw):
        raise RuntimeError("db down")

    bridge.transport.upload_document, bridge.store.info_set = upload, broken
    with pytest.raises(RuntimeError):
        await bridge.pusher.push("Spec", pdf=sample_pdf(), target=Target(context="x"))
    assert bridge.store._fetch("SELECT * FROM docs") == []
    assert await bridge.library.list() == [] and len(await bridge.library.list(trashed=True)) == 1

    bridge.store.info_set = info_set
    result = await bridge.pusher.push("Spec", pdf=sample_pdf(), target=Target(context="x"))
    assert bridge.store.get(result.doc_id).status == "pushed"


async def test_documents_split_by_earlier_releases(bridge, tablet):
    for i in (1, 2):
        u = await tablet.t.upload_pdf(sample_pdf(), f"Long ({i}/2) · rm-abcdef.{i}", "Inbox")
        bridge.store.upsert(Doc(f"rm-abcdef.{i}", "rm-abcdef", "Long", "pdf", rm_uuid=u, status="pulled"))
    with pytest.raises(Ambiguous, match="split"):
        await bridge.info("rm-abcdef")
    assert (await bridge.info("rm-abcdef.2"))["doc_id"] == "rm-abcdef.2"


async def test_documents_never_pushed_have_no_doc_id(bridge, tablet):
    u = await tablet.upload(notebook([None]), "Notes")
    bridge.store.upsert(Doc("ext-12345678", "ext-12345678", "Notes", "external", rm_uuid=u, status="pulled"))
    info = await bridge.info(u)
    assert "doc_id" not in info and "pushed" not in info


async def test_a_push_is_recorded_before_it_uploads(bridge):
    t = bridge.transport
    seen = []
    upload = t.upload_document

    async def watching(*args, **kw):
        seen.extend((d["doc_id"], d["status"], d["rm_uuid"]) for d in bridge.store._fetch("SELECT * FROM docs"))
        return await upload(*args, **kw)

    t.upload_document = watching
    result = await bridge.pusher.push("Spec", pdf=sample_pdf())
    assert seen == [(result.doc_id, "pushing", None)]
    assert bridge.store.get(result.doc_id).status == "pushed"


async def test_push_rmdoc_refuses_other_files(bridge):
    with pytest.raises(WrongKind, match="not a zip"):
        await bridge.pusher.push("x", rmdoc=b"%PDF-1.7")


async def test_rendered_kinds_share_the_pipeline(bridge, monkeypatch):
    """Markdown, HTML and URLs render through the same steps, to one doc however many pages it has;
    the renderer is stubbed (no browser)."""
    from inkbridge.push import render
    from test_joinpdf import paged_pdf

    calls = []

    async def fake_render(base_id, title, *, html=None, url=None, ready_selector=None):
        calls.append((title, html, url, ready_selector))
        cuts = [render.Cut(1000.0, "page"), render.Cut(19000.0, "h2")]
        return render.Rendered(render.stamp_id(paged_pdf(3), base_id, title), render.PagePlan(30000.0, cuts),
                               [{"name": "F1", "page": 0, "rect": [0, 0, 9, 9]}])

    monkeypatch.setattr(render, "render_tall_pdf", fake_render)
    md = await bridge.pusher.push(None, markdown="# The Plan\n\n## One\n\n## Two", options=Options(ready_selector="#ok"))
    assert md.title == "The Plan" and md.tablet_paths == [f"/Inbox/The Plan · {md.doc_id}"]
    assert md.layout == {"layout": "tall", "pages": 3,
                         "cuts": [{"at_mm": 265, "by": "page"}, {"at_mm": 5027, "by": "h2"}]}
    assert calls[0][0] == "The Plan" and "<h1>The Plan</h1>" in calls[0][1] and calls[0][3] == "#ok"
    assert [d.source_kind for d in bridge.store.parts(md.doc_id)] == ["markdown"]

    assert (await bridge.info(md.doc_id))["areas"] == ["F1"]

    html = await bridge.pusher.push("", html="<title>Page</title><p>x</p>", source_kind="artifact")
    assert html.title == "Page" and bridge.store.get(html.doc_id).source_kind == "artifact"
    url = await bridge.pusher.push(None, url="https://example.com/spec")
    doc = bridge.store.get(url.doc_id)
    assert url.title == "example.com spec" and (doc.source_kind, doc.source_ref) == ("url", "https://example.com/spec")
