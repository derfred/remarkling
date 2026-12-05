"""Every pen stroke, kept in the store for good, with when it was written as far as can be told.

The tablet records the order of strokes (their IDs count up) but no time. The time comes from
watching: the change feed hands over each page whose strokes file changed, and the strokes new
in it are a batch, written in a window:

- after the page's previous change, by the tablet's clock (`modifed` in its .content entry), as
  recorded with the page last time. A page new to the bridge falls back to the latest change of the
  document's other pages, then to the document's creation, then to the end of the window.
- before the page's latest change, by the same clock, or when the bridge saw it if that is earlier
  or missing. The tablet often syncs minutes after it last changed a page, so its clock is the
  better bound.

A timing strategy (timing.py) places the batch's strokes in the window. Ink that was on the tablet
before strokes were kept is imported, all of it dated to when the import started (`stroke_import`):
the poller works through the library in the background, and the feed imports a page's earlier ink
itself when a page it has not got to yet changes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from ..document.scene import StrokeRecord, stroke_records
from ..store import Store, now
from . import timing
from .cloud import CloudError, CloudTransport
from .library import Library, Node

log = logging.getLogger(__name__)

RETRY_S = 600.0

# Returns a page's strokes file: (page ID, its hash) -> bytes.
Fetch = Callable[[str, str], Awaitable[bytes]]


def row(r: StrokeRecord) -> dict[str, Any]:
    """The columns of a stroke that come from the page."""
    x0, y0, x1, y1 = r.bbox
    return {"stroke_id": r.id, "author": r.author, "counter": r.counter, "tool": r.tool, "color": r.color,
            "rgba": r.rgba, "thickness": r.thickness, "anchor": r.anchor, "hidden": int(r.hidden),
            "x0": x0, "y0": y0, "x1": x1, "y1": y1, "n_points": r.n_points, "points": r.points}


def record_of(row: dict[str, Any]) -> StrokeRecord:
    """A stored stroke as the parser gave it."""
    return StrokeRecord(id=row["stroke_id"], author=row["author"], counter=row["counter"], tool=row["tool"],
                        color=row["color"], rgba=row["rgba"], thickness=row["thickness"], anchor=row["anchor"],
                        hidden=bool(row["hidden"]), points=bytes(row["points"]),
                        bbox=(row["x0"], row["y0"], row["x1"], row["y1"]))


class Strokes:
    def __init__(self, transport: CloudTransport, library: Library, store: Store, strategy: str | None = None):
        self.transport, self.library, self.store = transport, library, store
        self.strategy = timing.strategy(strategy)
        self._lock = asyncio.Lock()  # the feed and the import record one page at a time
        self._queue: list[tuple[str, dict[str, str]]] = []
        self._retry_at: dict[str, float] = {}

    # --- from the change feed -----------------------------------------------------------------

    async def observed(self, node: Node, old: dict[str, str], new: dict[str, str], seen_at: float,
                       fetch: Fetch) -> None:
        """Record the pages whose strokes file changed between two observations of a document
        (page ID -> hash, before and after). A page that cannot be read is logged and left out."""
        async with self._lock:
            recorded = {p: r for (_, p), r in self.store.stroke_pages(node.uuid).items()}
            floor = max((r["modified"] for r in recorded.values() if r["modified"] is not None),
                        default=node.created)
            for page in sorted(old.keys() | new.keys()):
                h, rec = new.get(page), recorded.get(page)
                if old.get(page) == h or (rec is not None and rec["ink"] == (h or "")):
                    continue
                try:
                    if rec is None and old.get(page):
                        # Ink from before the import got to this page.
                        try:
                            await self._import(node.uuid, page, old[page], None, fetch, seen_at)
                        except CloudError:  # its old file is gone: date all of it like the import
                            if h:
                                await self._import(node.uuid, page, h, node.page_modified(page), fetch, seen_at)
                            continue
                    modified = node.page_modified(page)
                    end = min(modified or seen_at, seen_at)
                    start = rec["modified"] if rec is not None and rec["modified"] is not None else floor
                    start = min(start if start is not None else end, end)
                    await self._record(node.uuid, page, h, modified, fetch, origin="sync", seen_at=seen_at,
                                       start=start, end=end)
                except Exception:  # a page we cannot read should not stop the feed
                    log.warning("could not record strokes", extra={"rm_uuid": node.uuid, "page_id": page},
                                exc_info=True)

    def gone(self, uuid: str, at: float) -> None:
        """A document was deleted for good: its strokes stay, marked gone."""
        self.store.strokes_gone(uuid, at)

    # --- the import ---------------------------------------------------------------------------

    def pending(self) -> list[tuple[str, dict[str, str]]]:
        """Documents with pages whose strokes were never recorded: (UUID, page ID -> hash), as the
        change feed last saw them. Nothing before the feed has started."""
        recorded = set(self.store.stroke_pages())
        out = []
        for uuid, state in self.store.feed_states().items():
            pages = {p: h for p, h in (state.get("ink") or {}).items() if (uuid, p) not in recorded}
            if pages and self._retry_at.get(uuid, 0) <= time.monotonic():
                out.append((uuid, pages))
        return out

    async def step(self) -> bool:
        """Import the earlier ink of one document. False once there is none left."""
        if not self._queue:
            self._queue = self.pending()
        if not self._queue:
            return False
        uuid, pages = self._queue.pop()
        node = (await self.library.nodes()).get(uuid)

        async def fetch(page: str, h: str) -> bytes:
            return await self.transport.get_blob(h, f"{uuid}/{page}.rm")

        at = now()
        async with self._lock:
            recorded = {p for _, p in self.store.stroke_pages(uuid)}  # the feed may have got there first
            for page, h in sorted(pages.items()):
                if page in recorded:
                    continue
                modified = node.page_modified(page) if node is not None and node.ink.get(page) == h else None
                try:
                    await self._import(uuid, page, h, modified, fetch, at)
                except CloudError:
                    # Changed since the feed saw it: the feed imports it with its next change.
                    log.info("strokes file gone before import", extra={"rm_uuid": uuid, "page_id": page})
                except Exception:
                    log.warning("could not import strokes", extra={"rm_uuid": uuid, "page_id": page}, exc_info=True)
                    self._retry_at[uuid] = time.monotonic() + RETRY_S
        return True

    async def _import(self, uuid: str, page: str, h: str, modified: float | None, fetch: Fetch,
                      seen_at: float) -> None:
        started = self.store.stroke_import_start(seen_at)
        await self._record(uuid, page, h, modified, fetch, origin="import", seen_at=seen_at,
                           start=started, end=started)

    # --- recording ----------------------------------------------------------------------------

    async def _record(self, uuid: str, page: str, h: str | None, modified: float | None, fetch: Fetch, *,
                      origin: str, seen_at: float, start: float, end: float) -> None:
        """A page as of its strokes file `h` (None: it has none now): its new strokes as a batch
        written between `start` and `end`, and those gone or back."""
        found = await asyncio.to_thread(stroke_records, await fetch(page, h)) if h else []
        known = self.store.stroke_states(uuid, page)
        present = {r.id for r in found}
        added = [r for r in found if r.id not in known]
        times = self.strategy.estimate(timing.Batch(start, end, added))
        rows = [row(r) | {"ink": h, "origin": origin, "seen_at": seen_at, "window_start": start, "window_end": end,
                          "t_start": t0, "t_end": t1, "timing": self.strategy.name}
                for r, (t0, t1) in zip(added, times)]
        removed = [s for s, at in known.items() if at is None and s not in present]
        back = [s for s, at in known.items() if at is not None and s in present]
        self.store.strokes_record(uuid, page, h or "", modified, rows, removed, back, seen_at)
        if rows or removed or back:
            log.info("strokes recorded", extra={"rm_uuid": uuid, "page_id": page, "origin": origin,
                                                "added": len(rows), "removed": len(removed), "back": len(back),
                                                "window_s": round(end - start, 1)})


def retime(store: Store, name: str | None = None) -> int:
    """Estimate the times of every stroke again with a strategy; returns how many strokes."""
    strategy = timing.strategy(name)
    count = 0
    for b in store.stroke_batches():
        rows = store.strokes(b["rm_uuid"], b["page_id"], ink=b["ink"], removed=True)
        batch = timing.Batch(rows[0]["window_start"], rows[0]["window_end"], [record_of(r) for r in rows])
        times = strategy.estimate(batch)
        store.stroke_times_set(b["rm_uuid"], b["page_id"],
                               [(r["stroke_id"], t0, t1) for r, (t0, t1) in zip(rows, times)], strategy.name)
        count += len(rows)
    return count
