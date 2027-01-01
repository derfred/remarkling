import json
import time

import pymupdf
import pytest

from inkbridge.push import addpages, render
from inkbridge.errors import BadRequest, Conflict
from inkbridge.push.pusher import Target
from rmfixtures import line, notebook, rm_page, rmdoc, sample_pdf
from test_joinpdf import paged_pdf

OLD = {"lastModified": "1700000000000"}


@pytest.fixture
def rendered(monkeypatch):
    """The browser's part: markdown renders to one page with an answer area."""
    async def fake(base_id, title, *, html=None, url=None, ready_selector=None):
        return render.Rendered(sample_pdf(text="Added text"), render.PagePlan(1000),
                               [{"name": "A", "page": 0, "rect": [0, 0, 100, 100]}])

    monkeypatch.setattr(render, "render_tall_pdf", fake)


async def append(bridge, ref, markdown="# More"):
    return await bridge.pusher.push(markdown=markdown, target=Target(append_to=ref))


async def test_pages_are_added_after_the_ones_with_ink(bridge, tablet, rendered):
    u = await tablet.upload(rmdoc(paged_pdf(2), [rm_page([line([(0, 1), (2, 3)])]), None]), "Spec")
    await tablet.edit(u, **OLD)
    before = await bridge.library.get(u)
    result = await append(bridge, u)
    assert result.uuid == u and result.layout["added_pages"] == [3]
    node = await bridge.library.get(u)
    assert node.ink == before.ink and node.ink_version == before.ink_version
    assert node.content.pages[:2] == before.content.pages and node.content.pages[2][1] == 2
    content = await tablet.content(u)
    assert content["pageCount"] == 3
    text = await bridge.reader.text(node, "3")
    assert "Added text" in text["pages"][0]["print"]
    assert bridge.store.info_get(u)["areas"] == [{"name": "A", "page": 2, "rect": [0, 0, 100, 100]}]
    # Right away again: the last write was ours, not the user's.
    assert (await append(bridge, u)).layout["added_pages"] == [4]


async def test_a_pushed_pdf_never_opened_takes_pages_too(bridge, tablet, rendered):
    pushed = await bridge.pusher.push("Spec", pdf=sample_pdf())
    assert (await append(bridge, pushed.doc_id)).layout["added_pages"] == [2]
    assert len(await tablet.open(pushed.uuid)) == 2
    doc = await bridge.reader.document(await bridge.library.get(pushed.uuid))
    with pymupdf.open(stream=doc.pdf, filetype="pdf") as pdf:
        assert pdf.page_count == 2
    assert doc.files[f"{pushed.uuid}.pagedata"] == b"Blank\nBlank"


async def test_a_notebook_gets_a_page_of_typed_text(bridge, tablet):
    u = await tablet.upload(notebook([rm_page([line([(0, 1), (2, 3)])])]), "Notes")
    await tablet.edit(u, **OLD)
    await append(bridge, u, "Answer:\nyes")
    node = await bridge.library.get(u)
    assert (await bridge.reader.text(node))["pages"][1]["typed"].split() == ["Answer:", "yes"]
    with pytest.raises(BadRequest, match="text only"):
        await bridge.pusher.push(pdf=sample_pdf(), target=Target(append_to=u))


async def test_a_document_in_use_is_left_alone(bridge, tablet, rendered):
    u = await tablet.upload(rmdoc(sample_pdf(), [None]), "Spec")
    await tablet.edit(u, lastModified=str(int(time.time() * 1000)))
    with pytest.raises(Conflict, match="may be open"):
        await append(bridge, u)
    with pytest.raises(BadRequest, match="do not apply"):
        await bridge.pusher.push(markdown="x", target=Target(append_to=u, folder="/Work"))


async def test_ink_written_meanwhile_is_kept(bridge, tablet, rendered, cloud_fake, monkeypatch):
    """The tablet syncs between our read and our write: the pages are added to what is there then."""
    u = await tablet.upload(rmdoc(sample_pdf(), [None]), "Spec")
    await tablet.edit(u, **OLD)
    put_root, raced = bridge.transport._put_root, []

    async def racing(index, generation):
        if not raced:
            raced.append(await tablet.ink(u, rm_page([line([(0, 1), (2, 3)])])))
        return await put_root(index, generation)

    monkeypatch.setattr(bridge.transport, "_put_root", racing)
    await append(bridge, u)
    node = await bridge.library.get(u)
    assert list(node.ink) == raced and len(node.content.pages) == 2


def test_page_order_keys():
    assert addpages.next_index(["ba", "bc", "bb"]) == "bd"
    keys = ["ba"]
    for _ in range(80):
        keys.append(addpages.next_index(keys))
    assert keys == sorted(keys) and len(set(keys)) == len(keys)


def test_extend_the_older_formats():
    old = {"pages": ["a", "b"], "redirectionPageMap": [0, -1], "pageCount": 2, "originalPageCount": 1}
    new, ids = addpages.extend(old, 2, 1)
    assert new["pages"] == ["a", "b", *ids] and new["redirectionPageMap"] == [0, -1, 1, 2]
    assert new["pageCount"] == 4 and new["originalPageCount"] == 3 and old["pages"] == ["a", "b"]
    # No redirections: they are spelled out, or the old pages would read as blank ones.
    new, _ = addpages.extend({"cPages": {"pages": [{"id": "a"}, {"id": "x", "deleted": {"value": 1}}, {"id": "b"}]}}, 1, 2)
    pages = new["cPages"]["pages"]
    assert [p.get("redir", {}).get("value") for p in pages] == [0, None, 1, 2]
    with pytest.raises(BadRequest, match="open it"):
        addpages.extend({"pageCount": 1}, 1, None)
    assert json.dumps(new)


async def test_a_change_newer_than_the_remembered_state_is_seen(bridge, tablet, rendered):
    """The lookup may be some seconds old; whether the document is left alone is judged on the current one."""
    u = await tablet.upload(rmdoc(paged_pdf(2), [None, None]), "Spec")
    await tablet.edit(u, **OLD)
    bridge.transport.root_max_age = 10
    await bridge.library.get(u)
    await tablet.ink(u, rm_page([line([(0, 1), (2, 3)])]))
    with pytest.raises(Conflict, match="may be open"):
        await append(bridge, u)
    assert (await tablet.content(u))["pageCount"] == 2


async def test_pages_are_added_once_when_the_limit_is_reached_after_the_commit(bridge, tablet, cloud_fake, rendered):
    u = await tablet.upload(rmdoc(paged_pdf(2), [None, None]), "Spec")
    await tablet.edit(u, **OLD)
    cloud_fake.serve_root = [True, True, False]  # found, committed, then no more
    result = await append(bridge, u)
    assert result.layout["added_pages"] == [3] and result.ink_version
    cloud_fake.serve_root = []
    assert (await tablet.content(u))["pageCount"] == 3


async def test_pages_are_added_once_when_the_swap_s_answer_is_lost(bridge, tablet, cloud_fake, rendered):
    u = await tablet.upload(rmdoc(paged_pdf(2), [None, None]), "Spec")
    await tablet.edit(u, **OLD)
    bridge.transport.retry_delays = (0,)
    cloud_fake.lose_swap_answer = True
    assert (await append(bridge, u)).layout["added_pages"] == [3]
    assert (await tablet.content(u))["pageCount"] == 3


async def test_a_push_that_cannot_be_read_back_still_succeeded(bridge, tablet, cloud_fake, rendered, monkeypatch):
    u = await tablet.upload(rmdoc(paged_pdf(2), [None, None]), "Spec")
    await tablet.edit(u, **OLD)
    get, before = bridge.library.get, cloud_fake.generation

    async def fails(ref, **kw):
        if cloud_fake.generation > before:
            raise RuntimeError("gone")
        return await get(ref, **kw)

    monkeypatch.setattr(bridge.library, "get", fails)
    result = await append(bridge, u)
    assert result.layout["added_pages"] == [3] and result.ink_version is None
    pushed = await bridge.pusher.push("New", pdf=sample_pdf())
    assert pushed.uuid and pushed.ink_version is None and bridge.store.get(pushed.doc_id).status == "pushed"
