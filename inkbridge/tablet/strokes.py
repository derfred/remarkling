"""Every pen stroke, kept in the store for good, with when it was first seen.

The tablet records the order of strokes (their IDs count up) but no time. The time comes from
watching: the change feed hands over each document whose ink changed, and the strokes new in a
page's strokes file are recorded with `at`, the observation the sync arrived in — everything first
seen in one sync shares it, and (counter, author) keeps their write order within it. A stroke that
disappears (erased, undone) stays in the table with `removed_at`; an undo clears it.

Ink that was on the tablet before strokes were kept is imported in the background by the poller,
one document at a time (`step`), dated to when the import started (`stroke_import`) and marked
`origin = "import"`. When the feed changes a page it has not recorded yet, it imports that page's
earlier ink first, so the new strokes are still told apart from the old.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

from . import ink
from .cloud import CloudError, CloudTransport
from ..store import Store, now

log = logging.getLogger(__name__)

RETRY_S = 600.0

# Returns a page's strokes file: (page ID, its hash) -> bytes.
Fetch = Callable[[str, str], Awaitable[bytes]]


class Strokes:
    def __init__(self, transport: CloudTransport, store: Store):
        self.transport, self.store = transport, store
        self._lock = asyncio.Lock()  # the feed and the import record one page at a time
        self._queue: list[tuple[str, dict[str, str]]] = []
        self._retry_at: dict[str, float] = {}

    # --- from the change feed -----------------------------------------------------------------

    async def observed(self, uuid: str, old: dict[str, str], new: dict[str, str], seen_at: float,
                       fetch: Fetch) -> None:
        """Record the pages whose strokes file changed between two observations of a document
        (page ID -> hash, before and after). A page that cannot be read is logged and left out."""
        async with self._lock:
            recorded = {p: r for (_, p), r in self.store.stroke_pages(uuid).items()}
            for page in sorted(old.keys() | new.keys()):
                h, rec = new.get(page), recorded.get(page)
                if old.get(page) == h or (rec is not None and rec["ink"] == (h or "")):
                    continue
                try:
                    if rec is None and old.get(page):
                        # Ink from before this page was ever recorded: import it first.
                        await self._import(uuid, page, old[page], fetch)
                    await self._record(uuid, page, h, fetch, origin="sync", at=seen_at)
                except Exception:  # a page we cannot read should not stop the feed
                    log.warning("could not record strokes", extra={"rm_uuid": uuid, "page_id": page},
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

        async def fetch(page: str, h: str) -> bytes:
            return await self.transport.get_blob(h, f"{uuid}/{page}.rm")

        at = self.store.stroke_import_start(now())
        async with self._lock:
            recorded = {p for _, p in self.store.stroke_pages(uuid)}  # the feed may have got there first
            for page, h in sorted(pages.items()):
                if page in recorded:
                    continue
                try:
                    await self._record(uuid, page, h, fetch, origin="import", at=at)
                except CloudError:
                    # Changed since the feed saw it: the feed records it with its next change.
                    log.info("strokes file gone before import", extra={"rm_uuid": uuid, "page_id": page})
                except Exception:
                    log.warning("could not import strokes", extra={"rm_uuid": uuid, "page_id": page}, exc_info=True)
                    self._retry_at[uuid] = time.monotonic() + RETRY_S
        return True

    # --- recording ----------------------------------------------------------------------------

    async def _import(self, uuid: str, page: str, h: str, fetch: Fetch) -> None:
        await self._record(uuid, page, h, fetch, origin="import", at=self.store.stroke_import_start(now()))

    async def _record(self, uuid: str, page: str, h: str | None, fetch: Fetch, *, origin: str, at: float) -> None:
        """A page as of its strokes file `h` (None: it has none now): the strokes new in it, those
        seen gone, and those back (an undone erase)."""
        found = await asyncio.to_thread(ink.records, await fetch(page, h)) if h else []
        known = self.store.stroke_states(uuid, page)
        present = {r["id"] for r in found}
        added = [r for r in found if r["id"] not in known]
        removed = [s for s, gone in known.items() if gone is None and s not in present]
        back = [s for s, gone in known.items() if gone is not None and s in present]
        rows = [{"item_id": r["id"], "author": r["author"], "counter": r["counter"], "kind": r["kind"],
                 "data": json.dumps(r["data"])} for r in added]
        self.store.strokes_record(uuid, page, h or "", origin, at, rows, removed, back)
        if rows or removed or back:
            log.info("strokes recorded", extra={"rm_uuid": uuid, "page_id": page, "origin": origin,
                                                "added": len(rows), "removed": len(removed), "back": len(back)})
