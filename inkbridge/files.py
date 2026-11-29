"""File responses: names and headers for downloads."""

from __future__ import annotations

import mimetypes
from pathlib import PurePath
from urllib.parse import quote

from starlette.responses import Response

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
