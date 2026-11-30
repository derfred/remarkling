"""The size of the pages, and where on them the content goes."""

from __future__ import annotations

from dataclasses import dataclass, field

PX_PER_MM = 96 / 25.4
PT_PER_PX = 72 / 96
MM_PER_PT = 25.4 / 72
VIEWPORT_WIDTH_PX = 680  # ~180 mm
VIEWPORT_HEIGHT_PX = 900  # what 100vh is
PAGE_WIDTH_PT = VIEWPORT_WIDTH_PX * PT_PER_PX
# PDF pages max out at 200 in (~5,080 mm); stay under it.
HEIGHT_CAP_PX = int(5000 * PX_PER_MM)
# Page margins added above and below the content of every page after a cut.
CUT_MARGIN_PX = round(12 * PX_PER_MM)
ROUNDING_PX = 3  # what the browser may add to the height of a page


@dataclass(frozen=True)
class Cut:
    at: float  # px from the top of the content
    by: str  # "page" (a page break in the content), one of CUT_RANKS, or "cap" (nothing better fit)


def content_cap(height_cap_px: float, scale: float) -> float:
    """How much content (px) a page of that height holds, less the margins of one with a cut above and below."""
    return (height_cap_px - 2 * CUT_MARGIN_PX - ROUNDING_PX) / scale


@dataclass(frozen=True)
class PagePlan:
    """Content `height` px tall, shrunk by `scale` to fit the width (see fit_scale), on pages cut at `cuts`.

    The one place that knows where something in the content (px as the browser lays it out) ends up on
    the pages (points as drawn).
    """

    height: float
    cuts: list[Cut] = field(default_factory=list)
    scale: float = 1.0

    @property
    def windows(self) -> list[tuple[float, float]]:
        """The stretch of the content on each page."""
        bounds = [0.0, *(c.at for c in self.cuts), float(self.height)]
        return list(zip(bounds, bounds[1:]))

    @property
    def print_width_px(self) -> float:
        """The width of the page to print on, which is then scaled to the tablet's."""
        return VIEWPORT_WIDTH_PX / self.scale

    def margins_pt(self, page: int) -> tuple[float, float]:
        """Above and below the content of a page: there is one on the side of every cut."""
        margin = CUT_MARGIN_PX * PT_PER_PX
        return (margin if page > 0 else 0.0, margin if page < len(self.cuts) else 0.0)

    def to_pt(self, px: float) -> float:
        """A length of content as drawn."""
        return px * self.scale * PT_PER_PX

    def cuts_mm(self) -> list[float]:
        """How far down the content as drawn each cut is."""
        return [self.to_pt(c.at) * MM_PER_PT for c in self.cuts]

    def place(self, rect: list[float]) -> list[tuple[int, list[float]]]:
        """Where a rect of the content is drawn: (page from 0, rect in points), on both pages when a cut divides it."""
        x0, y0, x1, y1 = rect
        out = []
        for page, (start, end) in enumerate(self.windows):
            top, bottom = max(y0, start), min(y1, end)
            if top < bottom:
                above = self.margins_pt(page)[0]
                out.append((page, [self.to_pt(x0), self.to_pt(top - start) + above,
                                   self.to_pt(x1), self.to_pt(bottom - start) + above]))
        return out
