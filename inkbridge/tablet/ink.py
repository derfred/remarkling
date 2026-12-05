"""Ink versions: a name for "the ink of a document at some moment".

A document's ink is the set of its pages' strokes files, by content hash: opening or moving a
document leaves it alone. The store keeps which pages each reported version had, and the item IDs
of each strokes file met, so "what is new since version X" can be answered per stroke.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ..document.scene import ink_records, item_ids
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


def added_ids(old: dict[str, list[str]], new: dict[str, list[str]]) -> set[str]:
    """The item IDs a page gained between two versions of it."""
    before, after = set(old["strokes"]) | set(old["highlights"]), set(new["strokes"]) | set(new["highlights"])
    return after - before


def records(data: bytes, only: set[str] | None = None) -> list[dict[str, Any]]:
    """The storable records of a strokes file's items (see scene.ink_records), only those whose ID
    is in `only` if given."""
    return [r for r in ink_records(data) if only is None or r["id"] in only]
