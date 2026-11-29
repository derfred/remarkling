"""Transcripts: agents' readings of pages, each kept with the ink it was read from."""

from __future__ import annotations

from typing import Any

from ..errors import BadRequest, Conflict
from ..store import Store
from ..tablet.library import Library


class Transcripts:
    def __init__(self, library: Library, store: Store):
        self.library, self.store = library, store

    async def put(self, ref: str, page: int | str, text: str, *, ink: str | None = None,
                             kind: str = "text", data: Any = None, author: str | None = None) -> dict[str, Any]:
        """Keep an agent's reading of a page. `ink` is the strokes hash it was read from, as the page's
        ink reads give it; without one, the page's current ink."""
        node = await self.library.get(ref)
        page_id = node.page_id(page)
        current = node.ink.get(page_id) if page_id else None
        if current is None:
            raise Conflict(f"page {page} of {node.title!r} has no ink to transcribe")
        if not kind.strip() or not (text.strip() or data is not None):
            raise BadRequest("a transcript needs a kind, and text or data")
        if ink and ink != current and self.store.page_items_get(ink) is None:
            raise BadRequest(f"no such ink: {ink!r}; give the page's \"ink\" as it was read, or leave it out")
        self.store.transcript_put(node.uuid, page_id, kind.strip(), ink or current, text, data, author)
        return {"uuid": node.uuid, "page": node.page_number(page), "kind": kind.strip(), "ink": ink or current,
                "stale": bool(ink) and ink != current}

    async def list(self, ref: str, kind: str | None = None) -> dict[str, Any]:
        """Every transcript of a document, of older ink versions too, newest first."""
        node = await self.library.get(ref)
        numbers = {p: i for i, (p, _) in enumerate(node.content.pages, start=1)}
        return {"uuid": node.uuid, "name": node.title, "transcripts": [
            {"page": numbers.get(t["page_id"]), "page_id": t["page_id"], "kind": t["kind"], "ink": t["ink"],
             "stale": node.ink.get(t["page_id"]) != t["ink"], "text": t["text"], "data": t["data"],
             "by": t["author"], "at": t["updated_at"]}
            for t in self.store.transcripts(node.uuid, kind=kind)]}

    async def delete(self, ref: str, page: int | str, kind: str = "text") -> int:
        node = await self.library.get(ref)
        return self.store.transcript_delete(node.uuid, node.page_id(page) or "", kind)
