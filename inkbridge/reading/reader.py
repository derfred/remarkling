"""Reading documents: their text, their pages as images, and their ink, all of it or what is new.

Everything comes from the tablet's cloud as it is now. Only the files a request needs are fetched,
by content hash, through a small in-memory cache.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any

import pymupdf

from ..tablet import ink as inks
from ..tablet.cloud import CloudTransport, Entry
from ..errors import BadRequest, NotFound
from ..tablet.library import Library, Node, iso
from ..document.renderer import PageNotFound, Renderer
from ..document.rmdoc import RmDoc
from ..document.scene import COLORS, COLOR_NAMES, unpack_points, unpack_rects
from ..store import Store
from .textindex import mark_texts, print_file, print_texts

log = logging.getLogger(__name__)

TEXT_CHARS = 40_000  # of a text response; the rest is paged
# New ink closer together than this (points) is one region; a region is at most this tall.
REGION_GAP = 24.0
REGION_MAX = 700.0
REGION_MARGIN = 30.0  # around a region's image
# Documents with more inked pages than this have only the strokes of the pages asked for fetched.
FEW_PAGES = 30
DETAILS = ("regions", "strokes")


class BlobCache:
    """Recently used file contents by hash, up to `size` bytes."""

    def __init__(self, size: int = 96 * 2**20):
        self.size = size
        self._data: OrderedDict[str, bytes] = OrderedDict()
        self._total = 0

    def get(self, h: str) -> bytes | None:
        if (data := self._data.get(h)) is not None:
            self._data.move_to_end(h)
        return data

    def put(self, h: str, data: bytes) -> None:
        if h in self._data or len(data) > self.size:
            return
        self._data[h] = data
        self._total += len(data)
        while self._total > self.size:
            _, dropped = self._data.popitem(last=False)
            self._total -= len(dropped)


def parse_pages(spec: str | None) -> list[int] | None:
    """"1,3,5-8" as page numbers, None for every page."""
    if not spec:
        return None
    out: list[int] = []
    for part in str(spec).split(","):
        first, dash, last = part.strip().partition("-")
        try:
            a, b = int(first), int(last) if dash else int(first)
        except ValueError:
            raise BadRequest('pages must look like "1,3,5-8"') from None
        if a < 1 or b < a or b - a > 5000:
            raise BadRequest(f"no such page range: {part.strip()}")
        out += range(a, b + 1)
    return sorted(set(out))


class Reader:
    def __init__(self, transport: CloudTransport, library: Library, store: Store, rm_width: float):
        self.transport, self.library, self.store, self.rm_width = transport, library, store, rm_width
        self.blobs = BlobCache()
        self._renderers: OrderedDict[tuple, Renderer] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._render_lock = asyncio.Lock()

    async def blob(self, entry: Entry) -> bytes:
        lock = self._locks.setdefault(entry.hash, asyncio.Lock())
        try:
            async with lock:  # concurrent requests for a file share one download
                if (data := self.blobs.get(entry.hash)) is None:
                    data = await self.transport.get_blob(entry.hash, entry.id)
                    self.blobs.put(entry.hash, data)
                return data
        finally:
            if not lock.locked():
                self._locks.pop(entry.hash, None)

    async def document(self, node: Node, inked: set[str] | None = None) -> RmDoc:
        """The document's files; with `inked`, only those pages' strokes."""
        names = [n for n in node.files if inked is None or not n.endswith(".rm") or n[1:-3] in inked]
        data = await asyncio.gather(*(self.blob(node.files[n]) for n in names))
        return RmDoc(node.uuid, {node.uuid + n: d for n, d in zip(names, data)})

    async def renderer(self, node: Node, inked: set[str] | None = None) -> Renderer:
        """A renderer of the document as it is; with `inked`, one that has only those pages' ink."""
        key = (node.uuid, node.hash, frozenset(inked) if inked is not None else None)
        for k in (key, (node.uuid, node.hash, None)):
            if k in self._renderers:
                self._renderers.move_to_end(k)
                return self._renderers[k]
        async with self._render_lock:  # one at a time: it can hold a whole document in memory
            if key not in self._renderers:
                self._renderers[key] = await asyncio.to_thread(Renderer, await self.document(node, inked), self.rm_width)
                while len(self._renderers) > 4:
                    self._renderers.popitem(last=False)
            return self._renderers[key]

    async def page_renderer(self, node: Node, page: int | str) -> tuple[Renderer, int]:
        """A renderer with at least the ink of one page, and that page's number."""
        if node.folder:
            raise BadRequest(f"{node.path} is a folder")
        inked = None
        if len(node.ink) > FEW_PAGES and node.content.pages:
            page_id = node.page_id(page)
            inked = {page_id} if page_id else set()
        renderer = await self.renderer(node, inked)
        try:
            return renderer, renderer.number(int(page) if str(page).isdigit() else page)
        except PageNotFound:
            raise NotFound(f"{node.name!r} has no page {page}") from None

    # --- what a document is -------------------------------------------------------------------

    def info(self, node: Node, nodes: dict[str, Node]) -> dict[str, Any]:
        """Everything known about a document short of its content."""
        self.store.ink_version_put(node.uuid, node.ink_version, node.ink)
        out = node.summary()
        out["path"] = node.path
        out["size"] = node.size
        out["ink"] = {"version": node.ink_version, "pages": len(node.ink)}
        transcribed = self._transcripts(node)
        numbers = []
        for i, (page_id, pdf_page) in enumerate(node.content.pages, start=1):
            page: dict[str, Any] = {"number": i, "id": page_id}
            if pdf_page is not None:
                page["pdf_page"] = pdf_page + 1
            if page_id in node.ink:
                page["ink"] = node.ink[page_id]
            if page_id in transcribed:
                page["transcripts"] = {k: "stale" if t["stale"] else "current" for k, t in transcribed[page_id].items()}
            numbers.append(page)
        out["page_list"] = numbers
        info = self.store.info_get(node.uuid)
        if info["context"] is not None:
            out["context"] = info["context"]
        if info["replaces"]:
            out["replaces"] = self._ref(info["replaces"], nodes)
        replaced_by = [u for u, i in self.store.infos().items() if i["replaces"] == node.uuid]
        if replaced_by:
            out["replaced_by"] = [self._ref(u, nodes) for u in replaced_by]
        if info["areas"]:
            out["areas"] = sorted({a["name"] for a in info["areas"]})
        doc = self.store.get(node.doc_id) if node.doc_id else None
        if doc is not None:
            out["pushed"] = {"at": iso(doc.pushed_at), "kind": doc.source_kind, "source": doc.source_ref}
        return out

    @staticmethod
    def _ref(uuid: str, nodes: dict[str, Node]) -> dict[str, Any]:
        n = nodes.get(uuid)
        if n is None:
            return {"uuid": uuid, "removed": True}
        return {"uuid": uuid, "name": n.title, **({"doc_id": n.doc_id} if n.doc_id else {}),
                **({"trashed": True} if n.trashed else {})}

    def _transcripts(self, node: Node) -> dict[str, dict[str, dict[str, Any]]]:
        """Page ID -> kind -> the transcript of the page's current ink, else the newest one (stale)."""
        current = node.ink
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for t in self.store.transcripts(node.uuid):  # newest first
            kinds = out.setdefault(t["page_id"], {})
            stale = current.get(t["page_id"]) != t["ink"]
            if t["kind"] in kinds and (stale or not kinds[t["kind"]]["stale"]):
                continue
            kinds[t["kind"]] = {
                "text": t["text"], "stale": stale, "at": iso(t["updated_at"]),
                **({"by": t["author"]} if t["author"] else {}), **({"data": t["data"]} if t["data"] is not None else {}),
            }
        return out

    # --- text ---------------------------------------------------------------------------------

    async def text(self, node: Node, pages: str | None = None) -> dict[str, Any]:
        """Per page: printed and typed text, highlighted passages and transcripts. About TEXT_CHARS
        at a time; "next" is the `pages` to ask for then."""
        if node.folder:
            raise BadRequest(f"{node.path} is a folder")
        wanted = parse_pages(pages)
        printed = await self._printed(node)
        transcripts = self._transcripts(node)
        order = list(node.content.pages) or [(None, i) for i in range(len(printed))]
        epub = node.content.file_type == "epub"
        out: dict[str, Any] = {"uuid": node.uuid, "name": node.title, "pages": []}
        items = [(i, pid, pdf) for i, (pid, pdf) in enumerate(order, start=1)]
        if epub:
            # The tablet lays an EPUB out itself: its pages have the ink, MuPDF's have the text.
            out["note"] = "an EPUB's printed pages are numbered on their own; tablet_pages are the tablet's"
            if wanted is None:
                out["tablet_pages"] = [p for i, pid, _ in items if len(p := await self._page_text(node, i, pid, transcripts)) > 1]
            items = [(i + 1, None, i) for i in range(len(printed))]
        if wanted is not None:
            missing = set(wanted) - {i for i, _, _ in items}
            if missing:
                raise NotFound(f"{node.name!r} has no page {min(missing)}")
            items = [x for x in items if x[0] in set(wanted)]
        chars = 0
        for at, (number, page_id, pdf_page) in enumerate(items):
            page = await self._page_text(node, number, page_id, transcripts)
            if pdf_page is not None and pdf_page < len(printed) and printed[pdf_page]:
                page = {"page": number, "print": printed[pdf_page], **page}
            size = len(str(page))
            if out["pages"] and chars + size > TEXT_CHARS:
                out["next"] = _spec([n for n, _, _ in items[at:]])
                break
            chars += size
            if len(page) > 1 or wanted is not None:
                out["pages"].append(page)
        return out

    async def _page_text(self, node: Node, number: int, page_id: str | None, transcripts: dict) -> dict[str, Any]:
        """What was written on a page: typed text, highlighted passages, transcripts."""
        page: dict[str, Any] = {"page": number}
        if page_id in node.ink:
            typed, highlights = await self._marks(node, page_id)
            if typed:
                page["typed"] = typed
            if highlights:
                page["highlights"] = highlights
            if not (typed or highlights) and page_id not in transcripts:
                page["handwriting"] = "not transcribed"
        if page_id in transcripts:
            page["transcripts"] = transcripts[page_id]
        return page

    async def _printed(self, node: Node) -> list[str]:
        found = print_file(node)
        if found is None:
            return []
        file_type, entry = found
        if self.store.text_sources().get((node.uuid, "print")) == entry.hash:
            rows = {int(p): t for p, t in self.store.text_rows(node.uuid, "print").items()}
            if rows:
                return [rows.get(i, "") for i in range(max(rows) + 1)]
        data = await self.blob(entry)
        try:
            return await asyncio.to_thread(print_texts, data, file_type)
        except Exception as e:
            raise BadRequest(f"unreadable {file_type}: {e}") from e

    async def _marks(self, node: Node, page_id: str) -> tuple[str, list[str]]:
        try:
            return await asyncio.to_thread(mark_texts, await self.blob(node.files[f"/{page_id}.rm"]))
        except Exception:
            log.warning("could not read page", extra={"rm_uuid": node.uuid, "page_id": page_id}, exc_info=True)
            return "", []

    # --- ink ----------------------------------------------------------------------------------

    def base(self, node: Node, since: str | None) -> dict[str, str]:
        """The pages (ID -> strokes hash) of the ink version `since` names; none for None."""
        if since in (None, "", inks.NO_INK):
            return {}
        if since == node.ink_version:
            return node.ink
        pages = self.store.ink_version_get(node.uuid, since)
        if pages is None:
            raise NotFound(f"no ink version {since} of {node.name!r} (they are kept for a while only); "
                           "leave since out for all of its ink")
        return pages

    async def old_items(self, node: Node, page_id: str | None, base: dict[str, str]) -> set[str] | None:
        """The IDs a page's base version had. None if that version can no longer be read."""
        h = base.get(page_id) if page_id else None
        if h is None:
            return set()
        found = inks.items(self.store, h)
        if found is None:
            try:
                data = await self.transport.get_blob(h, f"{node.uuid}/{page_id}.rm")
                found = await asyncio.to_thread(inks.items, self.store, h, data)
            except Exception:
                log.warning("base strokes unreadable", extra={"rm_uuid": node.uuid, "page_id": page_id})
                return None
        return set(found["strokes"]) | set(found["highlights"])

    async def ink(self, node: Node, since: str | None = None, pages: str | None = None,
                  detail: str = "regions") -> dict[str, Any]:
        """The ink on a document, or with `since` (an ink version) only what was added to it, per page:
        regions (where, the printed text there, the answer areas it is in), or every stroke's points."""
        if node.folder:
            raise BadRequest(f"{node.path} is a folder")
        if detail not in DETAILS:
            raise BadRequest(f"detail must be one of {', '.join(DETAILS)}")
        base = self.base(node, since)
        self.store.ink_version_put(node.uuid, node.ink_version, node.ink)
        wanted = parse_pages(pages)
        current = node.ink
        order = {pid: i for i, (pid, _) in enumerate(node.content.pages, start=1) if pid}
        changed = [p for p in current if current[p] != base.get(p)]
        changed = sorted((p for p in changed if p in order and (wanted is None or order[p] in wanted)),
                         key=lambda p: order[p])
        erased = [order[p] for p in base if p not in current and p in order and (wanted is None or order[p] in wanted)]
        out: dict[str, Any] = {"uuid": node.uuid, "name": node.title, "version": node.ink_version,
                               "since": since or None, "pages": []}
        if erased:
            out["cleared_pages"] = sorted(erased)
        if not changed:
            return out
        renderer = await self.renderer(node, set(changed))
        areas = self.store.info_get(node.uuid)["areas"] or []
        for page_id in changed:
            data = await self.blob(node.files[f"/{page_id}.rm"])
            entry: dict[str, Any] = {"page": order[page_id], "id": page_id, "ink": current[page_id]}
            try:
                new = await asyncio.to_thread(inks.items, self.store, current[page_id], data)
            except Exception as e:
                out["pages"].append(entry | {"error": f"unreadable strokes: {e}"})
                continue
            old = await self.old_items(node, page_id, base)
            if old is None:
                entry["note"] = "its earlier ink can no longer be read, so all of the page's ink is given"
                old = set()
            entry["removed"] = len(old - set(new["strokes"]) - set(new["highlights"]))
            found = await asyncio.to_thread(page_ink, renderer, order[page_id], old, areas, detail)
            if found["added"] or entry["removed"]:
                out["pages"].append(entry | found)
        return out

    def strokes(self, node: Node, since: float | None = None, page: int | str | None = None, *,
                removed: bool = False, limit: int = 2000) -> dict[str, Any]:
        """The pen items stored for a document, by first-seen time then write order, each decoded to
        JSON. `at` is when the bridge first saw the item and `origin` how (sync | import): a .rm file
        carries the order of the items (their counter) but not their time, so `at` is the sync
        observation they arrived in — everything first seen in one sync shares it. `since` is a time
        (epoch or ISO) to start from; with `removed`, items seen gone (erased, undone) come too, with
        `removed_at`."""
        if node.folder:
            raise BadRequest(f"{node.path} is a folder")
        page_id = node.page_id(page) if page is not None else None
        rows = self.store.strokes_get(node.uuid, page_id=page_id, since=since, removed=removed, limit=limit)
        numbers = {pid: i for i, (pid, _) in enumerate(node.content.pages, start=1)}
        return {
            "uuid": node.uuid, "name": node.title, "since": iso(since), "removed": removed, "count": len(rows),
            "strokes": [_stroke_json(numbers.get(r["page_id"]), r) for r in rows],
        }

    async def png(self, node: Node, page: int | str, *, width: int | None = None, top: float | None = None,
                  bottom: float | None = None, ink: bool = True, since: str | None = None) -> bytes:
        """A page, or a band of it, as a PNG. With `since`, ink it had then is drawn pale."""
        renderer, number = await self.page_renderer(node, page)
        faded: set[str] = set()
        if since:
            page_id = renderer.pages[number - 1].id
            faded = await self.old_items(node, page_id, self.base(node, since)) or set()
        return await asyncio.to_thread(renderer.png, number, width, top=top, bottom=bottom, ink=ink, faded=faded)

    async def strips(self, node: Node, found: dict[str, Any], limit: int, skip: int = 0
                     ) -> tuple[list[dict[str, Any]], list[bytes], int]:
        """Images of the regions in an `ink` result, from `skip` on: (page and rect of each, PNGs,
        how many regions there are in all)."""
        regions = [(p["page"], r["rect"]) for p in found["pages"] for r in p.get("regions", [])]
        which, images = [], []
        for page, rect in regions[skip:skip + limit]:
            which.append({"page": page, "rect": rect})
            images.append(await self.png(node, page, top=rect[1] - REGION_MARGIN, bottom=rect[3] + REGION_MARGIN,
                                         since=found["since"]))
        return which, images, len(regions)


def _stroke_json(page: int | None, r: dict[str, Any]) -> dict[str, Any]:
    """A stored pen item as JSON for the API: the binary payload decoded, the pen as names."""
    out: dict[str, Any] = {
        "page": page, "page_id": r["page_id"], "id": r["item_id"], "kind": r["kind"],
        "origin": r["origin"], "at": iso(r["at"]), "ink": r["ink"],
        "tool": r["tool"], "color": COLOR_NAMES.get(r["color"], "black"),
        "thickness": r["thickness"], "hidden": r["hidden"],
        "bbox": [r["x0"], r["y0"], r["x1"], r["y1"]], "n_points": r["n_points"],
        **({"removed_at": iso(r["removed_at"])} if r["removed_at"] is not None else {}),
        **({"anchor": r["anchor"]} if r["anchor"] else {}),
    }
    if r["rgba"] is not None:
        v = r["rgba"]
        out["rgba"] = [(v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255]
    else:
        out["rgb"] = [round(c, 3) for c in COLORS.get(r["color"], (0, 0, 0))]
    if r["kind"] == "stroke":
        # [x, y, pressure, speed, width, direction], as the reader's "strokes" detail gives them
        out["points"] = [[x, y, pr, sp, w, d] for x, y, sp, d, w, pr in unpack_points(r["points"])]
    else:
        out["text"] = r["text"]
        out["rects"] = [list(rect) for rect in unpack_rects(r["points"])]
    return out


def page_ink(renderer: Renderer, number: int, old: set[str], areas: list[dict], detail: str) -> dict[str, Any]:
    """What a page has beyond the items `old`. Rects and points are in points on the rendered page."""
    page, info, mapping = renderer.ink(number), renderer.pages[number - 1], renderer.mapping(number)
    strokes = [s for s in page.strokes if s.id not in old]
    highlights = [h for h in page.highlights if h.id not in old]
    out: dict[str, Any] = {"added": len(strokes) + len(highlights),
                           "size": [round(info.width, 1), round(info.height, 1)]}
    boxes = []  # (x0, y0, x1, y1, highlighted text or None)
    for s in strokes:
        pts = [mapping.pt(x, y) for x, y in s.points]
        boxes.append((min(p.x for p in pts), min(p.y for p in pts), max(p.x for p in pts), max(p.y for p in pts), None))
    for h in highlights:
        for i, (x, y, w, hh) in enumerate(h.rects):
            a, b = mapping.pt(x, y), mapping.pt(x + w, y + hh)
            boxes.append((a.x, a.y, b.x, b.y, h.text.strip() if i == 0 else ""))
    dx, dy = renderer.pdf_offset(number)
    here = [a for a in areas if a["page"] == info.pdf_page and info.pdf_page is not None]
    named = {a["name"]: (a["rect"][0] + dx, a["rect"][1] + dy, a["rect"][2] + dx, a["rect"][3] + dy) for a in here}
    if detail == "strokes":
        out["mapping"] = {"scale": mapping.scale, "x0": mapping.x0, "y0": mapping.y0,
                          "use": "page point = (x * scale + x0, y * scale + y0); points are the pen's own units"}
        out["fields"] = ["x", "y", "pressure", "speed", "width", "direction"]
        out["strokes"] = [{
            "id": s.id, "tool": s.tool, "color": s.color_name, "thickness": s.thickness,
            "points": [[round(p.x, 2), round(p.y, 2), p.pressure, p.speed, p.width, p.direction] for p in s.samples],
        } for s in strokes]
        out["highlights"] = [{"id": h.id, "text": h.text, "color": h.color, "rects": h.rects} for h in highlights]
        return out
    out["regions"] = _regions(renderer, number, boxes, named)
    if here:
        answers = {name: sum(_center_in(b, rect) for b in boxes) for name, rect in named.items()}
        out["areas"] = {n: c for n, c in answers.items() if c}
    return out


def _center_in(box: tuple, rect: tuple) -> bool:
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]


def _regions(renderer: Renderer, number: int, boxes: list[tuple], named: dict[str, tuple]) -> list[dict[str, Any]]:
    """Boxes grouped into bands down the page, each with the printed text beside it."""
    groups: list[list[tuple]] = []
    bottom = top = 0.0
    for box in sorted(boxes, key=lambda b: (b[1], b[0])):
        if groups and box[1] - bottom <= REGION_GAP and max(bottom, box[3]) - top <= REGION_MAX:
            groups[-1].append(box)
            bottom = max(bottom, box[3])
        else:
            groups.append([box])
            top, bottom = box[1], box[3]
    doc, _ = renderer.render(ink=False, numbers=[number])
    out = []
    with doc:
        page = doc[0]
        for group in groups:
            rect = (min(b[0] for b in group), min(b[1] for b in group), max(b[2] for b in group), max(b[3] for b in group))
            entry: dict[str, Any] = {"rect": [round(v, 1) for v in rect], "items": len(group)}
            clip = pymupdf.Rect(0, max(rect[1] - 4, 0), page.rect.width, min(rect[3] + 4, page.rect.height))
            near = " ".join(page.get_text("text", clip=clip).split())
            if near:
                entry["text"] = near if len(near) <= 600 else near[:600] + "…"
            marked = [b[4] for b in group if b[4]]
            if marked:
                entry["highlighted"] = marked
            inside = [n for n, r in named.items() if any(_center_in(b, r) for b in group)]
            if inside:
                entry["areas"] = inside
            out.append(entry)
    return out


def _spec(numbers: list[int]) -> str:
    """Page numbers as "3-7,9"."""
    runs: list[list[int]] = []
    for n in sorted(set(numbers)):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
