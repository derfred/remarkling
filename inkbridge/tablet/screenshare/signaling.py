"""Screen share signalling: finding the tablet's room and trading SDP with it, through the cloud.

The tablet creates a room when the user starts Screen Share; viewers join it. A viewer asks for an
offer, the tablet sends one (it is the WebRTC offerer) and trickles its ICE candidates, and the
viewer answers. Every signalling body is JSON:

  viewer -> room    {"type": "broadcast", "roomId": R, "payload": {"type": "request-offer", "id": me}}
  tablet -> viewer  {"type": "direct", "clientId": T, "payload": {"type": "webtrc",
                      "payload": {"type": "offer", "description": SDP}}}
                    ... {"type": "candidate", "candidate": "candidate:...", "mid": "0"}
  viewer -> tablet  {"type": "direct", "roomId": R, "clientId": T, "payload": {"type": "webtrc",
                      "payload": {"type": "answer", "description": SDP}}}

("webtrc" is how xochitl spells it.) The cloud carries these one of two ways, depending on the
firmware; both are reverse engineered (github.com/coleleavitt/remarkable-rs, remarkable-server,
rmfakecloud) and, as far as is published, were only verified against self-hosted clouds:

  mqtt  raw MQTT 3.1.1 over TLS to the broker xochitl names (vernemq-prod.cloud.remarkable.engineering:443).
        Publish to remarkable/screenshare/signaling/user/{uid}/client/{cid}; replies arrive on
        user/{uid}/signaling and user/{uid}/client/{cid}/signaling/#.
  rest  /screenshare/v1/rooms/... over HTTPS (OS 3.27+); replies arrive on the notifications websocket
        as ScreenshareMessage events with the body in the message data. Seen working against the
        official cloud (2026-12-02, sync host internal.cloud.remarkable.com): join-active answers the
        room's clients (the tablet isOwner) and Twilio STUN/TURN servers; the tablet's offer and
        trickled candidates come as the bare {"type": "webtrc", "payload": ...}, sender not named.
        The cloud keeps one notifications socket per token: holding one closes the poller's.

"auto" tries REST, then MQTT. Everything sent and received is logged at debug level, so the first
real session shows which of it the official cloud does.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from ...errors import NotFound
from ..cloud import CloudError, CloudTransport, token_claims

log = logging.getLogger(__name__)

JOIN_TIMEOUT_S = 15.0


class NotSharing(NotFound):
    """The tablet is not sharing its screen."""

    def __init__(self, detail: str = ""):
        super().__init__("the tablet is not sharing its screen: start Screen Share on it first"
                         + (f" ({detail})" if detail else ""))


class ScreenShareError(CloudError):
    """Signalling or the connection to the tablet failed."""


class Unavailable(ScreenShareError):
    """This way of signalling does not work here (endpoint missing, refused, unreachable)."""


@dataclass
class Room:
    room_id: str
    ice_servers: list[dict] = field(default_factory=list)  # [{"urls": [...], "username": ..., "credential": ...}]
    client_id: str | None = None  # ours, as the room knows it
    via: str = ""
    owner: str | None = None  # the tablet's client ID (it created the room), if the room says


class Signaling(Protocol):
    room: Room

    async def request_offer(self) -> None: ...

    async def send(self, to: str, payload: dict) -> None:
        """A direct message to one client of the room (the tablet)."""

    def messages(self) -> AsyncIterator[dict]:
        """What the room sends us: {"type": "direct"|"broadcast", "clientId": sender, "payload": ...}."""

    async def settled(self) -> None:
        """The connection is up: signalling is no longer needed (it may let go of what it holds)."""


def ice_servers(value: Any) -> list[dict]:
    """The ICE servers of a room reply, as RTCIceServer arguments. The cloud sends a list, or a
    {"ice_servers": [...]} object; an entry has "url" or "urls", and maybe credentials."""
    if isinstance(value, dict):
        value = value.get("ice_servers", value.get("iceServers", []))
    out = []
    for s in value if isinstance(value, list) else []:
        if not isinstance(s, dict):
            continue
        urls = s.get("urls", s.get("url"))
        urls = [urls] if isinstance(urls, str) else [u for u in urls or [] if isinstance(u, str)]
        if urls:
            out.append({"urls": urls, "username": s.get("username"), "credential": s.get("credential")})
    return out


def user_id(token: str) -> str:
    """The user's ID as the signalling topics use it: the one the cloud put in the user token."""
    claims = token_claims(token)
    profile = claims.get("auth0-profile") if isinstance(claims.get("auth0-profile"), dict) else {}
    uid = profile.get("UserID") or claims.get("auth0-userid") or claims.get("sub")
    if not uid:
        raise ScreenShareError("the user token names no user")
    return str(uid)


def _decode(body: Any) -> dict | None:
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    return body if isinstance(body, dict) else None


# --- MQTT -----------------------------------------------------------------------------------------


class MqttSignaling:
    def __init__(self, transport: CloudTransport, broker: str):
        host, _, port = broker.rpartition(":") if ":" in broker else (broker, "", "443")
        self.host, self.port = host, int(port or 443)
        self.transport = transport
        self.room: Room
        self._queue: asyncio.Queue[dict] = asyncio.Queue()

    @asynccontextmanager
    async def joined(self) -> AsyncIterator[MqttSignaling]:
        import aiomqtt

        token = await self.transport.user_token()
        self.uid = user_id(token)
        self.cid = f"{self.uid}-{uuid.uuid4()}"
        self.topic = f"remarkable/screenshare/signaling/user/{self.uid}/client/{self.cid}"
        client = aiomqtt.Client(
            self.host, self.port, identifier=self.cid, username=self.uid, password=token,
            tls_context=ssl.create_default_context(), keepalive=30, timeout=JOIN_TIMEOUT_S,
            protocol=aiomqtt.ProtocolVersion.V311,
        )
        try:
            await client.__aenter__()
        except aiomqtt.MqttError as e:
            raise Unavailable(f"MQTT broker {self.host}:{self.port}: {e}") from e
        reader = None
        try:
            await client.subscribe(f"user/{self.uid}/signaling", qos=1)
            await client.subscribe(f"user/{self.uid}/client/{self.cid}/signaling/#", qos=1)

            async def read():
                async for m in client.messages:
                    body = _decode(m.payload)
                    log.debug("screen share signal in", extra={"via": "mqtt", "topic": str(m.topic), "body": body})
                    if body is not None:
                        self._queue.put_nowait(body)

            reader = asyncio.create_task(read())
            self._client = client
            await self._publish({"type": "join-active-room", "room": "", "roomId": ""})
            self.room = await self._await_room()
            yield self
        except aiomqtt.MqttError as e:
            raise ScreenShareError(f"MQTT: {e}") from e
        finally:
            if reader:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader
            with contextlib.suppress(Exception):
                await client.__aexit__(None, None, None)

    async def _await_room(self) -> Room:
        early = []
        try:
            async with asyncio.timeout(JOIN_TIMEOUT_S):
                while True:
                    body = await self._queue.get()
                    kind = body.get("type")
                    if kind == "room-not-found":
                        raise NotSharing(body.get("message", ""))
                    if kind == "room-joined" and body.get("roomId"):
                        for b in early:
                            self._queue.put_nowait(b)
                        return Room(str(body["roomId"]), ice_servers(body.get("iceServers")), self.cid, "mqtt")
                    early.append(body)
        except TimeoutError:
            raise ScreenShareError("the MQTT broker did not answer join-active-room") from None

    async def _publish(self, body: dict) -> None:
        log.debug("screen share signal out", extra={"via": "mqtt", "topic": self.topic, "body": body})
        await self._client.publish(self.topic, json.dumps(body), qos=1)

    async def request_offer(self) -> None:
        await self._publish({"type": "broadcast", "roomId": self.room.room_id,
                             "payload": {"type": "request-offer", "id": self.cid}})

    async def send(self, to: str, payload: dict) -> None:
        await self._publish({"type": "direct", "roomId": self.room.room_id, "clientId": to, "payload": payload})

    async def messages(self) -> AsyncIterator[dict]:
        while True:
            yield await self._queue.get()

    async def settled(self) -> None:
        pass


# --- REST -----------------------------------------------------------------------------------------


class RestSignaling:
    def __init__(self, transport: CloudTransport, base_url: str):
        self.transport = transport
        self.base = base_url.rstrip("/") + "/screenshare/v1"
        self.room: Room
        self._queue: asyncio.Queue[dict] = asyncio.Queue()

    async def _call(self, method: str, path: str, body: dict | None = None) -> httpx.Response:
        for refresh in (False, True):
            token = await self.transport.user_token(refresh=refresh)
            log.debug("screen share signal out", extra={"via": "rest", "method": method, "path": path, "body": body})
            try:
                r = await self.transport.client.request(
                    method, self.base + path, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=JOIN_TIMEOUT_S)
            except httpx.TransportError as e:
                raise Unavailable(f"{self.base}: {e}") from e
            log.debug("screen share signal answer", extra={"via": "rest", "path": path, "status": r.status_code,
                                                          "body": r.text[:2000]})
            if r.status_code != 401:
                return r
        return r

    @asynccontextmanager
    async def joined(self) -> AsyncIterator[RestSignaling]:
        async with AsyncExitStack() as stack:
            # Replies come on the notifications websocket: listen before asking for anything. The cloud
            # keeps one such socket per token, so this one closes the poller's: settled() gives it back.
            self._listening = AsyncExitStack()
            stack.push_async_callback(self._listening.aclose)
            events = await self._listening.enter_async_context(self.transport.notifications())
            reader = asyncio.create_task(self._read(events))
            self._listening.callback(reader.cancel)
            r = await self._call("POST", "/rooms/join-active", {})
            body = _decode(r.text) or {}
            if r.status_code == 404 and "room" in json.dumps(body).lower():
                raise NotSharing(body.get("error", ""))
            if r.status_code != 200 or not body.get("roomId"):
                raise Unavailable(f"POST {self.base}/rooms/join-active: {r.status_code} {r.text[:200]}")
            me = body.get("clientId") or next(
                (c.get("clientId") for c in body.get("clients", []) if isinstance(c, dict) and c.get("self")), None)
            owner = next((c.get("clientId") for c in body.get("clients", [])
                          if isinstance(c, dict) and c.get("isOwner")), None)
            self.room = Room(str(body["roomId"]), ice_servers(body.get("iceServers")), me, "rest", owner)
            yield self

    async def settled(self) -> None:
        await self._listening.aclose()

    async def _read(self, events: AsyncIterator[dict]) -> None:
        async for event in events:
            if not str(event.get("event", "")).startswith("Screenshare"):
                continue
            body = _decode(event.get("data"))
            log.debug("screen share signal in", extra={
                "via": "rest", "event": event.get("event"), "body": body,
                "attributes": {k: v for k, v in event.items() if k != "data"}})
            if body is None:
                continue
            # The official cloud delivers the payload itself ({"type": "webtrc", "payload": ...}),
            # the sender at most in the attributes; self-hosted ones wrap it as "direct".
            if body.get("type") not in ("direct", "broadcast"):
                body = {"type": "direct", "payload": body}
            room = getattr(self, "room", None)
            body["clientId"] = (body.get("clientId") or event.get("sourceClientId") or event.get("clientId")
                                or (room.owner if room else None))
            self._queue.put_nowait(body)

    async def request_offer(self) -> None:
        payload: dict = {"type": "request-offer"}
        if self.room.client_id:
            payload["id"] = self.room.client_id
        r = await self._call("POST", f"/rooms/{self.room.room_id}/messages/broadcast", {"payload": payload})
        if r.status_code >= 300:
            raise ScreenShareError(f"request-offer: {r.status_code} {r.text[:200]}")

    async def send(self, to: str, payload: dict) -> None:
        r = await self._call("POST", f"/rooms/{self.room.room_id}/messages/direct",
                             {"targetClientId": to, "payload": payload})
        if r.status_code >= 300:
            raise ScreenShareError(f"direct message: {r.status_code} {r.text[:200]}")

    async def messages(self) -> AsyncIterator[dict]:
        while True:
            yield await self._queue.get()


@asynccontextmanager
async def join(transport: CloudTransport, mode: str, mqtt_broker: str, rest_url: str) -> AsyncIterator[Signaling]:
    """Join the tablet's active room by `mode` (auto, rest or mqtt). NotSharing if there is none."""
    modes = ["rest", "mqtt"] if mode == "auto" else [mode]
    if not set(modes) <= {"rest", "mqtt"}:
        raise ScreenShareError(f"unknown screen share signalling {mode!r} (auto, rest or mqtt)")
    reasons: list[str] = []
    not_sharing: NotSharing | None = None
    for m in modes:
        sig = RestSignaling(transport, rest_url) if m == "rest" else MqttSignaling(transport, mqtt_broker)
        stack = AsyncExitStack()
        try:
            joined = await stack.enter_async_context(sig.joined())
        except NotSharing as e:
            await stack.aclose()
            not_sharing = e
            reasons.append(f"{m}: no room")
            continue
        except Unavailable as e:
            await stack.aclose()
            log.info("screen share signalling unavailable", extra={"via": m, "error": str(e)})
            reasons.append(f"{m}: {e}")
            continue
        log.info("screen share room joined", extra={"via": m, "room_id": joined.room.room_id,
                                                    "ice_servers": len(joined.room.ice_servers)})
        async with stack:
            yield joined
        return
    if not_sharing is not None:
        raise not_sharing
    raise ScreenShareError("no way to reach the tablet's screen share: " + "; ".join(reasons))
