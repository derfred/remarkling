"""Rendering a document, and the facts about the PDF it comes out as that checks.py checks."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pikepdf
import pymupdf

from inkbridge.push import render

DOC_ID = "rm-test00"
MM = 72 / 25.4  # points per mm
INK_DPI = 72
WHITE = 245  # gray levels from here up count as blank (a code block's #f3f3f3 background does not)
FOOTER_RULE_PT = 12.0  # the rule over the footer is this close to it (2 mm and the line height)
FOOTER_START = "Ink Bridge ·"


@cache
def chromium_available() -> bool:
    """Whether Playwright can launch its Chromium here (installed for this Playwright, where it looks)."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:
        return False


@dataclass
class Span:
    text: str
    size_pt: float
    bbox: tuple[float, float, float, float]
    baseline: float  # y
    line: int  # spans with the same number are on one line


@dataclass
class Page:
    width_pt: float
    height_pt: float
    ink_bottom_pt: float  # the lowest thing drawn (not white)
    ink_right_pt: float  # the rightmost thing drawn
    spans: list[Span]  # all text but the footer
    footer: list[Span]  # the footer's, empty where there is none
    ink_above_footer: bool  # anything drawn above the footer and the rule over it

    @property
    def blank_bottom_pt(self) -> float:
        return self.height_pt - self.ink_bottom_pt

    @property
    def lines(self) -> list[str]:
        out: dict[int, str] = {}
        for s in self.spans:
            out[s.line] = out.get(s.line, "") + s.text
        return list(out.values())

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class Layout:
    pages: list[Page]
    cuts: list[str]  # the kind of each cut (render.Cut.by)
    areas: list[dict]  # answer areas, as render_tall_pdf returns them (page counted from 0)
    height_cap_pt: float
    doc_id: str | None

    @property
    def footer_pt(self) -> float | None:
        """The footer's font size as drawn on the last page; None when it is not there."""
        footer = self.pages[-1].footer
        return footer[0].size_pt if footer else None


def document_html(path: Path) -> str:
    text = path.read_text()
    return render.markdown_to_html(text, path.stem) if path.suffix == ".md" else text


def _ink(page: pymupdf.Page) -> tuple[float, float, float]:
    """(bottom, right, top) of what is drawn on the page, in points."""
    pix = page.get_pixmap(dpi=INK_DPI, colorspace=pymupdf.csGRAY)
    data, stride = pix.samples, pix.stride
    bottom = next((y + 1 for y in range(pix.height - 1, -1, -1)
                   if min(data[y * stride: y * stride + pix.width]) < WHITE), 0)
    right = next((x + 1 for x in range(pix.width - 1, -1, -1) if min(data[x::stride]) < WHITE), 0)
    first = next((y for y in range(pix.height) if min(data[y * stride: y * stride + pix.width]) < WHITE), pix.height)
    return tuple(v * 72 / INK_DPI for v in (bottom, right, first))


def _page(page: pymupdf.Page) -> Page:
    spans: list[Span] = []
    # Not clipped to the page, so that text that runs off it is seen to: by default it is left out.
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_MEDIABOX_CLIP
    lines = [line for b in page.get_text("dict", flags=flags, clip=pymupdf.INFINITE_RECT())["blocks"] for line in b.get("lines", [])]
    for n, line in enumerate(lines):
        spans += [Span(s["text"], s["size"], tuple(s["bbox"]), s["origin"][1], n) for s in line["spans"]]
    # The footer is the last thing in the document: its first line, and what it wraps to below that.
    top = next((s.bbox[1] for s in spans if s.text.startswith(FOOTER_START)), None)
    footer = [s for s in spans if top is not None and s.bbox[1] >= top - 1]
    bottom, right, first = _ink(page)
    return Page(page.rect.width, page.rect.height, bottom, right, [s for s in spans if s not in footer], footer,
                top is None or first < top - FOOTER_RULE_PT)


def measure(pdf: bytes, cuts: list[str] = (), areas: list[dict] = (),
            height_cap_px: float = render.HEIGHT_CAP_PX) -> Layout:
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        pages = [_page(p) for p in doc]
    with pikepdf.open(io.BytesIO(pdf)) as doc:
        doc_id = str(doc.docinfo[render.ID_KEY]) if render.ID_KEY in doc.docinfo else None
    return Layout(pages, list(cuts), list(areas), height_cap_px * render.PT_PER_PX, doc_id)


def render_document(path: Path, height_cap_px: float | None = None) -> tuple[bytes, Layout]:
    cap = height_cap_px or render.HEIGHT_CAP_PX
    pdf, cuts, areas = asyncio.run(
        render.render_tall_pdf(DOC_ID, path.stem, html=document_html(path), height_cap_px=cap))
    return pdf, measure(pdf, [c.by for c in cuts], areas, cap)
