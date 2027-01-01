"""InkBridge: what the HTTP API, the MCP tools and the poller call.

A bridge and nothing more: it finds, reads, pushes and changes documents on the tablet, and says
what changed there. What any of it means, and what to do about it, is up to the agents using it.
"""

from __future__ import annotations

import logging
from functools import cached_property
from typing import Any

from .config import Settings, get_settings
from .errors import NotFound
from .push.pusher import Pusher
from .push.uploads import Uploads
from .reading.reader import Reader
from .reading.search import Searcher
from .reading.textindex import TextIndex
from .reading.http_recognizer import HttpRecognizer
from .reading.recognizer import Recognizer
from .reading.transcribe import Transcriber, load_recognizer
from .reading.transcripts import Transcripts
from .store import Store, now, open_store
from .tablet.changes import Feed
from .tablet.cloud import KNOWN, CloudTransport
from .tablet.library import Library
from .tablet.organise import Organiser
from .tablet.strokes import Strokes

log = logging.getLogger(__name__)


class InkBridge:
    def __init__(self, settings: Settings | None = None, store: Store | None = None,
                 transport: CloudTransport | None = None):
        self.settings = settings or get_settings()
        self.store = store or open_store(self.settings)
        self._transport = transport
        if transport is not None:
            transport.on_write = self.store.own_write

    @property
    def transport(self) -> CloudTransport:
        if self._transport is None:
            s = self.settings
            self._transport = CloudTransport(
                s.rm_device_token, s.rm_auth_host, s.rm_sync_host,
                cache=self.store, notifications_url=s.rm_notifications_url,
            )
            self._transport.on_write = self.store.own_write
        return self._transport

    @cached_property
    def library(self) -> Library:
        return Library(self.transport, self.store)

    @cached_property
    def searcher(self) -> Searcher:
        return Searcher(self.library, self.store, self.text_index)

    @cached_property
    def reader(self) -> Reader:
        return Reader(self.transport, self.library, self.store, self.settings.rm_page_width_units)

    @cached_property
    def transcripts(self) -> Transcripts:
        return Transcripts(self.library, self.store)

    @cached_property
    def pusher(self) -> Pusher:
        return Pusher(self.transport, self.library, self.store, self.settings)

    @cached_property
    def uploads(self) -> Uploads:
        return Uploads(self.store, self.settings.upload_ttl_s)

    @cached_property
    def organiser(self) -> Organiser:
        return Organiser(self.transport, self.library, self.store)

    @cached_property
    def feed(self) -> Feed:
        return Feed(self.transport, self.library, self.store, self.strokes)

    @cached_property
    def strokes(self) -> Strokes:
        return Strokes(self.transport, self.store)

    @cached_property
    def text_index(self) -> TextIndex:
        return TextIndex(self.transport, self.library, self.store, self.settings.text_index_max_mb)

    @cached_property
    def transcriber(self) -> Transcriber | None:
        """The ink transcriber, if a recognizer is configured: TRANSCRIBER_URL (the default HTTP one,
        http_recognizer.HttpRecognizer) or TRANSCRIBER (a "module:attr" addon); else None."""
        s = self.settings
        if s.transcriber_url and s.transcriber:
            log.error("both TRANSCRIBER_URL and TRANSCRIBER are set; no ink will be transcribed")
            return None
        try:
            if s.transcriber_url:
                recognizer: Recognizer = HttpRecognizer(
                    s.transcriber_url, token=s.transcriber_token, name=s.transcriber_name,
                    kinds=s.transcriber_kinds, timeout_s=s.transcriber_timeout_s,
                )
            elif s.transcriber:
                recognizer = load_recognizer(s.transcriber)
            else:
                return None
        except Exception:
            log.error("could not load the transcriber; no ink will be transcribed",
                      extra={"transcriber": s.transcriber_url or s.transcriber}, exc_info=True)
            return None
        return Transcriber(self.library, self.reader, self.store, recognizer)

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()
        transcriber = self.__dict__.get("transcriber")
        if transcriber is not None and hasattr(transcriber.recognizer, "aclose"):
            await transcriber.recognizer.aclose()

    async def info(self, ref: str) -> dict[str, Any]:
        try:
            node = await self.library.get(ref, folders=True)
        except NotFound:
            # A push that is no longer on the tablet: what is remembered of it.
            docs = [d for d in ([self.store.get(ref)] if "." in ref else self.store.parts(ref)) if d]
            if not docs:
                raise
            return {"doc_id": ref, "name": docs[0].title, "on_tablet": False}
        return self.reader.info(node, await self.library.nodes(KNOWN))

    async def update(self, ref: str, **changes: Any) -> dict[str, Any]:
        """Organiser.update, answered with the document's info."""
        node = await self.organiser.update(ref, **changes)
        return self.reader.info(node, await self.library.nodes(KNOWN))

    async def changes(self, since: int | None = None, *, doc: str | None = None, **options: Any) -> dict[str, Any]:
        uuid = (await self.library.get(doc, folders=True)).uuid if doc else None
        return await self.feed.read(since, uuid=uuid, **options)

    def prune(self) -> int:
        """Drop events and ink versions past the retention window."""
        return self.store.prune(now() - self.settings.retention_days * 86400)


_bridge: InkBridge | None = None


def get_bridge() -> InkBridge:
    global _bridge
    if _bridge is None:
        _bridge = InkBridge()
    return _bridge
