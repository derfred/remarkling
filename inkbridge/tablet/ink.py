"""Ink versions: a name for "the ink of a document at some moment".

A document's ink is the set of its pages' strokes files, by content hash: opening or moving a
document leaves it alone. The store keeps which pages each reported version had, and the item IDs
of each strokes file met, so "what is new since version X" can be answered per stroke.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ..document.scene import InkRecord, ink_records, item_ids
from ..store import Store


def version_of(pages: dict[str, str]) -> str:
    """The ink version of a document with these strokes files (page ID -> hash)."""
    return hashlib.sha256("\n".join(f"{p}:{h}" for p, h in sorted(pages.items())).encode()).hexdigest()[:16]


NO_INK = version_of({})


def items(store: Store, h: str, data: bytes | None = None) -> dict[str, list[str]] | None:
    """The item IDs of a strokes file, from the store or (and then kept there) from its bytes."""
    found = store.page_items_get(h)
    if found is None and data is not None:
        found = item_ids(data)
        store.page_items_put(h, found)
    return found


def compare(old: dict[str, list[str]], new: dict[str, list[str]]) -> dict[str, Any]:
    """Items added and removed between two versions of a page."""
    before, after = set(old["strokes"]) | set(old["highlights"]), set(new["strokes"]) | set(new["highlights"])
    return {"added": len(after - before), "removed": len(before - after)}


def records(data: bytes) -> list[InkRecord]:
    """The storable records of a strokes file's items (see scene.ink_records), in write order."""
    return ink_records(data)


def row(r: InkRecord) -> dict[str, Any]:
    """The store columns of an ink record (see Store._STROKE_COLUMNS)."""
    x0, y0, x1, y1 = r.bbox
    return {"item_id": r.id, "author": r.author, "counter": r.counter, "kind": r.kind, "tool": r.tool,
            "color": r.color, "rgba": r.rgba, "thickness": r.thickness, "anchor": r.anchor,
            "hidden": int(r.hidden), "x0": x0, "y0": y0, "x1": x1, "y1": y1, "n_points": r.n_points,
            "points": r.payload, "text": r.text}
