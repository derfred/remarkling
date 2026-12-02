"""Screen share: the RFB v2 decoder, signalling messages, and a whole session against a fake tablet
(an aiortc peer that offers the "screenshare" data channel, as xochitl does)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import zlib
from contextlib import asynccontextmanager

import pytest
from PIL import Image

from inkbridge.tablet.cloud import parse_notification
from inkbridge.tablet.screenshare import rfb, signaling
from inkbridge.tablet.screenshare.rfb import CLIENT_HANDSHAKE, Decoder, Framebuffer, ProtocolError
from inkbridge.tablet.screenshare.session import ScreenShare, parse_ice_servers
from inkbridge.tablet.screenshare.signaling import NotSharing, Room

W, H = 64, 48


def grey565(v: int) -> int:
    """The RGB565 value xochitl sends for a 5-bit grey level."""
    return (v << 11) | (((v << 1) | (v >> 4)) << 5) | v


def handshake(w=W, h=H, version=2) -> bytes:
    return b"h" + struct.pack(">HHH", version, w, h)


def update(*rects: tuple[int, int, int, int, int]) -> bytes:
    """An update of solid rectangles (x, y, w, h, rgb565), deflated the way xochitl does: flushed, unfinished."""
    raw = b""
    for x, y, w, h, colour in rects:
        pixels = struct.pack("<H", colour) * (w * h)
        raw += struct.pack(">HHHHI", x, y, w, h, len(pixels)) + pixels
    z = zlib.compressobj()
    body = z.compress(raw) + z.flush(zlib.Z_PARTIAL_FLUSH)
    return b"\x00" + struct.pack(">HI", len(rects), len(body)) + body


def test_client_handshake():
    assert CLIENT_HANDSHAKE == b"reMarkable\x00\x02"


def test_decode_any_chunking():
    stream = handshake() + update((0, 0, 4, 2, 0)) + b"d" + struct.pack(">HH", 5, 6) + b"g" \
        + b"f" + struct.pack(">i", 90) + b"e" + b"junk after shutdown"
    for size in (1, 3, 7, len(stream)):
        d = Decoder()
        out = []
        for i in range(0, len(stream), size):
            out += d.feed(stream[i:i + size])
        assert [type(m).__name__ for m in out] == ["Handshake", "Update", "Cursor", "Ping", "Rotation", "Shutdown"]
        assert out[0] == rfb.Handshake(2, W, H)
        assert out[1].rects[0].pixels == b"\x00\x00" * 8
        assert out[2] == rfb.Cursor(5, 6) and out[4] == rfb.Rotation(90)
        assert d.closed and d.feed(b"\x00") == []


def test_rotation_version_1_is_one_byte():
    d = Decoder()
    assert d.feed(handshake(version=1) + b"f\x01f\x00") == [rfb.Handshake(1, W, H), rfb.Rotation(0), rfb.Rotation(270)]


def test_bad_streams():
    with pytest.raises(ProtocolError):
        Decoder().feed(b"x")
    with pytest.raises(ProtocolError):
        Decoder().feed(update((0, 0, 1, 1, 0)))  # before the handshake
    with pytest.raises(ProtocolError):
        Decoder().feed(b"h" + struct.pack(">HHH", 2, 0, 10))


def test_rects_outside_the_screen_are_skipped():
    d = Decoder()
    msgs = d.feed(handshake() + update((W - 2, 0, 4, 1, 0), (1, 1, 1, 1, 0)))
    assert [(r.x, r.y) for r in msgs[1].rects] == [(1, 1)]


def test_framebuffer_grey_png_and_rotation():
    d = Decoder()
    fb = Framebuffer(W, H)
    for m in d.feed(handshake() + update((0, 0, 10, 5, grey565(0)), (10, 0, 5, 5, grey565(16)))):
        fb.apply(m)
    img = Image.open(io.BytesIO(fb.png()))
    assert img.mode == "L" and img.size == (W, H)
    assert img.getpixel((0, 0)) == 0 and img.getpixel((W - 1, H - 1)) == 255
    assert 120 < img.getpixel((12, 2)) < 140
    fb.apply(rfb.Rotation(90))  # the user turned the tablet: the picture turns back a quarter
    img = Image.open(io.BytesIO(fb.png()))
    assert img.size == (H, W) and fb.turn == 3
    assert img.getpixel((0, W - 1)) == 0  # top-left went to bottom-left


def test_framebuffer_colour():
    fb = Framebuffer(4, 4)
    fb.apply(rfb.Update([rfb.Rect(0, 0, 1, 1, struct.pack("<H", 0xF800))]))  # red
    img = Image.open(io.BytesIO(fb.png()))
    assert img.mode == "RGB" and img.getpixel((0, 0)) == (255, 0, 0)


def test_ice_servers_and_user_id():
    assert signaling.ice_servers({"ice_servers": [{"url": "stun:a"}, {"urls": ["turn:b"], "username": "u",
                                                                       "credential": "c"}, "x"]}) == [
        {"urls": ["stun:a"], "username": None, "credential": None},
        {"urls": ["turn:b"], "username": "u", "credential": "c"}]
    assert parse_ice_servers("stun:a, turn:b") == [{"urls": ["stun:a"]}, {"urls": ["turn:b"]}]
    claims = base64.urlsafe_b64encode(json.dumps({"auth0-profile": {"UserID": "auth0|abc"}}).encode()).decode()
    assert signaling.user_id(f"x.{claims.rstrip('=')}.y") == "auth0|abc"


def test_notification_data_is_decoded():
    body = {"type": "direct", "clientId": "t"}
    raw = json.dumps({"message": {"attributes": {"event": "ScreenshareMessage"},
                                  "data": base64.b64encode(json.dumps(body).encode()).decode()}})
    event = parse_notification(raw)
    assert event["event"] == "ScreenshareMessage" and json.loads(event["data"]) == body


# --- a whole session ------------------------------------------------------------------------------


class FakeTablet:
    """xochitl's side: offers on request-offer, trickles nothing (aiortc puts candidates in the SDP),
    and streams the screen once the viewer's handshake arrives."""

    def __init__(self, stream: bytes, chunk: int = 65536):
        from aiortc import RTCConfiguration, RTCPeerConnection

        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.channel = self.pc.createDataChannel("screenshare")
        self.stream, self.chunk = stream, chunk
        self.got: list[bytes] = []

        @self.channel.on("message")
        def on_message(data):
            self.got.append(data)
            for i in range(0, len(self.stream), self.chunk):
                self.channel.send(self.stream[i:i + self.chunk])

    async def offer(self) -> str:
        await self.pc.setLocalDescription(await self.pc.createOffer())
        return self.pc.localDescription.sdp

    async def answer(self, sdp: str) -> None:
        from aiortc import RTCSessionDescription

        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="answer"))


class FakeSignaling:
    def __init__(self, tablet: FakeTablet | None):
        self.tablet = tablet
        self.room = Room("room-1", [], "viewer-1", "fake")
        self.queue: asyncio.Queue = asyncio.Queue()
        self.sent: list = []

    async def request_offer(self):
        sdp = await self.tablet.offer()
        # A stray candidate from another client, and a broadcast, both ignored.
        self.queue.put_nowait({"type": "broadcast", "clientId": "x", "payload": {"type": "request-offer"}})
        self.queue.put_nowait({"type": "direct", "clientId": "tablet-1",
                               "payload": {"type": "webtrc", "payload": {"type": "offer", "description": sdp}}})

    async def send(self, to, payload):
        self.sent.append((to, payload))
        await self.tablet.answer(payload["payload"]["description"])

    async def messages(self):
        while True:
            yield await self.queue.get()


def screen_for(tablet: FakeTablet | None, **kw) -> tuple[ScreenShare, list]:
    joins: list = []

    @asynccontextmanager
    async def join():
        if tablet is None:
            raise NotSharing()
        sig = FakeSignaling(tablet)
        joins.append(sig)
        yield sig

    return ScreenShare(join, **kw), joins


async def test_session_against_a_fake_tablet():
    big = [(x, 0, 1, H, grey565(31 * (x % 2))) for x in range(W)]  # stripes: black, white, ...
    stream = handshake() + update(*big) + b"d" + struct.pack(">HH", 3, 4) + b"g"
    tablet = FakeTablet(stream, chunk=1000)
    screen, joins = screen_for(tablet)
    try:
        frame = await asyncio.wait_for(screen.frame(), 20)
        assert tablet.got == [CLIENT_HANDSHAKE]
        assert joins[0].sent[0][0] == "tablet-1"
        assert joins[0].sent[0][1]["type"] == "webtrc" and joins[0].sent[0][1]["payload"]["type"] == "answer"
        img = Image.open(io.BytesIO(frame.png))
        assert img.size == (W, H) and img.getpixel((0, 0)) == 0 and img.getpixel((1, 0)) == 255
        assert screen.status()["watching"] and screen.status()["room_id"] == "room-1"

        # A change arrives; next_frame waits for it.
        waiting = asyncio.create_task(screen.next_frame(frame.seq, wait=10))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        tablet.channel.send(update((0, 0, 2, 2, grey565(31))))
        changed = await asyncio.wait_for(waiting, 10)
        assert changed.seq > frame.seq
        assert Image.open(io.BytesIO(changed.png)).getpixel((0, 0)) == 255

        # The tablet ends the share.
        tablet.channel.send(b"e")
        with pytest.raises(NotSharing):
            await asyncio.wait_for(screen.next_frame(changed.seq, wait=10), 10)
    finally:
        await screen.aclose()
        await tablet.pc.close()


async def test_session_leaves_when_nobody_watches():
    tablet = FakeTablet(handshake() + update((0, 0, 1, 1, 0)))
    screen, _ = screen_for(tablet, idle_s=0.5)
    try:
        await asyncio.wait_for(screen.frame(), 20)
        for _ in range(50):
            await asyncio.sleep(0.1)
            if not screen.status()["watching"]:
                break
        assert screen.status()["watching"] is False
    finally:
        await screen.aclose()
        await tablet.pc.close()


async def test_not_sharing():
    screen, _ = screen_for(None)
    with pytest.raises(NotSharing):
        await screen.frame()
    await screen.aclose()


async def test_join_falls_back_from_rest_to_mqtt(monkeypatch):
    calls = []

    class Rest:
        def __init__(self, *a):
            pass

        @asynccontextmanager
        async def joined(self):
            calls.append("rest")
            raise signaling.Unavailable("404")
            yield

    class Mqtt:
        def __init__(self, *a):
            self.room = Room("r", via="mqtt")

        @asynccontextmanager
        async def joined(self):
            calls.append("mqtt")
            yield self

    monkeypatch.setattr(signaling, "RestSignaling", Rest)
    monkeypatch.setattr(signaling, "MqttSignaling", Mqtt)
    async with signaling.join(None, "auto", "b:443", "https://x") as sig:
        assert sig.room.via == "mqtt"
    assert calls == ["rest", "mqtt"]
    with pytest.raises(signaling.ScreenShareError, match="rest: 404"):
        async with signaling.join(None, "rest", "b:443", "https://x"):
            pass


async def test_http_routes(client):
    from inkbridge.tablet.screenshare.session import Frame

    class Screen:
        seq = 1

        async def frame(self, timeout=30.0):
            return Frame(self.seq, 3, 2, 0, (1, 2), 0.0, b"PNG")

        async def next_frame(self, after, wait=25.0):
            self.seq = after + 1
            return await self.frame()

        def status(self):
            return {"watching": True}

    client.bridge.__dict__["screen"] = Screen()
    r = await client.get("/api/screen")
    assert r.json() == {"seq": 1, "width": 3, "height": 2, "rotation": 0, "cursor": [1, 2],
                        "updated": "1970-01-01T00:00:00Z", "watching": True}
    r = await client.get("/api/screen.png", params={"after": 1})
    assert r.content == b"PNG" and r.headers["x-screen-seq"] == "2" and r.headers["x-screen-cursor"] == "1,2"

    class Off(Screen):
        async def frame(self, timeout=30.0):
            raise NotSharing()

    client.bridge.__dict__["screen"] = Off()
    r = await client.get("/api/screen.png")
    assert r.status_code == 404 and "Screen Share" in r.json()["detail"]


async def test_rest_messages_as_the_official_cloud_sends_them():
    """Captured 2026-12-02: the data of a ScreenshareMessage is the bare payload; the sender is the room's owner."""
    sig = signaling.RestSignaling(None, "https://x")
    sig.room = Room("r", owner="RM02A00423911AK", via="rest")

    def event(body):
        return {"event": "ScreenshareMessage", "data": json.dumps(body)}

    async def events():
        yield {"event": "SyncComplete"}
        yield event({"payload": {"description": "v=0\r\n", "type": "offer"}, "type": "webtrc"})
        yield event({"payload": {"candidate": "a=candidate:2 1 UDP 2114977535 192.168.1.2 35447 typ host",
                                 "mid": "0", "type": "candidate"}, "type": "webtrc"})

    await sig._read(events())
    offer, cand = sig._queue.get_nowait(), sig._queue.get_nowait()
    assert offer == {"type": "direct", "clientId": "RM02A00423911AK",
                     "payload": {"payload": {"description": "v=0\r\n", "type": "offer"}, "type": "webtrc"}}
    assert cand["clientId"] == "RM02A00423911AK"
    from inkbridge.tablet.screenshare.session import _candidate

    c = _candidate(cand["payload"]["payload"])
    assert (c.ip, c.port, c.type, c.sdpMid) == ("192.168.1.2", 35447, "host", "0")


def test_tablet_certificate_with_x509_version_2():
    """xochitl's DTLS certificate says version 2, which cryptography will not load (seen 2026-12-02)."""
    import hashlib
    import warnings

    from aiortc import RTCDtlsFingerprint, RTCDtlsParameters
    from aiortc import rtcdtlstransport as dtls
    from OpenSSL import crypto

    from inkbridge.tablet.screenshare.session import accept_any_certificate_version

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        key = crypto.PKey()
        key.generate_key(crypto.TYPE_RSA, 1024)
        cert = crypto.X509()
        cert.set_version(1)
        cert.set_serial_number(1)
        cert.gmtime_adj_notBefore(0)
        cert.gmtime_adj_notAfter(3600)
        cert.set_issuer(cert.get_subject())
        cert.set_pubkey(key)
        cert.sign(key, "sha256")
        der = crypto.dump_certificate(crypto.FILETYPE_ASN1, cert)
    with pytest.raises(Exception):
        cert.to_cryptography()

    accept_any_certificate_version()
    h = hashlib.sha256(der).hexdigest().upper()
    good = ":".join(h[i:i + 2] for i in range(0, len(h), 2))

    class Transport:
        state = None

        class _ssl:
            @staticmethod
            def get_peer_certificate():
                return cert

        def _set_state(self, state):
            self.state = state

    for value, failed in ((good, False), (good.replace(good[:2], "00", 1) if good[:2] != "00" else "FF" + good[2:], True)):
        t = Transport()
        dtls.RTCDtlsTransport._validate_peer_identity(t, RTCDtlsParameters([RTCDtlsFingerprint("sha-256", value)]))
        assert (t.state == dtls.State.FAILED) is failed
