"""Finding documents: by name, tag and folder (the library) and by what is in them (the text index)."""

from __future__ import annotations

from typing import Any

from ..errors import BadRequest
from ..store import Store
from ..tablet.library import Library, Node
from .textindex import KINDS, TextIndex, snippet

# Matching pages a search looks at.
TEXT_ROWS = 2000


class Searcher:
    def __init__(self, library: Library, store: Store, index: TextIndex):
        self.library, self.store, self.index = library, store, index

    async def search(self, query: str = "", *, within: list[str] | None = None, limit: int = 20, offset: int = 0,
                     path: str | None = None, **filters: Any) -> dict[str, Any]:
        """Documents by name and text (every word must be in the name, or on one page), with the
        `Library.list` filters. Without a query, all of them; with only `within`, those that have
        any such text (e.g. every highlight)."""
        kinds = within or ["name", *KINDS]
        unknown = set(kinds) - {"name", *KINDS}
        if unknown:
            raise BadRequest(f"unknown 'in' {', '.join(sorted(unknown))}; there are name, {', '.join(KINDS)}")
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
        pending = len(await self.index.pending()) if terms and text_kinds else 0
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


def _has(text: str, terms: list[str]) -> bool:
    return all(t.lower() in text.lower() for t in terms)
