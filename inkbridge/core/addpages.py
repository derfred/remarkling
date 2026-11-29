"""Adding pages at the end of a document, leaving its existing pages and their ink alone.

A PDF gets more PDF pages; a notebook gets a page of typed text. The document's .content lists the
new pages the way the tablet lists its own, in whichever of its formats the document has.
"""

from __future__ import annotations

import io
import json
import uuid as uuid_lib
from typing import Any

import pymupdf
from rmscene import write_blocks
from rmscene.scene_stream import simple_text_document

from .library import BadRequest


def join(pdf: bytes, more: bytes) -> tuple[bytes, int, int]:
    """(`pdf` with the pages of `more` after its own, how many it had, how many it got)."""
    with pymupdf.open(stream=pdf, filetype="pdf") as doc, pymupdf.open(stream=more, filetype="pdf") as extra:
        had = doc.page_count
        doc.insert_pdf(extra)
        return doc.tobytes(garbage=1, deflate=True), had, extra.page_count


def text_page(text: str) -> bytes:
    """A strokes file holding typed text only."""
    buf = io.BytesIO()
    write_blocks(buf, simple_text_document(text))
    return buf.getvalue()


def next_index(values: list[str]) -> str:
    """A page order key that sorts after `values` (the tablet's are ba, bb, ...)."""
    last = max(values, default="")
    if not last:
        return "ba"
    return last[:-1] + chr(ord(last[-1]) + 1) if "a" <= last[-1] < "z" else last + "a"


def extend(content: dict[str, Any], count: int, had_pdf: int | None) -> tuple[dict[str, Any], list[str]]:
    """The .content with `count` pages added, and their IDs. `had_pdf` is how many PDF pages there were
    (the new ones follow them), or None for pages with no PDF behind them."""
    content = json.loads(json.dumps(content))
    ids = [str(uuid_lib.uuid4()) for _ in range(count)]
    total = content.get("pageCount")
    if isinstance(total, int):
        content["pageCount"] = total + count
    cpages = content.get("cPages")
    if cpages and cpages.get("pages"):
        pages = cpages["pages"]
        keyed = [p["idx"]["value"] for p in pages if (p.get("idx") or {}).get("value")]
        stamp = next((p["idx"]["timestamp"] for p in reversed(pages) if (p.get("idx") or {}).get("timestamp")), "1:1")
        if had_pdf is not None and not any("redir" in p for p in pages):
            # Without any, pages follow the PDF one to one; with some, those without are blank pages.
            for i, p in enumerate(x for x in pages if not x.get("deleted")):
                p["redir"] = {"timestamp": stamp, "value": i}
        for i, page_id in enumerate(ids):
            key = next_index(keyed)
            keyed.append(key)
            page = {"id": page_id, "idx": {"timestamp": stamp, "value": key},
                    "template": {"timestamp": stamp, "value": "Blank"}}
            if had_pdf is not None:
                page["redir"] = {"timestamp": stamp, "value": had_pdf + i}
            pages.append(page)
        if had_pdf is not None and isinstance((cpages.get("original") or {}).get("value"), int):
            cpages["original"]["value"] = had_pdf + count
    elif content.get("pages"):
        had = len(content["pages"])
        redirect = content.get("redirectionPageMap")
        content["pages"] = content["pages"] + ids
        if isinstance(redirect, list) and len(redirect) == had:
            content["redirectionPageMap"] = redirect + [had_pdf + i if had_pdf is not None else -1 for i in range(count)]
    elif had_pdf is None:
        raise BadRequest("the document lists no pages yet; open it on the tablet first")
    if had_pdf is not None and isinstance(content.get("originalPageCount"), int) and content["originalPageCount"] >= 0:
        content["originalPageCount"] = had_pdf + count
    return content, ids
