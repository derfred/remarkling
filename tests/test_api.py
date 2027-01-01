import base64

import pytest
from starlette.testclient import TestClient

from inkbridge import config
from inkbridge import bridge as bridge_module
from inkbridge.push.pusher import PushResult
from inkbridge.tablet.cloud import CloudError
from inkbridge.tablet.ink import NO_INK
from rmfixtures import line, rm_page, sample_pdf


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_healthz_is_open(client):
    assert (await client.get("/healthz")).json() == {"ok": True}


async def test_ready_means_the_database_answers(client, monkeypatch):
    assert (await client.get("/readyz")).json() == {"ok": True}

    def down():
        raise RuntimeError("connection refused to secret-host")

    monkeypatch.setattr(client.bridge.store, "ping", down)
    r = await client.get("/readyz")
    assert r.status_code == 503 and "secret-host" not in r.text
    assert (await client.get("/healthz")).status_code == 200  # alive all the same


def test_a_server_that_cannot_use_its_database_does_not_start(monkeypatch):
    monkeypatch.setattr(bridge_module, "_bridge", None)
    monkeypatch.setenv("DATABASE_URL", "mysql://h/db")
    config.get_settings.cache_clear()
    from inkbridge.server.app import create_app

    with pytest.raises(ValueError, match="DATABASE_URL must be"):
        with TestClient(create_app()):
            pass
    config.get_settings.cache_clear()


async def test_the_app_does_no_auth(client):
    """Access control is the infrastructure's job: no route asks for credentials."""
    assert (await client.get("/api/cache")).status_code == 200
    assert (await client.get("/api/docs/nope/pages")).status_code == 404  # reached the route


def test_mcp_endpoint(bridge):
    from inkbridge.server.app import create_app

    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}}
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(create_app()) as c:
        r = c.post("/mcp", json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert "Ink Bridge" in r.text


async def test_push_rejects_unknown_types(client):
    assert (await client.post("/api/docs", files={"file": ("x.bin", b"\x00\x01", "application/octet-stream")})).status_code == 415
    assert (await client.post("/api/docs", data={})).status_code == 400


def _upload_url(ready_selector=None, layout="pages", **kw):
    from inkbridge.push.sources import Options

    options = Options(ready_selector=ready_selector, layout=layout)
    token, _ = bridge_module.get_bridge().uploads.create(**{"title": "Spec", **kw}, options=options)
    return f"/upload/{token}"


async def test_upload_pdf_once(client):
    url = _upload_url()
    r = await client.put(url, content=sample_pdf())
    assert r.status_code == 200, r.text
    doc = client.bridge.store.get(r.json()["doc_id"])
    [row] = client.bridge.store._fetch("SELECT * FROM uploads")
    assert row["doc_id"] == doc.doc_id and row["claimed_at"] and url.rsplit("/", 1)[1] not in str(row)
    assert doc.title == "Spec" and doc.source_kind == "pdf" and doc.source_ref == "upload"
    assert r.json() == {"doc_id": doc.doc_id, "title": "Spec", "tablet_paths": [f"/Inbox/Spec · {doc.doc_id}"],
                        "layout": {"layout": "pages"}, "uuid": doc.rm_uuid, "ink_version": NO_INK}
    # Sent again (say curl timed out while the push went through): the same result, no second push.
    again = await client.put(url, content=sample_pdf())
    assert again.status_code == 200 and again.json() == r.json()
    assert len(await client.bridge.library.list()) == 1


async def test_upload_markdown_and_html(client, monkeypatch):
    calls = []

    async def fake_push(title, **kw):
        calls.append((title, kw))
        return PushResult("rm-aaaaaa", title, ["/Inbox/x"])

    monkeypatch.setattr(client.bridge.pusher, "push", fake_push)
    assert (await client.put(_upload_url(kind="markdown"), content="# Hi".encode())).status_code == 200
    r = await client.post(_upload_url(kind="html", ready_selector="#done"), content=b"\xef\xbb\xbf<p>x</p>")
    assert r.status_code == 200
    # The declared kind decides, not the Content-Type: a PDF grant refuses HTML.
    r = await client.put(_upload_url(), content=b"<p>x</p>", headers={"Content-Type": "text/html"})
    assert r.status_code == 415 and "not a PDF" in r.json()["detail"]
    assert (await client.put(_upload_url(kind="markdown"), content=b"\xff\xfe\x00")).status_code == 415
    assert [(t, type(kw["source"]).__name__, kw["options"].ready_selector) for t, kw in calls] == [
        ("Spec", "MarkdownSource", None), ("Spec", "HtmlSource", "#done")]
    assert calls[1][1]["source"].html == "<p>x</p>"  # BOM dropped


async def test_upload_and_push_rmdoc(client):
    from rmfixtures import notebook

    source = notebook([rm_page([line([(0, 300), (10, 310)])])])
    r = await client.put(_upload_url(kind="rmdoc"), content=source.to_zip())
    assert r.status_code == 200, r.text
    doc = client.bridge.store.get(r.json()["doc_id"])
    assert doc.title == "Spec" and doc.source_kind == "rmdoc"
    assert (await client.put(_upload_url(kind="rmdoc", title=""), content=source.to_zip())).json()["title"] == "Notes"
    assert (await client.put(_upload_url(kind="rmdoc"), content=sample_pdf())).status_code == 415

    r = await client.post("/api/docs", files={"file": ("notes.rmdoc", source.to_zip(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Notes"  # the document's own name, not the file's
    # Told apart by its bytes: no file name or type needed.
    r = await client.post("/api/docs", files={"file": ("shared-file", source.to_zip(), "application/zip")})
    assert r.status_code == 200, r.text
    assert r.json()["layout"] is None and r.json()["ink_version"] != NO_INK


async def test_push_and_upload_refuse_the_same_way(client):
    """415 for bytes that are not the kind they were sent as, 400 for bytes that are but are
    broken, whichever route and kind."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.metadata", "{}")  # a zip with a .metadata but no .content
    broken_rmdoc = buf.getvalue()
    cases = [
        ("pdf", "x.pdf", b"%PDF-1.7 not really", 400),
        ("rmdoc", "x.rmdoc", broken_rmdoc, 400),
        ("markdown", "x.md", b"\xff\xfe\x00", 415),
        ("rmdoc", "x.rmdoc", b"plain text", 415),
        ("pdf", "x.pdf", b"plain text", 415),
    ]
    for kind, name, data, status in cases:
        r = await client.post("/api/docs", files={"file": (name, data, "application/octet-stream")})
        assert r.status_code == status, (name, data, r.text)
        u = await client.put(_upload_url(kind=kind), content=data)
        assert u.status_code == status, (kind, data, u.text)
    assert (await client.put(_upload_url(), content=b"")).status_code == 400


async def test_push_size_limit(client, monkeypatch):
    monkeypatch.setenv("UPLOAD_MAX_MB", "0")
    config.get_settings.cache_clear()
    r = await client.post("/api/docs", files={"file": ("spec.pdf", sample_pdf(), "application/pdf")})
    assert r.status_code == 413


async def test_cloud_failure_is_a_502_and_the_url_can_be_retried(client):
    t, upload = client.bridge.transport, client.bridge.transport.upload_document

    async def fail(*args, **kw):
        raise CloudError("PUT root: 503")

    t.upload_document = fail
    url = _upload_url()
    r = await client.put(url, content=sample_pdf())
    assert r.status_code == 502 and "reMarkable cloud" in r.json()["detail"]
    assert client.bridge.store._fetch("SELECT * FROM docs") == []  # the failed push left nothing
    t.upload_document = upload
    r = await client.put(url, content=sample_pdf())
    assert r.status_code == 200, r.text


async def test_failed_upload_can_be_retried(client, monkeypatch):
    url = _upload_url()
    assert (await client.put(url, content=b"\x00\x01")).status_code == 415
    assert (await client.put(url, content=b"")).status_code == 400
    assert (await client.put(url, content=sample_pdf())).status_code == 200


async def test_upload_size_limit(client, monkeypatch):
    monkeypatch.setenv("UPLOAD_MAX_MB", "0")
    config.get_settings.cache_clear()
    assert (await client.put(_upload_url(), content=sample_pdf())).status_code == 413


async def test_bad_upload_tokens(client):
    assert (await client.put("/upload/nonsense", content=sample_pdf())).status_code == 403


async def test_upload_with_layout_tall(client):
    from test_joinpdf import paged_pdf

    r = await client.put(_upload_url(layout="tall"), content=paged_pdf(4))  # the grant holds the layout
    assert r.status_code == 200, r.text
    assert r.json()["layout"]["layout"] == "tall" and r.json()["layout"]["joined"] == 4
    assert (await client.put(_upload_url(), content=paged_pdf(2))).json()["layout"] == {"layout": "pages"}


async def test_push_with_layout(client):
    from test_joinpdf import paged_pdf

    r = await client.post("/api/docs", files={"file": ("x.pdf", paged_pdf(4), "application/pdf")}, data={"layout": "tall"})
    assert r.status_code == 200, r.text
    assert r.json()["layout"]["joined"] == 4
    r = await client.post("/api/docs", files={"file": ("x.pdf", paged_pdf(2), "application/pdf")}, data={"layout": "wide"})
    assert r.status_code == 400 and "layout must be" in r.json()["detail"]
    r = await client.post("/api/docs", files={"file": ("x.md", b"# Hi", "text/markdown")}, data={"layout": "tall"})
    assert r.status_code == 400 and "layout does not apply to markdown" in r.json()["detail"]


async def test_the_cloud_s_rate_limit_is_a_429_and_nothing_was_written(client, tablet, cloud_fake):
    pushed = (await client.post("/api/docs", json={"pdf_base64": _b64(sample_pdf()), "title": "Spec"})).json()
    url = f"/api/docs/{pushed['doc_id']}"
    cloud_fake.limit_headers = {"Retry-After": "4"}
    known, client.bridge.transport._known = client.bridge.transport._known, None
    cloud_fake.serve_root = [False]
    r = await client.get(url)  # with no older state to read from
    client.bridge.transport._known = known
    assert r.status_code == 429 and r.headers["retry-after"] == "4" and "reMarkable cloud" in r.json()["detail"]
    for served in ([False], [True, False]):  # finding the folder, then committing
        cloud_fake.serve_root = list(served)
        r = await client.post("/api/docs", json={"pdf_base64": _b64(sample_pdf()), "title": "Other"})
        assert r.status_code == 429 and [d.name for d in await tablet.t.listed()] == [f"Spec · {pushed['doc_id']}"]
    cloud_fake.serve_root = [True, True, False]  # the limit reached only after the commit
    assert (await client.post("/api/docs", json={"pdf_base64": _b64(sample_pdf()), "title": "Other"})).status_code == 200


async def test_reading_goes_on_while_the_cloud_refuses(client, cloud_fake):
    doc = {"pdf_base64": _b64(sample_pdf()), "title": "Spec"}
    url = f"/api/docs/{(await client.post('/api/docs', json=doc)).json()['doc_id']}"
    r = await client.get(url)
    assert "stale" not in r.json() and "x-tablet-as-of" not in r.headers
    cloud_fake.serve_root, asked = [False] * 50, cloud_fake.root_gets
    for path in ("", "/text", "/ink", "/strokes", "/pages", "/transcripts"):
        r = await client.get(url + path)
        stale = r.json()["stale"]
        assert r.status_code == 200 and "rate limit" in stale["why"] and r.headers["x-tablet-as-of"] == stale["as_of"]
    assert (await client.get("/api/docs")).json()["stale"]
    assert (await client.get(url + "/pages/1.png")).headers["x-tablet-as-of"]
    assert cloud_fake.root_gets == asked + 1  # refused once, it is left alone for a while
    assert (await client.patch(url, json={"name": "New"})).status_code == 429  # a write does not go by it


async def test_root_requests_per_call(client, cloud_fake):
    """The requests the cloud limits: a write must not make one after its commit."""
    doc = {"pdf_base64": _b64(sample_pdf()), "title": "Spec"}
    url = f"/api/docs/{(await client.post('/api/docs', json=doc)).json()['doc_id']}"

    async def cost(method, path, **kw):
        before = cloud_fake.root_gets
        r = await client.request(method, path, **kw)
        assert r.status_code == 200, r.text
        return cloud_fake.root_gets - before

    assert await cost("GET", url) == 1
    assert await cost("GET", url + "/strokes") == 1
    assert await cost("POST", "/api/docs", json=doc) == 2  # the folder, the commit
    assert await cost("PATCH", url, json={"name": "New"}) == 2  # the document, the commit
    assert await cost("PATCH", url, json={"folder": "/Inbox"}) == 3
    assert await cost("PATCH", url, json={"context": {"a": 1}}) == 1
    assert await cost("DELETE", url) == 2
