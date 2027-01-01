"""The push pipeline: content in, a document (or more pages of one) on the tablet out.

    uploads.py   a one-time URL's bytes  ┐
    routes, MCP, CLI  ...................├─▶ sources.py   what it is, its title, its options
                                         │      └─ render/ (markdown, HTML, URLs), joinpdf.py (PDFs)
                                         └─▶ Pusher       record, upload, undo on failure
                                                └─ addpages.py (append_to)
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..errors import BadRequest, Conflict
from ..store import Doc, Store, now
from ..tablet.cloud import KNOWN, CloudTransport, Index
from ..tablet.library import Library, Node
from . import addpages, sources
from .sources import Options, Source

log = logging.getLogger(__name__)

# Pages are not added to a document changed on the tablet this recently: it may still be open there.
SETTLE_S = 60.0


@dataclass
class PushResult:
    """What every push returns (MCP, HTTP, /upload, the CLI): asdict() of it is the JSON."""

    doc_id: str  # names the document in every later call, as its uuid does
    title: str
    tablet_paths: list[str]
    layout: dict | None = None  # how the pages came out (PDFs, rendered content): see sources.Part
    uuid: str | None = None
    ink_version: str | None = None  # of the ink it arrived with


@dataclass(frozen=True)
class Target:
    """Where a push goes and what is remembered about it."""

    folder: str | None = None  # default: the inbox
    replaces: str | None = None  # the document this is a new version of
    context: Any = None  # free-form, for whoever picks the document up later
    append_to: str | None = None  # add it as pages of this document instead

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v is not None}


class Pusher:
    def __init__(self, transport: CloudTransport, library: Library, store: Store, settings: Settings):
        self.transport, self.library, self.store, self.settings = transport, library, store, settings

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
        target: Target | None = None,
        default_title: str | None = None,
        source_kind: str | None = None,
        source_ref: str | None = None,
    ) -> PushResult:
        """Put content on the tablet: a `source`, or exactly one of html, markdown, pdf, url, rmdoc.

        Every kind runs the same steps: resolve the title (given, else from the content, else
        `default_title`, else "Untitled"), mint a doc ID, let the source prepare the tablet's files,
        record the document as "pushing", upload it, and mark it "pushed". If that fails, what reached the
        tablet is trashed and the record dropped, so a retry starts clean. Refused input
        raises `PushError` (`WrongKind` for bytes of another kind), as do `options` that do not apply
        to the source's kind.
        """
        source = source or sources.from_args(html=html, markdown=markdown, pdf=pdf, url=url, rmdoc=rmdoc)
        options, target = options or Options(), target or Target()
        options.check(source)
        if target.append_to:
            if target.folder or target.replaces or target.context is not None:
                raise BadRequest("append_to adds to a document: folder, replaces and context do not apply")
            return await self._append(target.append_to, source, options)
        replaced = (await self.library.get(target.replaces, max_age=self.library.recent)
                    if target.replaces else None)
        title = sources.resolve_title(title, source, default_title)
        doc_id = self.store.mint_id()
        part = await source.prepare(doc_id, title, options=options, settings=self.settings)
        folder = target.folder if target.folder is not None else self.settings.inbox_folder

        # Recorded before the upload: a crash part-way leaves a visible record that holds the ID.
        self.store.upsert(Doc(doc_id=doc_id, base_id=doc_id, title=title, source_kind=source_kind or source.kind,
                              source_ref=source_ref or source.ref, status="pushing"))
        uuid = None
        try:
            uuid = await self.transport.upload_document(part.files, part.name, folder, metadata=part.metadata)
            self.store.update(doc_id, rm_uuid=uuid, status="pushed", pushed_at=now())
            if replaced is not None or target.context is not None or part.areas:
                self.store.info_set(uuid, context=target.context, areas=part.areas or None,
                                    replaces=replaced.uuid if replaced is not None else None)
        except Exception:
            log.exception("push failed; undoing it", extra={"doc_id": doc_id, "rm_uuid": uuid})
            await self._undo_push(doc_id, uuid)
            raise
        log.info("pushed", extra={"doc_id": doc_id, "kind": source.kind})
        node = await self._written(uuid)
        where = "/" + "/".join(p for p in folder.split("/") if p)
        return PushResult(doc_id, title, [f"{where.rstrip('/')}/{part.name}"], part.layout, uuid,
                          node.ink_version if node else None)

    async def _written(self, uuid: str) -> Node | None:
        """The document as this push left it, without asking the cloud again. None if that cannot be
        told: the push went through, and an error now would have the caller send it a second time."""
        try:
            node = await self.library.get(uuid, max_age=KNOWN)
            self.store.ink_version_put(uuid, node.ink_version, node.ink)
            return node
        except Exception:
            log.warning("could not read back what was pushed", extra={"rm_uuid": uuid}, exc_info=True)
            return None

    async def _undo_push(self, doc_id: str, uuid: str | None) -> None:
        """Take a failed push back: trash what reached the tablet, drop the record."""
        if uuid is not None:
            try:
                await self.transport.trash(uuid)
            except Exception:
                log.exception("could not trash a failed push", extra={"rm_uuid": uuid})
        self.store.delete(doc_id)

    async def _append(self, ref: str, source: Source, options: Options) -> PushResult:
        """Add content as pages at the end of a document."""
        node = await self.library.get(ref, max_age=self.library.recent)
        self._settled(node)
        if node.content.file_type == "notebook":
            if not isinstance(source, sources.MarkdownSource):
                raise BadRequest("a notebook takes text only (markdown, added as typed text)")
            more, areas, layout = addpages.text_page(source.markdown), [], None
        elif ".pdf" in node.files:
            if source.kind == "rmdoc":
                raise BadRequest("an .rmdoc cannot be added as pages")
            part = await source.prepare(node.doc_id or "added", node.title, options=options, settings=self.settings)
            more, areas, layout = part.files[".pdf"], part.areas, part.layout
        else:
            raise BadRequest(f"pages cannot be added to a {node.content.file_type or 'document'} like this")
        u, added = node.uuid, {}

        async def change(index: Index, meta: dict):
            if not added:  # the lookup above may be some seconds old; what the tablet writes from here on is kept
                self._settled(await self.library.get(u, max_age=KNOWN))
            files = {e.id.removeprefix(u): e for e in index.entries}
            content = json.loads(await self.transport.get_blob(files[".content"].hash, files[".content"].id))
            out: dict[str, bytes] = {}
            if node.content.file_type == "notebook":
                content, ids = addpages.extend(content, 1, None)
                out[f"{u}/{ids[0]}.rm"] = more
                added["count"] = 1
            else:
                pdf = await self.transport.get_blob(files[".pdf"].hash, files[".pdf"].id)
                out[f"{u}.pdf"], had, count = addpages.join(pdf, more)
                content, ids = addpages.extend(content, count, had)
                added.update(had=had, count=count)
            if ".pagedata" in files:
                lines = (await self.transport.get_blob(files[".pagedata"].hash, files[".pagedata"].id)).splitlines()
                out[f"{u}.pagedata"] = b"\n".join([*lines, *[b"Blank"] * added["count"]])
            out[f"{u}.content"] = json.dumps(content).encode()
            return {}, out

        await self.transport.edit(u, change)
        if areas:
            known = self.store.info_get(u)["areas"] or []
            self.store.info_set(u, areas=known + [{**a, "page": a["page"] + added["had"]} for a in areas])
        after = await self._written(u)
        last = (after.content.page_count if after else (node.content.page_count or 0) + added["count"]) or 0
        log.info("pages added", extra={"rm_uuid": u, "pages": added["count"]})
        return PushResult(node.doc_id or u, node.title, [node.path],
                          {**(layout or {}), "added_pages": list(range(last - added["count"] + 1, last + 1))},
                          u, after.ink_version if after else None)

    def _settled(self, node: Node) -> None:
        age = time.time() - (node.modified or 0)
        if age < SETTLE_S and node.hash not in self.store.own_writes([node.hash]):
            raise Conflict(f"{node.title!r} was changed on the tablet {age:.0f} s ago and may be open; "
                           f"try again once it has been left alone for {SETTLE_S:.0f} s")
