"""The agent API over HTTP: what the guide says works."""

import base64
import re

from inkbridge.push import render
from inkbridge.tablet.changes import KINDS
from rmfixtures import line, notebook, rm_page, sample_pdf


async def test_guide_names_every_route(client):
    r = await client.get("/api/guide")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert all(k in r.text for k in KINDS) and "{kinds}" not in r.text
    from inkbridge.server.routes import router

    for route in router.routes:
        if route.path == "/api/guide":
            continue
        tail = re.sub(r"\{\w+(:path)?\}", "", route.path.removeprefix("/api/docs/{doc}")).strip("/").split("/")[-1]
        assert tail in r.text, route.path


async def test_the_round_trip(client, tablet):
    bridge = client.bridge
    await bridge.feed.observe()
    cursor = (await client.get("/api/changes")).json()["cursor"]
    r = await client.post("/api/docs", files={"file": ("spec.pdf", sample_pdf(), "application/pdf")},
                          data={"title": "Spec", "folder": "/Work", "context": '{"thread": "t1"}'})
    assert r.status_code == 200, r.text
    pushed = r.json()
    doc = pushed["doc_id"]
    assert (await client.get(f"/api/docs/{doc}")).json()["context"] == {"thread": "t1"}

    page = await tablet.ink(pushed["uuid"], rm_page([line([(-200, 440), (100, 450)])]))
    await bridge.feed.observe()
    events = (await client.get("/api/changes", params={"since": cursor, "kind": "ink"})).json()["events"]
    assert [(e["doc_id"], e["from"]) for e in events] == [(doc, pushed["ink_version"])]
    ink = (await client.get(f"/api/docs/{doc}/ink", params={"since": events[0]["from"]})).json()
    [region] = ink["pages"][0]["regions"]
    assert "blast radius" in region["text"]
    r = await client.get(f"/api/docs/{doc}/pages/1.png",
                         params={"top": region["rect"][1] - 20, "bottom": region["rect"][3] + 20, "width": 600})
    assert r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert r.headers["content-disposition"].startswith("inline")

    r = await client.put(f"/api/docs/{doc}/pages/1/transcript",
                         json={"text": "why so small?", "ink": ink["pages"][0]["ink"], "by": "claude"})
    assert r.json()["stale"] is False
    found = (await client.get("/api/docs", params={"q": "so small", "in": "transcript"})).json()
    assert [d["doc_id"] for d in found["documents"]] == [doc]
    [t] = (await client.get(f"/api/docs/{doc}/transcripts")).json()["transcripts"]
    assert t["page_id"] == page and t["by"] == "claude"
    assert (await client.delete(f"/api/docs/{doc}/pages/1/transcript")).json() == {"deleted": 1}

    r = await client.patch(f"/api/docs/{doc}", json={"tags": ["Done"], "context": None})
    assert r.json()["tags"] == ["Done"] and "context" not in r.json()
    assert (await client.get("/api/docs", params={"path": "/Work/Spec"})).json()["documents"][0]["doc_id"] == doc
    assert (await client.delete(f"/api/docs/{doc}")).json()["trashed"] == pushed["uuid"]
    assert (await client.get("/api/docs", params={"folder": "/Work"})).json()["total"] == 0


async def test_push_as_json(client, monkeypatch):
    async def fake(base_id, title, **kw):
        return render.Rendered(sample_pdf(), render.PagePlan(1000), [])

    monkeypatch.setattr(render, "render_tall_pdf", fake)
    r = await client.post("/api/docs", json={"markdown": "# The plan\n", "context": {"a": 1}})
    assert r.status_code == 200 and r.json()["title"] == "The plan"
    r = await client.post("/api/docs", json={"pdf_base64": base64.b64encode(sample_pdf()).decode(), "title": "P",
                                             "replaces": r.json()["doc_id"]})
    assert r.status_code == 200, r.text
    added = await client.post(f"/api/docs/{r.json()['doc_id']}/pages", json={"markdown": "more"})
    assert added.status_code == 200 and added.json()["layout"]["added_pages"] == [2]
    for body, detail in (({"pdf_base64": "%%%"}, "base64"), ({"markdown": "x", "url": "http://x"}, "exactly one"),
                         ({"markdown": "x", "titel": "y"}, "titel"), ([], "object"), ({"markdown": 3}, "text"), ({}, "exactly one")):
        r = await client.post("/api/docs", json=body)
        assert r.status_code == 400 and detail in r.json()["detail"], (body, r.text)
    r = await client.post("/api/docs", content=b"{", headers={"content-type": "application/json"})
    assert r.status_code == 400


async def test_errors_have_one_shape(client, tablet):
    u = await tablet.upload(notebook([None]), "Notes")
    await tablet.upload(notebook([None]), "Same", "A")
    await tablet.upload(notebook([None]), "Same", "B")
    for status, method, path, kw in (
        (404, "get", "/api/docs/rm-zzzzzz", {}),
        (404, "get", f"/api/docs/{u}/ink?since=abc", {}),
        (404, "get", f"/api/docs/{u}/pages/7.png", {}),
        (404, "get", f"/api/docs/{u}/files/x.pdf", {}),
        (404, "get", "/api/docs?folder=/Nope", {}),
        (409, "get", "/api/docs/Same", {}),
        (409, "put", f"/api/docs/{u}/pages/1/transcript", {"json": {"text": "x"}}),
        (400, "get", "/api/docs?modified_since=yesterday", {}),
        (400, "get", "/api/docs?sort=size", {}),
        (400, "get", "/api/changes?since=99", {}),
        (422, "patch", f"/api/docs/{u}", {"json": {"titel": "x"}}),
        (415, "post", "/api/docs", {"files": {"file": ("x.bin", b"\x00", "application/octet-stream")}}),
    ):
        r = await getattr(client, method)(path, **kw)
        assert r.status_code == status and r.json()["detail"], (path, r.status_code, r.text)


async def test_downloads_and_rendering(client, tablet):
    import pymupdf

    from inkbridge.document.rmdoc import RmDoc

    r = await client.post("/api/docs", files={"file": ("spec.pdf", sample_pdf(), "application/pdf")})
    u = r.json()["uuid"]
    await tablet.ink(u, rm_page([line([(0, 300), (100, 400)])]))
    r = await client.get(f"/api/docs/{u}/rmdoc")
    assert RmDoc.from_zip(r.content).pdf and "filename*=UTF-8''spec" in r.headers["content-disposition"]
    r = await client.get(f"/api/docs/{u}/files/{u}.pdf")
    assert r.content[:5] == b"%PDF-" and r.headers["content-type"] == "application/pdf"
    [page] = (await client.get(f"/api/docs/{u}/pages")).json()["pages"]
    assert page["number"] == 1 and page["has_ink"] and page["pdf_page"] == 0
    r = await client.get(f"/api/docs/{u}/render.pdf")
    assert pymupdf.open(stream=r.content, filetype="pdf")[0].get_drawings()


async def test_previews_share_one_download_and_follow_changes(client, tablet):
    u = await tablet.t.upload_pdf(sample_pdf(), "Spec", "/")
    await client.get(f"/api/docs/{u}/pages")
    before = client.bridge.transport.blob_fetches
    first = (await client.get(f"/api/docs/{u}/pages/1.png?width=200")).content
    assert client.bridge.transport.blob_fetches == before
    await tablet.ink(u, rm_page([line([(0, 300), (300, 900)], width=30)]))
    assert (await client.get(f"/api/docs/{u}/pages/1.png?width=200")).content != first


async def test_stored_strokes_over_http(client, tablet):
    bridge = client.bridge
    u = await tablet.upload(notebook([None]), "Notes")
    await bridge.feed.observe()
    page = await tablet.ink(u, rm_page([line([(0, 0), (10, 5)])], highlights=[("hey", (1, 2, 30, 4))]))
    await bridge.feed.observe()
    r = await client.get(f"/api/docs/{u}/strokes")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["uuid"] == u and body["name"] == "Notes" and body["count"] == 2 and body["removed"] is False
    stroke, highlight = body["strokes"]  # in write order (the counter)
    assert (stroke["page"], stroke["page_id"], stroke["id"], stroke["kind"], stroke["origin"]) == \
        (1, page, "1:100", "stroke", "sync")
    assert stroke["at"].endswith("Z") and stroke["ink"] and "removed_at" not in stroke
    assert stroke["hidden"] is False and stroke["color"] == "black" and stroke["bbox"] == [0, 0, 10, 5]
    assert stroke["points"] == [[0, 0, 100, 0, 8, 0], [10, 5, 100, 0, 8, 0]]  # decoded from the binary payload
    assert (highlight["kind"], highlight["id"], highlight["text"], highlight["rects"]) == \
        ("highlight", "1:500", "hey", [[1, 2, 30, 4]])
    assert (await client.get(f"/api/docs/{u}/strokes", params={"since": stroke["at"]})).json()["count"] == 2
    assert (await client.get(f"/api/docs/{u}/strokes", params={"since": "2999-01-01T00:00:00Z"})).json()["count"] == 0
    assert (await client.get(f"/api/docs/{u}/strokes", params={"page": page})).json()["count"] == 2
    assert (await client.get(f"/api/docs/{u}/strokes", params={"page": 2})).status_code == 404
    # nothing new synced: nothing new stored
    await bridge.feed.observe()
    assert (await client.get(f"/api/docs/{u}/strokes")).json()["count"] == 2

    # an erased stroke stays stored, marked gone, and comes with removed=true
    await tablet.ink(u, rm_page([line([(0, 0), (10, 5)])]))
    await bridge.feed.observe()
    assert (await client.get(f"/api/docs/{u}/strokes")).json()["count"] == 1
    body = (await client.get(f"/api/docs/{u}/strokes", params={"removed": True})).json()
    assert body["removed"] is True and body["count"] == 2
    gone = next(s for s in body["strokes"] if s["id"] == "1:500")
    assert gone["removed_at"].endswith("Z")
