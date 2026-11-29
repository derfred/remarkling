"""Full text of the library: what is printed in PDFs and EPUBs, typed text and highlighted passages.

`TextIndex.step` brings one document up to date; the poller runs it in the background, newest
documents first, until none is left, then again after each sync. Only what changed is read: the
print text when the PDF did, the marks of pages whose strokes file did. Handwriting is not in here:
agents store what they read as transcripts, which searches cover too.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import pymupdf

from ..tablet.cloud import CloudTransport
from ..tablet.library import Library, Node
from ..document.scene import parse_page
from ..store import Store
from ..document import pagetext

log = logging.getLogger(__name__)

RETRY_S = 600.0

KINDS = ("print", "typed", "highlight", "transcript")


def print_texts(data: bytes, file_type: str) -> list[str]:
    """The text of each page of a PDF or EPUB. An EPUB's pages are MuPDF's, not the tablet's."""
    with pymupdf.open(stream=data, filetype=file_type) as doc:
        return [page.get_text("text").strip() for page in doc]


def mark_texts(data: bytes) -> tuple[str, list[str]]:
    """(typed text, highlighted passages) of a strokes file."""
    ink = parse_page(data)
    layout = pagetext.layout(ink.text) if ink.text is not None else None
    return (layout.plain if layout else ""), [h.text.strip() for h in ink.highlights if h.text.strip()]


def print_file(node: Node):
    """The PDF or EPUB behind a document: (file type, entry), or None."""
    for suffix in (".pdf", ".epub"):
        if suffix in node.files:
            return suffix[1:], node.files[suffix]
    return None


class TextIndex:
    def __init__(self, transport: CloudTransport, library: Library, store: Store, max_mb: float = 80):
        self.transport, self.library, self.store = transport, library, store
        self.max_bytes = max_mb * 2**20
        self._retry_at: dict[str, float] = {}  # documents that failed, e.g. on a cloud error

    async def pending(self) -> list[Node]:
        """Documents whose text is not indexed as it is now, newest first."""
        sources = self.store.text_sources()
        return [n for n in await self.library.list(kind="document")
                if sources.get((n.uuid, "print")) != _print_source(n)
                or sources.get((n.uuid, "marks")) != _marks_source(n)]

    async def step(self) -> bool:
        """Index one document; False if none was due. One that fails is left alone for a while."""
        t = time.monotonic()
        due = [n for n in await self.pending() if self._retry_at.get(n.uuid, 0) <= t]
        if not due:
            return False
        node = due[0]
        try:
            await self.index(node)
            self._retry_at.pop(node.uuid, None)
        except Exception:
            log.exception("text not indexed", extra={"rm_uuid": node.uuid, "doc_name": node.name})
            self._retry_at[node.uuid] = t + RETRY_S
        return True

    async def index(self, node: Node) -> None:
        sources = self.store.text_sources()
        if sources.get((node.uuid, "print")) != _print_source(node):
            await self._index_print(node)
        before = sources.get((node.uuid, "marks"))
        if before != _marks_source(node):
            await self._index_marks(node, json.loads(before) if before else {})

    async def _index_print(self, node: Node) -> None:
        source, rows, error = _print_source(node), [], None
        found = print_file(node)
        if found is not None:
            file_type, entry = found
            if entry.size > self.max_bytes:
                error = f"too large: {entry.size / 2**20:.0f} MB"
            else:
                data = await self.transport.get_blob(entry.hash, entry.id)
                try:
                    texts = await asyncio.to_thread(print_texts, data, file_type)
                    rows = [("print", str(i), t) for i, t in enumerate(texts)]
                except Exception as e:  # unreadable: recorded, and not tried again until it changes
                    error = f"{type(e).__name__}: {e}"
        if error:
            log.warning("print text not indexed", extra={"rm_uuid": node.uuid, "doc_name": node.name, "error": error})
        self.store.text_put(node.uuid, "print", source, rows, error=error)

    async def _index_marks(self, node: Node, before: dict[str, str]) -> None:
        pages = node.ink
        changed = [p for p in before.keys() | pages.keys() if before.get(p) != pages.get(p)]
        rows, error = [], None
        for page in changed:
            if page not in pages:
                continue
            entry = node.files[f"/{page}.rm"]
            data = await self.transport.get_blob(entry.hash, entry.id)
            try:
                typed, highlights = await asyncio.to_thread(mark_texts, data)
            except Exception as e:
                error = f"page {page}: {type(e).__name__}: {e}"
                continue
            rows.append(("typed", page, typed))
            rows.append(("highlight", page, "\n".join(highlights)))
        self.store.text_put(node.uuid, "marks", _marks_source(node), rows, pages=changed, error=error)


def _print_source(node: Node) -> str:
    found = print_file(node)
    return found[1].hash if found else ""


def _marks_source(node: Node) -> str:
    return json.dumps(node.ink, sort_keys=True)


def snippet(text: str, terms: list[str], size: int = 240) -> str:
    """The part of `text` around the first term in it, on one line."""
    flat = " ".join(text.split())
    at = min((i for i in (flat.lower().find(t.lower()) for t in terms) if i >= 0), default=0)
    start = max(0, at - size // 3)
    cut = flat[start:start + size]
    return ("…" if start else "") + cut + ("…" if start + size < len(flat) else "")
