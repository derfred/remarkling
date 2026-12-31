"""reMarkable cloud transport: an rmapi-style client for the sync 1.5 ("sync15") blob protocol.

The protocol is unofficial. Storage is a content-addressed blob store: a root index lists one
entry per document, each document index lists its files (.metadata, .content, .pdf, page .rm
files). Writing means uploading new blobs, then swapping the root hash with a generation check.
A root swap with `broadcast: true` makes the cloud send a "SyncComplete" message to every client
on the notifications websocket, which is how the poller learns that the tablet has synced.
Hosts and index details are the parts most likely to change; verify them during M0.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import struct
import time
import uuid as uuid_lib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Iterable, Protocol, Sequence

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from . import staleness

log = logging.getLogger(__name__)


class Cache(Protocol):
    """Shared, persistent cache for immutable values (implemented by `Store`). Values are JSON."""

    def cache_get_many(self, keys: Sequence[str]) -> dict[str, Any]: ...

    def cache_put_many(self, items: dict[str, Any]) -> None: ...

    def cache_retain(self, prefix: str, keep: Iterable[str]) -> int: ...


def check_file_name(doc_uuid: str, name: str) -> None:
    """A document's files are "<uuid>.<ext>" or live under "<uuid>/"; anything else is refused."""
    if not (name.startswith(doc_uuid + ".") or name.startswith(doc_uuid + "/")) or ".." in name.split("/"):
        raise FileNotFoundError(f"{name} is not a file of document {doc_uuid}")


def new_uuid() -> str:
    return str(uuid_lib.uuid4())


def now_ms() -> str:
    return str(int(time.time() * 1000))


def document_metadata(name: str, parent: str, kind: str = "DocumentType") -> dict:
    return {
        "createdTime": now_ms(),
        "deleted": False,
        "lastModified": now_ms(),
        "lastOpened": "0",
        "lastOpenedPage": 0,
        "metadatamodified": False,
        "modified": False,
        "parent": parent,
        "pinned": False,
        "synced": True,
        "type": kind,
        "version": 0,
        "visibleName": name,
    }


def pdf_content(page_count: int) -> dict:
    # fitToWidth so tall single-page PDFs open as one scrolling column.
    return {
        "coverPageNumber": 0,
        "documentMetadata": {},
        "extraMetadata": {},
        "fileType": "pdf",
        "fontName": "",
        "formatVersion": 1,
        "lineHeight": -1,
        "margins": 125,
        "orientation": "portrait",
        "pageCount": page_count,
        "sizeInBytes": "0",
        "tags": [],
        "textAlignment": "justify",
        "textScale": 1,
        "zoomMode": "fitToWidth",
    }


def pdf_files(pdf: bytes) -> dict[str, bytes]:
    """A PDF document's files, named relative to its UUID, for `upload_document`."""
    import pymupdf

    with pymupdf.open(stream=pdf, filetype="pdf") as d:
        pages = d.page_count
    return {
        ".content": json.dumps(pdf_content(pages)).encode(),
        ".pdf": pdf,
        ".pagedata": b"\n".join([b"Blank"] * pages),
    }


DOC_TYPE = "80000000"
FILE_TYPE = "0"
# The cloud rejects new v3 root indexes; document indexes stay v3 (hash of the sorted entry hashes).
ROOT_SCHEMA = "4"
DOC_SCHEMA = "3"


# As a `max_age`: the newest root this client has seen, however long ago; asks only if it has seen none.
KNOWN = math.inf
# How long a refused caller is told to wait when the cloud does not say. The limit has been seen to
# let one root request through every 2 to 7 s once a burst of 20 to 30 is used up.
RETRY_AFTER_S = 7
# How old a root reading makes do with, so many reads cost one request; see CloudTransport.root.
ROOT_MAX_AGE_S = 10.0
# How old a root reading makes do with while the cloud refuses to be asked.
STALE_MAX_S = 900.0
# How long a write waits for the cloud to let it ask.
ROOT_WAIT_S = 20.0


class CloudError(RuntimeError):
    pass


class RateLimited(CloudError):
    """The cloud answered 429. It limits how often an account may ask for the root; the poller and the
    server share that. `retry_after` is in whole seconds."""

    def __init__(self, what: str, retry_after: float | None = None):
        self.retry_after = max(1, math.ceil(RETRY_AFTER_S if retry_after is None else retry_after))
        super().__init__(f"{what}: 429, too many requests; try again in {self.retry_after} s")


def parse_retry_after(value: str | None) -> float | None:
    """A Retry-After header, in seconds or an HTTP date, as seconds from now. None if there is none."""
    value = (value or "").strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def check_limit(r: httpx.Response, method: str, path: str) -> None:
    """Raise RateLimited for a 429. Its headers are logged: how the limit works is not documented."""
    if r.status_code != 429:
        return
    log.warning("cloud rate limit", extra={
        "method": method, "path": path, "retry_after": r.headers.get("retry-after"),
        "headers": {k: v for k, v in r.headers.items() if k.lower() != "set-cookie"}})
    raise RateLimited(f"{method} {path}", parse_retry_after(r.headers.get("retry-after")))


@dataclass
class Entry:
    hash: str
    type: str
    id: str
    subfiles: int
    size: int

    def line(self) -> str:
        return f"{self.hash}:{self.type}:{self.id}:{self.subfiles}:{self.size}"


@dataclass
class Index:
    schema: str
    entries: list[Entry]

    @classmethod
    def parse(cls, data: bytes) -> "Index":
        lines = data.decode().splitlines()
        if not lines:
            return cls("3", [])
        schema = lines[0].strip()
        body = lines[1:]
        if schema == "4" and body and body[0].startswith("0:"):
            body = body[1:]  # summary line "0:<id or .>:<count>:<size>"
        entries = []
        for line in body:
            if not line.strip():
                continue
            h, t, i, n, s = line.split(":", 4)
            entries.append(Entry(h, t, i, int(n), int(s)))
        return cls(schema, entries)

    def serialize(self, own_id: str = ".") -> bytes:
        entries = sorted(self.entries, key=lambda e: e.id)
        lines = [self.schema]
        if self.schema == "4":
            lines.append(f"0:{own_id}:{len(entries)}:{sum(e.size for e in entries)}")
        lines += [e.line() for e in entries]
        return ("\n".join(lines) + "\n").encode()

    def hash(self, data: bytes) -> str:
        if self.schema == "3":
            # Schema 3: hash of the sorted entry hashes, not of the index file.
            h = hashlib.sha256()
            for e in sorted(self.entries, key=lambda e: e.id):
                h.update(bytes.fromhex(e.hash))
            return h.hexdigest()
        return hashlib.sha256(data).hexdigest()

    def get(self, entry_id: str) -> Entry | None:
        return next((e for e in self.entries if e.id == entry_id), None)

    def put(self, entry: Entry) -> None:
        self.entries = [e for e in self.entries if e.id != entry.id] + [entry]


@dataclass(frozen=True)
class Root:
    """The root index as of a moment."""

    hash: str
    generation: int
    index: Index
    at: float  # time.monotonic() when it was asked for, or written


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _crc32c_table() -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table.append(c)
    return table


_CRC32C = _crc32c_table()


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc = _CRC32C[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


async def register_device(code: str, auth_host: str) -> str:
    """Exchange a one-time code from my.remarkable.com/device/desktop/connect for a device token."""
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"{auth_host}/token/json/2/device/new",
            json={"code": code, "deviceDesc": "desktop-linux", "deviceID": new_uuid()},
        )
        r.raise_for_status()
        return r.text.strip()


# Index and metadata blobs: small, fetched on every listing, worth caching.
# Payloads (.pdf, .rm, ...) are fetched once per document and the reader keeps its own copy.
_CACHED_SUFFIXES = (".docSchema", ".metadata", ".content")
# Key prefix of cached blobs in the document store's cache table.
CACHE_PREFIX = "cloud.blob:"
NOTIFICATIONS_PATH = "/notifications/ws/json/1"


def default_notifications_url(sync_host: str) -> str:
    """wss://<sync host>/notifications/ws/json/1, the endpoint rmapi and rmfakecloud use."""
    host = sync_host.rstrip("/")
    for http, ws in (("https://", "wss://"), ("http://", "ws://")):
        if host.startswith(http):
            return ws + host.removeprefix(http) + NOTIFICATIONS_PATH
    return host + NOTIFICATIONS_PATH


def parse_notification(raw: str | bytes) -> dict:
    """The attributes of a notification: {"event": "SyncComplete", "sourceDeviceID": ..., ...}.

    Messages look like {"message": {"attributes": {...}, "messageId": ..., "publishTime": ...},
    "subscription": ...}. Anything else still counts as "something changed", so it parses to {}.
    """
    try:
        msg = json.loads(raw)
        attrs = msg.get("message", {}).get("attributes", {})
        return dict(attrs) if isinstance(attrs, dict) else {}
    except (ValueError, AttributeError):
        return {}


class BlobCache:
    """Blobs keyed by hash, in the document store (SQLite or Postgres), which the server and the
    poller share and which survives restarts. A blob never changes once stored, so entries never
    go stale; `retain` drops the ones the current root no longer references.

    The cache only saves requests: if the store fails, callers fall back to the cloud.
    """

    def __init__(self, store: Cache | None):
        self.store = store
        self._prefetched: dict[str, bytes] = {}

    def _call(self, what: str, fn, default=None):
        if self.store is None:
            return default
        try:
            return fn(self.store)
        except Exception:
            log.warning("blob cache failed; continuing without it", extra={"op": what}, exc_info=True)
            return default

    def prefetch(self, hashes: list[str]) -> None:
        """Load many blobs with one query, so a listing does not cost a query per blob."""
        missing = [h for h in hashes if h not in self._prefetched]
        if missing:
            found = self._call("read", lambda s: s.cache_get_many([CACHE_PREFIX + h for h in missing]), {})
            for key, value in found.items():
                self._prefetched[key.removeprefix(CACHE_PREFIX)] = base64.b64decode(value)

    def peek(self, h: str) -> bytes | None:
        return self._prefetched.get(h)

    def get(self, h: str) -> bytes | None:
        if h in self._prefetched:
            return self._prefetched.pop(h)
        found = self._call("read", lambda s: s.cache_get_many([CACHE_PREFIX + h]), {})
        value = found.get(CACHE_PREFIX + h)
        return base64.b64decode(value) if value is not None else None

    def put(self, h: str, data: bytes) -> None:
        self._call("write", lambda s: s.cache_put_many({CACHE_PREFIX + h: base64.b64encode(data).decode()}))

    def retain(self, hashes: set[str]) -> None:
        self._prefetched.clear()
        self._call("prune", lambda s: s.cache_retain(CACHE_PREFIX, {CACHE_PREFIX + h for h in hashes}))


class CloudTransport:
    def __init__(
        self,
        device_token: str,
        auth_host: str,
        sync_host: str,
        client: httpx.AsyncClient | None = None,
        cache: Cache | None = None,
        notifications_url: str = "",
    ):
        if not device_token:
            raise CloudError("RM_DEVICE_TOKEN is not set; run `inkbridge register <code>` first")
        self.device_token = device_token
        self.auth_host = auth_host.rstrip("/")
        self.sync_host = sync_host.rstrip("/")
        # "" derives the URL from the sync host; "off" disables notifications.
        self.notifications_url = notifications_url or default_notifications_url(self.sync_host)
        self.client = client or httpx.AsyncClient(timeout=60)
        self._user_token: str | None = None
        self._lock = asyncio.Lock()
        self.retry_delays: tuple[float, ...] = (1.0, 4.0)  # between attempts at a failed request
        self.cache = BlobCache(cache)
        # doc index hash -> (index, metadata) for the entries of the last listed root.
        self._doc_cache: dict[str, tuple[Index, dict]] = {}
        # (root hash, live entries with metadata): an unchanged root needs no blob fetches at all.
        self._listing: tuple[str, list[tuple[Entry, dict]]] | None = None
        # (root hash, uuid -> (entry, index, metadata)) of the last listed root, the trash included.
        self._entries: tuple[str, dict[str, tuple[Entry, Index, dict]]] | None = None
        self.root_max_age = ROOT_MAX_AGE_S
        self.root_wait_s = ROOT_WAIT_S
        # The newest root seen, read or written by this client.
        self._known: Root | None = None
        self._outdated_at = -math.inf  # a root asked for before this may be older than the change feed's
        self._asking = asyncio.Lock()  # one root request at a time, shared by those waiting for it
        self._refused: tuple[float, float] = (-math.inf, -math.inf)  # the last 429: when, and until when
        # Told the hash of every document index this client is about to make current (see Store.own_write).
        self.on_write: Callable[[str], None] | None = None
        self.blob_fetches = 0

    async def aclose(self) -> None:
        await self.client.aclose()

    # --- HTTP -------------------------------------------------------------------------------

    async def _refresh_user_token(self) -> str:
        r = await self.client.post(
            f"{self.auth_host}/token/json/2/user/new",
            headers={"Authorization": f"Bearer {self.device_token}"},
        )
        check_limit(r, "POST", "/token/json/2/user/new")
        if r.status_code != 200:
            raise CloudError(f"user token refresh failed: {r.status_code} {r.text[:200]}")
        self._user_token = r.text.strip()
        return self._user_token

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        """A sync API request: a 401 refreshes the user token once; a network error or a 5xx is
        retried after each of `retry_delays`. Every request is safe to repeat: blobs are content
        addressed and a root swap checks the generation. A 429 is not retried: RateLimited."""
        token = self._user_token or await self._refresh_user_token()
        extra = kw.pop("headers", {})
        refreshed = False
        delays = iter(self.retry_delays)
        while True:
            headers = {"Authorization": f"Bearer {token}", **extra}
            try:
                r = await self.client.request(method, f"{self.sync_host}{path}", headers=headers, **kw)
            except httpx.TransportError as e:
                if (delay := next(delays, None)) is None:
                    raise
                log.warning("cloud request failed; retrying", extra={"method": method, "path": path, "error": str(e)})
                await asyncio.sleep(delay)
                continue
            if r.status_code == 401 and not refreshed:
                token, refreshed = await self._refresh_user_token(), True
                continue
            if r.status_code >= 500 and (delay := next(delays, None)) is not None:
                log.warning("cloud error; retrying", extra={"method": method, "path": path, "status": r.status_code})
                await asyncio.sleep(delay)
                continue
            check_limit(r, method, path)
            return r

    @property
    def notifications_enabled(self) -> bool:
        return self.notifications_url.lower() not in ("off", "none", "false", "0")

    async def _connect_notifications(self) -> ClientConnection:
        token = self._user_token or await self._refresh_user_token()
        for attempt in range(2):
            try:
                return await connect(
                    self.notifications_url,
                    additional_headers={"Authorization": f"Bearer {token}"},
                    open_timeout=30,
                    max_size=2**20,
                )
            except InvalidStatus as e:
                status = e.response.status_code
                if status == 401 and attempt == 0:
                    token = await self._refresh_user_token()
                    continue
                raise CloudError(f"notifications websocket: {status}") from e
        raise AssertionError("unreachable")

    @asynccontextmanager
    async def notifications(self) -> AsyncIterator[AsyncIterator[dict]]:
        """Connect to the notifications websocket; yield an iterator over its messages' attributes.

        The iterator ends when the connection closes (the caller reconnects). Pings keep the
        connection alive and detect a dead one.
        """
        if not self.notifications_enabled:
            raise CloudError("notifications are disabled (RM_NOTIFICATIONS_URL=off)")
        ws = await self._connect_notifications()

        async def events() -> AsyncIterator[dict]:
            try:
                async for raw in ws:
                    yield parse_notification(raw)
            except ConnectionClosed as e:
                log.info("notifications websocket closed", extra={"reason": str(e)})

        try:
            yield events()
        finally:
            await ws.close()

    async def get_blob(self, h: str, filename: str) -> bytes:
        cacheable = filename.endswith(_CACHED_SUFFIXES)
        if cacheable and (data := self.cache.get(h)) is not None:
            return data
        self.blob_fetches += 1
        # The cloud answers 400 unless rm-filename names the blob (e.g. "root.docSchema", "<uuid>.metadata").
        r = await self._request("GET", f"/sync/v3/files/{h}", headers={"rm-filename": filename})
        if r.status_code != 200:
            raise CloudError(f"GET blob {filename} ({h}): {r.status_code} {r.text[:200]}")
        if cacheable:
            self.cache.put(h, r.content)
        return r.content

    async def put_blob(self, data: bytes, filename: str, h: str | None = None) -> str:
        h = h or sha256(data)
        crc = base64.b64encode(struct.pack(">I", crc32c(data))).decode()
        r = await self._request(
            "PUT",
            f"/sync/v3/files/{h}",
            content=data,
            headers={
                "rm-filename": filename,
                "Content-Type": "application/octet-stream",
                "x-goog-hash": f"crc32c={crc}",
            },
        )
        if r.status_code not in (200, 201, 202, 204):
            raise CloudError(f"PUT blob {filename}: {r.status_code} {r.text[:200]}")
        if filename.endswith(_CACHED_SUFFIXES):
            self.cache.put(h, data)
        return h

    async def get_root(self) -> tuple[str, int, Index]:
        """The cloud's current root: (hash, generation, index). This is the request it limits, so ask
        through `root`."""
        asked = time.monotonic()
        r = await self._request("GET", "/sync/v4/root")
        if r.status_code != 200:
            raise CloudError(f"GET root: {r.status_code} {r.text[:200]}")
        info = r.json()
        root_hash, generation = info["hash"], int(info.get("generation", 0))
        index = Index.parse(await self.get_blob(root_hash, "root.docSchema")) if root_hash else Index(ROOT_SCHEMA, [])
        self._saw(Root(root_hash, generation, index, asked))
        return root_hash, generation, index

    def _saw(self, root: Root) -> None:
        """Remember a root as the newest, unless its request overlapped one that saw a later root."""
        known = self._known
        if known is None or root.at >= known.at or root.generation > known.generation:
            self._known = root

    def recorded(self, root_hash: str | None) -> None:
        """The change feed has moved to this root. If it is not the one remembered, that may be the
        older one: ask before using it again, so what the feed reported can be read."""
        if self._known is not None and self._known.hash != root_hash:
            self._outdated_at = time.monotonic()

    def _remembered(self, age: float) -> Root | None:
        """The newest root seen, if it is at most `age` seconds old and not outdated."""
        known = self._known
        if known is None or age == KNOWN:
            return known
        return known if known.at >= self._outdated_at and 0 < age and time.monotonic() - known.at <= age else None

    async def root(self, max_age: float | None = None, until: float | None = None) -> Root:
        """The newest root seen if it is recent enough, else the current one.

        Without `max_age`, for reading: at most `root_max_age` seconds old or, while the cloud refuses
        to be asked, STALE_MAX_S, which is noted in `staleness`. A `max_age` in seconds is kept to: 0
        asks in any case, and `KNOWN` is what was seen last, which after a commit of this client's
        includes it. With nothing to go by, a refusal is waited out for up to `root_wait_s` (or until
        `until`, a time.monotonic()), then raised as RateLimited.
        """
        if until is None:
            until = time.monotonic() + self.root_wait_s
        age = self.root_max_age if max_age is None else max_age
        while (found := self._remembered(age)) is None:
            older = self._known if max_age is None else None
            if older is not None and time.monotonic() - older.at > STALE_MAX_S:
                older = None
            try:
                if older is None or time.monotonic() >= self._refused[1]:
                    return await self._ask(age)
            except RateLimited as e:
                if older is None:
                    if time.monotonic() + e.retry_after > until:
                        raise
                    log.info("waiting for the cloud's rate limit", extra={"wait_s": e.retry_after})
                    await asyncio.sleep(e.retry_after)
                    continue
            age_s = time.monotonic() - older.at
            log.info("reading an older state", extra={"root": older.hash, "age_s": round(age_s, 1)})
            staleness.note(age_s)
            return older
        return found

    async def _ask(self, age: float) -> Root:
        """Ask for the root, one request at a time: who comes meanwhile waits, then shares the next one
        with the others who did, its refusal too. (Or the one waited for, if `age` allows.)"""
        asked = time.monotonic()
        async with self._asking:
            if (found := self._remembered(age)) is not None:
                return found
            if self._known is not None and self._known.at > max(asked, self._outdated_at):
                return self._known
            refused_at, refused_until = self._refused
            if refused_at > asked:
                raise RateLimited("GET /sync/v4/root", refused_until - time.monotonic())
            try:
                await self.get_root()
            except RateLimited as e:
                now = time.monotonic()
                self._refused = (now, now + e.retry_after)
                raise
            return self._known

    async def _put_root(self, index: Index, generation: int) -> bool:
        index = Index(ROOT_SCHEMA, index.entries)  # upgrade a v3 root on first write
        data = index.serialize(".")
        h = await self.put_blob(data, "root.docSchema", index.hash(data))
        r = await self._request("PUT", "/sync/v3/root", json={"broadcast": True, "generation": generation, "hash": h})
        if r.status_code == 412:
            return False
        if r.status_code not in (200, 201):
            raise CloudError(f"PUT root: {r.status_code} {r.text[:200]}")
        try:
            generation = int(r.json()["generation"])
        except (ValueError, KeyError, TypeError):
            generation += 1  # only compared with others, and later ones are higher
        self._saw(Root(h, generation, index, time.monotonic()))
        return True

    # --- documents --------------------------------------------------------------------------

    async def _doc(self, entry: Entry) -> tuple[Index, dict]:
        cached = self._doc_cache.get(entry.hash)
        if cached:
            return cached
        index = Index.parse(await self.get_blob(entry.hash, f"{entry.id}.docSchema"))
        meta_entry = next((e for e in index.entries if e.id.endswith(".metadata")), None)
        meta = json.loads(await self.get_blob(meta_entry.hash, meta_entry.id)) if meta_entry else {}
        self._doc_cache[entry.hash] = (index, meta)
        return index, meta

    def _prefetch(self, entries: list[Entry]) -> None:
        """Load the cached index, then metadata, blobs of entries not in memory: two queries in all."""
        missing = [e for e in entries if e.hash not in self._doc_cache]
        self.cache.prefetch([e.hash for e in missing])
        meta_hashes = []
        for e in missing:
            data = self.cache.peek(e.hash)
            if data is not None:
                meta_hashes += [f.hash for f in Index.parse(data).entries if f.id.endswith(".metadata")]
        self.cache.prefetch(meta_hashes)

    async def _all_docs(self, root_hash: str, root: Index) -> list[tuple[Entry, dict]]:
        if self._listing and self._listing[0] == root_hash:
            log.debug("root unchanged; reusing listing", extra={"root": root_hash})
            return self._listing[1]
        fetches = self.blob_fetches
        self._prefetch(root.entries)
        sem = asyncio.Semaphore(8)

        async def one(e: Entry):
            async with sem:
                index, meta = await self._doc(e)
                return e, index, meta

        # Every root entry is a document or folder; v4 roots may type them "0" instead of DOC_TYPE.
        listed = await asyncio.gather(*(one(e) for e in root.entries))
        results = [(e, m) for e, _, m in listed]
        self._entries = (root_hash, {e.id: (e, index, m) for e, index, m in listed})
        # Keep only the current entries so neither the memo nor the store grows with every edit.
        # A concurrent lister on a newer root may lose blobs it just cached; it refetches them.
        current = {e.hash for e in root.entries}
        self._doc_cache = {h: v for h, v in self._doc_cache.items() if h in current}
        live = {root_hash} | current
        for index, _ in self._doc_cache.values():
            live |= {f.hash for f in index.entries if f.id.endswith(_CACHED_SUFFIXES)}
        self.cache.retain(live)
        docs = [(e, m) for e, m in results if not m.get("deleted") and m.get("parent") != "trash"]
        self._listing = (root_hash, docs)
        log.info("root listed", extra={"root": root_hash, "entries": len(root.entries),
                                       "blob_fetches": self.blob_fetches - fetches})
        return docs

    async def entries(self, max_age: float | None = None) -> tuple[str, dict[str, tuple[Entry, Index, dict]]]:
        """The current root's hash and every document and folder in it (the trash included): entry,
        file index and metadata by UUID. At most one request while nothing changed; see `root`."""
        root = await self.root(max_age)
        while True:
            await self._all_docs(root.hash, root.index)
            if self._entries is not None and self._entries[0] == root.hash:
                return self._entries
            # A concurrent listing moved on to another root; list this one again.
            self._listing = None

    async def contents(self, files: Iterable[Entry]) -> dict[str, dict]:
        """Parsed .content files by blob hash; cached blobs cost no request."""
        unique = list({f.hash: f for f in files}.values())
        self.cache.prefetch([f.hash for f in unique])
        sem = asyncio.Semaphore(8)

        async def one(f: Entry) -> tuple[str, dict]:
            async with sem:
                data = await self.get_blob(f.hash, f.id)
            try:
                parsed = json.loads(data)
            except ValueError:
                parsed = None
            return f.hash, parsed if isinstance(parsed, dict) else {}

        return dict(await asyncio.gather(*(one(f) for f in unique)))

    async def sync(self) -> dict:
        """Fill the blob cache for the current root: every index, .metadata and .content blob.

        A listing caches indexes and metadata only, and skips the store entirely while the root
        is unchanged; this re-reads the store and fetches whatever is missing, .content included
        (which carries page counts and file types). Blobs already cached cost no request.
        """
        fetches = self.blob_fetches
        current = await self.root(0)
        root_hash, root = current.hash, current.index
        self._listing = None
        self._doc_cache.clear()  # go through the store, so rows missing there are refetched
        docs = await self._all_docs(root_hash, root)
        # By hash: identical .content files (e.g. one-page PDFs) are one blob.
        contents = list({f.hash: f for index, _ in self._doc_cache.values() for f in index.entries
                         if f.id.endswith(".content")}.values())
        self.cache.prefetch([f.hash for f in contents])
        sem = asyncio.Semaphore(8)

        async def one(f: Entry):
            async with sem:
                await self.get_blob(f.hash, f.id)

        await asyncio.gather(*(one(f) for f in contents))
        log.info("blob cache synced", extra={"root": root_hash, "entries": len(root.entries), "documents": len(docs),
                                             "blob_fetches": self.blob_fetches - fetches})
        return {"root": root_hash, "entries": len(root.entries), "documents": len(docs),
                "fetched": self.blob_fetches - fetches}

    async def _upload_doc_files(self, doc_uuid: str, files: dict[str, bytes]) -> Entry:
        entries = []
        for name, data in files.items():
            h = await self.put_blob(data, name)
            entries.append(Entry(h, FILE_TYPE, name, 0, len(data)))
        index = Index(DOC_SCHEMA, entries)
        data = index.serialize(doc_uuid)
        h = await self.put_blob(data, f"{doc_uuid}.docSchema", index.hash(data))
        return Entry(h, DOC_TYPE, doc_uuid, len(entries), sum(e.size for e in entries))

    async def _commit(self, mutate) -> None:
        """Apply `mutate(root_index) -> None` (which may upload blobs) and swap the root, retrying on conflicts."""
        until = time.monotonic() + self.root_wait_s  # waiting for other commits included
        async with self._lock:
            written: dict[str, str] = {}  # entry ID -> hash, of what the last attempt changed
            for attempt in range(1, 6):
                current = await self.root(0, until)
                generation, root = current.generation, current.index
                if written and all((e := root.get(i)) is not None and e.hash == h for i, h in written.items()):
                    # The swap went through but its answer was lost, so its repeat was refused. Another
                    # attempt would apply `mutate` twice.
                    log.info("root swap had gone through", extra={"attempt": attempt})
                    return
                before = {e.hash for e in root.entries}
                root = Index(root.schema, list(root.entries))  # the one read stays as it is
                await mutate(root)
                written = {e.id: e.hash for e in root.entries if e.hash not in before}
                if self.on_write is not None:
                    for e in root.entries:
                        if e.hash not in before:
                            self.on_write(e.hash)
                if await self._put_root(root, generation):
                    return
                log.info("root changed during commit; retrying", extra={"attempt": attempt})
            raise CloudError("could not update root after 5 attempts")

    async def _folder_uuid(self, path: str, docs: list[tuple[Entry, dict]]) -> str | None:
        """The UUID of the folder at `path` ("Inbox", "/Work/Notes"); "" for the top level."""
        parent = ""
        for name in _segments(path):
            found = next((e.id for e, m in docs if m.get("type") == "CollectionType"
                          and m.get("visibleName") == name and m.get("parent", "") == parent), None)
            if found is None:
                return None
            parent = found
        return parent

    async def ensure_folder(self, path: str) -> str:
        """The UUID of the folder at `path`, created with any missing folders above it."""
        started = time.monotonic()
        root = await self.root(self.root_max_age)
        docs = await self._all_docs(root.hash, root.index)
        if root.at < started and await self._folder_uuid(path, docs) is None:
            root = await self.root(0)  # it may have been made since
            docs = await self._all_docs(root.hash, root.index)
        parent, walked = "", []
        for name in _segments(path):
            walked.append(name)
            found = await self._folder_uuid("/".join(walked), docs)
            if found is None:
                found = await self._create_folder(name, parent)
                new = await self.root(KNOWN)
                docs = await self._all_docs(new.hash, new.index)
            parent = found
        return parent

    async def _create_folder(self, name: str, parent: str) -> str:
        folder_uuid = new_uuid()

        async def mutate(root: Index):
            files = {
                f"{folder_uuid}.metadata": json.dumps(document_metadata(name, parent, "CollectionType")).encode(),
                f"{folder_uuid}.content": b"{}",
            }
            root.put(await self._upload_doc_files(folder_uuid, files))

        await self._commit(mutate)
        return folder_uuid

    async def upload_document(self, files: dict[str, bytes], visible_name: str, folder: str,
                              metadata: dict | None = None) -> str:
        """Upload a new document under `folder`; returns its UUID.

        `files` are named relative to the document's UUID (".pdf", ".content", "/<page>.rm"): see
        `pdf_files`, or an .rmdoc's files, strokes included. The .metadata is made here, over
        `metadata` (what an .rmdoc had); device-local state (.local) is left out.
        """
        folder_uuid = await self.ensure_folder(folder)
        doc_uuid = new_uuid()
        named = {doc_uuid + n: b for n, b in files.items() if not n.endswith((".local", ".metadata"))}
        meta = {**(metadata or {}), **document_metadata(visible_name, folder_uuid)}
        named[f"{doc_uuid}.metadata"] = json.dumps(meta).encode()

        async def mutate(root: Index):
            root.put(await self._upload_doc_files(doc_uuid, named))

        await self._commit(mutate)
        return doc_uuid

    async def trash(self, doc_uuid: str) -> None:
        """Move a document to the tablet's trash, from where the user can restore it."""
        async def change(index: Index, meta: dict):
            return {"parent": "trash"}, {}

        await self.edit(doc_uuid, change)

    async def edit(self, doc_uuid: str,
                   change: Callable[[Index, dict], Awaitable[tuple[dict, dict[str, bytes]]]]) -> None:
        """Rewrite some of a document's files: `change(index, metadata)` returns the metadata fields
        to set and the files to add or replace, named "<uuid>.<ext>" or "<uuid>/<page>.rm". Every other
        file keeps its blob. It is called again, on the new state, if another device wrote meanwhile."""
        async def mutate(root: Index):
            entry = root.get(doc_uuid)
            if entry is None:
                raise FileNotFoundError(f"document {doc_uuid} not found")
            index, meta = await self._doc(entry)
            fields, files = await change(index, meta)
            for name in files:
                check_file_name(doc_uuid, name)
            meta = {**meta, "lastModified": now_ms(), "metadatamodified": True, **fields}
            files = {**files, f"{doc_uuid}.metadata": json.dumps(meta).encode()}
            index = Index(index.schema, list(index.entries))
            for name, data in files.items():
                index.put(Entry(await self.put_blob(data, name), FILE_TYPE, name, 0, len(data)))
            data = index.serialize(doc_uuid)
            h = await self.put_blob(data, f"{doc_uuid}.docSchema", index.hash(data))
            root.put(Entry(h, DOC_TYPE, doc_uuid, len(index.entries), sum(e.size for e in index.entries)))

        await self._commit(mutate)


def _segments(path: str) -> list[str]:
    return [p for p in path.split("/") if p]


def location(meta: dict, by_uuid: dict[str, dict]) -> str:
    """The folder path a document sits in, from its parents' visible names."""
    names, parent, seen = [], meta.get("parent", ""), set()
    while parent and parent not in seen and parent in by_uuid:
        seen.add(parent)
        names.append(by_uuid[parent].get("visibleName", parent))
        parent = by_uuid[parent].get("parent", "")
    return "/" + "/".join(reversed(names))
