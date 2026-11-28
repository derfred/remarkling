"""HTTP entry point: FastAPI routes for iPhone Shortcuts plus the MCP endpoint at /mcp.

The app does no authentication: whoever can reach it can use it. Access control belongs to the
infrastructure in front of it (ingress auth, NetworkPolicy, a mesh), split by path:
  /mcp                       MCP realm (claude.ai connector)
  /api/, /push, /poll         API realm (web UI, Shortcuts, REST)
  /upload/<token>             upload realm: the one-time token is the credential (see uploads.py),
                              so it must be reachable without the API realm's auth
  /docs, /redoc, /openapi.json the API's schema; no data
  /healthz, /, /ui/           no data; the UI's calls go to /api/
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path, PurePath
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles

from .config import get_settings
from .core.explorer import KINDS, CacheSnapshot
from .core.pipeline import get_bridge
from .core.renderer import PageNotFound, Renderer
from .core import sources
from .core.cloud import CloudError, RemoteDoc
from .mcp_server import mcp
from .uploads import UploadError, get_uploads

UI_DIR = Path(__file__).parent / "web"


class UIFiles(StaticFiles):
    """Vite fingerprints everything under assets/, so those can be cached for good; index.html never."""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        immutable = PurePath(full_path).parent.name == "assets"
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return response


# Types browsers know but mimetypes may not; everything else is application/octet-stream.
FILE_TYPES = {".pdf": "application/pdf", ".epub": "application/epub+zip", ".json": "application/json",
              ".metadata": "application/json", ".content": "application/json", ".pagedata": "text/plain",
              ".rmdoc": "application/zip", ".rm": "application/octet-stream"}  # not RealMedia


def download_name(visible_name: str, doc_uuid: str, name: str) -> str:
    """Name a file after its document: <uuid>.pdf -> Spec.pdf, <uuid>/<page>.rm -> Spec <page>.rm."""
    rest = name.removeprefix(doc_uuid)
    if rest.startswith("/"):
        rest = " " + rest[1:].replace("/", " ")
    base = "".join(c for c in visible_name if c not in '/\\:*?"<>|' and c >= " ").strip() or doc_uuid
    return base + rest


def file_response(data: bytes, filename: str, inline: bool = False, cache: str = "private, no-store") -> Response:
    suffix = PurePath(filename).suffix.lower()
    ctype = FILE_TYPES.get(suffix) or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    # filename= for old clients (ASCII only), filename*= (RFC 6266) for the real name.
    ascii_name = filename.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
    disposition = (f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; "
                   f"filename*=UTF-8''{quote(filename, safe='')}")
    return Response(data, media_type=ctype, headers={"Content-Disposition": disposition, "Cache-Control": cache})


class RenderCache:
    """Renderers of recently viewed documents, so a page of previews downloads the document once.

    Entries live `ttl` seconds: previews may lag the tablet by that much. Full downloads bypass it.
    """

    def __init__(self, ttl: float = 120, size: int = 4):
        self.ttl, self.size = ttl, size
        self._items: dict[str, tuple[float, Renderer]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, uuid: str, fresh: bool = False) -> Renderer:
        lock = self._locks.setdefault(uuid, asyncio.Lock())
        async with lock:  # concurrent previews of one document share one download
            hit = self._items.get(uuid)
            if hit and not fresh and hit[0] > time.monotonic():
                return hit[1]
            try:
                rmdoc = await get_bridge().transport.download(RemoteDoc(uuid, "", ""))
            except FileNotFoundError as e:
                raise HTTPException(404, "no such document") from e
            rm_width = get_settings().rm_page_width_units
            renderer = await asyncio.to_thread(Renderer, rmdoc, rm_width)
            self._items.pop(uuid, None)
            self._items[uuid] = (time.monotonic() + self.ttl, renderer)
            while len(self._items) > self.size:
                oldest = next(iter(self._items))
                del self._items[oldest]
                self._locks.pop(oldest, None)
            return renderer


def _mcp_app():
    settings = get_settings()
    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=settings.mcp_allowed_hosts,
                                  allowed_origins=[f"https://{h}" for h in settings.mcp_allowed_hosts]
                                  + ["https://claude.ai"])
        if settings.mcp_allowed_hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    return mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=security,
                                   stateless_http=True, host="0.0.0.0")


def _raise_http(e: BaseException):
    """Raise the HTTP error for a failed push (see `_http_error`), or `e` itself if it has none."""
    err = _http_error(e) if isinstance(e, Exception) else e
    if err is e:
        raise e
    raise err from e


def _http_error(e: Exception) -> Exception:
    """The HTTP error for a failed push, the same for every route and kind: 415 for a file that is
    not the kind it was sent as, 400 for one that is but cannot be used, 413 for one too large,
    502 when the reMarkable cloud failed (worth a retry). Anything else stays a 500."""
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, UploadError):
        return HTTPException(e.status, str(e))
    if isinstance(e, sources.WrongKind):
        return HTTPException(415, str(e))
    if isinstance(e, ValueError):  # a PushError, or content a renderer could not use
        return HTTPException(400, f"unusable file: {e}" if not isinstance(e, sources.PushError) else str(e))
    if isinstance(e, (CloudError, httpx.TransportError)):
        return HTTPException(502, f"reMarkable cloud: {e}")
    return e


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        yield
    await get_bridge().aclose()


def create_app() -> FastAPI:
    mcp_app = _mcp_app()
    app = FastAPI(title="Ink Bridge", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "interpretation": "on" if get_settings().anthropic_api_key else "off"}

    @app.post("/poll")
    async def poll():
        result = await get_bridge().poll()
        return {
            "count": len(result.pulled),
            "titles": [d.title for d in result.pulled],
            "trilium_url": result.pulled[0].trilium_url if result.pulled else None,
            "failed": [{"title": f.title, "stage": f.stage, "error": f.error} for f in result.failed],
        }

    @app.post("/push")
    async def push(
        file: UploadFile | None = File(None),
        url: str | None = Form(None),
        title: str | None = Form(None),
        ready_selector: str | None = Form(None),
        layout: str = Form("pages"),
    ):
        """A file (PDF, HTML, Markdown or .rmdoc, told apart by its bytes, type and name) or a url.
        ready_selector (rendered kinds) and layout (PDFs) as for push_document; refused (400) for
        kinds they do not apply to. Returns {doc_id, title, tablet_paths, layout}, as every push does."""
        if file is None and not url:
            raise HTTPException(400, "send a file or a url")
        try:
            if file is None:
                kw = {"source": sources.UrlSource(url), "source_kind": "url"}
            else:
                limit = get_settings().upload_max_mb * 2**20
                data = await file.read(limit + 1)
                if len(data) > limit:
                    raise UploadError(413, f"file larger than {get_settings().upload_max_mb} MB")
                kw = {
                    "source": sources.from_bytes(data, filename=file.filename, content_type=file.content_type),
                    "default_title": PurePath(file.filename or "").stem,
                    "source_ref": file.filename,
                }
            options = sources.Options(ready_selector=ready_selector or None, layout=layout)
            result = await get_bridge().push_document(title, options=options, **kw)
        except Exception as e:
            _raise_http(e)
        return asdict(result)

    @app.api_route("/upload/{token}", methods=["PUT", "POST"])
    async def upload(token: str, request: Request):
        """The body of a create_upload URL: a PDF, HTML, Markdown or .rmdoc file, e.g. `curl -T spec.pdf <url>`.

        Sent again after it went through, it returns the same result and pushes nothing."""
        uploads = get_uploads()
        try:
            grant = uploads.claim(token)
        except UploadError as e:
            raise HTTPException(e.status, str(e)) from e
        if grant.result is not None:
            return grant.result
        try:
            limit = get_settings().upload_max_mb * 2**20
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > limit:
                    raise UploadError(413, f"upload larger than {get_settings().upload_max_mb} MB")
            source = sources.from_bytes(bytes(body), grant.kind)
            result = await get_bridge().push_document(
                grant.title, source=source, options=grant.options, source_ref="upload",
            )
        except BaseException as e:
            uploads.release(grant)  # nothing is left on the tablet: a failed push undoes itself
            _raise_http(e)
        out = asdict(result)
        uploads.complete(grant, result.doc_id, out)
        return out

    # --- cache explorer: read-only REST API under /api/cache, web UI at /ui ---------------------

    def snapshot() -> CacheSnapshot:
        return CacheSnapshot(get_bridge().store)

    @app.get("/api/cache")
    def cache_summary():
        return snapshot().summary()

    @app.post("/api/cache/sync")
    async def cache_sync():
        return await get_bridge().transport.sync()

    @app.get("/api/cache/library")
    def cache_library():
        return {"items": snapshot().library()}

    @app.get("/api/cache/library/{uuid}")
    def cache_node(uuid: str):
        detail = snapshot().node_detail(uuid)
        if detail is None:
            raise HTTPException(404, "not in the cached library")
        return detail

    @app.get("/api/cache/blobs")
    def cache_blobs(
        kind: str | None = Query(None, pattern="^(" + "|".join(KINDS) + ")$"),
        q: str = "",
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ):
        return snapshot().blob_list(kind, q, limit, offset)

    @app.get("/api/cache/blobs/{key:path}")
    def cache_blob(key: str):
        detail = snapshot().blob_detail(key)
        if detail is None:
            raise HTTPException(404, "no such cache entry")
        return detail

    # --- downloads: a document's files, fetched from the cloud, not the cache -----------------

    async def visible_name(uuid: str) -> str:
        node = snapshot().nodes.get(uuid)
        if node is not None and node.metadata is not None:
            return node.name
        try:
            meta = json.loads(await get_bridge().transport.download_file(uuid, f"{uuid}.metadata"))
            return meta.get("visibleName") or uuid
        except (FileNotFoundError, ValueError):
            return uuid

    @app.get("/api/docs/{uuid}/rmdoc")
    async def download_rmdoc(uuid: str):
        """The whole document as an .rmdoc (zip): the original PDF/EPUB, metadata and page strokes."""
        try:
            rmdoc = await get_bridge().transport.download(RemoteDoc(uuid, "", ""))
        except FileNotFoundError as e:
            raise HTTPException(404, "no such document") from e
        name = rmdoc.metadata.get("visibleName") or await visible_name(uuid)
        return file_response(rmdoc.to_zip(), download_name(name, uuid, ".rmdoc"))

    @app.get("/api/docs/{uuid}/files/{name:path}")
    async def download_file(uuid: str, name: str):
        """One file of a document, by its name in the doc index ("<uuid>.pdf", "<uuid>/<page>.rm")."""
        try:
            data = await get_bridge().transport.download_file(uuid, name)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        return file_response(data, download_name(await visible_name(uuid), uuid, name))

    # --- rendering: pages as the tablet shows them, ink included (see core/renderer.py) ---------

    renders = RenderCache()

    def page_or_404(fn, *args):
        try:
            return fn(*args)
        except PageNotFound as e:
            raise HTTPException(404, str(e)) from e

    @app.get("/api/docs/{uuid}/pages")
    async def doc_pages(uuid: str):
        """Every page in tablet order: number, page ID, the PDF page behind it, ink, size in points."""
        return {"pages": [p.as_dict() for p in (await renders.get(uuid)).pages]}

    @app.get("/api/docs/{uuid}/pages/{number}.png")
    async def page_png(uuid: str, number: int, width: int | None = Query(None, ge=32, le=4000)):
        renderer = await renders.get(uuid)
        png = await asyncio.to_thread(page_or_404, renderer.png, number, width)
        name = download_name(await visible_name(uuid), uuid, f" p{number}.png")
        return file_response(png, name, inline=True, cache="private, max-age=60")

    @app.get("/api/docs/{uuid}/render.pdf")
    async def render_pdf(uuid: str):
        """The whole document rendered with its ink, fetched fresh from the tablet."""
        renderer = await renders.get(uuid, fresh=True)
        pdf = await asyncio.to_thread(page_or_404, renderer.pdf)
        name = renderer.doc.metadata.get("visibleName") or await visible_name(uuid)
        return file_response(pdf, download_name(name, uuid, " (rendered).pdf"))

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    async def to_ui():
        return RedirectResponse("/ui/")

    if (UI_DIR / "index.html").is_file():
        app.mount("/ui", UIFiles(directory=UI_DIR, html=True), name="ui")
    else:
        @app.get("/ui/{path:path}", include_in_schema=False)
        async def ui_missing(path: str):
            return HTMLResponse("The web UI is not built: run <code>npm ci && npm run build</code> in web/.",
                                status_code=503)

    app.mount("/", mcp_app)
    return app


app = create_app()
