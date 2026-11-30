"""HTML / Markdown / URL -> a PDF of tall pages, each exactly as tall as its content, stamped with a doc ID.

Content up to HEIGHT_CAP_PX is one page. Longer content, and content with page breaks in it, becomes
several tall pages of one PDF (one document on the tablet). Where to cut is planned by plan_pages from
the break marks the page carries (BREAKS_JS): CSS page breaks, data-break="prefer", headings, and
boxes that must not be cut.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from bisect import bisect_left
from dataclasses import dataclass, field, fields
from datetime import date
from math import ceil

import pikepdf
import pymupdf
from markdown_it import MarkdownIt

log = logging.getLogger(__name__)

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
ID_KEY = "/InkBridgeId"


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


@dataclass
class Marks:
    """What the browser measured of the content (BREAKS_JS), in px from its top left."""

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
            raise ValueError(f"BREAKS_JS and Marks differ: {sorted(names ^ set(measured))}")
        return cls(**measured)


@dataclass
class Rendered:
    pdf: bytes
    plan: PagePlan
    areas: list[dict]  # answer areas: {name, page (from 0), rect in points}


PRINT_CSS = """
@page { margin: 0 !important; size: auto !important; }
* { page: auto !important; }  /* a named page is a page break, and another size */
/* The page is as tall as the content, so nothing may be as tall as the page. Not height: auto: without a
   doctype that makes the body fill the window. */
html, body {
  height: fit-content !important; min-height: 0 !important; max-height: none !important;
  overflow: visible !important; zoom: 1 !important;
}
html {
  max-width: none !important; width: auto !important;
  background: #fff !important;
}
body {
  /* 14 mm left, 24 mm right for writing room, 40 mm bottom for a summary */
  padding: 12mm 24mm 40mm 14mm !important;
  box-sizing: border-box;
  max-width: none !important;
  width: 680px !important;
  background: #fff !important;
  color: #000;
  will-change: transform !important;  /* absolute and fixed elements are placed in the body, and cut with it */
}
img, svg, video, canvas { max-width: 100%; height: auto; }
pre { white-space: pre-wrap; word-break: break-word; }
/* Content wider than the page makes Chromium shrink the whole page to fit when printing, leaving the
   bottom of a page measured at full size blank. Let long words, identifiers and URLs wrap instead. */
body { overflow-wrap: break-word; }
code, a { overflow-wrap: anywhere; }
.inkbridge-footer {
  margin-top: 10mm; padding-top: 2mm; border-top: 0.3mm solid #bbb;
  font: 8pt/1.3 system-ui, sans-serif; color: #888;
}
"""

MARKDOWN_CSS = """
body { font: 11pt/1.5 Georgia, 'Times New Roman', serif; }
h1, h2, h3, h4 { font-family: system-ui, sans-serif; line-height: 1.25; margin: 1.2em 0 0.4em; }
h1 { font-size: 20pt; } h2 { font-size: 15pt; } h3 { font-size: 12.5pt; }
code, pre { font: 9.5pt/1.4 'DejaVu Sans Mono', monospace; background: #f3f3f3; }
code { padding: 0 0.2em; } pre { padding: 0.6em 0.8em; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; width: 100%; font-size: 10pt; }
th, td { border: 0.3mm solid #999; padding: 0.3em 0.5em; text-align: left; vertical-align: top; }
blockquote { margin: 0; padding-left: 1em; border-left: 1mm solid #ccc; color: #444; }
"""

# What must hold of html and body whatever the document's own CSS says: inline, nothing overrides it. With
# anything above the body, it would not fit its page, and would be moved to the next one whole.
RESET_JS = """
() => {
  const set = (el, props) => { for (const [k, v] of Object.entries(props)) el.style.setProperty(k, v, 'important'); };
  set(document.documentElement, {margin: '0', padding: '0', border: '0', position: 'static', transform: 'none', display: 'block'});
  set(document.body, {margin: '0', position: 'relative', inset: 'auto', float: 'none', transform: 'none', zoom: '1',
                      'clip-path': 'none', 'break-before': 'auto', 'break-after': 'auto'});
}
"""

# Open <details>, reveal hidden tab panels and similar collapsed content before measuring.
EXPAND_JS = """
() => {
  document.querySelectorAll('details').forEach(d => d.open = true);
  document.querySelectorAll('[role=tabpanel], .tab-pane, .tab-content > *').forEach(el => {
    el.hidden = false;
    el.removeAttribute('aria-hidden');
    const s = getComputedStyle(el);
    if (s.display === 'none') el.style.setProperty('display', 'block', 'important');
  });
  document.querySelectorAll('[aria-expanded=false]').forEach(el => el.setAttribute('aria-expanded', 'true'));
}
"""

# Scrolling boxes show all they hold: there is no scrolling on paper. One that scrolls sideways has its
# content shrunk to fit, rather than the whole page (see fit_scale).
UNSCROLL_JS = """
() => {
  const set = (el, k, v) => el.style.setProperty(k, v, 'important');
  const open = el => {
    set(el, 'overflow', 'visible'); set(el, 'height', 'auto'); set(el, 'max-height', 'none');
  };
  for (const el of document.body.querySelectorAll('*')) {
    if (el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') continue;
    const s = getComputedStyle(el), scrolls = v => v === 'auto' || v === 'scroll';
    const down = scrolls(s.overflowY) && el.scrollHeight > el.clientHeight + 1;
    const across = scrolls(s.overflowX) && el.scrollWidth > el.clientWidth + 1;
    if (!down && !across) continue;
    if (across) {
      let zoom = 1;
      for (let i = 0; i < 4 && el.scrollWidth > el.clientWidth + 1; i++) {
        zoom *= el.clientWidth / el.scrollWidth;
        set(el, 'zoom', zoom);
      }
    }
    open(el);
    // What is around it must not clip it either, nor stay as short as it was.
    for (let up = el.parentElement; down && up && up !== document.body; up = up.parentElement)
      if (getComputedStyle(up).overflowY !== 'visible') open(up);
  }
}
"""

# Whether the document is dark, before PRINT_CSS makes its background white.
IS_DARK_JS = """
() => [document.body, document.documentElement].some(el => {
  const [r, g, b, a = 1] = (getComputedStyle(el).backgroundColor.match(/[\\d.]+/g) || []).map(Number);
  return a > 0.5 && 0.2126 * r + 0.7152 * g + 0.0722 * b < 90;
})
"""

# A dark document's text, now on white (or, inheriting black, still in a dark box), in black or white:
# whichever can be read there. Text over a background image is left alone.
RECOLOR_JS = """
() => {
  const rgba = c => { const [r, g, b, a = 1] = (c.match(/[\\d.]+/g) || [0, 0, 0, 0]).map(Number); return [r, g, b, a]; };
  const lum = c => c.slice(0, 3).map(v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const over = (c, under) => [0, 1, 2].map(i => c[i] * c[3] + under[i] * (1 - c[3]));
  const contrast = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + 0.05) / (y + 0.05); };
  const background = el => {
    const layers = [];
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.backgroundImage !== 'none') return null;
      const c = rgba(s.backgroundColor);
      if (c[3] > 0) layers.push(c);
      if (c[3] === 1) break;
    }
    return layers.reduceRight((under, c) => over(c, under), [255, 255, 255]);
  };
  const change = [];
  for (const el of [document.body, ...document.body.querySelectorAll('*')]) {
    if (!Array.from(el.childNodes).some(n => n.nodeType === 3 && n.data.trim())) continue;
    const bg = background(el);
    if (bg && contrast(over(rgba(getComputedStyle(el).color), bg), bg) < 4.5)
      change.push([el, lum(bg) > 0.18 ? '#000' : '#fff']);
  }
  for (const [el, color] of change) {
    el.style.setProperty('transition', 'none', 'important');
    el.style.setProperty('color', color, 'important');
  }
}
"""

# The media queries in attributes, and the viewport units in style attributes (see freeze_css).
FREEZE_ATTRIBUTES_JS = """
([pattern, units]) => {
  for (const el of document.querySelectorAll('style[media], link[media]'))
    if (el.media) el.media = matchMedia(el.media).matches ? 'all' : 'not all';
  const unit = new RegExp(pattern, 'gi');
  for (const el of document.querySelectorAll('[style]')) {
    const style = el.getAttribute('style');
    const fixed = style.replace(unit, (_, n, u) => `${Number(n) * units[u.toLowerCase()]}px`);
    if (fixed !== style) el.setAttribute('style', fixed);
  }
}
"""

# Where the content may or must be cut, in CSS px from the top of the document (see plan_pages).
BREAKS_JS = """
() => {
  const y = el => el.getBoundingClientRect().top + window.scrollY;
  const bottom = el => el.getBoundingClientRect().bottom + window.scrollY;
  const PAGE = new Set(['page', 'always', 'left', 'right', 'recto', 'verso']);
  const hard = [], prefer = [], avoid = [], gap = [];
  for (const el of document.body.querySelectorAll('*')) {
    const s = getComputedStyle(el);
    if (s.display === 'none' || el.getClientRects().length === 0) continue;
    if (PAGE.has(s.breakBefore) || el.dataset.break === 'page') hard.push(y(el));
    if (PAGE.has(s.breakAfter)) hard.push(bottom(el));
    if (el.dataset.break === 'prefer') prefer.push(y(el));
    if (s.breakInside === 'avoid' || s.breakInside === 'avoid-page'
        || ['IMG', 'SVG', 'CANVAS', 'VIDEO', 'FIGURE', 'TR', 'PRE'].includes(el.tagName.toUpperCase()))
      avoid.push([y(el), bottom(el)]);
  }
  // Lines of text (and form fields), less what a font leaves free above and below its letters.
  const lines = [], range = document.createRange();
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    if (!texts.currentNode.data.trim()) continue;
    range.selectNodeContents(texts.currentNode);
    for (const r of range.getClientRects())
      if (r.width && r.height) lines.push([r.top + window.scrollY + r.height * 0.14, r.bottom + window.scrollY - r.height * 0.02]);
  }
  for (const el of document.body.querySelectorAll('input, button, select'))
    if (el.getClientRects().length) lines.push([y(el), bottom(el)]);
  // Gaps between blocks: the children of the body, or of the wrapper the content sits in.
  let box = document.body;
  while (box.children.length === 1 && box.firstElementChild.children.length) box = box.firstElementChild;
  const kids = Array.from(box.children).filter(el => el.getClientRects().length);
  kids.slice(1).forEach(el => gap.push(y(el)));
  const tops = sel => Array.from(document.querySelectorAll(sel)).map(y);
  // Answer areas: boxes the content names, so ink in them can be told by name (see place_areas).
  const areas = Array.from(document.querySelectorAll('[data-answer]'))
    .filter(el => el.getClientRects().length)
    .map(el => { const r = el.getBoundingClientRect();
                 return {name: el.dataset.answer, rect: [r.left + window.scrollX, y(el), r.right + window.scrollX, bottom(el)]}; });
  // How far the content reaches: not scrollHeight, which is never less than the viewport's height.
  let reach = bottom(document.body);
  for (const el of document.body.querySelectorAll('*')) if (el.getClientRects().length) reach = Math.max(reach, bottom(el));
  const height = Math.ceil(reach);
  return {height, width: document.documentElement.scrollWidth, hard, prefer, avoid, gap, lines,
          h2: tops('h2'), h3: tops('h3'), areas};
}
"""

# Kinds of cut, best first, when content must be cut to fit under the cap.
CUT_RANKS = ("prefer", "h2", "h3", "gap")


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


def place_areas(areas: list[dict], plan: PagePlan) -> list[dict]:
    """Answer areas of the content (name, rect in px) on its pages: {name, page (from 0), rect in points}.
    One that a cut divides is on both pages."""
    return [{"name": a["name"], "page": page, "rect": [round(v, 2) for v in rect]}
            for page in range(len(plan.windows)) for a in areas if a["name"]
            for on, rect in plan.place(a["rect"]) if on == page]


def fit_scale(content_width: float, page_width: float = VIEWPORT_WIDTH_PX) -> float:
    """How much to shrink content `content_width` px wide to fit the page: 1 when it fits.

    Printed on a page narrower than itself, Chromium shrinks the content but leaves the page as tall as
    we asked, so the bottom of the page comes out blank and every cut lands in the wrong place. So content that is still too wide after PRINT_CSS let it wrap is printed on a page as
    wide as it is, and stack_windows shrinks that page to the tablet's width.
    """
    return 1.0 if content_width <= page_width + 1 else page_width / content_width


# Viewport units in px. The viewport is the page when printing, whose size follows from the content: what
# is as tall as the page would make the page taller.
VIEWPORT_UNITS_PX = {
    prefix + unit: size / 100
    for prefix in ("", "s", "l", "d")
    for unit, size in {"vw": VIEWPORT_WIDTH_PX, "vi": VIEWPORT_WIDTH_PX, "vh": VIEWPORT_HEIGHT_PX, "vb": VIEWPORT_HEIGHT_PX,
                       "vmin": min(VIEWPORT_WIDTH_PX, VIEWPORT_HEIGHT_PX),
                       "vmax": max(VIEWPORT_WIDTH_PX, VIEWPORT_HEIGHT_PX)}.items()
}
# In a value, not in a selector: .h-50vh, .h-\\[50vh\\], .h-\\[calc\\(50vh\\)\\]
_VIEWPORT_UNIT = r"(?<![\w.\\\[#])(?<!\w-)(?<!\\\()(\d*\.?\d+)([sld]?v(?:min|max|[whib]))\b"
_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_MEDIA = re.compile(r"@media\b([^{;]*)(?=\{)", re.I)
_PAGE = re.compile(r"@page\b[^{;]*\{", re.I)


def media_queries(css: str) -> list[str]:
    return [q.strip() for q in _MEDIA.findall(_COMMENT.sub("", css))]


def freeze_css(css: str, matches: dict[str, bool]) -> str:
    """A stylesheet that lays out the same whatever the size of the page: its viewport units in px, its
    media queries decided (`matches`: query -> whether it holds), its @page rules gone."""
    css = _COMMENT.sub("", css)
    css = _MEDIA.sub(lambda m: "@media all " if matches.get(m[1].strip(), True) else "@media not all ", css)
    css = re.sub(_VIEWPORT_UNIT, lambda m: f"{float(m[1]) * VIEWPORT_UNITS_PX[m[2].lower()]:g}px", css, flags=re.I)
    out, at = [], 0
    while m := _PAGE.search(css, at):
        out.append(css[at:m.start()])
        depth, at = 1, m.end()  # margin boxes nest in it
        while depth and at < len(css):
            depth += {"{": 1, "}": -1}.get(css[at], 0)
            at += 1
    return "".join(out) + css[at:]


async def freeze_layout(page) -> None:
    """Make the document lay out when printed as it does now, when it is measured (see freeze_css)."""
    from playwright.async_api import Error as PlaywrightError

    cdp = await page.context.new_cdp_session(page)  # unlike the page itself, sees stylesheets of other origins
    sheets: list[str] = []
    cdp.on("CSS.styleSheetAdded", lambda e: sheets.append(e["header"]["styleSheetId"]))
    try:
        await cdp.send("DOM.enable")
        await cdp.send("CSS.enable")
        for sheet in list(sheets):
            try:
                css = (await cdp.send("CSS.getStyleSheetText", {"styleSheetId": sheet}))["text"]
                queries = media_queries(css)
                matches = await page.evaluate("qs => qs.map(q => matchMedia(q).matches)", queries) if queries else []
                frozen = freeze_css(css, dict(zip(queries, matches)))
                if frozen != css:
                    await cdp.send("CSS.setStyleSheetText", {"styleSheetId": sheet, "text": frozen})
            except PlaywrightError as e:
                log.warning("stylesheet left as it is: %s", e)
    finally:
        await cdp.detach()
    await page.evaluate(FREEZE_ATTRIBUTES_JS, [_VIEWPORT_UNIT, VIEWPORT_UNITS_PX])


def markdown_to_html(markdown: str, title: str) -> str:
    md = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": True}).enable(
        ["table", "strikethrough"]
    )
    body = md.render(markdown)
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html_lib.escape(title)}</title>"
        f"<style>{MARKDOWN_CSS}</style></head><body>{body}</body></html>"
    )


def footer_html(doc_id: str, title: str) -> str:
    text = f"Ink Bridge · {doc_id} · {title} · {date.today().isoformat()}"
    return f"<div class='inkbridge-footer'>{html_lib.escape(text)}</div>"


def stack_windows(windows: list[bytes], plan: PagePlan) -> bytes:
    """One-page PDFs of the plan's windows -> one PDF with a page each, as wide as the tablet's, with a margin
    on the side of every cut.

    The margin is added here rather than in the browser, where it would be filled with the content around
    the window.
    """
    out = pymupdf.open()
    for i, w in enumerate(windows):
        with pymupdf.open(stream=w, filetype="pdf") as one:
            r = one[0].rect
            height = r.height * PAGE_WIDTH_PT / r.width
            above, below = plan.margins_pt(i)
            page = out.new_page(width=PAGE_WIDTH_PT, height=height + above + below)
            page.show_pdf_page(pymupdf.Rect(0, above, PAGE_WIDTH_PT, above + height), one, 0)
    data = out.tobytes(garbage=3, deflate=True)
    out.close()
    return data


async def render_tall_pdf(
    doc_id: str,
    title: str,
    *,
    html: str | None = None,
    url: str | None = None,
    ready_selector: str | None = None,
    timeout_ms: int = 30_000,
    height_cap_px: float = HEIGHT_CAP_PX,
) -> Rendered:
    """Render HTML (or a public URL) to one PDF of tall pages, none taller than `height_cap_px`, cut where
    plan_pages says."""
    from playwright.async_api import async_playwright

    if (html is None) == (url is None):
        raise ValueError("pass exactly one of html or url")

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": VIEWPORT_WIDTH_PX, "height": VIEWPORT_HEIGHT_PX})
            await page.emulate_media(media="print", color_scheme="light")
            if url is not None:
                await page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            else:
                await page.set_content(html, wait_until="networkidle", timeout=timeout_ms)
            if ready_selector:
                await page.wait_for_selector(ready_selector, timeout=timeout_ms)
            await freeze_layout(page)
            dark = await page.evaluate(IS_DARK_JS)
            await page.add_style_tag(content=PRINT_CSS)
            await page.evaluate(RESET_JS)
            await page.evaluate("document.fonts.ready")
            await page.evaluate(EXPAND_JS)
            await page.evaluate(UNSCROLL_JS)
            if dark:
                await page.evaluate(RECOLOR_JS)
            await page.evaluate(
                "(f) => document.body.insertAdjacentHTML('beforeend', f)", footer_html(doc_id, title)
            )
            marks = Marks.from_page(await page.evaluate(BREAKS_JS))
            plan = plan_pages(marks, height_cap_px)

            # One box of a size that does not depend on what is in it is never divided between pages. Left to
            # divide it, the browser keeps lines, rows and boxes whole by its own rules: what is on the edge
            # of a window would go to the page after it, which is not printed.
            await page.evaluate(
                """h => {
                  document.body.style.setProperty('height', `${h}px`, 'important');
                  document.body.style.setProperty('contain', 'size', 'important');
                }""",
                plan.height,
            )
            windows = []
            for start, end in plan.windows:
                # Shift the content up and clip it to this window.
                await page.evaluate(
                    """([start, end, height]) => {
                      const html = document.documentElement.style;
                      html.setProperty('height', `${end - start}px`, 'important');
                      html.setProperty('overflow', 'hidden', 'important');
                      // The page is up to a pixel taller than the window: without the clip, the tips of
                      // the next line are on it.
                      document.body.style.setProperty(
                        'clip-path', `inset(${start}px -100000px ${height - end}px -100000px)`, 'important');
                      document.body.style.setProperty('margin-top', `${-start}px`, 'important');
                    }""",
                    [start, end, plan.height],
                )
                windows.append(await page.pdf(
                    width=f"{plan.print_width_px:.2f}px",
                    height=f"{int(end - start) + 1}px",
                    print_background=True,
                    page_ranges="1",
                ))
            pdf = stamp_id(stack_windows(windows, plan), doc_id, title)
            return Rendered(pdf, plan, place_areas(marks.areas, plan))
        finally:
            await browser.close()


def stamp_id(pdf: bytes, doc_id: str, title: str | None = None) -> bytes:
    """Write the doc ID into the PDF document info as /InkBridgeId."""
    import io

    with pikepdf.open(io.BytesIO(pdf)) as doc:
        doc.docinfo[ID_KEY] = doc_id
        if title:
            doc.docinfo["/Title"] = title
        out = io.BytesIO()
        doc.save(out)
        return out.getvalue()


def passthrough_pdf(pdf: bytes, doc_id: str, title: str) -> bytes:
    """Existing PDFs keep their pages; add the footer line on the last page and stamp the ID."""
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    try:
        page = doc[-1]
        r = page.rect
        page.insert_text(
            (r.x0 + 12, r.y1 - 6), f"Ink Bridge · {doc_id} · {title}", fontsize=6, color=(0.55, 0.55, 0.55)
        )
        data = doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()
    return stamp_id(data, doc_id, title)
