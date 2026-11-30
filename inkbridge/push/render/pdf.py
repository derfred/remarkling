"""The PDF: putting the printed windows together, and the doc ID."""

from __future__ import annotations

import io

import pikepdf
import pymupdf

from .geometry import PAGE_WIDTH_PT, PagePlan

ID_KEY = "/InkBridgeId"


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


def stamp_id(pdf: bytes, doc_id: str, title: str | None = None) -> bytes:
    """Write the doc ID into the PDF document info as /InkBridgeId."""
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
