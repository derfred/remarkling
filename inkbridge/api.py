"""HTTP entry point: the agent API (routes.py), the cache explorer, uploads, and the MCP endpoint at /mcp.

The app does no authentication: whoever can reach it can use it. Access control belongs to the
infrastructure in front of it (ingress auth, NetworkPolicy, a mesh), split by path:
  /mcp                       MCP realm (claude.ai connector)
  /api/                       API realm (agents, scripts, web UI, Shortcuts)
  /upload/<token>             upload realm: the one-time token is the credential (see uploads.py),
                              so it must be reachable without the API realm's auth
  /docs, /redoc, /openapi.json the API's schema; no data
  /healthz, /readyz, /, /ui/  no data; the UI's calls go to /api/
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path, PurePath

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles

from . import routes
from .config import get_settings
from .core import sources
from .core.cloud import CloudError
from .core.explorer import KINDS, CacheSnapshot
from .core.library import BadRequest, Conflict, NotFound
from .core.pipeline import Target, get_bridge
from .core.renderer import PageNotFound
from .mcp_server import mcp
from .uploads import UploadError, get_uploads

log = logging.getLogger(__name__)

UI_DIR = Path(__file__).parent / "web"


class UIFiles(StaticFiles):
    """Vite fingerprints everything under assets/, so those can be cached for good; index.html never."""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        immutable = PurePath(full_path).parent.name == "assets"
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return response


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


def _error(e: Exception) -> tuple[int, str] | None:
    """The status and detail an error gets, the same on every route: 400 for a request that cannot be
    used, 404 for something that is not there, 409 for one at odds with what is, 413 and 415 for
    files, 502 when the reMarkable cloud failed (worth a retry). None: a bug, 500."""
    if isinstance(e, UploadError):
        return e.status, str(e)
    if isinstance(e, sources.WrongKind):
        return 415, str(e)
    if isinstance(e, (sources.PushError, BadRequest)):
        return 400, str(e)
    if isinstance(e, Conflict):
        return 409, str(e)
    if isinstance(e, (NotFound, PageNotFound, FileNotFoundError)):
        return 404, str(e)
    if isinstance(e, (CloudError, httpx.TransportError)):
        return 502, f"reMarkable cloud: {e}"
    if isinstance(e, ValueError):  # content a renderer could not use
        log.warning("request refused", exc_info=e)
        return 400, f"unusable: {e}"
    return None


async def _handle(request: Request, e: Exception):
    found = _error(e)
    if found is None:
        raise e
    return JSONResponse({"detail": found[1]}, found[0])


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_bridge()  # opens (and migrates) the database: a server that cannot use it does not start
    async with mcp.session_manager.run():
        yield
    await get_bridge().aclose()


def create_app() -> FastAPI:
    mcp_app = _mcp_app()
    app = FastAPI(title="Ink Bridge", lifespan=lifespan)

    for known in (UploadError, ValueError, LookupError, FileNotFoundError, Conflict, CloudError, httpx.TransportError):
        app.add_exception_handler(known, _handle)

    @app.get("/healthz")
    async def healthz():
        """The process is alive."""
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        """The process can serve: its database answers. (Not the reMarkable cloud: an outage there
        should neither take the service down nor block a rollout.)"""
        try:
            get_bridge().store.ping()
        except Exception as e:
            log.warning("not ready", exc_info=e)
            return JSONResponse({"ok": False, "detail": "database unavailable"}, 503)
        return {"ok": True}

    app.include_router(routes.router)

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
                grant.title, source=source, options=grant.options, target=Target(**grant.target), source_ref="upload",
            )
        except BaseException:
            uploads.release(grant)  # nothing is left on the tablet: a failed push undoes itself
            raise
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
