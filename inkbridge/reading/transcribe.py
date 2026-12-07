"""Transcribing ink in the background: a pluggable recognizer reads pages, its readings are kept as
transcripts.

The bridge ships the default HTTP recognizer (TRANSCRIBER_URL, see http_recognizer) and a deployment
can add its own: `Settings.transcriber` ("TRANSCRIBER=module:attr") names one in its own package (see
load_recognizer); without either, nothing is transcribed. The poller runs this after each poll and
after each stroke import, one page at a time (`step`), like the text index and the stroke import.

A page is due when the feed's last sight of it (its current ink) is recorded in the store — the
importer records pages first — and some kind the recognizer writes has no transcript at that ink.
The recognizer reads the whole page as of that ink (`PageJob`); its readings are stored keyed by
that ink, so reading the same ink again overwrites, and older ink goes stale for readers (see
transcripts.py). A page whose read fails is left alone for a while (`_retry_at`) and tried again.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import time
from typing import Any

from ..document.renderer import PageNotFound
from ..document.scene import COLORS, COLOR_NAMES, unpack_points, unpack_rects
from ..store import Store
from ..tablet.library import Library
from .reader import Reader
from .recognizer import PageJob, Reading, Recognizer, StrokeItem

log = logging.getLogger(__name__)

RETRY_S = 600.0
# A page's stored pen items are read in full, however many there are (the store's default limit is
# for API reads).
STROKE_LIMIT = 100_000


def load_recognizer(spec: str) -> Recognizer:
    """The recognizer a "module:attr" spec names: the attribute itself, a class to instantiate, or a
    zero-argument factory."""
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise ValueError(f'a recognizer is named "module:attr", got {spec!r}')
    try:
        obj = getattr(importlib.import_module(module_name), attr)
    except (ImportError, AttributeError) as e:
        raise ValueError(f"no recognizer at {spec!r}: {e}") from e
    if inspect.isclass(obj):
        obj = obj()
    if not isinstance(obj, Recognizer) and callable(obj):
        obj = obj()  # a factory
    if not isinstance(obj, Recognizer):
        raise ValueError(f"{spec!r} is not a Recognizer: it needs name, kinds and an async read(job)")
    if not obj.kinds:
        raise ValueError(f"{spec!r} declares no kinds")
    return obj


class Transcriber:
    def __init__(self, library: Library, reader: Reader, store: Store, recognizer: Recognizer):
        self.library, self.reader, self.store, self.recognizer = library, reader, store, recognizer
        self._retry_at: dict[tuple[str, str], float] = {}  # pages that failed, e.g. the model was down

    def pending(self) -> list[tuple[str, str, str]]:
        """The pages due to be read: (rm_uuid, page ID, ink hash) of those whose current ink is
        recorded in the store and at which some kind of the recognizer has no transcript yet."""
        done = self.store.transcript_inks(self.recognizer.kinds)
        recorded = self.store.stroke_pages()
        out = []
        for uuid, state in sorted(self.store.feed_states().items()):
            live = set(state.get("pages") or ())
            for page, h in sorted((state.get("ink") or {}).items()):
                if live and page not in live:
                    continue  # the page is no longer in the document
                rec = recorded.get((uuid, page))
                if rec is None or rec["ink"] != h:
                    continue  # its strokes are not recorded yet; the import records them first
                if all(done.get((uuid, page, kind), ("", 0.0))[0] == h for kind in self.recognizer.kinds):
                    continue
                out.append((uuid, page, h))
        return out

    async def step(self) -> bool:
        """Read one due page and store its readings; False once no page is due. One that fails is
        left alone for RETRY_S."""
        t = time.monotonic()
        due = [p for p in self.pending() if self._retry_at.get((p[0], p[1]), 0) <= t]
        if not due:
            return False
        uuid, page, ink = due[0]
        try:
            await self.read(uuid, page, ink)
            self._retry_at.pop((uuid, page), None)
        except Exception:
            log.exception("could not transcribe page", extra={"rm_uuid": uuid, "page_id": page})
            self._retry_at[(uuid, page)] = t + RETRY_S
        return True

    async def read(self, rm_uuid: str, page_id: str, ink: str) -> list[Reading]:
        """Read one page as of its strokes file `ink` and store the readings, keyed by that ink."""
        node = await self.library.get(rm_uuid)
        rows = self.store.strokes_get(rm_uuid, page_id, limit=STROKE_LIMIT)
        newest = self.store.transcript_inks(self.recognizer.kinds)
        before = [v for k, v in newest.items() if k[0] == rm_uuid and k[1] == page_id]
        since = max(before, key=lambda v: v[1])[0] if before else None
        try:
            renderer, number = await self.reader.page_renderer(node, page_id)
            size = renderer.pages[number - 1]
            mapping = renderer.mapping(number)
            width, height = size.width, size.height
            unit_scale, unit_origin = mapping.scale, (mapping.x0, mapping.y0)
            image = await self.reader.png(node, number)
        except PageNotFound:  # the page is gone from the document's page order meanwhile
            number, width, height = None, 0.0, 0.0
            unit_scale, unit_origin, image = 1.0, (0.0, 0.0), None
        order = {pid: (i, pdf) for i, (pid, pdf) in enumerate(node.content.pages, start=1)}
        _, pdf = order.get(page_id, (None, None))
        printed = self.store.text_rows(rm_uuid, "print")
        highlights = self.store.text_rows(rm_uuid, "highlight").get(page_id, "")
        job = PageJob(
            rm_uuid=rm_uuid, page_id=page_id, page=number, ink=ink, since_ink=since,
            width=width, height=height, unit_scale=unit_scale, unit_origin=unit_origin,
            strokes=[_item(r) for r in rows],
            print_text=printed.get(str(pdf), "") if pdf is not None else "",
            typed=self.store.text_rows(rm_uuid, "typed").get(page_id, ""),
            highlights=[h for h in highlights.split("\n") if h],
            image=image,
            meta={"name": node.title, "location": node.location, "tags": sorted(node.content.tags),
                  **self.store.info_get(rm_uuid)},
        )
        # A page with nothing on it still gets its (empty) readings, so it is not due again.
        readings = ([Reading(kind=k) for k in self.recognizer.kinds] if not rows
                    else await self.recognizer.read(job)) or [Reading(kind=k) for k in self.recognizer.kinds]
        stored = []
        for r in readings:
            if r.kind not in self.recognizer.kinds:
                log.warning("recognizer wrote an undeclared kind", extra={"rm_uuid": rm_uuid, "page_id": page_id,
                                                                          "author": self.recognizer.name, "kind": r.kind})
                continue
            self.store.transcript_put(rm_uuid, page_id, r.kind, ink, r.text, r.data, self.recognizer.name)
            stored.append(r)
        log.info("page transcribed", extra={"rm_uuid": rm_uuid, "page_id": page_id, "ink": ink,
                                            "author": self.recognizer.name, "strokes": len(rows),
                                            "kinds": ",".join(r.kind for r in stored)})
        return stored


def _item(r: dict[str, Any]) -> StrokeItem:
    """A stored pen item as a StrokeItem, its binary payload decoded."""
    if r["kind"] == "stroke":
        points = [(x, y, pr, sp, w, d) for x, y, sp, d, w, pr in unpack_points(r["points"])]
        rects = None
    else:
        points, rects = None, [tuple(rect) for rect in unpack_rects(r["points"])]
    if r["rgba"] is not None:
        v = r["rgba"]
        rgba, rgb = [(v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255], None
    else:
        rgba, rgb = None, [round(c, 3) for c in COLORS.get(r["color"], (0, 0, 0))]
    return StrokeItem(item_id=r["item_id"], kind=r["kind"], tool=r["tool"],
                      color=COLOR_NAMES.get(r["color"], "black"), rgba=rgba, rgb=rgb,
                      thickness=r["thickness"], hidden=r["hidden"], anchor=r["anchor"],
                      bbox=(r["x0"], r["y0"], r["x1"], r["y1"]), points=points, rects=rects,
                      text=r["text"], ink=r["ink"], at=r["at"], origin=r["origin"])
