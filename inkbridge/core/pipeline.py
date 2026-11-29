"""InkBridge: what the HTTP API, the MCP tools and the poller call.

A bridge and nothing more: it finds, reads, pushes and changes documents on the tablet, and says
what changed there. What any of it means, and what to do about it, is up to the agents using it.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from ..config import Settings, get_settings
from . import addpages, sources
from .changes import Feed
from .cloud import CloudTransport, Index, now_ms
from .library import BadRequest, Conflict, Library, Node, NotFound
from .reading import Reader
from .sources import Options, Source
from .store import Doc, Store, now, open_store
from .textindex import KINDS as TEXT_KINDS
from .textindex import TextIndex, snippet

log = logging.getLogger(__name__)

# Pages are not added to a document changed on the tablet this recently: it may still be open there.
SETTLE_S = 60.0
# Matching pages a search looks at.
TEXT_ROWS = 2000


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


def _has(text: str, terms: list[str]) -> bool:
    return all(t.lower() in text.lower() for t in terms)


class InkBridge:
    def __init__(self, settings: Settings | None = None, store: Store | None = None,
                 transport: CloudTransport | None = None):
        self.settings = settings or get_settings()
        self.store = store or open_store(self.settings)
        self._transport = transport
        if transport is not None:
            transport.on_write = self.store.own_write
        self._parts: dict[str, Any] = {}

    @property
    def transport(self) -> CloudTransport:
        if self._transport is None:
            s = self.settings
            self._transport = CloudTransport(
                s.rm_device_token, s.rm_auth_host, s.rm_sync_host,
                cache=self.store, notifications_url=s.rm_notifications_url,
            )
            self._transport.on_write = self.store.own_write
        return self._transport

    def _part(self, name: str, make):
        if name not in self._parts:
            self._parts[name] = make()
        return self._parts[name]

    @property
    def library(self) -> Library:
        return self._part("library", lambda: Library(self.transport, self.store))

    @property
    def reader(self) -> Reader:
        return self._part("reader", lambda: Reader(
            self.transport, self.library, self.store, self.settings.rm_page_width_units))

    @property
    def feed(self) -> Feed:
        return self._part("feed", lambda: Feed(self.transport, self.library, self.store))

    @property
    def text_index(self) -> TextIndex:
        return self._part("text_index", lambda: TextIndex(
            self.transport, self.library, self.store, self.settings.text_index_max_mb))

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()

    # --- find ---------------------------------------------------------------------------------

    async def search(self, query: str = "", *, within: list[str] | None = None, limit: int = 20, offset: int = 0,
                     path: str | None = None, **filters: Any) -> dict[str, Any]:
        """Documents by name and text (every word must be in the name, or on one page), with the
        `Library.list` filters. Without a query, all of them; with only `within`, those that have
        any such text (e.g. every highlight)."""
        kinds = within or ["name", *TEXT_KINDS]
        unknown = set(kinds) - {"name", *TEXT_KINDS}
        if unknown:
            raise BadRequest(f"unknown 'in' {', '.join(sorted(unknown))}; there are name, {', '.join(TEXT_KINDS)}")
        if path is not None:
            node = await self.library.get("/" + path.lstrip("/"), folders=True)
            return {"total": 1, "documents": [node.summary()]}
        listed = await self._listed(filters)
        terms = query.split()
        hits: dict[str, list[dict[str, Any]]] = {}
        rows: list[dict[str, Any]] = []
        text_kinds = [k for k in kinds if k != "name"]
        if text_kinds and (terms or within):
            by_uuid = {n.uuid: n for n in listed}
            rows = self.store.text_search(terms, text_kinds, TEXT_ROWS)
            for row in rows:
                node = by_uuid.get(row["rm_uuid"])
                if node is not None:
                    hits.setdefault(node.uuid, []).append(row)
        scored: list[tuple[int, Node]] = []
        for node in listed:
            score = 0
            if "name" in kinds and terms:
                score = (3 if _has(node.name, terms) else
                         2 if _has(f"{node.path} {' '.join(node.content.tags)}", terms) else 0)
            if not terms and not within or score or node.uuid in hits:
                scored.append((score, node))
        if terms:
            # Stable: within a rank, the order asked for (most recent first).
            scored.sort(key=lambda x: -x[0])
        docs = []
        for _, node in scored[offset:offset + limit]:
            item = node.summary()
            if node.uuid in hits:
                item["matches"] = [self._match(node, r, terms) for r in hits[node.uuid][:5]]
                if len(hits[node.uuid]) > 5:
                    item["more_matches"] = len(hits[node.uuid]) - 5
            docs.append(item)
        out = {"total": len(scored), "documents": docs}
        if offset + limit < len(scored):
            out["next_offset"] = offset + limit
        if len(rows) >= TEXT_ROWS:
            out["truncated"] = "too many pages match; not all were looked at. Add words or filters."
        pending = len(await self.text_index.pending()) if terms and text_kinds else 0
        if pending:
            out["not_indexed"] = pending  # their text is not searched yet
        return out

    async def _listed(self, filters: dict[str, Any]) -> list[Node]:
        nodes = await self.library.list(**filters)
        if filters.get("kind") is None and filters.get("folder") is not None and filters.get("recursive") is False:
            # A folder's own listing shows the folders in it too.
            nodes = await self.library.list(**{**filters, "kind": "folder"}) + nodes
        return nodes

    @staticmethod
    def _match(node: Node, row: dict[str, Any], terms: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {"in": row["kind"], "text": snippet(row["text"], terms)}
        if row["kind"] == "print":
            pdf_page = int(row["page"])
            if node.content.file_type == "epub":
                return {"page": pdf_page + 1, **out}
            number = next((i for i, (_, p) in enumerate(node.content.pages, start=1) if p == pdf_page), None)
        else:
            number = next((i for i, (p, _) in enumerate(node.content.pages, start=1) if p == row["page"]), None)
            if row["kind"] == "transcript" and node.ink.get(row["page"]) != row["ink"]:
                out["stale"] = True
        return {"page": number, **out}

    async def info(self, ref: str) -> dict[str, Any]:
        try:
            node = await self.library.get(ref, folders=True)
        except NotFound:
            # A push that is no longer on the tablet: what is remembered of it.
            docs = [d for d in ([self.store.get(ref)] if "." in ref else self.store.parts(ref)) if d]
            if not docs:
                raise
            return {"doc_id": ref, "name": docs[0].title, "on_tablet": False,
                    **({"earlier_feedback": docs[0].feedback} if docs[0].feedback else {})}
        return self.reader.info(node, await self.library.nodes())

    # --- push ---------------------------------------------------------------------------------

    async def push_document(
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
        `default_title`, else "Untitled"), mint a doc ID, let the source prepare its parts, record
        them as "pushing", upload each, and mark it "pushed". If an upload fails, the parts already
        on the tablet are trashed and the records dropped, so a retry starts clean. Refused input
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
        replaced = await self.library.get(target.replaces) if target.replaces else None
        title = sources.resolve_title(title, source, default_title)
        base_id = self.store.mint_id()
        parts = await source.prepare(base_id, title, options=options, settings=self.settings)
        folder = target.folder if target.folder is not None else self.settings.inbox_folder

        # Recorded before the upload: a crash part-way leaves a visible record that holds the ID.
        docs = [self.store.upsert(Doc(
            doc_id=part.doc_id, base_id=base_id, title=title, source_kind=source_kind or source.kind,
            source_ref=source_ref or source.ref, status="pushing",
        )) for part in parts]
        uploaded: list[str] = []
        try:
            for part, doc in zip(parts, docs):
                rm_uuid = await self.transport.upload_document(part.files, part.name, folder, metadata=part.metadata)
                uploaded.append(rm_uuid)
                doc.rm_uuid, doc.status, doc.pushed_at = rm_uuid, "pushed", now()
                self.store.update(doc.doc_id, rm_uuid=rm_uuid, status="pushed", pushed_at=doc.pushed_at)
                if replaced is not None or target.context is not None or part.areas:
                    self.store.info_set(rm_uuid, context=target.context, areas=part.areas or None,
                                        replaces=replaced.uuid if replaced is not None else None)
        except Exception:
            log.exception("push failed; undoing it", extra={"doc_id": base_id, "uploaded": len(uploaded)})
            await self._undo_push(docs, uploaded)
            raise
        log.info("pushed", extra={"doc_id": base_id, "kind": source.kind, "parts": len(parts)})
        node = await self.library.get(uploaded[0]) if len(parts) == 1 else None
        if node is not None:
            self.store.ink_version_put(node.uuid, node.ink_version, node.ink)
        where = "/" + "/".join(p for p in folder.split("/") if p)
        return PushResult(base_id, title, [f"{where.rstrip('/')}/{p.name}" for p in parts],
                          parts[0].layout if len(parts) == 1 else None, uploaded[0] if len(parts) == 1 else None,
                          node.ink_version if node is not None else None)

    async def _undo_push(self, docs: list[Doc], uploaded: list[str]) -> None:
        """Take a failed push back: trash what reached the tablet, drop the records."""
        for rm_uuid in uploaded:
            try:
                await self.transport.trash(rm_uuid)
            except Exception:
                log.exception("could not trash a part of a failed push", extra={"rm_uuid": rm_uuid})
        for doc in docs:
            self.store.delete(doc.doc_id)

    async def _append(self, ref: str, source: Source, options: Options) -> PushResult:
        """Add content as pages at the end of a document."""
        node = await self.library.get(ref)
        self._settled(node)
        if node.content.file_type == "notebook":
            if not isinstance(source, sources.MarkdownSource):
                raise BadRequest("a notebook takes text only (markdown, added as typed text)")
            more, areas, layout = addpages.text_page(source.markdown), [], None
        elif ".pdf" in node.files:
            if source.kind == "rmdoc":
                raise BadRequest("an .rmdoc cannot be added as pages")
            [part] = await source.prepare(node.doc_id or "added", node.title, options=options, settings=self.settings)
            more, areas, layout = part.files[".pdf"], part.areas, part.layout
        else:
            raise BadRequest(f"pages cannot be added to a {node.content.file_type or 'document'} like this")
        u, added = node.uuid, {}

        async def change(index: Index, meta: dict):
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
        after = await self.library.get(u)
        self.store.ink_version_put(u, after.ink_version, after.ink)
        last = after.content.page_count or 0
        log.info("pages added", extra={"rm_uuid": u, "pages": added["count"]})
        return PushResult(node.doc_id or u, node.title, [node.path],
                          {**(layout or {}), "added_pages": list(range(last - added["count"] + 1, last + 1))},
                          u, after.ink_version)

    def _settled(self, node: Node) -> None:
        age = time.time() - (node.modified or 0)
        if age < SETTLE_S and node.hash not in self.store.own_writes([node.hash]):
            raise Conflict(f"{node.title!r} was changed on the tablet {age:.0f} s ago and may be open; "
                           f"try again once it has been left alone for {SETTLE_S:.0f} s")

    # --- change -------------------------------------------------------------------------------

    async def update(self, ref: str, *, name: str | None = None, folder: str | None = None,
                     tags: list[str] | None = None, pinned: bool | None = None, trashed: bool | None = None,
                     **info: Any) -> dict[str, Any]:
        """Rename, move, tag, pin, trash or restore a document or folder; `info` may set its context
        and replaces (None clears them). Returns what it is now."""
        node = await self.library.get(ref, folders=True)
        if name is not None and not name.strip():
            raise BadRequest("name must not be empty")
        if node.folder and (tags is not None or info):
            raise BadRequest("tags, context and replaces are for documents")
        if trashed and folder is not None:
            raise BadRequest("either trash it or move it")
        if info.get("replaces"):
            info["replaces"] = (await self.library.get(info["replaces"])).uuid
            if info["replaces"] == node.uuid:
                raise BadRequest("a document cannot replace itself")
        fields: dict[str, Any] = {}
        if name is not None:
            fields["visibleName"] = name.strip()
        if pinned is not None:
            fields["pinned"] = pinned
        if trashed:
            fields["parent"] = "trash"
        elif folder is not None or (trashed is False and node.trashed):
            # Restored to the top level unless it says where: what it was in is not kept.
            fields["parent"] = await self._folder(node, folder or "/")
            fields["deleted"] = False
        if fields or tags is not None:
            async def change(index: Index, meta: dict):
                if tags is None:
                    return fields, {}
                entry = index.get(f"{node.uuid}.content")
                content = json.loads(await self.transport.get_blob(entry.hash, entry.id))
                known = {t["name"]: t for t in content.get("tags") or [] if isinstance(t, dict) and t.get("name")}
                content["tags"] = [known.get(t) or {"name": t, "timestamp": int(now_ms())}
                                   for t in dict.fromkeys(t.strip() for t in tags) if t]
                return fields, {entry.id: json.dumps(content).encode()}

            await self.transport.edit(node.uuid, change)
        if info:
            self.store.info_set(node.uuid, **info)
        return await self.info(node.uuid)

    async def _folder(self, node: Node, path: str) -> str:
        parent = await self.transport.ensure_folder(path)
        nodes = await self.library.nodes()
        above = parent
        while above in nodes:
            if above == node.uuid:
                raise BadRequest("a folder cannot be moved into itself")
            above = nodes[above].parent
        return parent

    async def trash(self, ref: str) -> dict[str, Any]:
        """Move a document or folder to the tablet's trash, where the user can still restore it."""
        node = await self.library.get(ref, folders=True)
        if not node.trashed:
            await self.transport.trash(node.uuid)
        return {"trashed": node.uuid, "name": node.title}

    # --- transcripts --------------------------------------------------------------------------

    async def put_transcript(self, ref: str, page: int | str, text: str, *, ink: str | None = None,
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

    async def transcripts(self, ref: str, kind: str | None = None) -> dict[str, Any]:
        """Every transcript of a document, of older ink versions too, newest first."""
        node = await self.library.get(ref)
        numbers = {p: i for i, (p, _) in enumerate(node.content.pages, start=1)}
        return {"uuid": node.uuid, "name": node.title, "transcripts": [
            {"page": numbers.get(t["page_id"]), "page_id": t["page_id"], "kind": t["kind"], "ink": t["ink"],
             "stale": node.ink.get(t["page_id"]) != t["ink"], "text": t["text"], "data": t["data"],
             "by": t["author"], "at": t["updated_at"]}
            for t in self.store.transcripts(node.uuid, kind=kind)]}

    async def delete_transcript(self, ref: str, page: int | str, kind: str = "text") -> int:
        node = await self.library.get(ref)
        return self.store.transcript_delete(node.uuid, node.page_id(page) or "", kind)

    # --- changes ------------------------------------------------------------------------------

    async def changes(self, since: int | None = None, *, doc: str | None = None, **options: Any) -> dict[str, Any]:
        uuid = (await self.library.get(doc, folders=True)).uuid if doc else None
        return await self.feed.read(since, uuid=uuid, **options)

    def prune(self) -> int:
        """Drop events and ink versions past the retention window."""
        return self.store.prune(now() - self.settings.retention_days * 86400)


_bridge: InkBridge | None = None


def get_bridge() -> InkBridge:
    global _bridge
    if _bridge is None:
        _bridge = InkBridge()
    return _bridge
