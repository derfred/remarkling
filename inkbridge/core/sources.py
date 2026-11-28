"""What can be pushed: one Source per kind (markdown, html, url, pdf, rmdoc), and the intake that
turns bytes into one.

A push runs the same steps for every kind (see `InkBridge.push_document`); a Source supplies the
two that differ: what its content says its title is, and the tablet documents ("parts") it
becomes. `Options` say how, beyond what: each applies to some kinds only (`Source.takes`), and
one given for a kind it does not apply to is refused. Everything a Source refuses is a `PushError`: `WrongKind` when the bytes are not the kind
they were sent as (HTTP 415), a plain `PushError` when they are but cannot be used (HTTP 400).
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from dataclasses import asdict, dataclass, field, fields
from html.parser import HTMLParser
from pathlib import PurePath
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

from . import render
from .rmdoc import RmDoc

if TYPE_CHECKING:
    from ..config import Settings

KINDS = ("pdf", "html", "markdown", "rmdoc")  # what a file can be; a url is pushed by reference
MARKDOWN_SUFFIXES = {".md", ".markdown", ".txt"}
HTML_SUFFIXES = {".html", ".htm"}
# What tablet_title() appends: " (2/3) · rm-abc123.2". Stripped from titles found in content, so a
# document exported from the tablet and pushed again does not carry its old ID in its new name.
_TABLET_SUFFIX = re.compile(r"(?:\s*\(\d+/\d+\))?\s*·\s*" + render.ID_PATTERN.pattern + r"\s*$")


class PushError(ValueError):
    """Content that cannot be pushed as sent: HTTP 400."""


class WrongKind(PushError):
    """Bytes that are not the kind they were declared (or detected) as: HTTP 415."""


LAYOUTS = ("pages", "tall")  # a PDF's: its own pages, or joined into tall pages (see joinpdf)

# What each option does, for refusing one where it does not apply.
_OPTION_USE = {
    "ready_selector": "it waits for a page to render",
    "layout": "it joins a PDF's pages; rendered content is always tall pages",
}


@dataclass(frozen=True)
class Options:
    """How to push, beyond what. A default value is no option given."""

    ready_selector: str | None = None  # rendered kinds: wait for this CSS selector before rendering
    layout: str = "pages"  # pdf: "pages" keeps its pages, "tall" joins them into tall pages

    def __post_init__(self):
        if self.layout not in LAYOUTS:
            raise PushError(f"layout must be one of {', '.join(LAYOUTS)}")

    def given(self) -> list[str]:
        """The options set to something other than their default."""
        return [f.name for f in fields(self) if getattr(self, f.name) != f.default]

    def check(self, source: Source | type[Source]) -> None:
        """Refuse options that do not apply to the source's kind."""
        for name in self.given():
            if name not in source.takes:
                raise PushError(f"{name} does not apply to {source.kind}: {_OPTION_USE[name]}")

    def to_json(self) -> str | None:
        """The given options as JSON, None for none (see from_json)."""
        given = {k: v for k, v in asdict(self).items() if k in self.given()}
        return json.dumps(given) if given else None

    @classmethod
    def from_json(cls, text: str | None) -> Options:
        """Options kept by to_json; names this version does not know are ignored."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in json.loads(text or "{}").items() if k in known})


@dataclass
class Part:
    """One tablet document a push makes."""

    doc_id: str
    name: str  # its name on the tablet, ending in the doc ID
    files: dict[str, bytes]  # relative to the document's UUID: ".pdf", ".content", "/<page>.rm", ...
    original_pdf: bytes  # what pulls render the ink over
    metadata: dict = field(default_factory=dict)  # carried into the new .metadata (rmdoc)
    ink: dict[str, str] | None = None  # page ID -> .rm hash it arrives with: the new-ink baseline
    keep: dict[str, bytes] = field(default_factory=dict)  # extra files for the doc's directory
    layout: dict | None = None  # how its pages came out (PDFs and rendered content), for the push result


def clean_title(title: str | None) -> str | None:
    """A title as a person would give it: whitespace trimmed, no tablet ID suffix; None if empty."""
    title = _TABLET_SUFFIX.sub("", (title or "").strip()).strip()
    return title or None


def resolve_title(given: str | None, source: Source, default: str | None = None) -> str:
    """The title a push uses: the one given, else what the content says, else `default` (e.g. a
    file name), else "Untitled"."""
    given = (given or "").strip()
    return given or clean_title(source.title_hint()) or clean_title(default) or "Untitled"


class Source:
    kind: ClassVar[str]
    takes: ClassVar[frozenset[str]] = frozenset()  # the Options that apply to this kind

    @property
    def ref(self) -> str | None:
        """Where the content came from, when the source itself says (a URL)."""
        return None

    def title_hint(self) -> str | None:
        return None

    async def prepare(self, base_id: str, title: str, *, options: Options,
                      settings: Settings) -> list[Part]:
        raise NotImplementedError


class _Rendered(Source):
    """Content rendered to one document of tall pages: one page, unless it is very long or has page
    breaks in it (see render.plan_pages)."""

    takes = frozenset({"ready_selector"})

    async def _render(self, base_id: str, title: str, options: Options, **content) -> list[Part]:
        from .cloud import pdf_files

        pdf, cuts = await render.render_tall_pdf(base_id, title, ready_selector=options.ready_selector, **content)
        layout = {"layout": "tall", "pages": len(cuts) + 1}
        if cuts:
            layout["cuts"] = [{"at_mm": round(c.at / render.PX_PER_MM), "by": c.by} for c in cuts]
        return [Part(base_id, render.tablet_title(title, base_id), pdf_files(pdf), pdf, layout=layout)]


@dataclass
class HtmlSource(_Rendered):
    html: str
    kind: ClassVar[str] = "html"

    def title_hint(self) -> str | None:
        return _html_title(self.html)

    async def prepare(self, base_id, title, *, options, settings):
        return await self._render(base_id, title, options, html=self.html)


@dataclass
class MarkdownSource(_Rendered):
    markdown: str
    kind: ClassVar[str] = "markdown"

    def title_hint(self) -> str | None:
        from markdown_it import MarkdownIt

        tokens = MarkdownIt("commonmark").parse(self.markdown)
        for i, t in enumerate(tokens):
            if t.type == "heading_open" and t.tag == "h1":
                inline = tokens[i + 1]
                return "".join(c.content for c in inline.children or [] if c.type in ("text", "code_inline"))
        return None

    async def prepare(self, base_id, title, *, options, settings):
        return await self._render(base_id, title, options, html=render.markdown_to_html(self.markdown, title))


@dataclass
class UrlSource(_Rendered):
    url: str
    kind: ClassVar[str] = "url"

    def __post_init__(self):
        if urlparse(self.url).scheme not in ("http", "https"):
            raise PushError(f"not an http(s) URL: {self.url[:100]}")

    @property
    def ref(self) -> str | None:
        return self.url

    def title_hint(self) -> str | None:
        p = urlparse(self.url)
        tail = p.path.rstrip("/").rsplit("/", 1)[-1]
        return f"{p.netloc} {tail}".strip() if tail else p.netloc

    async def prepare(self, base_id, title, *, options, settings):
        return await self._render(base_id, title, options, url=self.url)


@dataclass
class PdfSource(Source):
    """A PDF keeps its own pages, or with layout="tall" has them joined into tall pages (see
    joinpdf, which keeps them when it cannot); it gets a footer line and the ID stamp."""

    pdf: bytes
    kind: ClassVar[str] = "pdf"
    takes: ClassVar[frozenset[str]] = frozenset({"layout"})

    def __post_init__(self):
        if self.pdf[:5] != b"%PDF-":
            raise WrongKind("not a PDF (no %PDF- header)")
        import pymupdf

        try:
            with pymupdf.open(stream=self.pdf, filetype="pdf") as d:
                if d.page_count == 0:
                    raise PushError("the PDF has no pages")
        except PushError:
            raise
        except Exception as e:
            raise PushError(f"unreadable PDF: {e}") from e

    def title_hint(self) -> str | None:
        import pikepdf

        try:
            with pikepdf.open(io.BytesIO(self.pdf)) as doc:
                value = doc.docinfo.get("/Title")
                return str(value) if value is not None else None
        except Exception:
            return None

    async def prepare(self, base_id, title, *, options, settings):
        from .cloud import pdf_files

        pdf, layout = self.pdf, {"layout": "pages"}
        if options.layout == "tall":
            from .joinpdf import join_pages

            joined = await asyncio.to_thread(join_pages, self.pdf)
            pdf, layout = joined.pdf, joined.report()
        pdf = render.passthrough_pdf(pdf, base_id, title)
        return [Part(base_id, render.tablet_title(title, base_id), pdf_files(pdf), pdf, layout=layout)]


@dataclass
class RmdocSource(Source):
    """A tablet document as it is (an .rmdoc export): its PDF or notebook pages, and any ink.

    It becomes a new document with its own UUID. Its PDF, if it has one, is stamped with the new
    doc ID. The ink it arrives with is the baseline: has_new_ink and changed_pages count only
    strokes added after the push, though a pull renders all of it.
    """

    rmdoc: RmDoc
    kind: ClassVar[str] = "rmdoc"

    @classmethod
    def from_bytes(cls, data: bytes) -> RmdocSource:
        if data[:4] != b"PK\x03\x04":
            raise WrongKind("not an .rmdoc (not a zip archive)")
        try:
            rmdoc = RmDoc.from_zip(data)
        except ValueError as e:
            raise PushError(str(e)) from e
        if f"{rmdoc.uuid}.content" not in rmdoc.files:
            raise PushError("not an .rmdoc: no .content file")
        try:
            rmdoc.metadata, rmdoc.content
        except ValueError as e:
            raise PushError(f"not an .rmdoc: unreadable .metadata or .content ({e})") from e
        return cls(rmdoc)

    def title_hint(self) -> str | None:
        return self.rmdoc.metadata.get("visibleName")

    async def prepare(self, base_id, title, *, options, settings):
        from .overlay import overlay

        doc = self.rmdoc
        files = {n[len(doc.uuid):]: b for n, b in doc.files.items()
                 if n.startswith((doc.uuid + ".", doc.uuid + "/")) and not n.endswith((".local", ".metadata"))}
        if doc.pdf:
            # Only the document info changes: pages, and so the strokes over them, stay put.
            files[".pdf"] = original = render.stamp_id(doc.pdf, base_id, title)
        else:  # a notebook: its "original" is the pages without ink, as a pull would render them
            original = overlay(doc, rm_width=settings.rm_page_width_units).text_pdf
        return [Part(base_id, render.tablet_title(title, base_id), files, original,
                     metadata=doc.metadata, ink=doc.ink_pages(), keep={"pushed.rmdoc": doc.to_zip()})]


CLASSES: dict[str, type[Source]] = {
    "markdown": MarkdownSource, "html": HtmlSource, "url": UrlSource, "pdf": PdfSource, "rmdoc": RmdocSource,
}


def from_args(*, html: str | None = None, markdown: str | None = None, pdf: bytes | None = None,
              url: str | None = None, rmdoc: bytes | None = None) -> Source:
    """The Source for push_document's keyword arguments: exactly one of them."""
    given = {k: v for k, v in {"html": html, "markdown": markdown, "pdf": pdf, "url": url, "rmdoc": rmdoc}.items() if v}
    if len(given) != 1:
        raise PushError("pass exactly one of html, markdown, pdf, url or rmdoc")
    [(kind, value)] = given.items()
    if kind == "rmdoc":
        return RmdocSource.from_bytes(value)
    return CLASSES[kind](value)


def from_bytes(data: bytes, kind: str | None = None, *, filename: str | None = None,
               content_type: str | None = None) -> Source:
    """The Source for a file's bytes: of the declared `kind`, or detected from the bytes, the file
    name and the content type. A body that does not match its kind is `WrongKind`."""
    if not data:
        raise PushError("empty file")
    if kind is None:
        kind = detect(data, filename, content_type)
    elif kind not in KINDS:
        raise PushError(f"kind must be one of {', '.join(KINDS)}")
    if kind == "pdf":
        return PdfSource(data)
    if kind == "rmdoc":
        return RmdocSource.from_bytes(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise WrongKind(f"not UTF-8 text, which {kind} needs") from e
    return HtmlSource(text) if kind == "html" else MarkdownSource(text)


def detect(data: bytes, filename: str | None = None, content_type: str | None = None) -> str:
    """The kind of a file sent without one. The bytes decide for PDFs and .rmdocs; text goes by
    its content type or file name."""
    suffix = PurePath(filename or "").suffix.lower()
    ctype = (content_type or "").split(";")[0].strip().lower()
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        if suffix == ".rmdoc" or _is_rmdoc(data):
            return "rmdoc"
        raise WrongKind("a zip archive that is not an .rmdoc (no .metadata and .content)")
    if suffix in (".pdf", ".rmdoc") or ctype == "application/pdf":
        raise WrongKind(f"not a {'PDF' if suffix != '.rmdoc' else '.rmdoc'}, though named as one")
    if ctype == "text/html" or suffix in HTML_SUFFIXES:
        return "html"
    if ctype in ("text/markdown", "text/plain") or suffix in MARKDOWN_SUFFIXES:
        return "markdown"
    raise WrongKind(f"unsupported file type {ctype or suffix or '(none given)'}; "
                    "send a PDF, HTML, Markdown or .rmdoc file")


def _is_rmdoc(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if "/" not in n]
    except zipfile.BadZipFile:
        return False
    return any(n.endswith(".metadata") for n in names) and any(n.endswith(".content") for n in names)


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title: list[str] | None = None
        self.h1: list[str] | None = None
        self._in: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "title" and self.title is None:
            self.title, self._in = [], "title"
        elif tag == "h1" and self.h1 is None:
            self.h1, self._in = [], "h1"

    def handle_endtag(self, tag):
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "title":
            self.title.append(data)
        elif self._in == "h1":
            self.h1.append(data)


def _html_title(html: str) -> str | None:
    """The document's <title>, else its first <h1>, as text."""
    p = _TitleParser()
    try:
        p.feed(html)
    except Exception:
        return None
    for parts in (p.title, p.h1):
        text = " ".join("".join(parts or []).split())
        if text:
            return text
    return None

