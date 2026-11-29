"""A fake reMarkable cloud, and a tablet syncing with it."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx

from inkbridge.core.cloud import CloudTransport, Index, sha256


class FakeCloud:
    """Just enough of the sync15 API: blobs, a generation-checked root, token endpoints."""

    def __init__(self, schema="4"):
        self.blobs: dict[str, bytes] = {}
        self.generation = 1
        empty = Index(schema, []).serialize(".")
        self.root = sha256(empty) if schema == "4" else Index(schema, []).hash(empty)
        self.blobs[self.root] = empty
        self.user_token_calls = 0
        self.conflict_next = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/user/new"):
            self.user_token_calls += 1
            return httpx.Response(200, text=f"user-{self.user_token_calls}")
        assert request.headers["authorization"].startswith("Bearer user-")
        if path == "/sync/v4/root":
            return httpx.Response(200, json={"hash": self.root, "generation": self.generation, "schemaVersion": 4})
        if path == "/sync/v3/root":
            body = json.loads(request.content)
            if self.conflict_next or body["generation"] != self.generation:
                self.conflict_next = False
                return httpx.Response(412)
            self.root = body["hash"]
            self.generation += 1
            return httpx.Response(200, json={"generation": self.generation})
        if path.startswith("/sync/v3/files/"):
            h = path.rsplit("/", 1)[1]
            if request.method == "PUT":
                assert request.headers["x-goog-hash"].startswith("crc32c=")
                self.blobs[h] = request.content
                return httpx.Response(200)
            if not request.headers.get("rm-filename"):
                return httpx.Response(400, text="missing rm-filename")  # the real cloud rejects these too
            return httpx.Response(200, content=self.blobs[h]) if h in self.blobs else httpx.Response(404)
        return httpx.Response(404)


def transport(fake: FakeCloud, store=None) -> CloudTransport:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    t = CloudTransport("device", "https://auth.test", "https://sync.test", client=client, cache=store)
    t.retry_delays = ()
    return t


class Tablet:
    """The user's side: another client of the same cloud."""

    def __init__(self, fake: FakeCloud):
        self.t = transport(fake)

    async def content(self, u: str) -> dict:
        return json.loads(await self.t.download_file(u, f"{u}.content"))

    async def edit(self, u: str, files: dict[str, bytes] | None = None, content: dict | None = None, **meta) -> None:
        """Files are named relative to the document: "/<page>.rm"."""
        out = {u + n: b for n, b in (files or {}).items()}
        if content is not None:
            out[f"{u}.content"] = json.dumps(content).encode()

        async def change(index, old):
            return meta, out

        await self.t.edit(u, change)

    async def open(self, u: str, page: int = 0) -> list[str]:
        """Open a document: the first time, the tablet gives its pages IDs. Returns them."""
        content = await self.content(u)
        if not (content.get("cPages") or content.get("pages")):
            pages = [{"id": str(uuid4()), "idx": {"timestamp": "1:2", "value": "b" + chr(97 + i)},
                      "redir": {"timestamp": "1:2", "value": i}} for i in range(content["pageCount"])]
            content["cPages"] = {"pages": pages, "original": {"timestamp": "1:1", "value": len(pages)}}
        ids = [p["id"] for p in content["cPages"]["pages"]] if content.get("cPages") else content["pages"]
        await self.edit(u, content=content, lastOpened="1795947057000", lastOpenedPage=page)
        return ids

    async def ink(self, u: str, rm: bytes, page: int = 0) -> str:
        """Write on a page (0-based); returns its ID."""
        ids = await self.open(u, page)
        await self.edit(u, {f"/{ids[page]}.rm": rm})
        return ids[page]

    async def upload(self, doc, name: str, folder: str = "/", **meta) -> str:
        """An RmDoc made on the tablet."""
        return await self.t.upload_document({n[len(doc.uuid):]: b for n, b in doc.files.items()}, name, folder)
