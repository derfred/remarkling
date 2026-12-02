"""The tablet's screen share stream ("RFB v2"): what xochitl sends over the WebRTC data channel.

Not VNC's RFB, despite the name. The viewer sends one message, CLIENT_HANDSHAKE, and nothing after
it (the tablet closes the channel on anything more). The tablet then pushes messages, each a type
byte and a payload. Integers are big-endian (Qt's QDataStream), pixels little-endian RGB565:

  'h' 0x68  handshake       u16 version, u16 width, u16 height
  0x00      update          u16 rects, u32 n, n bytes: one zlib stream (header, no end), inflating
                            to `rects` times: u16 x, u16 y, u16 w, u16 h, u32 len, len bytes of pixels
  'd' 0x64  cursor          u16 x, u16 y; (0, 0) means no pen near the screen
  'e' 0x65  shutdown        the tablet ended the share
  'f' 0x66  rotation        version 1: u8 (1 = upright, else 270); version 2: i32 degrees
  'g' 0x67  ping            sent while idle; a viewer that hears nothing for 20 s gives up

Data channel messages are chunks of this byte stream, cut anywhere: the decoder buffers.

The layout follows the public reverse engineering of xochitl's serverprotocol.cpp and the desktop
app's clientprotocol.cpp (github.com/coleleavitt/remarkable-rs, crates/remarkable-screenshare).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

import numpy as np

CLIENT_HANDSHAKE = b"reMarkable" + struct.pack(">h", 2)
PING_TIMEOUT_S = 20.0
MAX_PIXELS = 4096 * 4096

HANDSHAKE, UPDATE, CURSOR, SHUTDOWN, ROTATION, PING = 0x68, 0x00, 0x64, 0x65, 0x66, 0x67


class ProtocolError(Exception):
    """The stream is not what a tablet sends."""


@dataclass(frozen=True)
class Handshake:
    version: int
    width: int
    height: int


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int
    pixels: bytes  # RGB565 little-endian, w * 2 bytes a row


@dataclass(frozen=True)
class Update:
    rects: list[Rect]


@dataclass(frozen=True)
class Cursor:
    x: int
    y: int


@dataclass(frozen=True)
class Rotation:
    degrees: int  # as the tablet reports it; Framebuffer.turn is what to do about it


@dataclass(frozen=True)
class Shutdown:
    pass


@dataclass(frozen=True)
class Ping:
    pass


Message = Handshake | Update | Cursor | Rotation | Shutdown | Ping


class Decoder:
    """Bytes in, messages out. feed() takes data channel messages as they come."""

    def __init__(self):
        self._buf = bytearray()
        self.version = 1
        self.size: tuple[int, int] | None = None
        self.closed = False

    def feed(self, data: bytes) -> list[Message]:
        if self.closed:
            return []
        self._buf += data
        out: list[Message] = []
        while self._buf and not self.closed:
            msg = self._next()
            if msg is None:
                break
            out.append(msg)
        return out

    def _take(self, n: int, at: int = 1) -> bytes | None:
        """n bytes after the type byte (and `at - 1` more), or None until they have all arrived."""
        if len(self._buf) < at + n:
            return None
        return bytes(self._buf[at:at + n])

    def _consume(self, n: int) -> None:
        del self._buf[:n]

    def _next(self) -> Message | None:
        kind = self._buf[0]
        if kind == HANDSHAKE:
            if (b := self._take(6)) is None:
                return None
            version, width, height = struct.unpack(">HHH", b)
            if not width or not height or width * height > MAX_PIXELS:
                raise ProtocolError(f"bad screen size {width}x{height}")
            self._consume(7)
            self.version, self.size = max(version, 1), (width, height)
            return Handshake(self.version, width, height)
        if kind == UPDATE:
            if (head := self._take(6)) is None:
                return None
            rects, n = struct.unpack(">HI", head)
            if (body := self._take(n, 7)) is None:
                return None
            self._consume(7 + n)
            return Update(self._inflate(rects, body))
        if kind == CURSOR:
            if (b := self._take(4)) is None:
                return None
            self._consume(5)
            return Cursor(*struct.unpack(">HH", b))
        if kind == ROTATION:
            if self.version <= 1:
                if (b := self._take(1)) is None:
                    return None
                self._consume(2)
                return Rotation(0 if b[0] == 1 else 270)
            if (b := self._take(4)) is None:
                return None
            self._consume(5)
            return Rotation(struct.unpack(">i", b)[0])
        if kind == PING:
            self._consume(1)
            return Ping()
        if kind == SHUTDOWN:
            self._buf.clear()
            self.closed = True
            return Shutdown()
        raise ProtocolError(f"unknown message type 0x{kind:02x}")

    def _inflate(self, rects: int, body: bytes) -> list[Rect]:
        if self.size is None:
            raise ProtocolError("screen update before the handshake")
        width, height = self.size
        limit = 12 * rects + 2 * width * height
        # Each update is a fresh zlib stream that the tablet flushes but never finishes.
        inflate = zlib.decompressobj()
        try:
            raw = inflate.decompress(body, limit + 1)
        except zlib.error as e:
            raise ProtocolError(f"screen update does not inflate: {e}") from e
        if len(raw) > limit:
            raise ProtocolError("screen update inflates past the screen")
        out, at = [], 0
        for _ in range(rects):
            if at + 12 > len(raw):
                raise ProtocolError("screen update ends inside a rectangle header")
            x, y, w, h, n = struct.unpack_from(">HHHHI", raw, at)
            at += 12
            pixels = raw[at:at + n]
            at += n
            if len(pixels) < n:
                raise ProtocolError("screen update ends inside a rectangle")
            if w and h and x + w <= width and y + h <= height and w * h * 2 <= n:
                out.append(Rect(x, y, w, h, pixels[:w * h * 2]))
        return out


class Framebuffer:
    """The tablet's screen as the stream has drawn it so far."""

    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        self.pixels = np.full((height, width), 0xFFFF, dtype=np.uint16)  # white
        self.rotation = 0
        self.cursor: tuple[int, int] | None = None

    def apply(self, msg: Message) -> bool:
        """Draw a message; True if the picture changed."""
        if isinstance(msg, Update):
            for r in msg.rects:
                self.pixels[r.y:r.y + r.h, r.x:r.x + r.w] = np.frombuffer(r.pixels, dtype="<u2").reshape(r.h, r.w)
            return bool(msg.rects)
        if isinstance(msg, Cursor):
            self.cursor = None if (msg.x, msg.y) == (0, 0) else (msg.x, msg.y)
            return False
        if isinstance(msg, Rotation):
            changed = msg.degrees != self.rotation
            self.rotation = msg.degrees
            return changed
        return False

    @property
    def turn(self) -> int:
        """Clockwise quarter turns that show the picture upright: the tablet reports how far the
        user turned it, and the desktop app turns the picture back."""
        return ((360 - self.rotation % 360) % 360) // 90

    def _channels(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        p = self.pixels
        return ((p >> 11) & 0x1F).astype(np.uint16), ((p >> 5) & 0x3F).astype(np.uint16), (p & 0x1F).astype(np.uint16)

    def _upright(self, a: np.ndarray) -> np.ndarray:
        return np.ascontiguousarray(np.rot90(a, -self.turn)) if self.turn else a

    def grey(self) -> np.ndarray | None:
        """The picture as 8-bit grey (height, width), upright; None if it has colour in it."""
        r, g, b = self._channels()
        if not ((r == b).all() and ((g >> 1) == r).all()):
            return None
        # Green has the most bits of a grey: 6.
        return self._upright(((g << 2) | (g >> 4)).astype(np.uint8))

    def rgb(self) -> np.ndarray:
        """The picture as 8-bit RGB (height, width, 3), upright."""
        r, g, b = self._channels()
        out = np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=-1).astype(np.uint8)
        return self._upright(out)

    def png(self) -> bytes:
        """The picture as a PNG: grey when every pixel is (the reMarkable 2), else colour."""
        import pymupdf

        if (grey := self.grey()) is not None:
            pix = pymupdf.Pixmap(pymupdf.csGRAY, grey.shape[1], grey.shape[0], grey.tobytes(), 0)
        else:
            rgb = self.rgb()
            pix = pymupdf.Pixmap(pymupdf.csRGB, rgb.shape[1], rgb.shape[0], rgb.tobytes(), 0)
        return pix.tobytes("png")
