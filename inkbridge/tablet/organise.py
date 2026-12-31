"""Changing where documents are and what they are called, never their pages or ink."""

from __future__ import annotations

import json
from typing import Any

from ..errors import BadRequest
from ..store import Store
from .cloud import KNOWN, CloudTransport, Index, now_ms
from .library import Library, Node


class Organiser:
    def __init__(self, transport: CloudTransport, library: Library, store: Store):
        self.transport, self.library, self.store = transport, library, store

    async def update(self, ref: str, *, name: str | None = None, folder: str | None = None,
                     tags: list[str] | None = None, pinned: bool | None = None, trashed: bool | None = None,
                     **info: Any) -> Node:
        """Rename, move, tag, pin, trash or restore a document or folder; `info` may set its context
        and replaces (None clears them). Returns what it is now."""
        node = await self.library.get(ref, folders=True, max_age=self.library.recent)
        if name is not None and not name.strip():
            raise BadRequest("name must not be empty")
        if node.folder and (tags is not None or info):
            raise BadRequest("tags, context and replaces are for documents")
        if trashed and folder is not None:
            raise BadRequest("either trash it or move it")
        if info.get("replaces"):
            info["replaces"] = (await self.library.get(info["replaces"], max_age=self.library.recent)).uuid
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
        return await self.library.get(node.uuid, folders=True, max_age=KNOWN)

    async def _folder(self, node: Node, path: str) -> str:
        parent = await self.transport.ensure_folder(path)
        nodes = await self.library.nodes(KNOWN)
        above = parent
        while above in nodes:
            if above == node.uuid:
                raise BadRequest("a folder cannot be moved into itself")
            above = nodes[above].parent
        return parent

    async def trash(self, ref: str) -> dict[str, Any]:
        """Move a document or folder to the tablet's trash, where the user can still restore it."""
        node = await self.library.get(ref, folders=True, max_age=self.library.recent)
        if not node.trashed:
            await self.transport.trash(node.uuid)
        return {"trashed": node.uuid, "name": node.title}
