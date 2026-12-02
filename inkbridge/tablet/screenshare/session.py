"""Watching the tablet's screen while the user shares it.

ScreenShare runs a session only while someone looks: the first request joins the tablet's room
(signaling.py), answers its WebRTC offer and decodes the stream (rfb.py) into a framebuffer. The
session stays up `idle_s` after the last request, so a live view or a few requests in a row reuse
it, then leaves. It is a passive viewer: it never creates or closes the room, and the desktop app
or app.remarkable.com can watch at the same time.

The picture travels peer to peer. From a server outside the tablet's network that needs a TURN
server (the room's own, or RM_ICE_SERVERS) or a NAT that lets UDP through.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from .rfb import CLIENT_HANDSHAKE, PING_TIMEOUT_S, Cursor, Decoder, Framebuffer, Handshake, Message, ProtocolError, \
    Rotation, Shutdown, Update
from .signaling import NotSharing, ScreenShareError, Signaling

log = logging.getLogger(__name__)

OFFER_TIMEOUT_S = 15.0  # from request-offer to the tablet's offer
CONNECT_TIMEOUT_S = 20.0  # from the answer to the first picture
CHANNEL_LABEL = "screenshare"


@dataclass(frozen=True)
class Frame:
    """The screen as last drawn. seq goes up with every change to the picture."""

    seq: int
    width: int
    height: int
    rotation: int
    cursor: tuple[int, int] | None
    at: float  # time.time() of the last change
    png: bytes = field(repr=False)

    def info(self) -> dict[str, Any]:
        return {"seq": self.seq, "width": self.width, "height": self.height, "rotation": self.rotation,
                "cursor": list(self.cursor) if self.cursor else None,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.at))}


def accept_any_certificate_version() -> None:
    """Let aiortc check the tablet's DTLS certificate without parsing it.

    xochitl's certificate says X.509 version 2, which the cryptography package refuses to load, and
    aiortc loads it only to hash it against the offer's fingerprint. This hashes the DER instead:
    the same check, on any certificate. Seen with xochitl 3.x, 2026-12-02.
    """
    import hashlib
    import warnings

    from aiortc import rtcdtlstransport as dtls
    from OpenSSL import crypto

    if getattr(dtls.RTCDtlsTransport, "_inkbridge_patched", False):
        return

    def digest(der: bytes, algorithm: str) -> str:
        h = hashlib.new(algorithm.replace("-", ""), der).hexdigest().upper()
        return ":".join(h[i:i + 2] for i in range(0, len(h), 2))

    def validate(self, remoteParameters) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            der = crypto.dump_certificate(crypto.FILETYPE_ASN1, self._ssl.get_peer_certificate())
        checked = [f for f in remoteParameters.fingerprints if f.algorithm.lower() in dtls.X509_DIGEST_ALGORITHMS]
        if not checked or any(f.value.upper() != digest(der, f.algorithm.lower()) for f in checked):
            log.warning("the tablet's DTLS certificate does not match its offer")
            self._set_state(dtls.State.FAILED)

    dtls.RTCDtlsTransport._validate_peer_identity = validate
    dtls.RTCDtlsTransport._inkbridge_patched = True


def _ice_server(s: dict):
    from aiortc import RTCIceServer

    return RTCIceServer(urls=s["urls"], username=s.get("username"), credential=s.get("credential"))


def _candidate(payload: dict):
    """An RTCIceCandidate from the tablet's {"candidate": "candidate:...", "mid": "0"}; None for the
    end-of-candidates marker."""
    from aiortc.sdp import candidate_from_sdp

    line = str(payload.get("candidate") or "").removeprefix("a=").strip()
    if not line:
        return None
    c = candidate_from_sdp(line.removeprefix("candidate:"))
    c.sdpMid = str(payload.get("mid", payload.get("sdpMid", "0")))
    c.sdpMLineIndex = payload.get("sdpMLineIndex", 0)
    return c


class Session:
    """One connection to the tablet's screen, from joining to the end of the stream."""

    def __init__(self, signaling: Signaling, extra_ice: list[dict] | None = None,
                 on_change: Callable[[], None] | None = None):
        self.signaling = signaling
        self.extra_ice = extra_ice or []
        self.on_change = on_change or (lambda: None)
        self.decoder = Decoder()
        self.fb: Framebuffer | None = None
        self.seq = 0
        self.changed_at = 0.0
        self.first_picture = asyncio.Event()
        self.ended = asyncio.Event()
        self.end_reason: BaseException | None = None
        self._last_data = time.monotonic()
        self._tablet: str | None = None

    def _end(self, reason: BaseException | None) -> None:
        if not self.ended.is_set():
            self.end_reason = reason
            self.ended.set()
            self.on_change()

    def _on_data(self, data: bytes | str) -> None:
        self._last_data = time.monotonic()
        if isinstance(data, str):
            data = data.encode()
        try:
            messages = self.decoder.feed(data)
        except ProtocolError as e:
            log.warning("screen share stream broken", extra={"error": str(e)})
            self._end(ScreenShareError(f"screen share stream: {e}"))
            return
        changed = False
        for m in messages:
            changed |= self._apply(m)
            if isinstance(m, Update) and self.fb is not None:
                self.first_picture.set()  # a handshake alone is a blank screen, not the picture
        if changed:
            self.seq += 1
            self.changed_at = time.time()
            self.on_change()

    def _apply(self, m: Message) -> bool:
        if isinstance(m, Handshake):
            log.info("screen share stream started", extra={"version": m.version, "width": m.width, "height": m.height})
            self.fb = Framebuffer(m.width, m.height)
            return True
        if isinstance(m, Shutdown):
            log.info("screen share ended by the tablet")
            self._end(NotSharing("the tablet ended it"))
            return False
        if self.fb is None:
            return False
        if isinstance(m, Cursor):
            before = self.fb.cursor
            self.fb.apply(m)
            return self.fb.cursor != before
        if isinstance(m, Rotation):
            log.info("screen share rotated", extra={"degrees": m.degrees})
        return self.fb.apply(m)

    async def _settle(self) -> None:
        settled = getattr(self.signaling, "settled", None)
        if settled is None:
            return
        try:
            await settled()
        except Exception as e:
            log.info("signalling did not let go", extra={"error": str(e)})

    async def run(self) -> None:
        """Until the stream ends: request an offer, answer it, read the data channel."""
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        room = self.signaling.room
        servers = [_ice_server(s) for s in room.ice_servers + self.extra_ice]
        # Only the room's and configured servers: aiortc would otherwise ask Google's STUN server.
        accept_any_certificate_version()
        pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        pending: list[Any] = []  # candidates that came before the offer

        @pc.on("datachannel")
        def on_channel(channel):
            if channel.label != CHANNEL_LABEL:
                log.warning("unexpected data channel", extra={"label": channel.label})
            log.info("screen share channel open", extra={"label": channel.label})
            channel.on("message", self._on_data)
            channel.on("close", lambda: self._end(ScreenShareError("the data channel closed")))
            channel.send(CLIENT_HANDSHAKE)
            asyncio.get_running_loop().create_task(self._settle())

        @pc.on("connectionstatechange")
        def on_state():
            log.info("screen share connection", extra={"state": pc.connectionState})
            if pc.connectionState in ("failed", "closed"):
                self._end(ScreenShareError(f"WebRTC connection {pc.connectionState}"))

        async def signals():
            async for body in self.signaling.messages():
                payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                if payload.get("type") not in ("webtrc", "webrtc") or not isinstance(payload.get("payload"), dict):
                    continue
                inner = payload["payload"]
                sender = body.get("clientId") or getattr(self.signaling.room, "owner", None)
                if inner.get("type") == "offer":
                    if self._tablet is not None:
                        continue  # one offer per session; a second is for another viewer
                    self._tablet = sender
                    desc = inner.get("description")
                    sdp = desc.get("sdp") if isinstance(desc, dict) else desc
                    if not isinstance(sdp, str):
                        raise ScreenShareError("the tablet's offer has no SDP")
                    log.info("screen share offer", extra={"from_client": sender})
                    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
                    for c in pending:
                        await pc.addIceCandidate(c)
                    pending.clear()
                    await pc.setLocalDescription(await pc.createAnswer())
                    # aiortc gathers every candidate before setLocalDescription returns: the answer has them all.
                    await self.signaling.send(sender, {"type": "webtrc", "payload": {
                        "type": "answer", "description": pc.localDescription.sdp}})
                    offered.set()
                elif inner.get("type") == "candidate":
                    if self._tablet is not None and sender != self._tablet:
                        continue
                    try:
                        c = _candidate(inner)
                    except (ValueError, IndexError) as e:
                        log.info("unreadable ICE candidate", extra={"error": str(e)})
                        continue
                    if c is None:
                        continue
                    if pc.remoteDescription is None:
                        pending.append(c)
                    else:
                        await pc.addIceCandidate(c)

        async def watchdog():
            await offered.wait()
            try:
                await asyncio.wait_for(self.first_picture.wait(), CONNECT_TIMEOUT_S)
            except TimeoutError:
                self._end(ScreenShareError(
                    "no picture from the tablet: WebRTC could not connect (needs UDP, or a TURN server: RM_ICE_SERVERS)"))
                return
            while not self.ended.is_set():
                await asyncio.sleep(2)
                if time.monotonic() - self._last_data > PING_TIMEOUT_S:
                    self._end(ScreenShareError("the tablet went quiet"))

        offered = asyncio.Event()
        tasks = [asyncio.create_task(signals()), asyncio.create_task(watchdog())]
        tasks[0].add_done_callback(lambda t: t.cancelled() or (t.exception() and self._end(t.exception())))
        try:
            await self.signaling.request_offer()
            try:
                await asyncio.wait_for(offered.wait(), OFFER_TIMEOUT_S)
            except TimeoutError:
                self._end(ScreenShareError("the tablet sent no offer"))
            await self.ended.wait()
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            await pc.close()


class ScreenShare:
    """The tablet's screen, on request. `join` opens signalling (signaling.join, bound to settings)."""

    def __init__(self, join: Callable[[], contextlib.AbstractAsyncContextManager[Signaling]],
                 extra_ice: list[dict] | None = None, idle_s: float = 20.0):
        self._join = join
        self.extra_ice = extra_ice or []
        self.idle_s = idle_s
        self._session: Session | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._used = time.monotonic()
        self._watchers = 0
        self._changed = asyncio.Condition()
        self._png: tuple[int, bytes] | None = None

    def _notify(self) -> None:
        async def wake():
            async with self._changed:
                self._changed.notify_all()

        asyncio.get_running_loop().create_task(wake())

    async def _run(self, session: Session, joined: asyncio.Future) -> None:
        try:
            async with self._join() as signaling:
                session.signaling = signaling
                joined.set_result(None)
                runner = asyncio.create_task(session.run())
                try:
                    while not runner.done():
                        idle = time.monotonic() - self._used
                        if not self._watchers and idle > self.idle_s:
                            log.info("screen share left: nobody watching")
                            session._end(None)
                        await asyncio.wait({runner}, timeout=1.0)
                finally:
                    runner.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await runner
                    session._end(session.end_reason)
        except BaseException as e:
            if not joined.done():
                joined.set_exception(e)
            session._end(e if isinstance(e, Exception) else None)
            if not isinstance(e, Exception):
                raise
            if not isinstance(e, NotSharing):
                log.warning("screen share failed", extra={"error": str(e), "error_type": type(e).__name__})

    async def _ensure(self) -> Session:
        self._used = time.monotonic()
        async with self._lock:
            s = self._session
            if s is not None and not s.ended.is_set():
                return s
            s = Session(None, self.extra_ice, on_change=self._notify)  # type: ignore[arg-type]
            joined = asyncio.get_running_loop().create_future()
            self._session, self._png = s, None
            self._task = asyncio.create_task(self._run(s, joined))
            await joined  # NotSharing / ScreenShareError come from here
            return s

    def _frame(self, s: Session) -> Frame:
        fb = s.fb
        assert fb is not None
        if self._png is None or self._png[0] != s.seq:
            self._png = (s.seq, fb.png())
        h, w = (fb.height, fb.width) if fb.turn % 2 == 0 else (fb.width, fb.height)
        return Frame(s.seq, w, h, fb.rotation, fb.cursor, s.changed_at, self._png[1])

    async def frame(self, timeout: float = 30.0) -> Frame:
        """The screen now: joins the share if need be and waits for its first picture."""
        self._watchers += 1  # a request waiting for the picture keeps the session up
        try:
            s = await self._ensure()
            done = asyncio.ensure_future(s.first_picture.wait())
            ended = asyncio.ensure_future(s.ended.wait())
            try:
                await asyncio.wait({done, ended}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            finally:
                done.cancel()
                ended.cancel()
        finally:
            self._watchers -= 1
        if s.first_picture.is_set() and s.fb is not None:
            self._used = time.monotonic()
            return self._frame(s)
        if s.ended.is_set():
            raise s.end_reason or ScreenShareError("the screen share ended")
        raise ScreenShareError("no picture from the tablet in time")

    async def next_frame(self, after: int, wait: float = 25.0) -> Frame:
        """The screen once it differs from frame `after` (a seq), or as it is after `wait` seconds."""
        f = await self.frame()
        s = self._session
        if f.seq != after or s is None:
            return f
        self._watchers += 1
        try:
            async with self._changed:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait_for(lambda: s.ended.is_set() or s.seq != after), wait)
        finally:
            self._watchers -= 1
            self._used = time.monotonic()
        if s.ended.is_set():
            raise s.end_reason or ScreenShareError("the screen share ended")
        return self._frame(s)

    async def frames(self) -> AsyncIterator[Frame]:
        """Every change of the screen, starting with the current one, until the share ends."""
        first = await self.frame()
        self._watchers += 1
        try:
            yield first
            seq = first.seq
            while True:
                s = self._session
                async with self._changed:
                    await self._changed.wait_for(lambda: s is None or s.ended.is_set() or s.seq != seq)
                if s is None or s.ended.is_set():
                    return
                self._used = time.monotonic()
                f = self._frame(s)
                seq = f.seq
                yield f
        finally:
            self._watchers -= 1
            self._used = time.monotonic()

    def status(self) -> dict[str, Any]:
        s = self._session
        if s is None:
            return {"watching": False}
        out: dict[str, Any] = {"watching": not s.ended.is_set(), "seq": s.seq}
        if s.signaling is not None and getattr(s.signaling, "room", None) is not None:
            out.update(room_id=s.signaling.room.room_id, via=s.signaling.room.via)
        if s.ended.is_set() and s.end_reason is not None:
            out["ended"] = str(s.end_reason)
        return out

    async def aclose(self) -> None:
        if self._session is not None:
            self._session._end(None)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task


def parse_ice_servers(value: str) -> list[dict]:
    """RM_ICE_SERVERS: a JSON list of {"urls", "username", "credential"}, or comma-separated URLs."""
    from .signaling import ice_servers

    value = value.strip()
    if not value:
        return []
    if value.startswith("["):
        return ice_servers(json.loads(value))
    return [{"urls": [u.strip()]} for u in value.split(",") if u.strip()]
