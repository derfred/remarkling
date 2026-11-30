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
    """What the browser measured of the content (js/marks.js, js/extent.js), in px from its top left."""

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
            raise ValueError(f"what the browser measured and Marks differ: {sorted(names ^ set(measured))}")
        return cls(**measured)


class Obstacles:
    """What cuts should not go through: lines of text, and boxes to keep whole."""

    EPS = 1.0
    LEADING = 12  # px: gaps between lines up to this are cut halfway

    def __init__(self, lines: list[list[float]], boxes: list[list[float]], cap: float):
        self.cap = cap
        self.boxes = [(a, b) for a, b in boxes if b - a < cap]  # a taller one has to be cut
        self.lines: list[tuple[float, float]] = []  # in order, those that overlap made one
        for a, b in sorted(map(tuple, lines)):
            if self.lines and a < self.lines[-1][1]:
                self.lines[-1] = (self.lines[-1][0], max(self.lines[-1][1], b))
            else:
                self.lines.append((a, b))
        self.tops = [a for a, _ in self.lines]

    def _line_from_above(self, y: float) -> tuple[float, float] | None:
        """The last line that begins above y."""
        i = bisect_left(self.tops, y) - 1
        return self.lines[i] if i >= 0 else None

    def _boxes_at(self, y: float) -> list[tuple[float, float]]:
        return [(a, b) for a, b in self.boxes if a + self.EPS < y < b - self.EPS]

    def blocks(self, y: float) -> bool:
        line = self._line_from_above(y)
        # Lines that overlap all down the page say nothing about where to cut it.
        in_line = line and line[0] + self.EPS < y < line[1] - self.EPS and line[1] - line[0] < self.cap / 2
        return bool(in_line or self._boxes_at(y))

    def clear_above(self, y: float, start: float) -> float:
        """The lowest place to cut, down to y: clear of lines and boxes; if there is none below `start`, of
        lines; or else y."""
        for keep_boxes in (True, False):
            found = self._climb(y, start, keep_boxes)
            if found is not None:
                return found
        return y

    def _climb(self, limit: float, start: float, keep_boxes: bool) -> float | None:
        y = limit
        while y > start + self.EPS:
            over = [a for a, _ in self._boxes_at(y)] if keep_boxes else []
            line = self._line_from_above(y)
            if line and y < line[1]:
                over.append(line[0])
            if not over:
                return self._into_leading(y, line, start) if y < limit else y
            y = min(over)
        return None

    def _into_leading(self, y: float, above: tuple[float, float] | None, start: float) -> float:
        """Halfway from the top of a line up to the one above, where one ends and the next begins; on a whole
        px, which is where the browser draws letters."""
        if not above or above[1] <= start or y - above[1] >= self.LEADING:
            return y
        return min(y, float(ceil((y + above[1]) / 2)))


def plan_cuts(marks: Marks, cap: float) -> list[Cut]:
    """Where to cut the content into pages: at every page break, and wherever a page would be taller than `cap`.

    A page that is too tall is cut at the best mark in its second half (prefer, then h2, then h3, then a gap
    between blocks), the lowest one of that kind; failing that, at the best mark anywhere on the page. A cut
    never falls inside an `avoid` box (an image, a figure, a break-inside: avoid block) unless the box itself is
    taller than a page. With no mark at all the page is cut at the cap, moved up to the top of an avoid box it
    would cut through, and in any case to between two lines of text.
    """
    eps = Obstacles.EPS
    obstacles = Obstacles(marks.lines, marks.avoid, cap)

    def best_mark(top: float, limit: float) -> Cut | None:
        for kind in CUT_RANKS:
            found = [y for y in getattr(marks, kind) if top + eps < y < limit and not obstacles.blocks(y)]
            if found:
                return Cut(max(found), kind)
        return None

    hard = sorted({y for y in marks.hard if eps < y < marks.height - eps})
    cuts: list[Cut] = []
    start = 0.0
    for end in [*hard, marks.height]:
        while end - start > cap:
            limit = start + cap
            pick = (best_mark(start + cap / 2, limit) or best_mark(start, limit)
                    or Cut(obstacles.clear_above(limit, start), "cap"))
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
