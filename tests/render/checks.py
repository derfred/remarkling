"""The checks a fixture's .toml can ask for. Each is a function from the facts about a PDF (measure.Layout)
to a list of what is wrong; the decorator says what its value in the .toml looks like.

Text is compared without whitespace, so it is found however it was wrapped. Pages count from 1.
"""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from typing import Any, Callable

from inkbridge.push import render

from .measure import DOC_ID, MM, Layout

FOOTER_PT = 8.0  # the footer's font size in render.print.css


@dataclass
class Check:
    validate: Callable[[Any], None]  # raises ValueError for a value it cannot take
    run: Callable[[Layout, Any], list[str]]


CHECKS: dict[str, Check] = {}


# --- values ---------------------------------------------------------------------------------------


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_page(v) -> bool:
    return v in ("first", "last") or (_is_int(v) and v >= 1)


def _is_text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_texts(v) -> bool:
    return isinstance(v, list) and bool(v) and all(_is_text(t) for t in v)


def _want(ok: bool, what: str, value) -> None:
    if not ok:
        raise ValueError(f"expected {what}, got {value!r}")


def _range(value) -> tuple[float, float]:
    """A number, {min, max} (either may be left out) or {is, tol} -> (lowest, highest)."""
    if _is_number(value):
        return value, value
    _want(isinstance(value, dict) and bool(value) and all(_is_number(v) for v in value.values()),
          "a number, {min, max} or {is, tol}", value)
    if set(value) <= {"min", "max"}:
        return value.get("min", float("-inf")), value.get("max", float("inf"))
    _want(set(value) == {"is", "tol"}, "a number, {min, max} or {is, tol}", value)
    return value["is"] - value["tol"], value["is"] + value["tol"]


def flag(fn):
    CHECKS[fn.__name__] = Check(lambda v: _want(v is True, "true", v), lambda layout, _: fn(layout))
    return fn


def number(fn):
    CHECKS[fn.__name__] = Check(lambda v: _want(_is_number(v), "a number", v), fn)
    return fn


def in_range(fn):
    CHECKS[fn.__name__] = Check(lambda v: _range(v) and None, lambda layout, v: fn(layout, *_range(v)))
    return fn


def whole_list(ok: Callable[[Any], bool], what: str):
    """A list of `what`."""

    def wrap(fn):
        def validate(v):
            _want(isinstance(v, list) and bool(v) and all(ok(x) for x in v), f"a list of {what}", v)

        CHECKS[fn.__name__] = Check(validate, fn)
        return fn

    return wrap


def values(ok: Callable[[Any], bool], what: str):
    """A list of `what`: the check is run on each."""

    def wrap(fn):
        whole_list(ok, what)(fn)
        CHECKS[fn.__name__].run = lambda layout, v: [f for x in v for f in fn(layout, x)]
        return fn

    return wrap


def tables(**options: Callable[[Any], bool]):
    """A list of tables with these options (those without a default are required)."""

    def wrap(fn):
        params = inspect.signature(fn).parameters
        required = {o for o in options if params[o].default is inspect.Parameter.empty}

        def validate(v):
            _want(isinstance(v, list) and bool(v) and all(isinstance(t, dict) for t in v), "a list of tables", v)
            for t in v:
                _want(set(t) <= set(options), f"only the options {sorted(options)}", t)
                _want(required <= set(t), f"the options {sorted(required)}", t)
                for k, x in t.items():
                    _want(options[k](x), f"a valid {k!r}", x)

        CHECKS[fn.__name__] = Check(validate, lambda layout, v: [f for t in v for f in fn(layout, **t)])
        return fn

    return wrap


# --- helpers --------------------------------------------------------------------------------------


def _squash(text: str) -> str:
    return "".join(text.split())


def _pages(layout: Layout, page) -> list[tuple[int, Any]]:
    """The pages `page` selects (all for None), with their numbers; none if there is no such page."""
    numbered = list(enumerate(layout.pages, 1))
    if page is None:
        return numbered
    n = {"first": 1, "last": len(numbered)}.get(page, page)
    return [(i, p) for i, p in numbered if i == n]


def _count(layout: Layout, text: str, page=None) -> int:
    # Page by page: a text never runs on from one page to the next.
    return sum(_squash(p.text).count(_squash(text)) for _, p in _pages(layout, page))


def _where(page) -> str:
    return "" if page is None else f" on page {page}"


def _outside(value: float, low: float, high: float) -> bool:
    return not low <= value <= high


# --- pages ----------------------------------------------------------------------------------------


@flag
def pages_match_cuts(layout):
    """One page more than there are cuts."""
    n, c = len(layout.pages), len(layout.cuts)
    return [] if n == c + 1 else [f"{n} page(s) for {c} cut(s)"]


@flag
def cuts_where_reported(layout):
    """Every page before the last is as tall as the content between the cuts around it, and the cut margins."""
    margin = render.CUT_MARGIN_PX * render.PT_PER_PX
    out = []
    for i, (start, end) in enumerate(zip([0.0, *layout.cuts_at_pt], layout.cuts_at_pt)):
        expected = end - start + (margin if i else 0.0) + margin
        if i < len(layout.pages) and abs(layout.pages[i].height_pt - expected) > 3:
            out.append(f"page {i + 1}: {layout.pages[i].height_pt:.0f} pt tall, by its cuts it should be {expected:.0f}")
    return out


@in_range
def page_count(layout, low, high):
    n = len(layout.pages)
    return [f"{n} page(s), expected {low:g} to {high:g}"] if _outside(n, low, high) else []


@in_range
def page_width_pt(layout, low, high):
    return [f"page {i}: {p.width_pt:.1f} pt wide, expected {low:g} to {high:g}"
            for i, p in _pages(layout, None) if _outside(p.width_pt, low, high)]


@flag
def within_height_cap(layout):
    """No page taller than the cap it was rendered with (but for rounding to whole px)."""
    return [f"page {i}: {p.height_pt:.0f} pt tall, cap {layout.height_cap_pt:.0f}"
            for i, p in _pages(layout, None) if p.height_pt > layout.height_cap_pt + 1.5]


@whole_list(lambda v: _is_text(v) or _is_texts(v), "kinds of cut (a list where several are fine)")
def cut_kinds(layout, kinds):
    """What each cut was made at (render.Cut.by), in order."""
    allowed = [[k] if isinstance(k, str) else k for k in kinds]
    if len(allowed) == len(layout.cuts) and all(c in k for c, k in zip(layout.cuts, allowed)):
        return []
    return [f"cut at {layout.cuts}, expected {kinds}"]


@flag
def has_doc_id(layout):
    """The document's ID is in the PDF's info, and in the footer on the last page."""
    out = [] if layout.doc_id == DOC_ID else [f"doc ID in the PDF is {layout.doc_id!r}, expected {DOC_ID!r}"]
    footer = "".join(s.text for s in layout.pages[-1].footer)
    return out + ([] if DOC_ID in footer else [f"no {DOC_ID!r} in the last page's footer: {footer!r}"])


# --- whitespace and size --------------------------------------------------------------------------


@number
def max_end_whitespace_mm(layout, limit):
    """Blank below the last thing on the last page. The body's bottom padding (40 mm) is part of it."""
    blank = layout.pages[-1].blank_bottom_pt / MM
    return [f"last page: {blank:.1f} mm blank at the end, limit {limit:g}"] if blank > limit else []


@number
def max_cut_whitespace_mm(layout, limit):
    """Blank below the last thing on every page before the last. The cut margin (12 mm) is part of it."""
    return [f"page {i} of {len(layout.pages)}: {p.blank_bottom_pt / MM:.1f} mm blank above the cut, limit {limit:g}"
            for i, p in _pages(layout, None)[:-1] if p.blank_bottom_pt / MM > limit]


@number
def right_margin_mm(layout, least):
    """Nothing is drawn in this much of the right of any page: it is writing room."""
    out = []
    for i, p in _pages(layout, None):
        margin = (p.width_pt - p.ink_right_pt) / MM
        if margin < least:
            out.append(f"page {i}: {margin:.1f} mm clear on the right, expected {least:g}")
    return out


@flag
def text_within_page(layout):
    out = []
    for i, p in _pages(layout, None):
        out += [f"page {i}: {s.text!r} runs off the page" for s in p.spans + p.footer
                if s.text.strip() and (s.bbox[0] < -1 or s.bbox[2] > p.width_pt + 1)]
    return out


@in_range
def text_scale(layout, low, high):
    """How much the page was shrunk: the footer's font size as drawn, over the size it was written at."""
    if layout.footer_pt is None:
        return ["no footer on the last page"]
    scale = layout.footer_pt / FOOTER_PT
    return [f"text drawn at {scale:.2f} of its size, expected {low:g} to {high:g}"] if _outside(scale, low, high) else []


@number
def min_text_pt(layout, least):
    """No text smaller than this, but for the footer."""
    out = []
    for i, p in _pages(layout, None):
        small = min((s for s in p.spans if s.text.strip()), key=lambda s: s.size_pt, default=None)
        if small and small.size_pt < least:
            out.append(f"page {i}: {small.text!r} at {small.size_pt:.1f} pt, expected at least {least:g}")
    return out


@flag
def no_sliced_lines(layout):
    """No line of text sticks out over the edge of what its page shows of the content: only a part of it is drawn."""
    margin = render.CUT_MARGIN_PX * render.PT_PER_PX
    out = []
    for i, p in _pages(layout, None):
        top = margin if i > 1 else 0.0
        bottom = p.height_pt - (margin if i < len(layout.pages) else 0.0)
        for s in p.spans + p.footer:
            # From the height of a capital to a descender: a font's own box is taller than its glyphs.
            if s.text.strip() and (s.baseline - 0.7 * s.size_pt < top - 1 or s.baseline + 0.2 * s.size_pt > bottom + 1):
                out.append(f"page {i}: the cut slices {s.text!r}")
    return out


@number
def min_contrast(layout, least):
    """No text too faint to read: gray levels (of 255) between it and what is behind it."""
    out = []
    for i, p in _pages(layout, None):
        faint = [s for s in p.spans if s.text.strip() and s.contrast < least]
        out += [f"page {i}: {len(faint)} text(s) too faint, such as {faint[0].text!r} ({faint[0].contrast})"] if faint else []
    return out


@flag
def footer_not_alone(layout):
    """The last page has more on it than the footer (images count)."""
    last = layout.pages[-1]
    alone = last.footer and not any(s.text.strip() for s in last.spans) and not last.ink_above_footer
    return ["the last page has only the footer on it"] if alone else []


@flag
def cheap_to_draw(layout):
    """Nothing in it a viewer takes seconds a page over: soft masks (Chromium's way to print a CSS gradient
    with transparency) or shadings computed per pixel (a repeating gradient)."""
    found = layout.costly_paint
    return [f"{len(found)} costly to draw, such as {found[0]}"] if found else []


# --- text -----------------------------------------------------------------------------------------


@tables(text=_is_text, page=_is_page, times=lambda v: _is_int(v) and v >= 1)
def contains(layout, text, page=None, times=None):
    """The text is there (on that page); with `times`, exactly that often."""
    n = _count(layout, text, page)
    if n == 0:
        return [f"{text!r} not found{_where(page)}"]
    return [f"{text!r} found {n} time(s){_where(page)}, expected {times}"] if times not in (None, n) else []


@tables(text=_is_text, page=_is_page)
def not_contains(layout, text, page=None):
    if not _pages(layout, page):
        return [f"there is no page {page}"]
    n = _count(layout, text, page)
    return [f"{text!r} found {n} time(s){_where(page)}, expected none"] if n else []


def _is_regex(v) -> bool:
    try:
        return _is_text(v) and bool(re.compile(v))
    except re.error:
        return False


@tables(pattern=_is_regex, count=lambda v: _is_int(v) and v >= 1, each_once=lambda v: isinstance(v, bool))
def contains_matches(layout, pattern, count, each_once=True):
    """`count` different texts match the regular expression, each of them once. Whitespace is one space."""
    found = [m.group() for _, p in _pages(layout, None) for m in re.finditer(pattern, " ".join(p.text.split()))]
    distinct = set(found)
    out = []
    if len(distinct) != count:
        out.append(f"{len(distinct)} different texts match {pattern!r}, expected {count}")
    if each_once and (repeated := sorted(t for t in distinct if found.count(t) > 1)):
        out.append(f"repeated: {repeated[:5]}")
    return out


@values(_is_texts, "lists of texts")
def kept_together(layout, texts):
    """There is a page with all of these on it, and none of them is on another."""
    on = [{i for i, p in _pages(layout, None) if _squash(t) in _squash(p.text)} for t in texts]
    if len(on[0]) == 1 and all(o == on[0] for o in on):
        return []
    return ["not on one page: " + ", ".join(f"{t!r} on {sorted(o) or 'none'}" for t, o in zip(texts, on))]


@values(_is_text, "texts")
def unbroken(layout, text):
    """Everywhere it appears, the text is on one line."""
    total = _count(layout, text)
    whole = sum(_squash(line).count(_squash(text)) for p in layout.pages for line in p.lines)
    if total == 0:
        return [f"{text!r} not found"]
    return [f"{text!r} is broken across lines {total - whole} of {total} time(s)"] if whole < total else []


# --- answer areas ---------------------------------------------------------------------------------


@tables(name=_is_text, encloses=_is_text, page=_is_page, height_pt=lambda v: _range(v) is not None)
def answer_area(layout, name, encloses, page=None, height_pt=None):
    """The area is there once, around the text it should enclose (which must be on one line)."""
    areas = [a for a in layout.areas if a["name"] == name]
    if len(areas) != 1:
        return [f"answer area {name!r}: found {len(areas)} of them, expected 1"]
    [area] = areas
    x0, y0, x1, y1 = area["rect"]
    out = []
    if page is not None and area["page"] + 1 not in [i for i, _ in _pages(layout, page)]:
        out.append(f"answer area {name!r} is on page {area['page'] + 1}, expected {page}")
    spans = [s for p in layout.pages[area["page"]:area["page"] + 1] for s in p.spans if _squash(encloses) in _squash(s.text)]
    if len(spans) != 1:
        out.append(f"answer area {name!r}: {encloses!r} found {len(spans)} time(s) on its page, expected 1")
    for s in spans:
        l, t, r, b = s.bbox
        if not (x0 - 1 <= l and r <= x1 + 1 and y0 - 2 <= t and b <= y1 + 2):
            out.append(f"answer area {name!r} at {area['rect']} does not enclose {encloses!r} at {[round(v) for v in s.bbox]}")
    if height_pt is not None and _outside(y1 - y0, *_range(height_pt)):
        out.append(f"answer area {name!r} is {y1 - y0:.0f} pt tall, expected {height_pt}")
    return out
