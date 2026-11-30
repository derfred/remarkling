"""The browser's part: loading a document, preparing it to be printed, measuring and printing it."""

from __future__ import annotations

import html as html_lib
from dataclasses import dataclass
from datetime import date

from .cuts import Marks, plan_pages
from .freeze import freeze_layout
from .geometry import HEIGHT_CAP_PX, VIEWPORT_HEIGHT_PX, VIEWPORT_WIDTH_PX, PagePlan
from .pdf import stack_windows, stamp_id
from .resources import css, js


@dataclass
class Rendered:
    pdf: bytes
    plan: PagePlan
    areas: list[dict]  # answer areas: {name, page (from 0), rect in points}


def place_areas(areas: list[dict], plan: PagePlan) -> list[dict]:
    """Answer areas of the content (name, rect in px) on its pages: {name, page (from 0), rect in points}.
    One that a cut divides is on both pages."""
    return [{"name": a["name"], "page": page, "rect": [round(v, 2) for v in rect]}
            for page in range(len(plan.windows)) for a in areas if a["name"]
            for on, rect in plan.place(a["rect"]) if on == page]


def footer_html(doc_id: str, title: str) -> str:
    text = f"Ink Bridge · {doc_id} · {title} · {date.today().isoformat()}"
    return f"<div class='inkbridge-footer'>{html_lib.escape(text)}</div>"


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
            dark = await page.evaluate(js("is_dark"))
            await page.add_style_tag(content=css("print"))
            await page.evaluate(js("reset"))
            await page.evaluate("document.fonts.ready")
            await page.evaluate(js("expand"))
            await page.evaluate(js("unscroll"))
            if dark:
                await page.evaluate(js("recolor"))
            await page.evaluate(
                "(f) => document.body.insertAdjacentHTML('beforeend', f)", footer_html(doc_id, title)
            )
            marks = Marks.from_page(await page.evaluate(js("marks")))
            plan = plan_pages(marks, height_cap_px)

            await page.evaluate(js("undivided"), plan.height)
            windows = []
            for start, end in plan.windows:
                await page.evaluate(js("window"), [start, end, plan.height])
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
