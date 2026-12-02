"""The agent-facing HTTP API under /api: find, read, push, change and follow documents.

Agents' instructions for it are guide.md, served at /api/guide. The MCP tools are a thin layer over
the same InkBridge methods.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from dataclasses import asdict
from pathlib import Path, PurePath
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import UploadFile
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from ..config import get_settings
from ..push import sources
from ..tablet.changes import KINDS
from ..errors import BadRequest
from ..tablet.library import parse_time
from ..push.pusher import Target
from ..bridge import get_bridge
from ..document.renderer import PageNotFound
from .files import download_name, file_response
from ..push.uploads import UploadError

GUIDE = (Path(__file__).parent / "guide.md").read_text().replace("{kinds}", ", ".join(KINDS))

router = APIRouter(prefix="/api")


def words(value: str | None) -> list[str] | None:
    """A comma list as its items; None for none."""
    return [w for w in (v.strip() for v in (value or "").split(",")) if w] or None


@router.get("/guide", response_class=PlainTextResponse)
def guide():
    """How to use this API, for agents (Markdown)."""
    return PlainTextResponse(GUIDE, media_type="text/markdown")


# --- find -------------------------------------------------------------------------------------


@router.get("/docs")
async def search(
    q: str = "", path: str | None = None, folder: str | None = None, recursive: bool = True,
    tag: str | None = None, type: str | None = None, modified_since: str | None = None,
    opened_since: str | None = None, trashed: bool = False, sort: str = "modified",
    in_: str | None = Query(None, alias="in"),
    limit: int = Query(20, ge=1, le=500), offset: int = Query(0, ge=0),
):
    return await get_bridge().searcher.search(
        q, within=words(in_), path=path, folder=folder, recursive=recursive, tag=tag, kind=type,
        modified_since=parse_time(modified_since, "modified_since"),
        opened_since=parse_time(opened_since, "opened_since"), trashed=trashed, sort=sort, limit=limit, offset=offset)


@router.get("/docs/{doc}")
async def info(doc: str):
    return await get_bridge().info(doc)


# --- read -------------------------------------------------------------------------------------


async def _node(doc: str):
    return await get_bridge().library.get(doc)


@router.get("/docs/{doc}/text")
async def text(doc: str, pages: str | None = None):
    return await get_bridge().reader.text(await _node(doc), pages)


@router.get("/docs/{doc}/ink")
async def ink(doc: str, since: str | None = None, pages: str | None = None, detail: str = "regions"):
    return await get_bridge().reader.ink(await _node(doc), since, pages, detail)


@router.get("/docs/{doc}/pages")
async def pages(doc: str):
    """Every page as rendered, in tablet order: number, page ID, the PDF page behind it, ink, size in points."""
    renderer = await get_bridge().reader.renderer(await _node(doc))
    return {"pages": [p.as_dict() for p in renderer.pages]}


@router.get("/docs/{doc}/pages/{page}.png")
async def page_png(doc: str, page: str, width: int | None = Query(None, ge=32, le=4000),
                   top: float | None = None, bottom: float | None = None, ink: bool = True, since: str | None = None):
    node = await _node(doc)
    png = await get_bridge().reader.png(node, page, width=width, top=top, bottom=bottom, ink=ink, since=since)
    return file_response(png, download_name(node.name, node.uuid, f" p{page}.png"), inline=True,
                         cache="private, max-age=60")


@router.get("/docs/{doc}/render.pdf")
async def render_pdf(doc: str):
    """The whole document rendered with its ink."""
    node = await _node(doc)
    renderer = await get_bridge().reader.renderer(node)
    try:
        pdf = await asyncio.to_thread(renderer.pdf)
    except PageNotFound as e:
        raise HTTPException(404, str(e)) from e
    return file_response(pdf, download_name(node.name, node.uuid, " (rendered).pdf"))


@router.get("/docs/{doc}/rmdoc")
async def rmdoc(doc: str):
    """The whole document as an .rmdoc (zip): the original PDF/EPUB, metadata and page strokes."""
    node = await _node(doc)
    files = await get_bridge().reader.document(node)
    return file_response(files.to_zip(), download_name(node.name, node.uuid, ".rmdoc"))


@router.get("/docs/{doc}/files/{name:path}")
async def file(doc: str, name: str):
    """One file of a document, by its name in the document index ("<uuid>.pdf", "<uuid>/<page>.rm")."""
    node = await _node(doc)
    entry = node.files.get(name.removeprefix(node.uuid)) if name.startswith(node.uuid) else None
    if entry is None:
        raise HTTPException(404, f"{node.name!r} has no file {name}")
    return file_response(await get_bridge().reader.blob(entry), download_name(node.name, node.uuid, name))


# --- push -------------------------------------------------------------------------------------


async def read_push(request: Request) -> tuple[dict[str, Any], sources.Source, dict[str, Any]]:
    """A push request, JSON or multipart: (its fields, its source, Pusher.push arguments)."""
    limit = get_settings().upload_max_mb * 2**20
    if int(request.headers.get("content-length") or 0) > limit * 1.4 + 2**20:  # base64 is a third larger
        raise UploadError(413, f"larger than {get_settings().upload_max_mb} MB")
    if request.headers.get("content-type", "").split(";")[0].strip() == "application/json":
        try:
            body = await request.json()
        except ValueError:
            raise BadRequest("the body is not JSON") from None
        if not isinstance(body, dict):
            raise BadRequest("the body must be a JSON object")
        pdf = body.get("pdf_base64")
        try:
            pdf = base64.b64decode(pdf, validate=True) if pdf else None
        except (binascii.Error, ValueError, TypeError):
            raise BadRequest("pdf_base64 is not base64") from None
        content = {k: body.get(k) for k in ("markdown", "html", "url")}
        if bad := [k for k, v in content.items() if v is not None and not isinstance(v, str)]:
            raise BadRequest(f"{', '.join(bad)} must be text")
        return body, sources.from_args(pdf=pdf, **content), {}
    form = await request.form()
    body = {k: v for k, v in form.items() if isinstance(v, str)}
    if isinstance(body.get("context"), str) and body["context"]:
        try:
            body["context"] = json.loads(body["context"])
        except ValueError:
            pass  # plain text
    upload = form.get("file")
    if isinstance(upload, UploadFile):
        data = await upload.read(limit + 1)
        if len(data) > limit:
            raise UploadError(413, f"file larger than {get_settings().upload_max_mb} MB")
        source = sources.from_bytes(data, filename=upload.filename, content_type=upload.content_type)
        return body, source, {"default_title": PurePath(upload.filename or "").stem, "source_ref": upload.filename}
    if body.get("url"):
        return body, sources.UrlSource(body["url"]), {}
    raise HTTPException(400, "send a file or a url")


FIELDS = {"title", "folder", "replaces", "context", "ready_selector", "layout"}
CONTENT = {"file", "url", "markdown", "html", "pdf_base64"}


async def push(request: Request, append_to: str | None = None) -> dict[str, Any]:
    body, source, kw = await read_push(request)
    unknown = body.keys() - FIELDS - CONTENT
    if unknown:
        raise BadRequest(f"unknown field {', '.join(sorted(unknown))}; there are {', '.join(sorted(FIELDS | CONTENT))}")
    options = sources.Options(ready_selector=body.get("ready_selector") or None, layout=body.get("layout") or "pages")
    target = Target(folder=body.get("folder") or None, replaces=body.get("replaces") or None,
                    context=body.get("context"), append_to=append_to)
    return asdict(await get_bridge().pusher.push(body.get("title"), source=source, options=options, target=target, **kw))


@router.post("/docs")
async def push_document(request: Request):
    """Push a document: multipart (file or url, plus the options) or JSON. See /api/guide."""
    return await push(request)


@router.post("/docs/{doc}/pages")
async def add_pages(doc: str, request: Request):
    """Add content at the end of a document: as POST /api/docs, without folder, replaces and context."""
    return await push(request, append_to=doc)


# --- change -----------------------------------------------------------------------------------


class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    folder: str | None = None
    tags: list[str] | None = None
    pinned: bool | None = None
    trashed: bool | None = None
    context: Any = None
    replaces: str | None = None


@router.patch("/docs/{doc}")
async def update(doc: str, body: Update):
    """Change what is given; a context or replaces of null clears it."""
    given = body.model_dump(exclude_unset=True)
    return await get_bridge().update(doc, **given)


@router.delete("/docs/{doc}")
async def trash(doc: str):
    """Move a document or folder to the tablet's trash."""
    return await get_bridge().organiser.trash(doc)


# --- transcripts ------------------------------------------------------------------------------


class Transcript(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = ""
    ink: str | None = None
    kind: str = "text"
    data: Any = None
    by: str | None = None


@router.put("/docs/{doc}/pages/{page}/transcript")
async def put_transcript(doc: str, page: str, body: Transcript):
    return await get_bridge().transcripts.put(doc, page, body.text, ink=body.ink, kind=body.kind, data=body.data,
                                             author=body.by)


@router.delete("/docs/{doc}/pages/{page}/transcript")
async def delete_transcript(doc: str, page: str, kind: str = "text"):
    return {"deleted": await get_bridge().transcripts.delete(doc, page, kind)}


@router.get("/docs/{doc}/transcripts")
async def transcripts(doc: str, kind: str | None = None):
    return await get_bridge().transcripts.list(doc, kind)


# --- screen -----------------------------------------------------------------------------------

# The live stream's frame rate cap: the tablet's own updates come much faster while the user writes.
LIVE_MIN_INTERVAL_S = 0.25


@router.get("/screen")
async def screen(after: int | None = None, wait: float = Query(25, ge=0, le=50)):
    """The tablet's screen while the user shares it: its size, rotation, pen position and seq.
    404 when nothing is shared. See /api/guide."""
    s = get_bridge().screen
    frame = await (s.next_frame(after, wait) if after is not None else s.frame())
    return {**frame.info(), **s.status()}


@router.get("/screen.png")
async def screen_png(after: int | None = None, wait: float = Query(25, ge=0, le=50)):
    """The tablet's screen as a PNG; with after=<seq>, once it changes (or after wait seconds)."""
    s = get_bridge().screen
    frame = await (s.next_frame(after, wait) if after is not None else s.frame())
    return Response(frame.png, media_type="image/png", headers={
        "Cache-Control": "no-store", "X-Screen-Seq": str(frame.seq),
        "X-Screen-Cursor": ",".join(map(str, frame.cursor)) if frame.cursor else "",
    })


@router.get("/screen/live")
async def screen_live():
    """The tablet's screen as a live image stream (multipart/x-mixed-replace): open it in a browser."""
    frames = get_bridge().screen.frames()
    first = await anext(frames)  # errors (not sharing) as a normal response, before streaming starts

    async def parts():
        frame = first
        try:
            while True:
                yield (b"--frame\r\nContent-Type: image/png\r\nContent-Length: " + str(len(frame.png)).encode()
                       + b"\r\n\r\n" + frame.png + b"\r\n")
                await asyncio.sleep(LIVE_MIN_INTERVAL_S)
                frame = await anext(frames)
        except StopAsyncIteration:
            return
        finally:
            await frames.aclose()

    return StreamingResponse(parts(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@router.get("/screen/status")
def screen_status():
    """Whether a screen share session is up, without starting one."""
    return get_bridge().screen.status()


# --- follow -----------------------------------------------------------------------------------


@router.get("/changes")
async def changes(since: int | None = None, wait: float = 0, quiet: float = 0, doc: str | None = None,
                  folder: str | None = None, kind: str | None = None, own: bool = False,
                  limit: int = Query(100, ge=1, le=1000)):
    """What changed on the tablet after a cursor. See /api/guide."""
    return await get_bridge().changes(since, wait=wait, quiet=quiet, doc=doc, folder=folder,
                                      kinds=words(kind), own=own, limit=limit)
