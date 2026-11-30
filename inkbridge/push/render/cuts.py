"""Where to cut the content into pages."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field, fields
from math import ceil

from .geometry import HEIGHT_CAP_PX, VIEWPORT_WIDTH_PX, Cut, PagePlan, content_cap

# Kinds of cut, best first, when content must be cut to fit under the cap.
CUT_RANKS = ("prefer", "h2", "h3", "gap")


@dataclass
class Marks:
    """What the browser measured of the content (js/marks.js), in px from its top left."""

    height: float
    width: float = VIEWPORT_WIDTH_PX
    # Where to cut: must, then by how good a place it is (see CUT_RANKS).
    hard: list[float] = field(default_factory=list)
    prefer: list[float] = field(default_factory=list)
    h2: list[float] = field(default_factory=list)
    h3: list[float] = field(default_factory=list)
    gap: list[float] = field(default_factory=list)
    # Where not to: [top, bottom] of boxes to keep whole, and of lines of text.
    avoid: list[list[float]] = field(default_factory=list)
    lines: list[list[float]] = field(default_factory=list)
    areas: list[dict] = field(default_factory=list)  # answer areas: {name, rect}

    @classmethod
    def from_page(cls, measured: dict) -> Marks:
        names = {f.name for f in fields(cls)}
        if names != set(measured):
            raise ValueError(f"js/marks.js and Marks differ: {sorted(names ^ set(measured))}")
        return cls(**measured)


def _merged(intervals: list[list[float]]) -> list[tuple[float, float]]:
    """The intervals, in order, with those that overlap made one."""
    out: list[tuple[float, float]] = []
    for a, b in sorted(map(tuple, intervals)):
        if out and a < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def plan_cuts(marks: Marks, cap: float) -> list[Cut]:
    """Where to cut the content into pages: at every page break, and wherever a page would be taller than `cap`.

    A page that is too tall is cut at the best mark in its second half (prefer, then h2, then h3, then a gap
    between blocks), the lowest one of that kind; failing that, at the best mark anywhere on the page. A cut
    never falls inside an `avoid` box (an image, a figure, a break-inside: avoid block) unless the box itself is
    taller than a page. With no mark at all the page is cut at the cap, moved up to the top of an avoid box it
    would cut through, and in any case to between two lines of text.
    """
    eps = 1.0
    avoid = [(a, b) for a, b in marks.avoid if b - a < cap]
    lines = _merged(marks.lines)
    tops = [a for a, _ in lines]

    def line_at(o: float) -> tuple[float, float] | None:
        i = bisect_left(tops, o) - 1
        return lines[i] if i >= 0 and o < lines[i][1] else None

    def inside(o: float) -> bool:
        line = line_at(o)
        if line and line[0] + eps < o < line[1] - eps and line[1] - line[0] < cap / 2:
            return True
        return any(a + eps < o < b - eps for a, b in avoid)

    def clear(limit: float, start: float, boxes: list[tuple[float, float]]) -> float | None:
        """The lowest place down to `limit` that is in no line and none of the boxes, if there is one after `start`."""
        o = limit
        while o > start + eps:
            over = [a for a, b in boxes if a + eps < o < b - eps]
            if line := line_at(o):
                over.append(line[0])
            if not over:
                # Halfway up to the line above, where one ends and the next begins.
                i = bisect_left(tops, o) - 1
                above = lines[i][1] if i >= 0 else start
                if o < limit and above > start and o - above < 12:
                    # On a whole px, which is where the browser draws letters.
                    o = min(o, float(ceil((o + above) / 2)))
                return o
            o = min(over)
        return None

    def forced(limit: float, start: float) -> float:
        for boxes in (avoid, []):
            o = clear(limit, start, boxes)
            if o is not None and o > start + eps:
                return o
        return limit

    def fits(o: float, start: float, end: float) -> bool:
        return start + eps < o < end - eps and not inside(o)

    hard = sorted({o for o in marks.hard if eps < o < marks.height - eps})
    cuts: list[Cut] = []
    start = 0.0
    for end in [*hard, marks.height]:
        while end - start > cap:
            limit = start + cap
            pick = None
            for lo in (start + cap / 2, start):
                for kind in CUT_RANKS:
                    found = [o for o in getattr(marks, kind) if fits(o, max(lo, start), limit + eps)]
                    if found:
                        pick = Cut(max(found), kind)
                        break
                if pick:
                    break
            if pick is None:
                pick = Cut(forced(limit, start), "cap")
            cuts.append(pick)
            start = pick.at
        if end < marks.height:
            cuts.append(Cut(end, "page"))
            start = end
    return cuts


def plan_pages(marks: Marks, height_cap_px: float = HEIGHT_CAP_PX) -> PagePlan:
    """The pages for content, none taller than `height_cap_px` (see plan_cuts)."""
    scale = fit_scale(marks.width)
    return PagePlan(marks.height, plan_cuts(marks, content_cap(height_cap_px, scale)), scale)


def fit_scale(content_width: float, page_width: float = VIEWPORT_WIDTH_PX) -> float:
    """How much to shrink content `content_width` px wide to fit the page: 1 when it fits.

    Printed on a page narrower than itself, Chromium shrinks the content but leaves the page as tall as
    we asked, so the bottom of the page comes out blank and every cut lands in the wrong place. So content
    that is still too wide after print.css let it wrap is printed on a page as wide as it is, and
    stack_windows shrinks that page to the tablet's width.
    """
    return 1.0 if content_width <= page_width + 1 else page_width / content_width
