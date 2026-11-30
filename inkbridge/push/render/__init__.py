"""HTML / Markdown / URL -> a PDF of tall pages, each exactly as tall as its content, stamped with a doc ID.

Content up to HEIGHT_CAP_PX is one page. Longer content, and content with page breaks in it, becomes
several tall pages of one PDF (one document on the tablet). Where to cut is planned by plan_cuts from
the break marks the page carries (js/marks.js): CSS page breaks, data-break="prefer", headings, and
boxes that must not be cut.

    page.py      the stages, in the browser: load, freeze_layout, prepare, measure, print_windows
    freeze.py    so that the document lays out the same when measured and when printed
    cuts.py      where to cut: Marks (what was measured) -> PagePlan
    geometry.py  page sizes; PagePlan: where on the pages the content goes
    pdf.py       the printed windows -> one PDF, stamped
    markdown.py  markdown -> HTML
    js/, *.css   what goes into the page
"""

from .cuts import Marks, Obstacles, fit_scale, plan_cuts, plan_pages
from .freeze import freeze_css, media_queries
from .geometry import (
    CUT_MARGIN_PX, HEIGHT_CAP_PX, MM_PER_PT, PAGE_WIDTH_PT, PT_PER_PX, PX_PER_MM, VIEWPORT_HEIGHT_PX, VIEWPORT_WIDTH_PX,
    Cut, PagePlan,
)
from .markdown import markdown_to_html
from .page import Rendered, place_areas, render_tall_pdf
from .pdf import ID_KEY, passthrough_pdf, stack_windows, stamp_id

__all__ = [
    "CUT_MARGIN_PX", "HEIGHT_CAP_PX", "ID_KEY", "MM_PER_PT", "PAGE_WIDTH_PT", "PT_PER_PX", "PX_PER_MM",
    "VIEWPORT_HEIGHT_PX", "VIEWPORT_WIDTH_PX", "Cut", "Marks", "Obstacles", "PagePlan", "Rendered", "fit_scale", "freeze_css",
    "markdown_to_html", "media_queries", "passthrough_pdf", "place_areas", "plan_cuts", "plan_pages",
    "render_tall_pdf", "stack_windows", "stamp_id",
]
