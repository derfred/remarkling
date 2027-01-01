"""The whole library on the tablet: every document and folder, with lookup and listing.

Built from the cloud's root index and the cached index, metadata and content blobs, so listing it
costs one request while nothing changed and downloads no document. A document can be named by its
UUID, the ID a push gave it (rm-xxxxxx), its path (/Work/Notes) or its name, if only one has it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from ..errors import Ambiguous, BadRequest, NotFound
from .cloud import CloudTransport, Entry, Index, location
from .ink import version_of
from ..document.rmdoc import page_order
from .naming import clean_title
from ..store import Store

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
_DOC_ID = re.compile(r"rm-[a-z2-7]{6}(?:\.\d+)?")
KINDS = ("document", "folder", "notebook", "pdf", "epub")
SORTS = ("modified", "opened", "name")


@dataclass(frozen=True)
class Content:
    """What we use of a .content file."""

    file_type: str | None = None
    page_count: int | None = None
    tags: tuple[str, ...] = ()
    page_tags: tuple[tuple[str, str], ...] = ()  # (page ID, tag)
    pages: tuple[tuple[str | None, int | None], ...] = ()  # (page ID, PDF page), in tablet order
    last_page_id: str | None = None  # where it was last open

    @classmethod
    def of(cls, content: dict) -> Content:
        count = content.get("pageCount")
        count = count if isinstance(count, int) else None
        file_type = content.get("fileType") or None
        # The PDF's own page count is not in .content; redirections never point past it.
        pages = tuple(page_order(content, 10**6 if content.get("cPages") or content.get("pages") else count or 0)
                      ) if file_type == "pdf" else tuple((p, None) for p, _ in page_order(content, 0))
        page_tags = tuple((t["pageId"], t["name"]) for t in content.get("pageTags") or []
                          if isinstance(t, dict) and t.get("pageId") and t.get("name"))
        last = ((content.get("cPages") or {}).get("lastOpened") or {}).get("value")
        return cls(file_type, len(pages) or count, tag_names(content), page_tags, pages, last or None)


def tag_names(content: dict) -> tuple[str, ...]:
    names = [t.get("name") if isinstance(t, dict) else t for t in content.get("tags") or []]
    return tuple(n for n in names if n)


@dataclass
class Node:
    uuid: str
    hash: str  # of the document index: changes whenever anything in the document does
    name: str
    folder: bool
    parent: str  # folder UUID, "" for the top level, "trash"
    location: str  # path of the folder it is in
    trashed: bool
    metadata: dict[str, Any]
    files: dict[str, Entry]  # by name relative to the UUID: ".pdf", "/<page>.rm"
    content: Content = field(default_factory=Content)
    doc_id: str | None = None  # the ID a push gave it

    @property
    def path(self) -> str:
        return f"{self.location.rstrip('/')}/{self.name}"

    @property
    def title(self) -> str:
        """The name without the ID a push adds to it."""
        return clean_title(self.name) or self.name

    @property
    def ink(self) -> dict[str, str]:
        """Page ID -> hash of its strokes file."""
        return {n[1:-3]: e.hash for n, e in self.files.items() if n.startswith("/") and n.endswith(".rm")}

    @property
    def ink_version(self) -> str:
        return version_of(self.ink)

    @property
    def modified(self) -> float | None:
        return _ms(self.metadata.get("lastModified"))

    @property
    def opened(self) -> float | None:
        return _ms(self.metadata.get("lastOpened"))

    @property
    def last_page(self) -> int | None:
        """The page it was last open at, 1-based."""
        for i, (page_id, _) in enumerate(self.content.pages, start=1):
            if page_id is not None and page_id == self.content.last_page_id:
                return i
        page = self.metadata.get("lastOpenedPage")
        return page + 1 if isinstance(page, int) and self.opened else None

    @property
    def size(self) -> int:
        return sum(e.size for e in self.files.values())

    def page_number(self, page: int | str) -> int:
        """The 1-based number of a page given by number or ID."""
        pages = self.content.pages
        if isinstance(page, int) or str(page).isdigit():
            if 1 <= int(page) <= (len(pages) or self.content.page_count or 0):
                return int(page)
        else:
            for i, (page_id, _) in enumerate(pages, start=1):
                if page_id == page:
                    return i
        raise NotFound(f"{self.name!r} has no page {page}")

    def page_id(self, page: int | str) -> str | None:
        number = self.page_number(page)
        return self.content.pages[number - 1][0] if number <= len(self.content.pages) else None

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": self.uuid, "name": self.title}
        if self.doc_id:
            out["doc_id"] = self.doc_id
        if self.folder:
            return {**out, "path": self.path, "type": "folder", "modified": iso(self.modified),
                    **({"trashed": True} if self.trashed else {})}
        c = self.content
        out |= {"folder": self.location, "type": c.file_type or "document", "pages": c.page_count,
                "modified": iso(self.modified), "opened": iso(self.opened), "last_page": self.last_page}
        if c.tags:
            out["tags"] = list(c.tags)
        if c.page_tags:
            numbers = {pid: i for i, (pid, _) in enumerate(c.pages, start=1)}
            out["page_tags"] = [{"page": numbers[p], "tag": t} for p, t in c.page_tags if p in numbers]
        if self.ink:
            out["inked_pages"] = len(self.ink)
        if self.metadata.get("pinned"):
            out["pinned"] = True
        if self.trashed:
            out["trashed"] = True
        return out


def _ms(value: Any) -> float | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    return ms / 1000 if ms > 0 else None


def iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if t else None


def parse_time(value: str | float | None, name: str = "time") -> float | None:
    """Epoch seconds from an ISO date or datetime (UTC unless it says otherwise) or a number."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise BadRequest(f"{name} must be an ISO date or datetime, e.g. 2026-11-29") from None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


class Library:
    def __init__(self, transport: CloudTransport, store: Store):
        self.transport, self.store = transport, store
        self._nodes: tuple[str, dict[str, Node]] | None = None
        self._feed_root: str | None = None  # where the change feed was at the last lookup
        self._contents: dict[str, Content] = {}  # by .content blob hash

    @property
    def recent(self) -> float:
        """The `max_age` to look up a document with that will be written to: what reading makes do
        with, but not the older state it falls back on. The commit asks for the current root itself."""
        return self.transport.root_max_age

    async def nodes(self, max_age: float | None = None) -> dict[str, Node]:
        """Every document and folder by UUID, the trash included.

        As it was a few seconds ago at most, but never from before what the change feed has reported.
        With `max_age`, at most so many seconds ago; `cloud.KNOWN` is the newest state seen, with
        everything this bridge wrote, and costs no request. See CloudTransport.root."""
        return (await self.snapshot(max_age))[1]

    async def snapshot(self, max_age: float | None = None) -> tuple[str, dict[str, Node]]:
        """(root hash, nodes); see `nodes`."""
        if (feed_root := self.store.feed_root()) != self._feed_root:
            self._feed_root = feed_root
            self.transport.recorded(feed_root)
        root, entries = await self.transport.entries(max_age)
        if self._nodes is None or self._nodes[0] != root:
            self._nodes = (root, await self._build(entries))
        doc_ids = self.store.doc_ids()  # pushes change these without a new root
        for uuid, node in self._nodes[1].items():
            node.doc_id = doc_ids.get(uuid)
        return self._nodes

    async def _build(self, entries: dict[str, tuple[Entry, Index, dict]]) -> dict[str, Node]:
        files = {u: {f.id.removeprefix(u): f for f in index.entries} for u, (_, index, _) in entries.items()}
        wanted = [fs[".content"] for fs in files.values() if ".content" in fs]
        missing = [f for f in wanted if f.hash not in self._contents]
        if missing:
            self._contents |= {h: Content.of(c) for h, c in (await self.transport.contents(missing)).items()}
        keep = {f.hash for f in wanted}
        self._contents = {h: c for h, c in self._contents.items() if h in keep}
        metas = {u: m for u, (_, _, m) in entries.items()}
        out = {}
        for u, (entry, _, meta) in entries.items():
            content = files[u].get(".content")
            out[u] = Node(
                uuid=u, hash=entry.hash, name=meta.get("visibleName") or u,
                folder=meta.get("type") == "CollectionType", parent=meta.get("parent", ""),
                location=location(meta, metas), trashed=_trashed(meta, metas), metadata=meta, files=files[u],
                content=self._contents[content.hash] if content else Content(),
            )
        return out

    async def get(self, ref: str, *, folders: bool = False, trashed: bool = True,
                  max_age: float | None = None) -> Node:
        """The document (or folder, with `folders`) a reference names; see `nodes` for `max_age`."""
        ref = ref.strip()
        nodes = await self.nodes(max_age)
        if _UUID.fullmatch(ref):
            node = nodes.get(ref.lower())
            if node is None:
                raise NotFound(f"no document {ref} on the tablet")
            return self._check(node, folders)
        if _DOC_ID.fullmatch(ref):
            return self._check(self._by_doc_id(ref, nodes), folders)
        found = [n for n in nodes.values() if not n.trashed and (folders or not n.folder)]
        if ref.startswith("/"):
            path = "/" + "/".join(p for p in ref.split("/") if p)
            found = (_exact(found, path, lambda n: n.path) or
                     _exact(found, path, lambda n: f"{n.location.rstrip('/')}/{n.title}"))
        else:
            found = _exact(found, ref, lambda n: n.name) or _exact(found, ref, lambda n: n.title)
        if not found:
            raise NotFound(f"no document {ref!r}; search for it, or give a UUID, rm- ID or path")
        if len(found) > 1:
            raise Ambiguous(f"{len(found)} documents are called {ref!r}; use a UUID: " +
                            ", ".join(f"{n.uuid} ({n.path})" for n in found[:10]))
        return found[0]

    def _by_doc_id(self, ref: str, nodes: dict[str, Node]) -> Node:
        docs = [d for d in ([self.store.get(ref)] if "." in ref else self.store.parts(ref)) if d]
        if not docs:
            raise NotFound(f"no document {ref}")
        there = [nodes[d.rm_uuid] for d in docs if d.rm_uuid in nodes]
        if not there:
            raise NotFound(f"{ref} ({docs[0].title}) is not on the tablet (deleted, or never uploaded)")
        if len(there) > 1:
            raise Ambiguous(f"{ref} was split into {', '.join(d.doc_id for d in docs)}; name one of them")
        return there[0]

    @staticmethod
    def _check(node: Node, folders: bool) -> Node:
        if node.folder and not folders:
            raise BadRequest(f"{node.path} is a folder")
        return node

    async def list(self, *, folder: str | None = None, recursive: bool = True, tag: str | None = None,
                   kind: str | None = None, modified_since: float | None = None,
                   opened_since: float | None = None, trashed: bool = False, sort: str = "modified") -> list[Node]:
        if kind is not None and kind not in KINDS:
            raise BadRequest(f"type must be one of {', '.join(KINDS)}")
        if sort not in SORTS:
            raise BadRequest(f"sort must be one of {', '.join(SORTS)}")
        at = None
        if folder is not None:
            at = "/" + "/".join(p for p in folder.split("/") if p)
        nodes = await self.nodes()
        if at not in (None, "/") and not any(n.folder and not n.trashed and n.path.lower() == at.lower()
                                             for n in nodes.values()):
            raise NotFound(f"no folder {at}")
        out = []
        for n in nodes.values():
            if n.trashed != trashed or not _is_kind(n, kind):
                continue
            if at is not None and not _inside(n.location, at, recursive):
                continue
            if tag is not None and tag.lower() not in {t.lower() for t in (*n.content.tags, *(t for _, t in n.content.page_tags))}:
                continue
            if modified_since is not None and (n.modified or 0) < modified_since:
                continue
            if opened_since is not None and (n.opened or 0) < opened_since:
                continue
            out.append(n)
        if sort == "name":
            return sorted(out, key=lambda n: n.name.lower())
        return sorted(out, key=lambda n: -((n.opened if sort == "opened" else n.modified) or 0))


def _is_kind(n: Node, kind: str | None) -> bool:
    if kind is None or kind == "document":
        return not n.folder
    return n.folder if kind == "folder" else not n.folder and n.content.file_type == kind


def _inside(where: str, at: str, recursive: bool) -> bool:
    where, at = where.lower().rstrip("/"), at.lower().rstrip("/")
    return where == at or (recursive and where.startswith(at + "/"))


def _exact(nodes: Iterable[Node], value: str, key) -> list[Node]:
    """The nodes with exactly that key, else those that differ in case only."""
    nodes = list(nodes)
    return [n for n in nodes if key(n) == value] or [n for n in nodes if key(n).lower() == value.lower()]


def _trashed(meta: dict, metas: dict[str, dict]) -> bool:
    """Whether it, or a folder above it, is deleted or in the trash."""
    seen: set[str] = set()
    while True:
        parent = meta.get("parent", "")
        if meta.get("deleted") or parent == "trash":
            return True
        if not parent or parent in seen or parent not in metas:
            return False
        seen.add(parent)
        meta = metas[parent]
