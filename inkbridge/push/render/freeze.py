"""Making a document lay out the same when it is measured and when it is printed."""

from __future__ import annotations

import logging
import re

from .geometry import VIEWPORT_HEIGHT_PX, VIEWPORT_WIDTH_PX
from .resources import js

log = logging.getLogger(__name__)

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
    await page.evaluate(js("freeze_attributes"), [_VIEWPORT_UNIT, VIEWPORT_UNITS_PX])
