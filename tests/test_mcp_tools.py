import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inkbridge import config
from inkbridge.server import mcp_server
from inkbridge import bridge as bridge_module
from inkbridge.push import render
from inkbridge.server.mcp_server import mcp
from rmfixtures import line, notebook, rm_page, sample_pdf


def _blocks(result):
    return result[0] if isinstance(result, tuple) else getattr(result, "content", result)


async def call(name, **args):
    """(the first block as JSON, every block)."""
    blocks = _blocks(await mcp.call_tool(name, args))
    try:
        return json.loads(blocks[0].text), blocks
    except (ValueError, AttributeError):
        return None, blocks


def images(blocks):
    return [b for b in blocks if getattr(b, "type", "") == "image"]


async def test_tools_listed():
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == {"search", "read", "push", "create_upload", "update", "transcribe", "remove", "changes"}
    assert tools["search"].annotations.read_only_hint and tools["remove"].annotations.destructive_hint
    assert all(t.description for t in tools.values())
    from inkbridge.tablet.changes import KINDS
    assert all(k in tools["changes"].description for k in KINDS)


@pytest.fixture
def rendered(monkeypatch):
    async def fake(base_id, title, **kw):
        return render.Rendered(sample_pdf(), render.PagePlan(1000), [])

    monkeypatch.setattr(render, "render_tall_pdf", fake)


async def test_round_trip_through_tools(bridge, tablet, rendered):
    await bridge.feed.observe()
    cursor = (await call("changes"))[0]["cursor"]
    pushed, _ = await call("push", markdown="# Spec", context={"thread": 1}, folder="/Work")
    found, _ = await call("search", query="spec")
    assert found["documents"][0]["doc_id"] == pushed["doc_id"]

    await tablet.ink(pushed["uuid"], rm_page([line([(-200, 440), (100, 450)]), line([(0, 3000), (50, 3100)])]))
    await bridge.feed.observe()
    changed, _ = await call("changes", since=cursor, kinds=["ink"], wait=1)
    [event] = changed["events"]
    ink, blocks = await call("read", doc=pushed["doc_id"], what="ink", since=event["from"])
    assert len(ink["pages"][0]["regions"]) == 2 == len(images(blocks))
    info, _ = await call("read", doc=pushed["doc_id"])
    assert info["context"] == {"thread": 1} and info["ink"]["version"] == ink["version"]
    text, _ = await call("read", doc=pushed["doc_id"], what="text")
    assert "blast radius" in text["pages"][0]["print"]
    stored, _ = await call("transcribe", doc=pushed["doc_id"], page=1, text="yes", ink=ink["pages"][0]["ink"])
    assert stored["stale"] is False
    again, blocks = await call("read", doc=pushed["doc_id"], what="ink", since=ink["version"])
    assert again["pages"] == [] and not images(blocks)
    stored_strokes, _ = await call("read", doc=pushed["doc_id"], what="strokes")
    assert [s["id"] for s in stored_strokes["strokes"]] == ["1:100", "1:101"]
    assert all(s["at"].endswith("Z") and s["origin"] == "sync" and s["points"] for s in stored_strokes["strokes"])
    assert (await call("read", doc=pushed["doc_id"], what="strokes", since="2999-01-01T00:00:00Z"))[0]["count"] == 0

    await tablet.ink(pushed["uuid"], rm_page([line([(-200, 440), (100, 450)])]))  # 1:101 erased
    await bridge.feed.observe()
    erased, _ = await call("read", doc=pushed["doc_id"], what="strokes")  # MCP delivers only the ones still there
    assert [s["id"] for s in erased["strokes"]] == ["1:100"]

    v2, _ = await call("push", markdown="# Spec 2", replaces=pushed["doc_id"])
    assert (await call("read", doc=v2["doc_id"]))[0]["replaces"]["doc_id"] == pushed["doc_id"]
    moved, _ = await call("update", doc=pushed["doc_id"], folder="/Done", tags=["Read"])
    assert moved["folder"] == "/Done" and moved["context"] == {"thread": 1}
    assert (await call("remove", doc=pushed["doc_id"]))[0]["trashed"] == pushed["uuid"]
    assert (await call("update", doc=pushed["uuid"], restore=True))[0]["folder"] == "/"


async def test_images_come_a_few_at_a_time(bridge, tablet):
    u = await tablet.upload(notebook([rm_page([line([(0, 100 + 150 * i), (40, 110 + 150 * i)]) for i in range(10)])]), "Notes")
    _, blocks = await call("read", doc=u, what="ink")
    assert len(images(blocks)) == 8 and "skip=8" in blocks[-1].text
    _, blocks = await call("read", doc=u, what="ink", skip=8)
    assert len(images(blocks)) == 2 and getattr(blocks[-1], "type", "") == "image"


async def test_whole_pages_as_images(bridge, tablet):
    u = await tablet.t.upload_pdf(sample_pdf(height_pt=7000), "Tall", "/")
    _, blocks = await call("read", doc=u, what="pages", pages="1")
    assert len(images(blocks)) == 8 and "skip=8" in blocks[-1].text
    _, blocks = await call("read", doc=u, what="pages", pages="1", skip=8)
    assert len(images(blocks)) == 2 and blocks[0].text.startswith("page 1")


async def test_mistakes_are_tool_errors(bridge, tablet):
    u = await tablet.upload(notebook([None]), "Notes")
    for name, args, message in (
        ("read", {"doc": "rm-zzzzzz"}, "no document"),
        ("read", {"doc": u, "what": "pages"}, "which pages"),
        ("read", {"doc": u, "what": "pages", "pages": "4"}, "no page 4"),
        ("push", {"markdown": "x", "html": "y"}, "exactly one"),
        ("push", {"pdf_base64": "%"}, "base64"),
        ("transcribe", {"doc": u, "page": 1, "text": "x"}, "no ink"),
        ("changes", {"kinds": ["nope"]}, "unknown kind"),
        ("search", {"modified_since": "soon"}, "ISO date"),
        ("create_upload", {"kind": "docx"}, "kind must be"),
        ("create_upload", {"append_to": "rm-zzzzzz"}, "no document"),
    ):
        with pytest.raises(ToolError, match=message):
            await mcp.call_tool(name, args)


async def test_create_upload(bridge, client, monkeypatch, tmp_path):
    result, _ = await call("create_upload", title="Spec", folder="/Work", context={"a": 1})
    assert result["upload_url"].startswith("https://ink.test/upload/")
    assert result["command"].endswith(f"-T <file> '{result['upload_url']}'")
    assert 0 < result["expires_in_s"] <= 900
    r = await client.put(result["upload_url"].removeprefix("https://ink.test"), content=sample_pdf())
    assert r.json()["tablet_paths"][0].startswith("/Work/Spec")
    assert (await bridge.info(r.json()["doc_id"]))["context"] == {"a": 1}

    tall, _ = await call("create_upload", layout="tall")
    grant = bridge_module.get_bridge().uploads.claim(tall["upload_url"].rsplit("/", 1)[1])
    assert grant.options.layout == "tall" and grant.target.to_dict() == {}
    for args, message in (({"kind": "markdown", "layout": "tall"}, "layout does not apply to markdown"),
                          ({"layout": "wide"}, "layout must be")):
        with pytest.raises(ToolError, match=message):
            await mcp.call_tool("create_upload", args)
    # No PUBLIC_URL and no HTTP request to take the URL from.
    monkeypatch.setattr(mcp_server, "get_settings", lambda: config.Settings(data_dir=tmp_path, public_url=""))
    with pytest.raises(ToolError, match="PUBLIC_URL"):
        await mcp.call_tool("create_upload", {})


@pytest.mark.parametrize("headers,expected", [
    ({}, "http://testserver/upload/"),  # called through the Service: its own URL
    ({"X-Forwarded-Proto": "https", "X-Forwarded-Host": "ink.example.com"}, "https://ink.example.com/upload/"),
    ({"X-Forwarded-Proto": "https, http", "X-Forwarded-Host": "ink.example.com, inner",
      "X-Forwarded-Prefix": "/remarkling/"}, "https://ink.example.com/remarkling/upload/"),
])
def test_create_upload_url_comes_from_the_request(bridge, monkeypatch, headers, expected):
    from starlette.testclient import TestClient

    monkeypatch.delenv("PUBLIC_URL")
    config.get_settings.cache_clear()
    from inkbridge.server.app import create_app

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "create_upload", "arguments": {"title": "Spec"}}}
    with TestClient(create_app()) as client:
        r = client.post("/mcp", json=body, headers={
            "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18", **headers})
    assert r.status_code == 200, r.text
    body = r.json() if r.headers["content-type"].startswith("application/json") else json.loads(
        next(line[5:] for line in r.text.splitlines() if line.startswith("data:")))
    result = json.loads(body["result"]["content"][0]["text"])
    assert result["upload_url"].startswith(expected), result
    assert bridge_module.get_bridge() is bridge


async def test_answers_from_an_older_state_say_so(bridge, tablet, cloud_fake):
    u = await tablet.upload(notebook([rm_page([line([(0, 1), (2, 3)])])]), "Notes")
    assert "stale" not in (await call("search", query="notes"))[0]
    cloud_fake.serve_root = [False] * 9
    found, _ = await call("search", query="notes")
    assert found["documents"][0]["uuid"] == u and "rate limit" in found["stale"]["why"]
    info, blocks = await call("read", doc=u)
    assert info["uuid"] == u and blocks[-1].text.startswith(f"This is the tablet as of {found['stale']['as_of'][:10]}")
    with pytest.raises(ToolError, match="try again in"):
        await call("update", doc=u, pinned=True)
