"""A fake reMarkable cloud, and a tablet syncing with it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

import httpx

from inkbridge.tablet.cloud import CloudTransport, Index, location, pdf_files, sha256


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
        self.root_gets = 0
        self.serve_root: list[bool] = []  # whether each of the next root requests is served, else 429; then all are
        self.limit_headers: dict[str, str] = {}
        self.lose_swap_answer = False  # apply the next root swap, but fail its request

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/user/new"):
            self.user_token_calls += 1
            return httpx.Response(200, text=f"user-{self.user_token_calls}")
        assert request.headers["authorization"].startswith("Bearer user-")
        if path == "/sync/v4/root":
            self.root_gets += 1
            if self.serve_root and not self.serve_root.pop(0):
                return httpx.Response(429, json={"message": "Too Many Requests"}, headers=self.limit_headers)
            return httpx.Response(200, json={"hash": self.root, "generation": self.generation, "schemaVersion": 4})
        if path == "/sync/v3/root":
            body = json.loads(request.content)
            if self.conflict_next or body["generation"] != self.generation:
                self.conflict_next = False
                return httpx.Response(412)
            self.root = body["hash"]
            self.generation += 1
            if self.lose_swap_answer:
                self.lose_swap_answer = False
                raise httpx.ReadTimeout("no answer")
            return httpx.Response(200, json={"hash": self.root, "generation": self.generation})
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


@dataclass
class Listed:
    uuid: str
    name: str
    version: str
    location: str
    pages: dict[str, str]  # page ID -> .rm hash


class Client(CloudTransport):
    """The client, with what only tests do. It asks for the root every time and takes no for an answer."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.root_max_age = self.root_wait_s = 0

    async def upload_pdf(self, pdf: bytes, name: str, folder: str) -> str:
        return await self.upload_document(pdf_files(pdf), name, folder)

    async def move(self, u: str, folder: str) -> None:
        parent = await self.ensure_folder(folder)

        async def change(index, meta):
            return {"parent": parent}, {}

        await self.edit(u, change)

    async def file(self, u: str, name: str) -> bytes:
        entry = (await self.entries())[1][u][1].get(u + name)
        return await self.get_blob(entry.hash, entry.id)

    async def listed(self, folder: str | None = None) -> list[Listed]:
        """The documents on the tablet, or those in a folder."""
        root, entries = await self.entries()
        metas = {u: m for u, (_, _, m) in entries.items()}
        out = [Listed(u, m["visibleName"], e.hash, location(m, metas),
                      {f.id[len(u) + 1:-3]: f.hash for f in index.entries if f.id.endswith(".rm")})
               for u, (e, index, m) in entries.items() if m["type"] == "DocumentType" and m["parent"] != "trash"]
        return [d for d in out if folder in (None, d.location.lstrip("/"))]


def transport(fake: FakeCloud, store=None, client=None) -> Client:
    client = client or httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    t = Client("device", "https://auth.test", "https://sync.test", client=client, cache=store)
    t.retry_delays = ()
    return t


class Tablet:
    """The user's side: another client of the same cloud."""

    def __init__(self, fake: FakeCloud):
        self.t = transport(fake)

    async def content(self, u: str) -> dict:
        return json.loads(await self.t.file(u, ".content"))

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
