"""Parse one .rm (v6) page with rmscene into what the renderer draws: strokes, highlights, text.

Coordinates stay in .rm units, x = 0 at the horizontal centre of the page. Groups offset their
children by `anchor_origin_x`; a group anchored to a character of the page's typed text also
moves down with that character's line, which only the text layout knows, so strokes keep their
anchor and `pagetext` resolves it. Hidden layers are dropped. Eraser strokes are dropped too: on
v6 pages the tablet has already removed what they erased from the strokes underneath.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field, replace
from typing import Any

from rmscene import read_tree
from rmscene import scene_items as si
from rmscene.tagged_block_common import CrdtId

# Screen size in .rm units on a reMarkable 2 (RM_PAGE_WIDTH_UNITS overrides the width of blank pages; 3:4).
RM_WIDTH = 1404
RM_HEIGHT = 1872

COLORS: dict[int, tuple[float, float, float]] = {
    si.PenColor.BLACK: (0, 0, 0),
    si.PenColor.GRAY: (0.5, 0.5, 0.5),
    si.PenColor.WHITE: (1, 1, 1),
    si.PenColor.YELLOW: (1.0, 0.86, 0.1),
    si.PenColor.GREEN: (0.3, 0.75, 0.3),
    si.PenColor.PINK: (1.0, 0.45, 0.7),
    si.PenColor.BLUE: (0.15, 0.35, 0.9),
    si.PenColor.RED: (0.85, 0.1, 0.1),
    si.PenColor.GRAY_OVERLAP: (0.6, 0.6, 0.6),
    si.PenColor.HIGHLIGHT: (1.0, 0.86, 0.1),
    si.PenColor.GREEN_2: (0.55, 0.85, 0.3),
    si.PenColor.CYAN: (0.2, 0.8, 0.9),
    si.PenColor.MAGENTA: (0.85, 0.2, 0.75),
    si.PenColor.YELLOW_2: (1.0, 0.9, 0.3),
}

COLOR_NAMES: dict[int, str] = {
    si.PenColor.BLACK: "black", si.PenColor.GRAY: "gray", si.PenColor.WHITE: "white",
    si.PenColor.YELLOW: "yellow", si.PenColor.GREEN: "green", si.PenColor.PINK: "pink",
    si.PenColor.BLUE: "blue", si.PenColor.RED: "red", si.PenColor.GRAY_OVERLAP: "gray",
    si.PenColor.HIGHLIGHT: "yellow", si.PenColor.GREEN_2: "green", si.PenColor.CYAN: "cyan",
    si.PenColor.MAGENTA: "magenta", si.PenColor.YELLOW_2: "yellow",
}

ERASERS = {si.Pen.ERASER, si.Pen.ERASER_AREA}
# Anchor IDs the tablet uses for "top of page" and "bottom of page"; they move nothing.
SPECIAL_ANCHORS = {CrdtId(0, 0xFFFFFFFFFFFE), CrdtId(0, 0xFFFFFFFFFFFF)}


@dataclass
class Sample:
    """One point of a stroke as the pen recorded it (rmscene's units: width and speed x 4)."""

    x: float
    y: float
    speed: float
    direction: float
    width: float
    pressure: float


@dataclass
class Stroke:
    samples: list[Sample]
    tool: int
    thickness: float  # the pen's thickness setting (thickness_scale)
    color: tuple[float, float, float]
    color_name: str
    highlighter: bool
    anchor: CrdtId | None = None  # text character the stroke's group hangs from
    id: str = ""  # "<author>:<counter>", stable across syncs

    @property
    def points(self) -> list[tuple[float, float]]:
        return [(s.x, s.y) for s in self.samples]

    @property
    def width(self) -> float:
        """Average width in .rm units."""
        return sum(s.width for s in self.samples) / len(self.samples) / 4

    def moved(self, dy: float) -> "Stroke":
        return replace(self, samples=[replace(s, y=s.y + dy) for s in self.samples], anchor=None)


@dataclass
class Highlight:
    text: str
    color: str
    rgb: tuple[float, float, float]
    rects: list[tuple[float, float, float, float]]  # .rm units: x, y, w, h
    id: str = ""


@dataclass
class PageInk:
    pdf_page: int
    strokes: list[Stroke] = field(default_factory=list)
    highlights: list[Highlight] = field(default_factory=list)
    text: si.Text | None = None  # the page's typed text, if any

    @property
    def has_marks(self) -> bool:
        return bool(self.strokes or self.highlights)


def _rgb(rgba: tuple[int, int, int, int] | None, fallback: int) -> tuple[float, float, float]:
    if rgba:
        r, g, b, _ = rgba
        return (r / 255, g / 255, b / 255)
    return COLORS.get(fallback, (0, 0, 0))


def _visible(group: si.Group) -> bool:
    return group.visible is None or group.visible.value is not False


def _id(item_id: CrdtId | None) -> str:
    return f"{item_id.part1}:{item_id.part2}" if item_id is not None else ""


def _walk(item, dx: float = 0.0, anchor: CrdtId | None = None, item_id: CrdtId | None = None):
    """Yield (leaf item, its ID, x offset, anchor) for visible items, honouring group anchors."""
    if isinstance(item, si.Group):
        if not _visible(item):
            return
        ox = dx + (item.anchor_origin_x.value if item.anchor_origin_x is not None else 0.0)
        if item.anchor_id is not None and item.anchor_id.value not in SPECIAL_ANCHORS:
            anchor = item.anchor_id.value
        for child_id, child in item.children.items():
            yield from _walk(child, ox, anchor, child_id)
    else:
        yield item, _id(item_id), dx, anchor


def parse_page(rm_bytes: bytes, pdf_page: int = 0) -> PageInk:
    ink = PageInk(pdf_page)
    tree = read_tree(io.BytesIO(rm_bytes))
    text = tree.root_text
    if text is not None and any(isinstance(v, str) and v.strip() for v in text.items.values()):
        ink.text = text
    for item, item_id, dx, anchor in _walk(tree.root):
        if isinstance(item, si.Line):
            if item.tool in ERASERS or not item.points:
                continue
            ink.strokes.append(Stroke(
                samples=[Sample(p.x + dx, p.y, p.speed, p.direction, p.width, p.pressure) for p in item.points],
                tool=int(item.tool),
                thickness=item.thickness_scale or 1.0,
                color=_rgb(item.color_rgba, item.color),
                color_name=COLOR_NAMES.get(item.color, "black"),
                highlighter=si.Pen.is_highlighter(item.tool),
                anchor=anchor if ink.text is not None else None,
                id=item_id,
            ))
        elif isinstance(item, si.GlyphRange):
            ink.highlights.append(Highlight(
                text=item.text or "",
                color=COLOR_NAMES.get(item.color, "yellow"),
                rgb=_rgb(getattr(item, "color_rgba", None), item.color if item.color != si.PenColor.HIGHLIGHT
                         else si.PenColor.YELLOW),
                rects=[(r.x + dx, r.y, r.w, r.h) for r in item.rectangles],
                id=item_id,
            ))
    return ink


# A stroke's points as stored: the tablet's own (v2) layout, so nothing is lost: x, y (float32),
# speed, width (uint16, x 4 as in rmscene), direction, pressure (uint8), little-endian. Pages from
# old firmware (v1 points) are rounded to it. A highlight's rectangles use the same idea: 4 floats.
POINT = struct.Struct("<2f2H2B")
RECT = struct.Struct("<4f")


@dataclass
class InkRecord:
    """A pen item as it is kept in the store: everything the page says about it, untransformed but
    for its group's x offset (as in `parse_page`)."""

    id: str  # "<author>:<counter>"
    author: int
    counter: int  # the tablet counts items up as they are made: the order of writing
    kind: str  # "stroke" | "highlight"
    tool: int  # rmscene Pen; 0 for a highlight
    color: int  # rmscene PenColor
    rgba: int | None  # 0xRRGGBBAA, for colours the palette lacks
    thickness: float
    anchor: str | None  # ID of the text character its group hangs from
    hidden: bool  # on a hidden layer
    bbox: tuple[float, float, float, float]  # x0, y0, x1, y1, .rm units
    payload: bytes  # a POINT per sample for a stroke, a RECT per rectangle for a highlight
    text: str | None = None  # the highlighted text

    @property
    def n_points(self) -> int:
        """POINT records for a stroke, RECT records for a highlight."""
        return len(self.payload) // (POINT.size if self.kind == "stroke" else RECT.size)

    @property
    def order(self) -> tuple[int, int]:
        return (self.counter, self.author)


def pack_points(points: list[tuple[float, float, float, float, float, float]]) -> bytes:
    """(x, y, speed, direction, width, pressure) per point, as in rmscene's Point, to POINT records."""
    def u(v: float, top: int) -> int:
        return min(max(int(round(v)), 0), top)

    return b"".join(POINT.pack(x, y, u(sp, 0xFFFF), u(w, 0xFFFF), u(d, 0xFF), u(pr, 0xFF))
                    for x, y, sp, d, w, pr in points)


def unpack_points(data: bytes) -> list[tuple[float, float, float, float, float, float]]:
    """POINT records back to (x, y, speed, direction, width, pressure)."""
    return [(x, y, sp, d, w, pr) for x, y, sp, w, d, pr in POINT.iter_unpack(data)]


def pack_rects(rects: list[tuple[float, float, float, float]]) -> bytes:
    """(x, y, w, h) per rectangle to RECT records."""
    return b"".join(RECT.pack(*r) for r in rects)


def unpack_rects(data: bytes) -> list[tuple[float, float, float, float]]:
    return list(RECT.iter_unpack(data))


def _rgba(item) -> int | None:
    if item.color_rgba:
        r, g, b, a = item.color_rgba
        return (r << 24) | (g << 16) | (b << 8) | a
    return None


def ink_records(rm_bytes: bytes) -> list[InkRecord]:
    """Every pen item of a page — strokes and text highlights, hidden layers included, eraser
    strokes not — as store records, in the order they were written.

    A .rm file carries the order of the items but not their time; the caller adds when each was
    first seen. Coordinates are in .rm units, group x offsets applied.
    """
    out: list[InkRecord] = []

    def walk(group: si.Group, dx: float, anchor: CrdtId | None, hidden: bool) -> None:
        dx += group.anchor_origin_x.value if group.anchor_origin_x is not None else 0.0
        if group.anchor_id is not None and group.anchor_id.value not in SPECIAL_ANCHORS:
            anchor = group.anchor_id.value
        hidden = hidden or not _visible(group)
        for item_id, item in group.children.items():
            if isinstance(item, si.Group):
                walk(item, dx, anchor, hidden)
            elif isinstance(item, si.Line) and item.tool not in ERASERS and item.points:
                pts = [(p.x + dx, p.y, p.speed, p.direction, p.width, p.pressure) for p in item.points]
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                out.append(InkRecord(
                    id=_id(item_id), author=item_id.part1, counter=item_id.part2, kind="stroke",
                    tool=int(item.tool), color=int(item.color), rgba=_rgba(item),
                    thickness=item.thickness_scale or 1.0,
                    anchor=_id(anchor) if anchor is not None else None, hidden=hidden,
                    bbox=(min(xs), min(ys), max(xs), max(ys)), payload=pack_points(pts)))
            elif isinstance(item, si.GlyphRange):
                rects = [(r.x + dx, r.y, r.w, r.h) for r in item.rectangles]
                xs = [r[0] for r in rects] + [r[0] + r[2] for r in rects]
                ys = [r[1] for r in rects] + [r[1] + r[3] for r in rects]
                color = item.color if item.color != si.PenColor.HIGHLIGHT else si.PenColor.YELLOW
                out.append(InkRecord(
                    id=_id(item_id), author=item_id.part1, counter=item_id.part2, kind="highlight",
                    tool=0, color=int(color), rgba=_rgba(item), thickness=1.0,
                    anchor=_id(anchor) if anchor is not None else None, hidden=hidden,
                    bbox=(min(xs), min(ys), max(xs), max(ys)), payload=pack_rects(rects),
                    text=item.text or ""))

    walk(read_tree(io.BytesIO(rm_bytes)).root, 0.0, None, False)
    out.sort(key=lambda r: r.order)
    return out


def item_ids(rm_bytes: bytes) -> dict[str, list[str]]:
    """The IDs of a page's pen strokes ("strokes", eraser strokes excluded) and text highlights
    ("highlights"), hidden layers included.

    IDs are stable across syncs, so comparing two versions of a page tells added items from removed
    (erased, undone) ones.
    """
    strokes: list[str] = []
    highlights: list[str] = []

    def walk(group: si.Group) -> None:
        for item_id, item in group.children.items():
            if isinstance(item, si.Group):
                walk(item)
            elif isinstance(item, si.Line) and item.tool not in ERASERS:
                strokes.append(_id(item_id))
            elif isinstance(item, si.GlyphRange):
                highlights.append(_id(item_id))

    walk(read_tree(io.BytesIO(rm_bytes)).root)
    return {"strokes": strokes, "highlights": highlights}
