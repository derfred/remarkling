import io
import zipfile

import pytest

from inkbridge.push import sources
from inkbridge.push.sources import (
    HtmlSource,
    MarkdownSource,
    PdfSource,
    PushError,
    RmdocSource,
    UrlSource,
    WrongKind,
    detect,
    from_args,
    from_bytes,
    resolve_title,
)
from inkbridge.tablet.naming import clean_title
from rmfixtures import line, notebook, rm_page, sample_pdf


def _zip(**files) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name.replace("__", "."), data)
    return buf.getvalue()


def test_detect_by_bytes_then_type_then_name():
    rmdoc = notebook([None]).to_zip()
    assert detect(sample_pdf()) == "pdf"
    assert detect(sample_pdf(), "x.md", "text/markdown") == "pdf"  # the bytes win
    assert detect(rmdoc) == "rmdoc" and detect(rmdoc, "shared-file", "application/zip") == "rmdoc"
    assert detect(b"<p>x</p>", "x.html") == "html" and detect(b"x", None, "text/html; charset=utf-8") == "html"
    assert detect(b"# x", "x.md") == "markdown" and detect(b"x", None, "text/plain") == "markdown"
    with pytest.raises(WrongKind, match="not an .rmdoc"):
        detect(_zip(a__txt="x"))
    with pytest.raises(WrongKind, match="named as one"):
        detect(b"hello", "x.pdf")
    with pytest.raises(WrongKind, match="unsupported"):
        detect(b"\x00\x01", "x.bin")


def test_from_bytes_of_a_declared_kind():
    assert isinstance(from_bytes(sample_pdf(), "pdf"), PdfSource)
    assert from_bytes("# Tïtle".encode(), "markdown") == MarkdownSource("# Tïtle")
    assert from_bytes(b"\xef\xbb\xbf<p>x</p>", "html") == HtmlSource("<p>x</p>")  # BOM dropped
    assert isinstance(from_bytes(notebook([None]).to_zip(), "rmdoc"), RmdocSource)
    wrong = [(b"# not a pdf", "pdf"), (b"\xff\xfe\x00", "markdown"), (b"%PDF-\xff", "html"), (b"%PDF-1.7", "rmdoc")]
    for data, kind in wrong:
        with pytest.raises(WrongKind):
            from_bytes(data, kind)
    broken = [(b"%PDF-1.7 not really", "pdf"), (_zip(x__metadata="{}"), "rmdoc"),
              (_zip(x__metadata="{", x__content="{}"), "rmdoc"), (b"", "pdf")]
    for data, kind in broken:
        with pytest.raises(PushError) as e:
            from_bytes(data, kind)
        assert not isinstance(e.value, WrongKind), (data, kind)
    with pytest.raises(PushError, match="kind must be"):
        from_bytes(b"x", "docx")


def test_from_args_takes_exactly_one():
    assert from_args(url="https://example.com/a") == UrlSource("https://example.com/a")
    for kw in ({}, {"pdf": b"%PDF", "url": "https://e.com"}):
        with pytest.raises(PushError, match="exactly one"):
            from_args(**kw)
    with pytest.raises(PushError, match="http"):
        from_args(url="file:///etc/passwd")


def test_titles_from_the_content():
    assert MarkdownSource("intro\n\n# The *Plan*\n\n# Second").title_hint() == "The Plan"
    assert MarkdownSource("```\n# not a heading\n```\n## Only h2").title_hint() is None
    assert HtmlSource("<html><head><title> A &amp; B </title></head><h1>C</h1>").title_hint() == "A & B"
    assert HtmlSource("<body><h1>The <em>Big</em>\n Plan</h1></body>").title_hint() == "The Big Plan"
    assert UrlSource("https://example.com/docs/spec/").title_hint() == "example.com spec"
    import pymupdf

    doc = pymupdf.open(stream=sample_pdf(), filetype="pdf")
    doc.set_metadata({"title": "Paper"})
    assert PdfSource(doc.tobytes()).title_hint() == "Paper"
    assert PdfSource(sample_pdf()).title_hint() is None


def test_title_resolution_drops_old_tablet_ids():
    assert clean_title("Spec · rm-abc234") == "Spec"
    assert clean_title("Spec (2/3) · rm-abc234.2 ") == "Spec"
    assert clean_title("Spec · notes") == "Spec · notes"
    assert clean_title(" · rm-abc234") is None
    src = MarkdownSource("# From content")
    assert resolve_title(" Given ", src, "file") == "Given"
    assert resolve_title("", src, "file") == "From content"
    assert resolve_title(None, MarkdownSource("text"), "file") == "file"
    assert resolve_title(None, MarkdownSource("text")) == "Untitled"
    exported = notebook([None])
    exported.files[f"{exported.uuid}.metadata"] = b'{"visibleName": "Spec \\u00b7 rm-abc234"}'
    assert resolve_title(None, RmdocSource(exported)) == "Spec"


async def test_rmdoc_parts_keep_strokes_and_stamp_the_pdf(tmp_path):
    from inkbridge.config import Settings
    from inkbridge.push import render
    from rmfixtures import rmdoc

    source = rmdoc(sample_pdf(), [rm_page([line([(0, 300), (10, 310)])])], name="Old")
    source.files[f"{source.uuid}.local"] = b"{}"
    [part] = await RmdocSource(source).prepare("rm-new234", "New", options=sources.Options(), settings=Settings(data_dir=tmp_path))
    assert part.doc_id == "rm-new234" and part.name == "New · rm-new234"
    assert render.read_id(part.files[".pdf"]) == "rm-new234" and part.original_pdf == part.files[".pdf"]
    assert set(part.files) == {".pdf", ".content", f"/{source.page_ids()[0]}.rm"}  # no .local, no .metadata
    assert part.metadata["visibleName"] == "Old" and part.ink == source.ink_pages()
    assert "pushed.rmdoc" in part.keep


def test_options_apply_to_some_kinds():
    assert {k for k, c in sources.CLASSES.items() if "ready_selector" in c.takes} == {"markdown", "html", "url"}
    assert {k for k, c in sources.CLASSES.items() if "layout" in c.takes} == {"pdf"}


def test_options_round_trip_as_json():
    Options = sources.Options
    assert Options().to_json() is None and Options.from_json(None) == Options()
    given = Options(ready_selector="#x", layout="tall")
    assert Options.from_json(given.to_json()) == given
    assert Options.from_json('{"layout": "tall", "from_a_later_version": 1}') == Options(layout="tall")
    with pytest.raises(sources.PushError, match="layout must be"):
        Options(layout="wide")
