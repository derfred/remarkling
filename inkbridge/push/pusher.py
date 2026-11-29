"""The push pipeline: content in, a document on the tablet out.

    uploads.py   a one-time URL's bytes  ┐
    /push, MCP, CLI  ....................├─▶ sources.py   what it is, its title, its options
                                         │      └─ render.py (markdown, HTML, URLs), joinpdf.py (PDFs)
                                         └─▶ Pusher       record, upload, undo on failure
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass

from ..config import Settings
from ..store import Doc, Store, now
from ..tablet.cloud import CloudTransport
from . import sources
from .render import write
from .sources import Options, Source

log = logging.getLogger(__name__)


@dataclass
class PushResult:
    """What every push returns (MCP, /push, /upload, the CLI): asdict() of it is the JSON."""

    doc_id: str  # the ID for every later call; a split doc's parts share it
    title: str
    tablet_paths: list[str]
    layout: dict | None = None  # how the pages came out (PDFs, rendered content): see sources.Part


class Pusher:
    def __init__(self, transport: CloudTransport, store: Store, settings: Settings):
        self.transport, self.store, self.settings = transport, store, settings

    async def push(
        self,
        title: str | None = None,
        *,
        html: str | None = None,
        markdown: str | None = None,
        pdf: bytes | None = None,
        url: str | None = None,
        rmdoc: bytes | None = None,
        source: Source | None = None,
        options: Options | None = None,
        default_title: str | None = None,
        source_kind: str | None = None,
        source_ref: str | None = None,
    ) -> PushResult:
        """Put content in the Inbox: a `source`, or exactly one of html, markdown, pdf, url, rmdoc.

        Every kind runs the same steps: resolve the title (given, else from the content, else
        `default_title`, else "Untitled"), mint a doc ID, let the source prepare its parts, record
        them as "pushing", upload each, and mark it "pushed". If an upload fails, the parts already
        on the tablet are trashed and the records dropped, so a retry starts clean. Refused input
        raises `PushError` (`WrongKind` for bytes of another kind), as do `options` that do not apply
        to the source's kind.
        """
        source = source or sources.from_args(html=html, markdown=markdown, pdf=pdf, url=url, rmdoc=rmdoc)
        options = options or Options()
        options.check(source)
        title = sources.resolve_title(title, source, default_title)
        base_id = self.store.mint_id()
        parts = await source.prepare(base_id, title, options=options, settings=self.settings)

        # Recorded before the upload: a crash part-way leaves a visible record that holds the ID,
        # and a doc that reached the tablet is still found by the ID in its name.
        docs = []
        for part in parts:
            d = self.settings.doc_dir(part.doc_id)
            write(d / "original.pdf", part.original_pdf)
            for name, data in part.keep.items():
                write(d / name, data)
            docs.append(self.store.upsert(Doc(
                doc_id=part.doc_id, base_id=base_id, title=title, source_kind=source_kind or source.kind,
                source_ref=source_ref or source.ref, status="pushing", dir=str(d),
                ink_seen=part.ink, ink_pulled=part.ink,
            )))
        uploaded: list[str] = []
        try:
            for part, doc in zip(parts, docs):
                rm_uuid = await self.transport.upload_document(
                    part.files, part.name, self.settings.inbox_folder, metadata=part.metadata)
                uploaded.append(rm_uuid)
                self.store.update(doc.doc_id, rm_uuid=rm_uuid, status="pushed", pushed_at=now())
        except Exception:
            log.exception("push failed; undoing it", extra={"doc_id": base_id, "uploaded": len(uploaded)})
            await self._undo_push(docs, uploaded)
            raise
        log.info("pushed", extra={"doc_id": base_id, "kind": source.kind, "parts": len(parts)})
        return PushResult(base_id, title, [f"/{self.settings.inbox_folder}/{p.name}" for p in parts],
                          parts[0].layout if len(parts) == 1 else None)

    async def _undo_push(self, docs: list[Doc], uploaded: list[str]) -> None:
        """Take a failed push back: trash what reached the tablet, drop the records and files."""
        for rm_uuid in uploaded:
            try:
                await self.transport.trash(rm_uuid)
            except Exception:
                log.exception("could not trash a part of a failed push", extra={"rm_uuid": rm_uuid})
        for doc in docs:
            self.store.delete(doc.doc_id)
            if doc.path:
                shutil.rmtree(doc.path, ignore_errors=True)
