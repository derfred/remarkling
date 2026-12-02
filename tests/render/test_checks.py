"""The checks themselves, on PDFs made to pass and to fail each of them. No browser needed."""

import io

import pikepdf
import pymupdf
import pytest

from inkbridge.push import render

from .cases import FixtureError, default_checks, load, parse
from .checks import CHECKS
from .measure import DOC_ID, MM, measure

MARGIN = render.CUT_MARGIN_PX * render.PT_PER_PX
AREA = {"name": "F1", "page": 0, "rect": [30, 80, 300, 120]}
CAP = 1000  # px: 750 pt


def footer(y, size=8):
    return (40, y, f"Ink Bridge · {DOC_ID} · Title", size)


def layout(*pages, height=400, width=510, cuts=None, areas=(), doc_id=DOC_ID, cut_at=0, soft_mask=False):
    """Pages of (x, baseline, text[, size]) -> the facts about a PDF of them. A 4-tuple of numbers is a box.
    soft_mask: the first box is drawn through a soft mask."""
    doc = pymupdf.open()
    for texts in pages:
        page = doc.new_page(width=width, height=height)
        for t in texts:
            if isinstance(t[2], str):
                page.insert_text(t[:2], t[2].replace("·", "·"), fontsize=t[3] if len(t) > 3 else 12,
                                 color=[t[4]] * 3 if len(t) > 4 else 0)
            else:
                page.draw_rect(pymupdf.Rect(*t))
    data = doc.tobytes()
    if soft_mask:
        data = with_soft_mask(data)
    if doc_id:
        data = render.stamp_id(data, doc_id, "Title")
    kinds = ["page"] * (len(pages) - 1) if cuts is None else cuts
    return measure(data, render.PagePlan(0, [render.Cut(cut_at / render.PT_PER_PX, by) for by in kinds]), areas, CAP)


def with_soft_mask(data: bytes) -> bytes:
    """The PDF with its first page drawn under a luminosity soft mask, as Chromium prints a gradient with alpha."""
    pdf = pikepdf.open(io.BytesIO(data))
    group = pdf.make_stream(b"1 g 0 0 510 400 re f", Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form,
                            BBox=[0, 0, 510, 400], Group=pikepdf.Dictionary(S=pikepdf.Name.Transparency))
    page = pdf.pages[0]
    page.Resources.ExtGState = pikepdf.Dictionary(
        GM=pikepdf.Dictionary(SMask=pikepdf.Dictionary(Type=pikepdf.Name.Mask, S=pikepdf.Name.Luminosity, G=group)))
    page.contents_add(pdf.make_stream(b"/GM gs"), prepend=True)
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


ONE = [(40, 100, "Some text"), (40, 120, "More text"), footer(380)]
TWO = ([(40, 100, "First"), (40, 350, "end of first")], [(40, 100, "Second"), footer(380)])

# check -> (value, a layout that passes, a layout that fails)
EXAMPLES = {
    "pages_match_cuts": [(True, layout(*TWO), layout(*TWO, cuts=[]))],
    "cuts_where_reported": [(True, layout(*TWO, cut_at=400 - MARGIN), layout(*TWO, cut_at=600))],
    "page_count": [(2, layout(*TWO), layout(ONE)), ({"min": 2}, layout(*TWO), layout(ONE)), ({"max": 1}, layout(ONE), layout(*TWO))],
    "page_width_pt": [({"is": 510, "tol": 1}, layout(ONE), layout(ONE, width=600))],
    "within_height_cap": [(True, layout(ONE, height=750), layout(ONE, height=760))],
    "cut_kinds": [(["h2"], layout(*TWO, cuts=["h2"]), layout(*TWO, cuts=["cap"])),
                  ([["prefer", "h2"]], layout(*TWO, cuts=["h2"]), layout(*TWO, cuts=["cap"])),
                  (["page"], layout(*TWO), layout(ONE))],
    "has_doc_id": [(True, layout(ONE), layout(ONE, doc_id=None)), (True, layout(ONE), layout(ONE, doc_id="rm-other0")),
                   (True, layout(ONE), layout(ONE[:2]))],
    "max_end_whitespace_mm": [(10, layout(ONE), layout(ONE, height=450))],
    "max_cut_whitespace_mm": [(20, layout(*TWO), layout([(40, 100, "First")], TWO[1]))],
    "right_margin_mm": [(24, layout(ONE), layout([*ONE, (300, 100, 500, 120)])),
                        (24, layout(ONE), layout([*ONE, (400, 200, "a line of text too long")]))],
    "text_within_page": [(True, layout(ONE), layout([*ONE, (450, 200, "over the right edge")])),
                         (True, layout(ONE), layout([*ONE, (-5, 200, "over the left edge")]))],
    "text_scale": [({"min": 0.98, "max": 1.02}, layout(ONE), layout([*ONE[:2], footer(380, 5)])),
                   ({"min": 0.98, "max": 1.02}, layout(ONE), layout(ONE[:2]))],
    "min_text_pt": [(9, layout(ONE), layout([*ONE, (40, 200, "tiny", 6)]))],
    "min_contrast": [(60, layout(ONE), layout([*ONE, (40, 200, "faint", 12, 0.95)]))],
    "no_sliced_lines": [(True, layout(*TWO), layout(TWO[0], [(40, MARGIN + 4, "sliced at the top"), *TWO[1]])),
                        (True, layout(*TWO), layout([*TWO[0], (40, 400 - MARGIN + 5, "sliced at the bottom")], TWO[1]))],
    "footer_not_alone": [(True, layout(*TWO), layout(TWO[0], [footer(380)])),
                         (True, layout(TWO[0], [(40, 100, 200, 200), footer(380)]), layout(TWO[0], [footer(380)]))],
    "cheap_to_draw": [(True, layout(ONE), layout(ONE, soft_mask=True))],
    "contains": [([{"text": "Some text"}], layout(ONE), layout(*TWO)),
                 ([{"text": "Some text More text"}], layout(ONE), layout(*TWO)),
                 ([{"text": "Second", "page": "last"}], layout(*TWO), layout(*TWO[::-1])),
                 ([{"text": "Second", "page": 2}], layout(*TWO), layout(TWO[1])),
                 ([{"text": "text", "times": 2}], layout(ONE), layout(ONE, ONE))],
    "not_contains": [([{"text": "First", "page": 2}], layout(*TWO), layout(*TWO[::-1])),
                     ([{"text": "First", "page": 2}], layout(*TWO), layout(ONE))],
    "contains_matches": [([{"pattern": r"(Some|More) text", "count": 2}], layout(ONE), layout(ONE[:1])),
                         ([{"pattern": r"(Some|More) text", "count": 2}], layout(ONE), layout(ONE, ONE))],
    "kept_together": [([["Some text", "More text"]], layout(ONE), layout(ONE[:1], ONE[1:])),
                      ([["Some text", "More text"]], layout(ONE), layout(ONE, ONE[:1])),
                      ([["Some text", "More text"]], layout(ONE), layout(*TWO))],
    "unbroken": [(["Some text"], layout(ONE), layout([(40, 100, "Some"), (40, 120, "text")])),
                 (["Some text"], layout(ONE), layout([*ONE, (40, 200, "Some"), (40, 220, "text")])),
                 (["Some text"], layout(ONE), layout(*TWO))],
    "answer_area": [([{"name": "F1", "encloses": "Some text", "page": 1, "height_pt": 40}],
                     layout(ONE, areas=[AREA]), layout(ONE, areas=[{**AREA, "rect": [30, 130, 300, 170]}])),
                    ([{"name": "F1", "encloses": "Some text"}], layout(ONE, areas=[AREA]), layout(ONE)),
                    ([{"name": "F1", "encloses": "Some text", "page": 1}],
                     layout(ONE, areas=[AREA]), layout(TWO[0], ONE, areas=[{**AREA, "page": 1}])),
                    ([{"name": "F1", "encloses": "Some text", "height_pt": {"max": 45}}],
                     layout(ONE, areas=[AREA]), layout(ONE, areas=[{**AREA, "rect": [30, 80, 300, 160]}]))],
}


def test_every_check_has_examples():
    assert set(EXAMPLES) == set(CHECKS)


@pytest.mark.parametrize("name, value, good, bad", [
    pytest.param(name, *example, id=f"{name}-{i}") for name, examples in EXAMPLES.items() for i, example in enumerate(examples)
])
def test_check(name, value, good, bad):
    check = CHECKS[name]
    check.validate(value)
    assert check.run(good, value) == []
    assert check.run(bad, value) != []


@pytest.mark.parametrize("name, value", [
    ("has_doc_id", 1), ("min_text_pt", "8"), ("min_text_pt", True), ("page_count", {"least": 1}), ("page_count", {"is": 1}),
    ("page_count", {}), ("contains", []), ("contains", [{"page": 1}]), ("contains", [{"text": "x", "pgae": 1}]),
    ("contains", [{"text": "x", "page": 0}]), ("contains", {"text": "x"}), ("contains", [{"text": " "}]),
    ("contains_matches", [{"pattern": "(", "count": 1}]), ("kept_together", ["a", "b"]), ("unbroken", "a"),
    ("cut_kinds", "h2"), ("answer_area", [{"name": "F", "encloses": "x", "height_pt": {"tall": 1}}]),
])
def test_wrong_values_are_refused(name, value):
    with pytest.raises(ValueError):
        CHECKS[name].validate(value)


OK = 'why = "x"\n[checks]\ncontains = [{ text = "x" }]\n'


def cases(tmp_path, toml, defaults=None):
    return parse(tmp_path / "doc.md", toml, {"min_text_pt": 8, "has_doc_id": True} if defaults is None else defaults)


def test_a_fixture_overrides_and_turns_off_defaults(tmp_path):
    [case] = cases(tmp_path, OK + "min_text_pt = 5\nhas_doc_id = false\n")
    assert case.checks == {"min_text_pt": 5, "contains": [{"text": "x"}]}


def test_a_case_per_cap_with_its_own_checks_and_known_failures(tmp_path):
    one, two = cases(tmp_path, OK + '[render]\nheight_caps = ["default", 900]\n[checks_at.900]\nmin_text_pt = 6\n'
                                    '[known_failure_at.900]\nhas_doc_id = "y"\n')
    assert (one.cap, one.checks["min_text_pt"], one.known_failure) == (None, 8, {})
    assert (two.cap, two.checks["min_text_pt"], two.known_failure) == (900, 6, {"has_doc_id": "y"})


@pytest.mark.parametrize("toml", [
    "why =", '[checks]\ncontains = [{ text = "x" }]', 'why = "x"', 'why = "x"\n[checks]\ncontains = false',
    OK + "max_end_whitespce_mm = 3\n", OK + "min_text_pt = true\n", "extra = 1\n" + OK, OK + "[render]\ncaps = [1]\n",
    OK + "[render]\nheight_caps = []\n", OK + "[render]\nheight_caps = [900, 900]\n", OK + "[render]\nheight_caps = [0]\n",
    OK + "[checks_at.900]\nmin_text_pt = 6\n", OK + '[known_failure_at.900]\nmin_text_pt = "y"\n',
    OK + '[known_failure]\nunbroken = "y"\n', OK + '[known_failure]\nmin_text_pt = ""\n',
])
def test_mistakes_in_a_toml_are_errors(tmp_path, toml):
    with pytest.raises(FixtureError):
        cases(tmp_path, toml)


def test_documents_and_tomls_come_in_pairs(tmp_path):
    (tmp_path / "doc.md").write_text("x")
    with pytest.raises(FixtureError, match="no doc.toml"):
        load(tmp_path)
    (tmp_path / "doc.toml").write_text(OK)
    assert len(load(tmp_path)) == 1
    (tmp_path / "other.toml").write_text(OK)
    with pytest.raises(FixtureError, match="other.toml"):
        load(tmp_path)


def test_default_checks_are_valid():
    assert default_checks()


def test_blank_is_measured_below_what_is_drawn():
    [page] = layout([(40, 100, 200, 300)]).pages
    assert page.blank_bottom_pt / MM == pytest.approx(100 / MM, abs=1)


def test_text_beside_the_footer_is_not_the_footer():
    [page] = layout([*ONE, (300, 380, "beside it")]).pages
    assert [s.text for s in page.footer] == [f"Ink Bridge · {DOC_ID} · Title"]
    assert "beside it" in page.text
