"""MCP server (Streamable HTTP) exposing Ink Bridge to Claude conversations."""

from __future__ import annotations

import base64
import json
from dataclasses import asdict
from datetime import datetime, timezone

from mcp.server.mcpserver import Context, Image, MCPServer

from .config import get_settings
from .core.pipeline import NotOnTablet, get_bridge
from .core.sources import Options
from .uploads import get_uploads

MAX_IMAGES = 10

mcp = MCPServer(
    name="Ink Bridge",
    instructions=(
        "Ink Bridge puts documents on the user's reMarkable tablet and brings back their handwriting.\n\n"
        "Send sources, not PDFs: the server renders markdown and HTML to tall scrolling pages, the "
        "layout the tablet works best with. Send a PDF only when nothing else exists (a paper, a scan, "
        "a file the user gave you).\n\n"
        "Sending (keep the doc_id it returns):\n"
        "- Content in your context: push_document(markdown=... or html=...).\n"
        "- A file on disk, with a shell: create_upload(kind) and run its curl command. This is the way "
        "that saves your context, as the bytes never pass through it; for anything over ~50 KB, write "
        "it to a file first and send it this way.\n"
        "- An .rmdoc export: create_upload(kind=\"rmdoc\").\n\n"
        "Getting ink back: when the user says they are done, pull_document(doc_id). If a pull fails, "
        "tell the user the error; don't retry."
    ),
)


def _annotations(doc_id: str, lead: list | None = None) -> list:
    views, images = get_bridge().get_annotations(doc_id)
    if not views:
        return [f"No document {doc_id}. Check the ID with list_documents or list_returned."]
    body = views[0] if len(views) == 1 else {"parts": views}
    out: list = [*(lead or []), json.dumps(body, indent=2, ensure_ascii=False)]
    if not images:
        out.append(f"No pulled annotations for {doc_id} yet. Call pull_document once the user has annotated it.")
    out += [Image(path=p) for p in images[:MAX_IMAGES]]
    if len(images) > MAX_IMAGES:
        out.append(f"{len(images) - MAX_IMAGES} more strips not shown.")
    return out


def _since(value: str | None) -> float | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@mcp.tool()
async def push_document(
    title: str | None = None,
    html: str | None = None,
    markdown: str | None = None,
    pdf_base64: str | None = None,
    url: str | None = None,
    ready_selector: str | None = None,
    layout: str = "pages",
) -> dict:
    """Put content in /Inbox on the tablet. Returns {doc_id, title, tablet_paths, layout}; keep doc_id.

    Exactly one of markdown, html, url (a public page) or pdf_base64 (small PDFs only; files go
    through create_upload). title is optional: the content's own is used.

    Rendered content is one tall page, continuing on more pages of the same doc past ~5 m. In HTML,
    break-before: page starts a new page, data-break="prefer" marks a good place to continue, and
    break-inside: avoid keeps a block together. ready_selector waits for a CSS selector before
    rendering (JS charts, Mermaid).

    layout (PDFs): "tall" joins the pages of one flowing text that an export or print cut up; not
    for slides, scans or forms. The result's layout says what was done.
    """
    result = await get_bridge().push_document(
        title,
        html=html,
        markdown=markdown,
        pdf=base64.b64decode(pdf_base64) if pdf_base64 else None,
        url=url,
        options=Options(ready_selector=ready_selector, layout=layout),
        source_kind="artifact" if html else None,
    )
    return asdict(result)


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


@mcp.tool()
async def create_upload(ctx: Context, title: str | None = None, kind: str = "pdf",
                        ready_selector: str | None = None, layout: str = "pages") -> dict:
    """A one-time URL to send a file already on disk from a shell, so its bytes skip your context. Run
    the returned command with <file> replaced by the path; it prints push_document's result.

    kind: "markdown" or "html" (rendered; preferred), "pdf" (default), or "rmdoc" (a tablet export,
    pushed as it is, ink included; ink it already has is not counted as new). title, ready_selector
    and layout as for push_document.

    Errors print {"detail": ...}: 415 wrong kind, 400 unusable file, 410 expired, so ask for a new
    URL. Anything else (timeout, 409, 502): run the same command again; a URL that already pushed
    returns its result instead of pushing twice.
    """
    settings = get_settings()
    try:
        request = ctx.request_context.request
    except ValueError:  # called outside an HTTP request
        request = None
    base = settings.public_url or request_base_url(request)
    if not base:
        return {"error": "No base URL for uploads: set PUBLIC_URL, or call this over HTTP."}
    try:
        token, grant = get_uploads().create(title, kind, Options(ready_selector=ready_selector, layout=layout))
    except ValueError as e:
        return {"error": str(e)}
    url = f"{base}/upload/{token}"
    return {
        "upload_url": url,
        "command": f"curl -sS --fail-with-body -T <file> '{url}'",
        "expires_in_s": round(grant.expires - datetime.now(timezone.utc).timestamp()),
        "max_mb": settings.upload_max_mb,
    }


@mcp.tool()
async def poll_now() -> dict:
    """Pull every document the user moved to /Outbox, note new ink on tracked documents, then
    interpret the handwriting where enabled. For a document you pushed, prefer pull_document.

    Returns {pulled, failed, changed}: "changed" are tracked docs with new ink not yet pulled; a
    failed doc carries its error and retry_at (epoch seconds).
    """
    return asdict(await get_bridge().poll())


@mcp.tool()
async def list_returned(since: str | None = None) -> list[dict]:
    """History of pulls (Outbox and pull_document, external docs included) and failed pulls, newest
    first, with interpretation state and feedback summary. since: ISO date or datetime. For the docs
    on the tablet and whether they have new ink, use list_documents."""
    return get_bridge().list_returned(_since(since))


@mcp.tool()
async def get_annotations(doc_id: str) -> list:
    """State and feedback JSON for a document plus its annotated page strips, as last pulled.

    Offline (for newer ink, pull_document). Strips come with the pull; marks, notes and summary once
    "interpretation" is "done". A doc that failed to pull carries "failure".
    """
    return _annotations(doc_id)


@mcp.tool()
async def pull_document(doc_id: str, force: bool = False) -> list:
    """Fetch a document's current annotations from the tablet, wherever it is, and return them as
    get_annotations does: state and feedback JSON plus the annotated page strips as images.

    The doc stays where it is. If its ink has not changed since the last pull, nothing is fetched
    ("new": false); force=True pulls anyway. Interpretation into marks starts afterwards in the
    background, so it is usually "pending" here: read the strips yourself, placing each mark by the
    printed text it sits on or beside, and call get_annotations later for the marks.
    """
    bridge = get_bridge()
    try:
        outcomes = await bridge.pull_document(doc_id, force=force)
    except NotOnTablet as e:
        return [f"{e}. Annotations pulled earlier, if any, follow.", *_annotations(doc_id)]
    except LookupError:
        return [f"No document {doc_id}. Check the ID with list_documents."]
    return _annotations(doc_id, [json.dumps({"pulled": [asdict(o) for o in outcomes]}, ensure_ascii=False)])


@mcp.tool()
async def document_status(doc_id: str) -> list[dict]:
    """Where a document is on the tablet and whether it has ink not yet pulled, checked now.

    Per part: location (folder), on_tablet, has_new_ink, changed_pages (page numbers whose ink
    differs from the last pull), ink_changed_at (epoch seconds), status, interpretation.
    """
    return await get_bridge().document_status(doc_id)


@mcp.tool()
async def list_documents(changed_only: bool = False, limit: int = 20) -> list[dict]:
    """Documents on the tablet that Ink Bridge tracks, most recently active first, with the same
    fields as document_status (changed_pages is a count here). changed_only: only those with ink
    not yet pulled."""
    return await get_bridge().list_documents(changed_only=changed_only, limit=limit)


@mcp.tool()
async def remove_document(doc_id: str) -> dict:
    """Move a document (every part) to the tablet's trash, where the user can still restore it,
    and stop tracking it. Pulled annotations stay available. Only on the user's request."""
    try:
        return {"removed": await get_bridge().remove_document(doc_id)}
    except LookupError:
        return {"removed": [], "error": f"No document {doc_id}"}


@mcp.tool()
async def list_inbox() -> list[dict]:
    """Documents still in /Inbox on the tablet. To find a doc you pushed, use list_documents: the user
    may have moved it."""
    return await get_bridge().list_inbox()
