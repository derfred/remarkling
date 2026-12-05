"""The change feed: what happened to documents on the tablet, as events with a cursor.

`Feed.observe` compares the library with the state stored at the last observation and appends an
event per change. The poller calls it on every sync; a compare-and-swap in the store keeps a second
observer from recording the same change. State and events are in the store, so a restart misses
nothing: it reports the net change since.

`Feed.read` serves them. The cursor is the reader's own, so readers do not affect each other. With
`quiet`, everything is held back until it is that old, and ink written to one document with pauses
shorter than that is one event: a reader then sees finished writing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Collection
from typing import Any

from . import ink
from .cloud import CloudError, CloudTransport
from ..errors import BadRequest
from .library import Library, Node, iso
from ..store import Store, now

log = logging.getLogger(__name__)

KINDS = {
    "created": "a new document or folder",
    "removed": "deleted for good",
    "trashed": "moved to the trash, itself or a folder above it",
    "restored": "back from the trash",
    "renamed": "data: from",
    "moved": "data: from, to (folders)",
    "ink": "strokes or highlights changed; data: from, to (ink versions), pages",
    "pages": "pages added, removed or reordered; data: added, removed (page IDs)",
    "content": "the PDF or EPUB behind it changed",
    "tags": "data: added, removed",
    "opened": "opened or turned to another page; data: page",
}
# Left out unless asked for: it says the user looked at something, on nearly every sync.
QUIET_KINDS = {"opened"}
MAX_WAIT_S = 300.0
WAIT_STEP_S = 1.0
READ_LIMIT = 5000


def state_of(node: Node) -> dict[str, Any]:
    return {
        "hash": node.hash, "name": node.name, "folder": node.folder, "parent": node.parent,
        "location": node.location, "trashed": node.trashed,
        "opened": node.metadata.get("lastOpened"), "page": node.last_page,
        "tags": sorted(node.content.tags), "pages": [p for p, _ in node.content.pages],
        "ink": node.ink,
        "content": {n: f.hash for n, f in node.files.items() if n in (".pdf", ".epub")},
    }


class Feed:
    def __init__(self, transport: CloudTransport, library: Library, store: Store):
        self.transport, self.library, self.store = transport, library, store
        self._lock = asyncio.Lock()

    # --- recording ----------------------------------------------------------------------------

    async def observe(self) -> list[dict[str, Any]]:
        """Record what changed since the last observation; returns the events. The first one ever only
        records the state."""
        async with self._lock:
            known = self.store.feed_root()
            root, nodes = await self.library.snapshot()
            if root == known:
                return []
            if known is None:
                if self.store.feed_advance(None, root, {u: state_of(n) for u, n in nodes.items()}, (), (), now()):
                    log.info("change feed started", extra={"root": root, "entries": len(nodes)})
                return []
            old = self.store.feed_states()
            # A folder's own move changes its documents' location and trashed flags without changing them.
            new = {u: state_of(n) for u, n in nodes.items()}
            changed = {u for u in new if old.get(u) != new[u]}
            own = self.store.own_writes(new[u]["hash"] for u in changed)
            events: list[dict[str, Any]] = []
            for u in sorted(changed):
                found = await self._compare(nodes[u], old.get(u), new[u])
                for kind, data in found:
                    events.append({"rm_uuid": u, "kind": kind, "own": new[u]["hash"] in own, "data": data})
                _log_synced(nodes[u], old.get(u), found, new[u]["hash"] in own)
            gone = old.keys() - new.keys()
            for u in sorted(gone):
                events.append({"rm_uuid": u, "kind": "removed", "own": False,
                               "data": {"name": old[u]["name"], "folder": old[u]["location"]}})
                log.info("doc synced", extra={"change": "gone", "rm_uuid": u, "doc_name": old[u]["name"],
                                              "location": old[u]["location"]})
            if not self.store.feed_advance(known, root, {u: new[u] for u in changed}, gone, events, now()):
                log.info("change feed moved on meanwhile", extra={"root": root})
                return []
            for u in gone:
                self.store.text_delete(u)
            return events

    async def _compare(self, node: Node, old: dict[str, Any] | None, new: dict[str, Any]) -> list[tuple[str, dict]]:
        base = {"name": node.name, "folder": node.location}
        if node.folder:
            base["type"] = "folder"
        if old is None:
            out = [("created", base)]
            if new["ink"]:
                out.append(("ink", base | await self._ink(node, {}, new["ink"])))
            return out
        out = []
        if old["trashed"] != new["trashed"]:
            out.append(("trashed" if new["trashed"] else "restored", base))
        if old["name"] != new["name"]:
            out.append(("renamed", base | {"from": old["name"]}))
        if old["parent"] != new["parent"] and not (old["trashed"] or new["trashed"]):
            out.append(("moved", base | {"from": old["location"], "to": new["location"]}))
        if old["content"] != new["content"] and old["content"]:
            out.append(("content", base))
        # A document's pages are listed once it was opened (a pushed PDF's only then): not a change.
        if old["pages"] != new["pages"] and any(old["pages"]):
            out.append(("pages", base | {"added": [p for p in new["pages"] if p not in old["pages"]],
                                         "removed": [p for p in old["pages"] if p not in new["pages"]]}))
        if old["tags"] != new["tags"]:
            out.append(("tags", base | {"added": sorted(set(new["tags"]) - set(old["tags"])),
                                        "removed": sorted(set(old["tags"]) - set(new["tags"]))}))
        if old["ink"] != new["ink"]:
            out.append(("ink", base | await self._ink(node, old["ink"], new["ink"])))
        if (old["opened"], old["page"]) != (new["opened"], new["page"]) and not node.folder:
            out.append(("opened", base | {"page": new["page"]}))
        return out

    async def _ink(self, node: Node, old: dict[str, str], new: dict[str, str]) -> dict[str, Any]:
        """An ink event's data. Costs at most two blob fetches per changed page: its strokes file
        before (still in the cloud this soon after) and after. The items a page gained are stored
        as strokes, stamped with this observation's time: a .rm file carries their order, not
        their time."""
        self.store.ink_version_put(node.uuid, ink.version_of(old), old)
        self.store.ink_version_put(node.uuid, ink.version_of(new), new)
        at = now()
        numbers = {p: i for i, (p, _) in enumerate(node.content.pages, start=1)}
        pages = []
        for page in sorted(old.keys() | new.keys(), key=lambda p: (numbers.get(p, 10**6), p)):
            if old.get(page) == new.get(page):
                continue
            entry: dict[str, Any] = {"id": page, "number": numbers.get(page)}
            before, _ = await self._items(node.uuid, page, old.get(page))
            after, data = await self._items(node.uuid, page, new.get(page))
            if before is not None and after is not None:
                entry |= ink.compare(before, after)
                await self._record(node.uuid, page, new[page], ink.added_ids(before, after), data, at)
            pages.append(entry)
        return {"from": ink.version_of(old), "to": ink.version_of(new), "pages": pages}

    async def _record(self, uuid: str, page: str, h: str, added: set[str], data: bytes | None, at: float) -> None:
        """Store a page's newly added items as strokes with `at`, when they were first seen. The
        strokes file has no time of its own; `at` is the observation's, so everything first seen in
        one sync shares it, in file order (`seq`)."""
        if not added:
            return
        if data is None:  # the file's items were already known, so its bytes were not fetched
            try:
                data = await self.transport.get_blob(h, f"{uuid}/{page}.rm")
            except CloudError:
                log.warning("strokes file gone", extra={"rm_uuid": uuid, "page_id": page})
                return
        try:
            found = await asyncio.to_thread(ink.records, data, added)
        except Exception:  # a strokes file we cannot parse should not stop the feed
            log.warning("could not read strokes", extra={"rm_uuid": uuid, "page_id": page}, exc_info=True)
            return
        self.store.stroke_put_many(
            [(uuid, page, r["id"], r["kind"], r["seq"], h, at, json.dumps(r["data"])) for r in found]
        )

    async def _items(self, uuid: str, page: str, h: str | None) -> tuple[dict[str, list[str]] | None, bytes | None]:
        """The item IDs of a strokes file, and its bytes if they had to be fetched for that."""
        if h is None:
            return {"strokes": [], "highlights": []}, None
        if (found := ink.items(self.store, h)) is not None:
            return found, None
        try:
            data = await self.transport.get_blob(h, f"{uuid}/{page}.rm")
            return await asyncio.to_thread(ink.items, self.store, h, data), data
        except CloudError:
            log.warning("strokes file gone", extra={"rm_uuid": uuid, "page_id": page})
        except Exception:  # a strokes file we cannot parse should not stop the feed
            log.warning("could not read strokes", extra={"rm_uuid": uuid, "page_id": page}, exc_info=True)
        return None, None

    # --- reading ------------------------------------------------------------------------------

    async def read(self, since: int | None = None, *, wait: float = 0, quiet: float = 0,
                   uuid: str | None = None, folder: str | None = None, kinds: Collection[str] | None = None,
                   own: bool = False, limit: int = 100) -> dict[str, Any]:
        """Events after the cursor `since` (None: from now on; 0: everything kept), oldest first.

        With `wait`, returns as soon as there is one, or empty after that many seconds. `own` includes
        what was written through the bridge. {events, cursor}: pass the cursor next time.
        """
        unknown = set(kinds or ()) - KINDS.keys()
        if unknown:
            raise BadRequest(f"unknown kind {', '.join(sorted(unknown))}; there are {', '.join(KINDS)}")
        if since is not None and since < 0 or quiet < 0 or wait < 0:
            raise BadRequest("since, wait and quiet must not be negative")
        if since is not None and since > self.store.feed_seq():
            raise BadRequest(f"cursor {since} is in the future; start over without one")
        start = self.store.feed_seq() if since is None else since
        missed = since is not None and 0 < since < self.store.events_floor()
        kinds = set(kinds) if kinds else KINDS.keys() - QUIET_KINDS
        deadline = time.monotonic() + min(wait, MAX_WAIT_S)
        while True:
            found, cursor = self._ready(start, quiet)
            out = []
            for item in found:
                if item["kind"] not in kinds or (item["own"] and not own) or (uuid and item["rm_uuid"] != uuid):
                    continue
                if folder and not (item["data"]["folder"].lower().rstrip("/") + "/").startswith(
                        "/" + folder.strip("/").lower() + "/" if folder.strip("/") else "/"):
                    continue
                out.append(item)
                if len(out) == limit:
                    cursor = item["seq"]
                    break
            left = deadline - time.monotonic()
            if out or left <= 0:
                # Filtered events are passed over too, so the cursor moves even when nothing came back.
                result = {"events": [self._public(e) for e in out], "cursor": cursor}
                if missed:
                    result["missed"] = "events before this were dropped; check the documents you follow"
                return result
            start = cursor
            await asyncio.sleep(min(WAIT_STEP_S, left))

    def _ready(self, start: int, quiet: float) -> tuple[list[dict[str, Any]], int]:
        """Events after `start` that are `quiet` seconds old, in order, and the cursor after them.

        Ink events of a document less than `quiet` apart are merged into the last of them. A merged
        event is ready when its last part is, so what is ready is always a prefix in seq order, and a
        merge can reach back behind the cursor without anything being reported twice or lost.
        """
        events = self.store.events_after(start, READ_LIMIT)
        ready_before = now() - quiet
        out, cursor = [], start
        for i, e in enumerate(events):
            if quiet and e["at"] > ready_before:
                break
            if quiet and e["kind"] == "ink":
                later = next((f for f in events[i + 1:] if f["rm_uuid"] == e["rm_uuid"] and f["kind"] == "ink"
                              and f["own"] == e["own"]), None)
                if later is not None and later["at"] - e["at"] < quiet:
                    cursor = e["seq"]
                    continue  # merged into the later one
                e = self._merged(e, quiet)
            out.append(e)
            cursor = e["seq"]
        return out, cursor

    def _merged(self, last: dict[str, Any], quiet: float) -> dict[str, Any]:
        """An ink event with the earlier ones of the same stretch of writing folded in."""
        merged, at = last, last["at"]
        pages = {p["id"]: p for p in last["data"]["pages"]}
        for e in self.store.events_before(last["rm_uuid"], "ink", last["seq"] - 1):
            if e["own"] != last["own"]:
                continue
            if at - e["at"] >= quiet:
                break
            at = e["at"]
            for p in e["data"]["pages"]:
                pages[p["id"]] = _add(p, pages.get(p["id"]))
            merged = {**last, "data": {**last["data"], "from": e["data"]["from"],
                                       "pages": sorted(pages.values(), key=lambda p: (p["number"] or 10**6))}}
        return merged

    def _public(self, e: dict[str, Any]) -> dict[str, Any]:
        doc_id = self.store.doc_ids().get(e["rm_uuid"])
        return {"seq": e["seq"], "at": iso(e["at"]), "kind": e["kind"], "uuid": e["rm_uuid"],
                **({"doc_id": doc_id} if doc_id else {}), **({"own": True} if e["own"] else {}), **e["data"]}


def _add(a: dict[str, Any], b: dict[str, Any] | None) -> dict[str, Any]:
    if b is None:
        return a
    out = {"id": b["id"], "number": b["number"]}
    if "added" in a and "added" in b:
        out |= {"added": a["added"] + b["added"], "removed": a["removed"] + b["removed"]}
    return out


def _log_synced(node: Node, old: dict[str, Any] | None, events: list[tuple[str, dict]], own: bool) -> None:
    """One "doc synced" line per changed document, flat for Loki."""
    if not events:
        return
    fields: dict[str, Any] = {"change": "new" if old is None else "changed", "rm_uuid": node.uuid,
                              "doc_name": node.name, "doc_type": "CollectionType" if node.folder else "DocumentType",
                              "location": node.location, "kinds": ",".join(k for k, _ in events)}
    if own:
        fields["own"] = True
    for kind, data in events:
        if kind == "renamed":
            fields["renamed_from"] = data["from"]
        elif kind == "moved":
            fields |= {"moved_from": data["from"], "moved_to": data["to"]}
        elif kind == "trashed":
            fields["moved_to"] = "trash"
        elif kind == "opened":
            fields |= {"opened": True, "page_to": data["page"]}
        elif kind == "ink":
            pages = data["pages"]
            fields |= {"strokes_added": sum(p.get("added", 0) for p in pages),
                       "strokes_removed": sum(p.get("removed", 0) for p in pages), "pages_changed": len(pages),
                       "pages": " ".join(f"{p['id']}:+{p.get('added', '?')}/-{p.get('removed', '?')}" for p in pages)}
    log.info("doc synced", extra=fields)
