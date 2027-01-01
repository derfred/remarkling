"""MCP server (Streamable HTTP): a thin layer over InkBridge for agents that call tools.

Agents with a shell are better served by the HTTP API (routes.py, guide.md), which the instructions
point them to: files and images then skip their context, and they can wait for changes.
"""

from __future__ import annotations

import base64
import binascii
import functools
import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ..config import get_settings
from ..tablet.cloud import CloudError
from ..errors import BadRequest, Conflict, NotFound
from ..tablet import staleness
from ..tablet.library import parse_time
from ..push.pusher import Target
from ..bridge import get_bridge
from ..reading.reader import REGION_MAX, parse_pages
from ..document.renderer import PageNotFound
from ..push.sources import Options, PushError

MAX_IMAGES = 8
MAX_WAIT_S = 50.0  # clients time tool calls out

mcp = MCPServer(
    name="Ink Bridge",
    instructions=(
        "Ink Bridge is the user's reMarkable tablet: find and read any document on it, put documents "
        "there, read what they write by hand, and follow what changes. Handwriting comes as images: "
        "read it yourself.\n\n"
        "With a shell that reaches this server, prefer its HTTP API: GET <base>/api/guide (search gives "
        "the base as \"http\"). Files and images then skip your context, and a background curl on "
        "/api/changes can wait for the user to write.\n\n"
        "Documents go by uuid, rm-xxxxxx ID, path (/Work/Notes) or unique name. Send sources (markdown, "
        "html), not PDFs: they render to tall scrolling pages, the layout the tablet works best with. "
        "Files on disk go through create_upload.\n\n"
        "To get ink back: read(doc, what=\"ink\"); keep its \"version\" and pass it as since next time for "
        "only what is new. Never replace pages the user has written on: push a new version (replaces) or "
        "add pages (append_to). Store what you read of handwriting with transcribe. If a call "
        "fails, tell the user the error."
    ),
)

READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)


def tool(annotations: ToolAnnotations):
    """Register a tool whose caller mistakes and cloud failures come back as tool errors."""
    def register(fn):
        @functools.wraps(fn)
        async def run(*args, **kw):
            try:
                with staleness.watch():
                    return _marked(await fn(*args, **kw))
            except (BadRequest, Conflict, NotFound, PushError, PageNotFound, FileNotFoundError) as e:
                raise ToolError(str(e)) from e
            except (CloudError, httpx.TransportError) as e:
                raise ToolError(f"reMarkable cloud: {e}") from e

        mcp.tool(annotations=annotations)(run)
        return fn

    return register


def _marked(out: Any) -> Any:
    """A tool's answer, saying so if it is from an older state than it should be."""
    if isinstance(out, dict):
        return staleness.marked(out)
    if isinstance(out, list) and (at := staleness.as_of()):
        return [*out, f"This is the tablet as of {at}: {staleness.WHY}."]
    return out


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _first(value: str | None) -> str:
    """The first entry of a forwarded header; proxies chained behind each other append theirs."""
    return (value or "").split(",")[0].strip()


def request_base_url(request) -> str:
    """The base URL a client used to reach this app, as the proxy in front of it reports it.

    Through a public proxy that is the public URL; called through the Service, the Service URL. The
    Host header is checked by the MCP endpoint when MCP_ALLOWED_HOSTS is set; the forwarded
    headers come from whatever proxy the infrastructure puts in front.
    """
    if request is None:
        return ""
    h = request.headers
    host = _first(h.get("x-forwarded-host")) or h.get("host", "")
    if not host:
        return ""
    proto = _first(h.get("x-forwarded-proto")) or request.url.scheme
    prefix = _first(h.get("x-forwarded-prefix")).rstrip("/")
    return f"{proto}://{host}{prefix}"


def _request(ctx: Context):
    try:
        return ctx.request_context.request
    except ValueError:  # called outside an HTTP request
        return None


@tool(READ)
async def search(ctx: Context, query: str = "", within: list[str] | None = None, folder: str | None = None,
                 tag: str | None = None, type: str | None = None, modified_since: str | None = None,
                 opened_since: str | None = None, trashed: bool = False,
                 sort: Literal["modified", "opened", "name"] = "modified", limit: int = 20, offset: int = 0) -> dict:
    """Find documents by name, tag, folder or content; without query, list them. Every word must be
    in the name, or on one page. sort="opened", limit=1 is what the user is looking at (last_page).

    within: some of name, print, typed, highlight, transcript (default all); alone, e.g.
    ["highlight"], it finds every document that has some. Handwriting is found only where it was
    transcribed. folder includes its subfolders. type: notebook, pdf, epub or folder. since: ISO dates."""
    out = await get_bridge().searcher.search(
        query, within=within, folder=folder, tag=tag, kind=type,
        modified_since=parse_time(modified_since, "modified_since"),
        opened_since=parse_time(opened_since, "opened_since"), trashed=trashed, sort=sort,
        limit=max(1, min(limit, 200)), offset=max(0, offset))
    base = request_base_url(_request(ctx))
    return {**out, "http": f"{base}/api"} if base else out


@tool(READ)
async def read(doc: str, what: Literal["info", "text", "ink", "pages", "strokes"] = "info", pages: str | None = None,
               since: str | None = None, skip: int = 0) -> list:
    """Read a document.

    info: pages, ink version, tags, context, versions, transcripts' state.
    text: per page the printed and typed text, highlighted passages and transcripts.
    ink: what was written, as JSON regions (where, the printed text beside it, named answer areas) and an
    image of each. since: an ink version, for only what was added after it (older ink is drawn pale).
    strokes: every pen stroke and highlight the server has stored for the document, by first-seen time
    then write order, each with the time it was first seen and origin (sync | import); only the ones
    still there — erased or undone ones are not delivered here. since here is a time (ISO or epoch),
    not an ink version, because the tablet's files carry the order of the strokes, not their time.
    pages: images of whole pages, ink included; needs pages.

    pages: "1,3,5-8". At most 8 images come at a time: skip that many to go on."""
    bridge = get_bridge()
    if what == "info":
        return [_json(await bridge.info(doc))]
    node = await bridge.library.get(doc)
    if what == "text":
        return [_json(await bridge.reader.text(node, pages))]
    if what == "strokes":
        return [_json(bridge.reader.strokes(node, since=parse_time(since, "since")))]
    if what == "ink":
        found = await bridge.reader.ink(node, since, pages)
        which, images, total = await bridge.reader.strips(node, found, MAX_IMAGES, max(0, skip))
        out: list[Any] = [_json(found), *_labelled([f"page {w['page']}, {w['rect']}" for w in which], images)]
        shown = max(0, skip) + len(images)
        if shown < total:
            out.append(f"{total - shown} more regions: call again with skip={shown}.")
        return out
    return await _pages(node, pages, since, max(0, skip))


async def _pages(node, pages: str | None, since: str | None, skip: int) -> list:
    numbers = parse_pages(pages)
    if numbers is None:
        raise BadRequest('say which pages, e.g. pages="1-3"')
    reader = get_bridge().reader
    # Tall pages come in bands, each of a readable size.
    bands: list[tuple[int, float, float]] = []
    for n in numbers:
        renderer, number = await reader.page_renderer(node, n)
        height, top = renderer.pages[number - 1].height, 0.0
        while top < height and len(bands) < skip + MAX_IMAGES + 1:
            bottom = height if height - top < REGION_MAX * 1.4 else top + REGION_MAX
            bands.append((n, top, bottom))
            top = bottom
        if len(bands) > skip + MAX_IMAGES:
            break
    shown = bands[skip:skip + MAX_IMAGES]
    images = [await reader.png(node, n, top=a, bottom=b, since=since) for n, a, b in shown]
    out = _labelled([f"page {n}, {a:.0f} to {b:.0f} pt" for n, a, b in shown], images)
    if len(bands) > skip + MAX_IMAGES:
        out.append(f"More to see: call again with skip={skip + MAX_IMAGES}.")
    return out or ["No more pages."]


def _labelled(labels: list[str], images: list[bytes]) -> list:
    out: list[Any] = []
    for label, data in zip(labels, images):
        out += [label, Image(data=data, format="png")]
    return out


@tool(WRITE)
async def push(title: str | None = None, markdown: str | None = None, html: str | None = None,
               url: str | None = None, pdf_base64: str | None = None, folder: str | None = None,
               replaces: str | None = None, context: Any = None, append_to: str | None = None,
               ready_selector: str | None = None, layout: str = "pages") -> dict:
    """Put a document on the tablet, in /Inbox unless folder says otherwise. Keep the doc_id, and the
    ink_version to ask for ink since.

    Exactly one of markdown, html, url (a public page) or pdf_base64 (small PDFs only; files go through
    create_upload). Rendered content is one tall page, continuing on more pages past ~5 m. In HTML,
    break-before: page starts a page, data-break="prefer" marks a good place to continue, and
    data-answer="F4" on an element names an answer box: ink in it is reported under that name (HTML
    works in markdown too). ready_selector waits for a CSS selector (JS charts, Mermaid).

    replaces: the document this is a new version of (it stays). context: any JSON for whoever picks it up
    later: where it came from, what is being asked. append_to: add it as pages at the end of that
    document instead (a notebook takes markdown as plain text). layout="tall" joins a flowing PDF's pages."""
    try:
        pdf = base64.b64decode(pdf_base64, validate=True) if pdf_base64 else None
    except (binascii.Error, ValueError):
        raise BadRequest("pdf_base64 is not base64") from None
    result = await get_bridge().pusher.push(
        title, html=html, markdown=markdown, pdf=pdf, url=url,
        options=Options(ready_selector=ready_selector, layout=layout),
        target=Target(folder=folder or None, replaces=replaces or None, context=context, append_to=append_to or None))
    return asdict(result)


@tool(WRITE)
async def create_upload(ctx: Context, title: str | None = None, kind: str = "pdf", folder: str | None = None,
                        replaces: str | None = None, context: Any = None, append_to: str | None = None,
                        ready_selector: str | None = None, layout: str = "pages") -> dict:
    """A one-time URL to send a file already on disk from a shell, so its bytes skip your context. Run
    the returned command with <file> replaced by the path; it prints push's result.

    kind: "markdown" or "html" (rendered; preferred), "pdf" (default), or "rmdoc" (a tablet export,
    pushed as it is, ink included). The rest as for push.

    Errors print {"detail": ...}: 415 wrong kind, 400 unusable file, 410 expired, so ask for a new
    URL. Anything else (timeout, 409, 502): run the same command again; a URL that already pushed
    returns its result instead of pushing twice."""
    settings = get_settings()
    base = settings.public_url or request_base_url(_request(ctx))
    if not base:
        raise BadRequest("No base URL for uploads: set PUBLIC_URL, or call this over HTTP.")
    bridge = get_bridge()
    for ref in (replaces, append_to):  # better said now than after the upload
        if ref:
            await bridge.library.get(ref)
    target = Target(folder=folder or None, replaces=replaces or None, context=context, append_to=append_to or None)
    try:
        token, grant = bridge.uploads.create(title, kind, Options(ready_selector=ready_selector, layout=layout),
                                            target)
    except ValueError as e:
        raise BadRequest(str(e)) from e
    url = f"{base}/upload/{token}"
    return {
        "upload_url": url,
        "command": f"curl -sS --fail-with-body -T <file> '{url}'",
        "expires_in_s": round(grant.expires - datetime.now(timezone.utc).timestamp()),
        "max_mb": settings.upload_max_mb,
    }


@tool(WRITE)
async def update(doc: str, name: str | None = None, folder: str | None = None, tags: list[str] | None = None,
                 pinned: bool | None = None, restore: bool = False, replaces: str | None = None,
                 context: Any = None) -> dict:
    """Rename, move (folder; missing ones are created), tag (the whole list), pin or restore a document
    or folder, or set a document's context (any JSON, replacing what is there) and the document it
    replaces. Returns its info."""
    info = {k: v for k, v in (("replaces", replaces), ("context", context)) if v is not None}
    return await get_bridge().update(doc, name=name, folder=folder, tags=tags, pinned=pinned,
                                     trashed=False if restore else None, **info)


@tool(WRITE)
async def transcribe(doc: str, page: int, text: str = "", ink: str | None = None, kind: str = "text",
                     data: Any = None) -> dict:
    """Store your reading of a page's handwriting, so it can be searched and need not be read again.

    ink: the page's "ink" from the read it came from; new ink later marks the transcript stale. kind keeps
    different readings of a page apart (default "text"); data takes any JSON."""
    return await get_bridge().transcripts.put(doc, page, text, ink=ink, kind=kind, data=data, author="mcp")


@tool(ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True))
async def remove(doc: str) -> dict:
    """Move a document or folder to the tablet's trash, where the user can still restore it. Only on
    the user's request."""
    return await get_bridge().organiser.trash(doc)


@tool(READ)
async def changes(since: int | None = None, wait: float = 0, quiet: float = 0, doc: str | None = None,
                  folder: str | None = None, kinds: list[str] | None = None, own: bool = False,
                  limit: int = 50) -> dict:
    """What changed on the tablet after a cursor: {events, cursor}. Without since: a cursor for "from
    now on". Keep the cursor, and act on each event once.

    wait: seconds to wait for something, at most 50. quiet: hold events back that long and join ink written
    without a longer pause, so you get finished writing (use one value throughout). An ink event's "from" is
    the since to read it with. own includes changes made through this server. kinds (default all but opened):
    created, removed, trashed, restored, renamed, moved, ink, pages, content, tags, opened."""
    return await get_bridge().changes(since, wait=min(wait, MAX_WAIT_S), quiet=quiet, doc=doc, folder=folder,
                                      kinds=kinds, own=own, limit=max(1, min(limit, 500)))
