import pytest

from inkbridge.config import Settings
from inkbridge.core import pipeline
from inkbridge.core import sources
from inkbridge.core.pipeline import InkBridge
from inkbridge.core.sources import Options, PushError, WrongKind
from inkbridge.core.store import SQLiteStore
from fakes import FakeInterpreter, MemoryTransport
from rmfixtures import line, rm_page, sample_pdf


@pytest.fixture
def bridge(tmp_path):
    settings = Settings(data_dir=tmp_path, anthropic_api_key="x", trilium_url="")
    return InkBridge(settings, SQLiteStore(":memory:"), MemoryTransport(), FakeInterpreter())


async def test_push_pdf_uploads_to_inbox(bridge):
    result = await bridge.push_document("Spec", pdf=sample_pdf())
    assert result.doc_id.startswith("rm-") and result.tablet_paths == [f"/Inbox/Spec · {result.doc_id}"]
    inbox = await bridge.list_inbox()
    assert inbox[0]["doc_id"] == result.doc_id
    assert bridge.store.get(result.doc_id).status == "pushed"


async def test_push_requires_exactly_one_input(bridge):
    with pytest.raises(ValueError):
        await bridge.push_document("x")
    with pytest.raises(ValueError):
        await bridge.push_document("x", pdf=b"%PDF", url="https://e.com")


async def test_poll_processes_outbox_archives_and_is_idempotent(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf(), source_ref="https://claude.ai/artifact/x")
    doc = bridge.store.get(pushed.doc_id)
    t.annotate(doc.rm_uuid, rm_page([line([(-200, 300), (200, 320)])]))

    result = await bridge.poll()
    assert [p.doc_id for p in result.pulled] == [pushed.doc_id] and result.failed == []
    pulled = result.pulled[0]
    assert not pulled.external and pulled.interpretation == "done" and pulled.marks == 1 and pulled.strips
    assert await t.list_folder("Outbox") == []
    assert len(await t.list_folder("Archive")) == 1

    stored = bridge.store.get(pushed.doc_id)
    assert stored.status == "pulled" and stored.interpret_status == "done"
    assert stored.feedback["source"] == {"kind": "pdf", "ref": "https://claude.ai/artifact/x"}
    assert (stored.path / "annotated.pdf").exists() and list(stored.path.glob("strip-*.png"))
    assert (stored.path / "ink.rmdoc").exists()

    assert (await bridge.poll()).pulled == []
    feedback, images = bridge.get_annotations(pushed.doc_id)
    assert feedback[0]["marks"][0]["instruction"] == "Explain blast radius" and images
    assert feedback[0]["interpretation"] == "done"
    assert bridge.list_returned()[0]["doc_id"] == pushed.doc_id


async def test_pull_works_without_an_interpreter(tmp_path):
    settings = Settings(data_dir=tmp_path, anthropic_api_key="", trilium_url="")
    bridge = InkBridge(settings, SQLiteStore(":memory:"), MemoryTransport())
    assert bridge.interpreter is None
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    bridge.transport.annotate(bridge.store.get(pushed.doc_id).rm_uuid, rm_page([line([(0, 300), (10, 310)])]))

    result = await bridge.poll()
    assert [p.interpretation for p in result.pulled] == ["off"] and result.pulled[0].marks is None
    feedback, images = bridge.get_annotations(pushed.doc_id)
    assert images and feedback[0]["status"] == "pulled" and feedback[0]["interpretation"] == "off"
    assert "marks" not in feedback[0]
    assert await bridge.interpret_pending() == []


async def test_failed_pull_is_recorded_and_backed_off(bridge, monkeypatch):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]))
    real_download, downloads = t.download, []

    async def broken(remote):
        downloads.append(remote.version)
        raise ConnectionError("cloud down")

    t.download = broken
    result = await bridge.poll()
    assert result.pulled == []
    [failed] = result.failed
    assert (failed.doc_id, failed.stage, failed.attempts) == (pushed.doc_id, "download", 1)
    assert failed.error == "ConnectionError: cloud down"
    stored = bridge.store.get(pushed.doc_id)
    assert stored.status == "failed" and stored.error_version == t.docs[uuid][0].version
    assert bridge.list_returned()[0]["failure"]["stage"] == "download"

    # Same version, inside the backoff: reported, not retried.
    assert (await bridge.poll()).failed[0].attempts == 1 and len(downloads) == 1

    # Backoff over: retried, and the attempt count grows.
    monkeypatch.setattr(pipeline, "now", lambda: failed.retry_at + 1)
    assert (await bridge.poll()).failed[0].attempts == 2 and len(downloads) == 2

    # A new version (more ink) is retried at once, and success clears the failure.
    monkeypatch.undo()
    t.download = real_download
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)]), line([(0, 900), (50, 950)])]))
    result = await bridge.poll()
    assert [p.doc_id for p in result.pulled] == [pushed.doc_id] and result.failed == []
    stored = bridge.store.get(pushed.doc_id)
    assert stored.status == "pulled" and stored.error is None and stored.attempts == 0


async def test_failed_interpretation_keeps_the_pull_and_is_retried(bridge, monkeypatch):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    t.annotate(bridge.store.get(pushed.doc_id).rm_uuid, rm_page([line([(0, 300), (10, 310)])]))
    real = bridge._interpreter.interpret

    async def unauthorized(*args):
        raise PermissionError("401 invalid bearer token")

    bridge._interpreter.interpret = unauthorized
    result = await bridge.poll()
    [pulled] = result.pulled
    assert pulled.interpretation == "failed" and "401" in pulled.interpretation_error
    assert len(await t.list_folder("Archive")) == 1  # the pull finished regardless
    feedback, images = bridge.get_annotations(pushed.doc_id)
    assert images and feedback[0]["interpretation_error"] == "PermissionError: 401 invalid bearer token"

    bridge._interpreter.interpret = real
    assert await bridge.interpret_pending() == []  # backing off
    stored = bridge.store.get(pushed.doc_id)
    monkeypatch.setattr(pipeline, "now", lambda: pipeline.retry_at(stored.interpret_failed_at, 1) + 1)
    assert await bridge.interpret_pending() == [pushed.doc_id]
    assert bridge.store.get(pushed.doc_id).feedback["marks"]


async def test_doc_moved_back_to_outbox_is_pulled_again(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]))
    await bridge.poll()
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)]), line([(0, 900), (50, 950)])]))
    assert len((await bridge.poll()).pulled) == 1
    assert bridge._interpreter.calls == 2


async def test_unknown_docs_are_processed_as_external(bridge):
    t = bridge.transport
    u = await t.upload_pdf(sample_pdf(), "Some paper", "Outbox")
    t.annotate(u, rm_page([line([(0, 300), (10, 310)])]))
    pulled = (await bridge.poll()).pulled
    assert pulled[0].external and pulled[0].doc_id == f"ext-{u[:8]}"
    assert bridge.store.get(pulled[0].doc_id).feedback["tags"] == ["external"]


async def test_placeholder_for_an_unidentified_failure_is_dropped(bridge):
    """A renamed pushed doc fails before its PDF is read: the failure goes on an ext- placeholder,
    which the successful pull replaces with the real doc (found by the ID stamped in the PDF)."""
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    doc = bridge.store.get(pushed.doc_id)
    doc.rm_uuid = None  # as if the push's record of the UUID were lost
    bridge.store.upsert(doc)
    r, rmdoc = t.docs[uuid]
    t.docs[uuid] = (type(r)(r.uuid, "Renamed on the tablet", r.parent, r.version), rmdoc)
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]))
    real_download = t.download

    async def broken(remote):
        raise ConnectionError("cloud down")

    t.download = broken
    [failed] = (await bridge.poll()).failed
    assert failed.doc_id == f"ext-{uuid[:8]}"

    t.download = real_download
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)]), line([(0, 900), (50, 950)])]))
    assert [p.doc_id for p in (await bridge.poll()).pulled] == [pushed.doc_id]
    assert bridge.store.get(f"ext-{uuid[:8]}") is None


async def test_failed_archive_move_is_retried_without_reprocessing(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]))
    real_move = t.move

    async def broken(remote, folder):
        raise RuntimeError("network")

    t.move = broken
    assert [p.doc_id for p in (await bridge.poll()).pulled] == [pushed.doc_id]
    assert bridge.store.get(pushed.doc_id).status == "pulled"
    t.move = real_move
    assert (await bridge.poll()).pulled == []
    assert len(await t.list_folder("Archive")) == 1
    assert bridge._interpreter.calls == 1


async def test_notebooks_in_outbox_are_processed(bridge):
    from rmscene import scene_items as si

    from inkbridge.core.cloud import RemoteDoc
    from rmfixtures import notebook, page_text

    t = bridge.transport
    doc = notebook([rm_page([line([(0, 300), (10, 310)])],
                            text=page_text([(si.ParagraphStyle.PLAIN, "Typed on the tablet")]))])
    t.docs[doc.uuid] = (RemoteDoc(doc.uuid, "Notes", "Outbox", version="v1"), doc)
    pulled = (await bridge.poll()).pulled
    assert len(pulled) == 1 and pulled[0].external
    stored = bridge.store.get(pulled[0].doc_id)
    assert stored.status == "pulled" and t.docs[doc.uuid][0].parent == "Archive"
    assert (stored.path / "original.pdf").exists() and list(stored.path.glob("strip-*.png"))


async def test_failure_while_storing_is_recorded_and_others_still_pulled(bridge):
    t = bridge.transport
    first = await bridge.push_document("First", pdf=sample_pdf())
    second = await bridge.push_document("Second", pdf=sample_pdf())
    for p in (first, second):
        t.annotate(bridge.store.get(p.doc_id).rm_uuid, rm_page([line([(0, 300), (10, 310)])]))
    real_upsert = bridge.store.upsert

    def flaky(doc):
        if doc.doc_id == first.doc_id and doc.status == "pulled":
            raise OSError("disk full")
        return real_upsert(doc)

    bridge.store.upsert = flaky
    result = await bridge.poll_outbox()
    assert [p.doc_id for p in result.pulled] == [second.doc_id]
    assert [(f.doc_id, f.stage, f.error) for f in result.failed] == [(first.doc_id, "save", "OSError: disk full")]


# --- tracked documents -------------------------------------------------------------------------


async def test_pull_document_where_it_is_and_track_its_ink(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid

    [status] = await bridge.document_status(pushed.doc_id)
    assert status["location"] == "/Inbox" and status["on_tablet"] and not status["has_new_ink"]
    assert (await bridge.poll()).changed == []

    t.annotate(uuid, rm_page([line([(-200, 300), (200, 320)])]), move_to=None)
    t.open(uuid)  # a new version without new ink
    result = await bridge.poll()
    assert [(c.doc_id, c.changed_pages) for c in result.changed] == [(pushed.doc_id, 1)]
    assert result.pulled == []  # nothing in the Outbox
    [status] = await bridge.document_status(pushed.doc_id)
    assert status["has_new_ink"] and status["changed_pages"] == [1]
    assert [d["doc_id"] for d in await bridge.list_documents(changed_only=True)] == [pushed.doc_id]

    [pulled] = await bridge.pull_document(pushed.doc_id)
    assert pulled.new and pulled.strips and pulled.interpretation == "pending"
    await bridge.drain()  # interpretation runs in the background
    stored = bridge.store.get(pushed.doc_id)
    assert stored.status == "pulled" and stored.interpret_status == "done" and stored.location == "/Inbox"
    assert t.moves == 0 and len(await t.list_folder("Inbox")) == 1  # left where it was
    [status] = await bridge.document_status(pushed.doc_id)
    assert not status["has_new_ink"] and status["changed_pages"] == []
    assert await bridge.list_documents(changed_only=True) == []

    # Unchanged ink: nothing is fetched again.
    t.open(uuid)
    [again] = await bridge.pull_document(pushed.doc_id)
    assert not again.new and again.interpretation == "done"
    assert (await bridge.poll()).changed == []

    # More ink: pulled again.
    t.annotate(uuid, rm_page([line([(-200, 300), (200, 320)]), line([(0, 500), (50, 520)])]), move_to=None)
    [status] = await bridge.document_status(pushed.doc_id)
    assert status["has_new_ink"]
    [fresh] = await bridge.pull_document(pushed.doc_id)
    assert fresh.new
    await bridge.drain()


async def test_pulled_doc_later_moved_to_outbox_is_only_archived(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]), move_to=None)
    await bridge.pull_document(pushed.doc_id)
    await bridge.drain()
    pulled_at = bridge.store.get(pushed.doc_id).pulled_at

    await t.move(t._state(uuid), "Outbox")
    result = await bridge.poll()
    # The move gave it a new version, so the Outbox pulls it again; its ink is unchanged.
    assert [p.doc_id for p in result.pulled] == [pushed.doc_id] and result.changed == []
    assert bridge.store.get(pushed.doc_id).pulled_at >= pulled_at
    assert bridge.store.get(pushed.doc_id).location == "/Archive"
    assert len(await t.list_folder("Archive")) == 1


async def test_pull_document_failure_is_recorded(bridge, monkeypatch):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())

    async def broken(remote):
        raise OSError("connection reset")

    monkeypatch.setattr(t, "download", broken)
    [failed] = await bridge.pull_document(pushed.doc_id)
    assert failed.stage == "download" and failed.attempts == 1
    [failed] = await bridge.pull_document(pushed.doc_id)  # on request: no backoff
    assert failed.attempts == 2
    [status] = await bridge.document_status(pushed.doc_id)
    assert status["status"] == "failed" and status["failure"]["error"] == "OSError: connection reset"


async def test_remove_document_trashes_and_stops_tracking(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]), move_to=None)
    await bridge.pull_document(pushed.doc_id)
    await bridge.drain()

    assert await bridge.remove_document(pushed.doc_id) == [pushed.doc_id]
    assert t.docs[uuid][0].parent == "trash"
    assert await bridge.list_documents() == []
    [status] = await bridge.document_status(pushed.doc_id)
    assert not status["on_tablet"] and status["location"] is None
    feedback, images = bridge.get_annotations(pushed.doc_id)  # what was pulled stays
    assert images and feedback[0]["marks"]
    with pytest.raises(pipeline.NotOnTablet):
        await bridge.pull_document(pushed.doc_id)
    assert await bridge.remove_document(pushed.doc_id) == [pushed.doc_id]  # idempotent
    with pytest.raises(LookupError):
        await bridge.remove_document("rm-zzzzzz")


async def test_doc_deleted_on_the_tablet_is_marked_removed(bridge):
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    del bridge.transport.docs[bridge.store.get(pushed.doc_id).rm_uuid]
    await bridge.poll()
    assert bridge.store.get(pushed.doc_id).removed_at is not None
    assert bridge.store.tracked() == []


async def test_doc_pulled_before_ink_tracking_is_not_reported_as_new(bridge):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]))
    await bridge.poll()
    bridge.store.update(pushed.doc_id, ink_seen=None, ink_pulled=None)  # as migration 2 leaves it

    assert (await bridge.poll()).changed == []
    [status] = await bridge.document_status(pushed.doc_id)
    assert not status["has_new_ink"] and status["location"] == "/Archive"


async def test_interpretation_result_is_dropped_if_the_doc_was_pulled_again(bridge, monkeypatch):
    t = bridge.transport
    pushed = await bridge.push_document("Spec", pdf=sample_pdf())
    uuid = bridge.store.get(pushed.doc_id).rm_uuid
    t.annotate(uuid, rm_page([line([(0, 300), (10, 310)])]), move_to=None)
    await bridge.pull_document(pushed.doc_id)
    doc = bridge.store.get(pushed.doc_id)
    bridge.store.update(pushed.doc_id, pulled_at=doc.pulled_at + 1)  # a pull landed meanwhile

    await bridge._interpret(doc)
    assert bridge.store.get(pushed.doc_id).interpret_status == "pending"
    await bridge.drain()


async def test_push_pdf_with_layout_tall_joins_its_pages(bridge):
    from test_joinpdf import paged_pdf

    pushed = await bridge.push_document("Export", pdf=paged_pdf(4))
    assert pushed.layout == {"layout": "pages"}
    tall = await bridge.push_document("Export", pdf=paged_pdf(4), options=Options(layout="tall"))
    assert tall.layout["layout"] == "tall" and tall.layout["joined"] == 4
    import pymupdf
    with pymupdf.open(bridge.store.get(tall.doc_id).path / "original.pdf") as d:
        assert d.page_count == 1  # what went to the tablet, and what ink is drawn over later
    with pytest.raises(PushError, match="layout must be"):
        await bridge.push_document("x", pdf=paged_pdf(2), options=Options(layout="wide"))


async def test_push_rmdoc_keeps_pages_and_ink_as_the_baseline(bridge):
    from rmfixtures import notebook

    t = bridge.transport
    source = notebook([rm_page([line([(0, 300), (10, 310)])]), None])
    result = await bridge.push_document("", rmdoc=source.to_zip(), source_ref="notes.rmdoc")
    assert result.title == "Notes" and result.tablet_paths == [f"/Inbox/Notes · {result.doc_id}"]
    doc = bridge.store.get(result.doc_id)
    assert doc.source_kind == "rmdoc" and doc.status == "pushed" and doc.rm_uuid != source.uuid
    assert (doc.path / "original.pdf").exists() and (doc.path / "pushed.rmdoc").exists()

    _, on_tablet = t.docs[doc.rm_uuid]
    assert on_tablet.page_ids() == source.page_ids()
    assert on_tablet.rm_file(source.page_ids()[0]) == source.rm_file(source.page_ids()[0])
    [status] = await bridge.document_status(result.doc_id)
    assert status["has_new_ink"] is False  # the ink it came with is not new

    t.annotate(doc.rm_uuid, rm_page([line([(0, 300), (10, 310)]), line([(50, 400), (90, 420)])]), move_to=None)
    [status] = await bridge.document_status(result.doc_id)
    assert status["has_new_ink"] is True and status["changed_pages"] == [1]
    [pulled] = await bridge.pull_document(result.doc_id)
    assert pulled.doc_id == result.doc_id and bridge.store.get(result.doc_id).status == "pulled"


async def test_pushed_rmdoc_is_not_mistaken_for_the_doc_it_was_exported_from(bridge):
    t = bridge.transport
    first = await bridge.push_document("Spec", pdf=sample_pdf())
    exported = t.docs[bridge.store.get(first.doc_id).rm_uuid][1]  # its PDF carries first.doc_id
    copy = await bridge.push_document("Spec again", rmdoc=exported.to_zip())
    t.annotate(bridge.store.get(copy.doc_id).rm_uuid, rm_page([line([(-200, 300), (200, 320)])]), move_to=None)
    [pulled] = await bridge.pull_document(copy.doc_id)
    assert pulled.doc_id == copy.doc_id
    assert bridge.store.get(first.doc_id).status == "pushed"
    # The copy's PDF carries its own ID, so even a lookup by the stamp finds it.
    from inkbridge.core import render

    on_tablet = t.docs[bridge.store.get(copy.doc_id).rm_uuid][1]
    assert render.read_id(on_tablet.pdf) == copy.doc_id


async def test_rmdoc_without_a_title_keeps_its_name_but_not_its_old_id(bridge):
    t = bridge.transport
    first = await bridge.push_document("Spec", pdf=sample_pdf())
    exported = t.docs[bridge.store.get(first.doc_id).rm_uuid][1]  # named "Spec · <first id>"
    copy = await bridge.push_document(None, rmdoc=exported.to_zip())
    assert copy.title == "Spec" and copy.tablet_paths == [f"/Inbox/Spec · {copy.doc_id}"]


async def test_options_are_refused_for_kinds_they_do_not_apply_to(bridge):
    with pytest.raises(PushError, match="ready_selector does not apply to pdf"):
        await bridge.push_document("x", pdf=sample_pdf(), options=Options(ready_selector="#done"))
    with pytest.raises(PushError, match="layout does not apply to markdown"):
        await bridge.push_document("x", markdown="# x", options=Options(layout="tall"))
    assert bridge.store._fetch("SELECT * FROM docs") == []


class TwoParts(sources.Source):
    kind = "pdf"

    async def prepare(self, base_id, title, *, options, settings):
        from inkbridge.core.cloud import pdf_files

        pdf = sample_pdf()
        return [sources.Part(f"{base_id}.{i}", f"{title} ({i}/2) · {base_id}.{i}", pdf_files(pdf), pdf)
                for i in (1, 2)]


async def test_a_failed_push_is_undone(bridge):
    t = bridge.transport
    t.fail_upload_at = 2  # the first part reaches the tablet, the second fails
    with pytest.raises(Exception, match="503"):
        await bridge.push_document("Long", source=TwoParts())
    assert [r.parent for r, _ in t.docs.values()] == ["trash"]
    assert bridge.store._fetch("SELECT * FROM docs") == []
    assert not list((bridge.settings.data_dir / "docs").iterdir())

    t.fail_upload_at = None
    result = await bridge.push_document("Long", source=TwoParts())
    assert [d.status for d in bridge.store.parts(result.doc_id)] == ["pushed", "pushed"]
    assert len(result.tablet_paths) == 2


async def test_a_push_is_recorded_before_it_uploads(bridge):
    t = bridge.transport
    seen = []
    upload = t.upload_document

    async def watching(*args, **kw):
        seen.extend((d["doc_id"], d["status"], d["rm_uuid"]) for d in bridge.store._fetch("SELECT * FROM docs"))
        return await upload(*args, **kw)

    t.upload_document = watching
    result = await bridge.push_document("Spec", pdf=sample_pdf())
    assert seen == [(result.doc_id, "pushing", None)]
    assert bridge.store.get(result.doc_id).status == "pushed"


async def test_push_rmdoc_refuses_other_files(bridge):
    with pytest.raises(WrongKind, match="not a zip"):
        await bridge.push_document("x", rmdoc=b"%PDF-1.7")


async def test_rendered_kinds_share_the_pipeline(bridge, monkeypatch):
    """Markdown, HTML and URLs render through the same steps, to one doc however many pages it has;
    the renderer is stubbed (no browser)."""
    from inkbridge.core import render
    from test_joinpdf import paged_pdf

    calls = []

    async def fake_render(base_id, title, *, html=None, url=None, ready_selector=None):
        calls.append((title, html, url, ready_selector))
        cuts = [render.Cut(1000.0, "page"), render.Cut(19000.0, "h2")]
        return render.stamp_id(paged_pdf(3), base_id, title), cuts

    monkeypatch.setattr(render, "render_tall_pdf", fake_render)
    md = await bridge.push_document(None, markdown="# The Plan\n\n## One\n\n## Two", options=Options(ready_selector="#ok"))
    assert md.title == "The Plan" and md.tablet_paths == [f"/Inbox/The Plan · {md.doc_id}"]
    assert md.layout == {"layout": "tall", "pages": 3,
                         "cuts": [{"at_mm": 265, "by": "page"}, {"at_mm": 5027, "by": "h2"}]}
    assert calls[0][0] == "The Plan" and "<h1>The Plan</h1>" in calls[0][1] and calls[0][3] == "#ok"
    assert [d.source_kind for d in bridge.store.parts(md.doc_id)] == ["markdown"]

    html = await bridge.push_document("", html="<title>Page</title><p>x</p>", source_kind="artifact")
    assert html.title == "Page" and bridge.store.get(html.doc_id).source_kind == "artifact"
    url = await bridge.push_document(None, url="https://example.com/spec")
    doc = bridge.store.get(url.doc_id)
    assert url.title == "example.com spec" and (doc.source_kind, doc.source_ref) == ("url", "https://example.com/spec")
