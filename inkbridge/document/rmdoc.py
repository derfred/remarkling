"""A document's files as the tablet stores them (the contents of an .rmdoc export)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field


def page_order(content: dict, n_pdf: int) -> list[tuple[str | None, int | None]]:
    """(page ID, PDF page or None) per tablet page, in tablet order, from a .content file. `n_pdf` is
    how many pages the PDF has (0 for none)."""
    def pdf_page(i: int | None) -> int | None:
        return i if i is not None and 0 <= i < n_pdf else None

    cpages = (content.get("cPages") or {}).get("pages")
    if cpages:
        live = [p for p in cpages if not p.get("deleted")]
        if any("redir" in p for p in live):
            # An original PDF page carries redir (its PDF page); a page added on the tablet does not.
            return [(p["id"], pdf_page((p.get("redir") or {}).get("value"))) for p in live]
        # No redirections at all: pages follow the PDF one to one.
        return [(p["id"], pdf_page(i)) for i, p in enumerate(live)]
    pages = content.get("pages")
    if pages:
        redirect = content.get("redirectionPageMap")  # older format: -1 marks an added page
        if isinstance(redirect, list) and len(redirect) == len(pages):
            return [(pid, pdf_page(r)) for pid, r in zip(pages, redirect)]
        return [(pid, pdf_page(i)) for i, pid in enumerate(pages)]
    # Never opened on the tablet: just the PDF.
    return [(None, i) for i in range(n_pdf)]


@dataclass
class RmDoc:
    """The unpacked contents of a .rmdoc: a document's files keyed by name relative to its UUID."""

    uuid: str
    files: dict[str, bytes] = field(default_factory=dict)  # "<uuid>.pdf", "<uuid>/<page>.rm", ...

    @property
    def metadata(self) -> dict:
        return json.loads(self.files.get(f"{self.uuid}.metadata", b"{}"))

    @property
    def content(self) -> dict:
        return json.loads(self.files.get(f"{self.uuid}.content", b"{}"))

    @property
    def pdf(self) -> bytes | None:
        return self.files.get(f"{self.uuid}.pdf")

    def page_ids(self) -> list[str]:
        """Page IDs in display order (v6 cPages, falling back to the older pages list)."""
        content = self.content
        cpages = content.get("cPages", {}).get("pages")
        if cpages:
            return [p["id"] for p in cpages if not p.get("deleted")]
        return list(content.get("pages", []))

    def rm_file(self, page_id: str) -> bytes | None:
        return self.files.get(f"{self.uuid}/{page_id}.rm")

    def ink_pages(self) -> dict[str, str]:
        """Page ID -> SHA-256 of the page's strokes file, as the cloud index reports it."""
        prefix = self.uuid + "/"
        return {n[len(prefix):-3]: hashlib.sha256(b).hexdigest()
                for n, b in self.files.items() if n.startswith(prefix) and n.endswith(".rm")}

    def to_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in sorted(self.files.items()):
                z.writestr(name, data)
        return buf.getvalue()

    @classmethod
    def from_zip(cls, data: bytes) -> "RmDoc":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                files = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
        except zipfile.BadZipFile as e:
            raise ValueError("not an .rmdoc: not a zip archive") from e
        meta = next((n for n in files if n.endswith(".metadata") and "/" not in n), None)
        if meta is None:
            raise ValueError("not an .rmdoc: no .metadata file")
        return cls(uuid=meta.removesuffix(".metadata"), files=files)
