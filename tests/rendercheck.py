"""Rendering fixtures and measuring the PDFs they come out as: what tests/test_render_layout.py checks.

    uv run python tests/rendercheck.py [out-dir]

renders every fixture in tests/fixtures/render to out-dir (default .render-out/): its PDF, a PNG per
page, and the measurements below, to look at by eye.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path

import pymupdf

FIXTURES = Path(__file__).parent / "fixtures" / "render"
END_MARK = "END-OF-FIXTURE"
FOOTER_PT = 8.0  # the footer's font size in render.PRINT_CSS: text drawn smaller means the page was shrunk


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
class PageLayout:
    width_pt: float
    height_pt: float
    ink_bottom_pt: float  # the lowest thing drawn on the page (not white)
    blank_bottom_pt: float  # white below it, to the page's bottom edge
    text_right_pt: float  # the rightmost text


@dataclass
class Layout:
    pages: list[PageLayout]
    footer_pt: float | None  # the footer's font size as drawn
    texts: list[str]  # each page's text


def fixtures() -> list[Path]:
    return sorted(p for p in FIXTURES.iterdir() if p.suffix in (".html", ".md") and p.name != "README.md")


def fixture_html(path: Path) -> str:
    from inkbridge.push import render

    text = path.read_text()
    return render.markdown_to_html(text, path.stem) if path.suffix == ".md" else text


async def render_fixture(path: Path) -> tuple[bytes, list, list]:
    from inkbridge.push import render

    return await render.render_tall_pdf("rm-test00", path.stem, html=fixture_html(path))


def _ink_bottom(page: pymupdf.Page, dpi: int = 24) -> float:
    """The lowest row with anything but white on it, in points."""
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    rows, w = pix.height, pix.width
    data = pix.samples
    for y in range(rows - 1, -1, -1):
        if min(data[y * pix.stride: y * pix.stride + w]) < 245:
            return (y + 1) * 72 / dpi
    return 0.0


def measure(pdf: bytes) -> Layout:
    pages, texts, footer = [], [], None
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        for page in doc:
            bottom = _ink_bottom(page)
            spans = [s for b in page.get_text("dict")["blocks"] for line in b.get("lines", []) for s in line["spans"]]
            right = max((s["bbox"][2] for s in spans if s["text"].strip()), default=0.0)
            for s in spans:
                if s["text"].startswith("Ink Bridge ·"):
                    footer = s["size"]
            pages.append(PageLayout(page.rect.width, page.rect.height, bottom, page.rect.height - bottom, right))
            texts.append(page.get_text())
    return Layout(pages, footer, texts)


async def _main(out: Path) -> None:
    from inkbridge.push import render

    out.mkdir(parents=True, exist_ok=True)
    for path in fixtures():
        pdf, cuts, areas = await render_fixture(path)
        (out / f"{path.stem}.pdf").write_bytes(pdf)
        layout = measure(pdf)
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            for i, page in enumerate(doc, 1):
                page.get_pixmap(dpi=72).save(out / f"{path.stem}-{i}.png")
        report = {"cuts": [(c.at, c.by) for c in cuts], "footer_pt": layout.footer_pt,
                  "pages": [asdict(p) for p in layout.pages], "page_width_pt": render.VIEWPORT_WIDTH_PX * render.PT_PER_PX}
        (out / f"{path.stem}.json").write_text(json.dumps(report, indent=1))
        worst = max(p.blank_bottom_pt for p in layout.pages)
        print(f"{path.name}: {len(layout.pages)} page(s), footer {layout.footer_pt} pt, most blank at a bottom {worst:.0f} pt")
    print(f"-> {out}")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    asyncio.run(_main(Path(sys.argv[1] if len(sys.argv) > 1 else ".render-out")))
