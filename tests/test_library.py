import pytest

from inkbridge.errors import Ambiguous, BadRequest, NotFound
from inkbridge.tablet.library import parse_time
from rmfixtures import line, notebook, rm_page, sample_pdf


@pytest.fixture
async def docs(bridge, tablet):
    """/Work/Plan and /Plan (notebooks), /Papers/Deep Nets (a tagged PDF), a pushed Spec, one in the trash."""
    out = {
        "work": await tablet.upload(notebook([rm_page([line([(0, 1), (2, 3)])]), None]), "Plan", "Work/2026"),
        "plan": await tablet.upload(notebook([None]), "Plan"),
        "nets": await tablet.t.upload_pdf(sample_pdf(text="Gradient flow matters"), "Deep Nets", "Papers"),
        "old": await tablet.upload(notebook([None]), "Old"),
    }
    await tablet.t.trash(out["old"])
    content = await tablet.content(out["nets"])
    await tablet.edit(out["nets"], content={**content, "tags": [{"name": "Read", "timestamp": 1}]})
    out["spec"] = (await bridge.pusher.push("Spec", pdf=sample_pdf())).uuid
    return out


async def test_references(bridge, docs):
    async def uuid(ref, **kw):
        return (await bridge.library.get(ref, **kw)).uuid

    doc_id = bridge.store.doc_ids()[docs["spec"]]
    assert await uuid(docs["nets"].upper()) == docs["nets"] and await uuid(doc_id) == docs["spec"]
    assert await uuid("deep nets") == docs["nets"] and await uuid("Spec") == docs["spec"]
    assert await uuid("/Work/2026/Plan") == docs["work"] and await uuid("/plan") == docs["plan"]
    assert await uuid("/Inbox/Spec") == docs["spec"]  # without the ID in its name
    with pytest.raises(Ambiguous, match="/Work/2026/Plan"):
        await uuid("Plan")
    for missing in ("Nope", "/Work/Nope", "Old", "rm-zzzzzz", "00000000-0000-0000-0000-000000000000"):
        with pytest.raises(NotFound):
            await uuid(missing)
    assert await uuid(docs["old"]) == docs["old"]  # by UUID, the trash too
    with pytest.raises(NotFound):
        await uuid("Work")
    folder = await uuid("/Work", folders=True)
    with pytest.raises(BadRequest, match="folder"):
        await uuid(folder)


async def names(bridge, query="", **kw):
    return [d["name"] for d in (await bridge.searcher.search(query, **kw))["documents"]]


async def test_listing_and_filters(bridge, docs, tablet):
    assert sorted(await names(bridge)) == ["Deep Nets", "Plan", "Plan", "Spec"]
    assert await names(bridge, folder="/Work") == ["Plan"]
    assert await names(bridge, folder="work", recursive=False) == ["2026"]  # its folders, in its own listing
    assert await names(bridge, tag="read") == ["Deep Nets"] and await names(bridge, kind="pdf", sort="name") == ["Deep Nets", "Spec"]
    assert sorted(await names(bridge, kind="folder")) == ["2026", "Inbox", "Papers", "Work"]
    assert await names(bridge, trashed=True) == ["Old"]
    page = await bridge.searcher.search(limit=3)
    assert page["total"] == 4 and page["next_offset"] == 3
    assert "next_offset" not in await bridge.searcher.search(limit=3, offset=3)
    for bad in ({"kind": "docx"}, {"sort": "size"}, {"within": ["ink"]}):
        with pytest.raises(BadRequest):
            await bridge.searcher.search(**bad)
    with pytest.raises(NotFound):
        await bridge.searcher.search(folder="/Nope")

    # What the user is looking at.
    await tablet.open(docs["work"], page=1)
    [top] = (await bridge.searcher.search(sort="opened", limit=1))["documents"]
    assert top["uuid"] == docs["work"] and top["last_page"] == 2 and top["opened"].startswith("2026-")
    assert await names(bridge, opened_since=parse_time("2026-01-01")) == ["Plan"]


async def test_search_by_name_and_text(bridge, docs):
    while await bridge.text_index.step():
        pass
    assert await names(bridge, "deep") == ["Deep Nets"]
    assert sorted(await names(bridge, "plan")) == ["Plan", "Plan"]
    assert await names(bridge, "2026 plan") == ["Plan"]  # the path counts
    found = await bridge.searcher.search("gradient FLOW")
    [doc] = found["documents"]
    assert doc["name"] == "Deep Nets" and "not_indexed" not in found
    assert doc["matches"][0]["in"] == "print" and doc["matches"][0]["page"] == 1
    assert "Gradient flow matters" in doc["matches"][0]["text"]
    assert await names(bridge, "gradient nothing") == []
    assert await names(bridge, "spec", within=["print"]) == ["Spec", "Deep Nets"]  # the printed words only

    await bridge.transcripts.put(docs["work"], 1, "ship the gradient thing")
    found = await bridge.searcher.search("gradient", within=["transcript"])
    assert [(d["uuid"], d["matches"][0]["page"]) for d in found["documents"]] == [(docs["work"], 1)]
    assert await names(bridge, within=["transcript"]) == ["Plan"]


async def test_search_says_what_is_not_indexed(bridge, docs):
    assert (await bridge.searcher.search("gradient"))["not_indexed"] == 4


async def test_restart_costs_no_blob_fetches(bridge, docs, cloud_fake):
    from fakes import transport
    from inkbridge.tablet.library import Library

    await bridge.library.list()
    t = transport(cloud_fake, bridge.store)
    assert len(await Library(t, bridge.store).list()) == 4
    assert t.blob_fetches == 0


async def test_what_a_trashed_folder_holds_is_trashed(bridge, tablet):
    u = await tablet.upload(notebook([None]), "Notes", "Old/Deep")
    await tablet.t.trash((await bridge.library.get("/Old", folders=True)).uuid)
    assert await bridge.library.list() == []
    assert [n.uuid for n in await bridge.library.list(trashed=True)] == [u]
    assert (await bridge.update(u, trashed=False, folder="/New"))["path"] == "/New/Notes"
