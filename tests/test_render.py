import pymupdf
import pytest

from inkbridge.push import render
from inkbridge.tablet import naming
from rmfixtures import sample_pdf


def cuts(height, cap=1000, **marks):
    return [(c.at, c.by) for c in render.plan_cuts(render.Marks(height, **marks), cap)]


def test_short_content_is_one_page():
    assert cuts(900, h2=[100, 500]) == []


def test_cuts_at_last_h2_before_cap():
    assert cuts(2500, h2=[300, 900, 1400, 2100]) == [(900, "h2"), (1400, "h2"), (2100, "h2")]


def test_hard_cut_at_cap_without_marks():
    assert cuts(2500) == [(1000, "cap"), (2000, "cap")]


def test_page_breaks_cut_even_when_short():
    assert cuts(900, hard=[400]) == [(400, "page")]
    assert cuts(2600, hard=[1200], h2=[700]) == [(700, "h2"), (1200, "page"), (2200, "cap")]


def test_prefer_beats_a_later_heading_in_the_second_half():
    assert cuts(1500, prefer=[600], h2=[950]) == [(600, "prefer")]


def test_a_mark_in_the_first_half_only_when_nothing_better():
    # the h2 in the second half wins over a prefer early on the page
    assert cuts(1500, prefer=[200], h2=[950]) == [(950, "h2")]
    assert cuts(1500, prefer=[200], gap=[100]) == [(200, "prefer"), (1200, "cap")]


def test_never_cuts_inside_an_avoid_box():
    assert cuts(1500, h2=[950], gap=[800], avoid=[[900, 1100]]) == [(800, "gap")]
    # nothing usable: cut at the top of the box instead of through it
    assert cuts(1500, avoid=[[700, 1200]]) == [(700, "cap")]
    # a box taller than a page has to be cut
    assert cuts(2500, avoid=[[100, 2400]]) == [(1000, "cap"), (2000, "cap")]


def read_id(pdf):
    import io

    import pikepdf

    with pikepdf.open(io.BytesIO(pdf)) as doc:
        return str(doc.docinfo[render.ID_KEY])


def test_stamp_id():
    assert read_id(render.stamp_id(sample_pdf(), "rm-abc234", "Title")) == "rm-abc234"


def test_answer_areas_are_placed_on_their_pages():
    areas = [{"name": "F1", "rect": [10, 100, 110, 200]}, {"name": "F2", "rect": [10, 900, 110, 1100]},
             {"name": "", "rect": [0, 0, 1, 1]}]
    m = render.CUT_MARGIN_PX * 0.75
    assert render.place_areas(areas, render.PagePlan(1500, [render.Cut(1000.0, "cap")])) == [
        {"name": "F1", "page": 0, "rect": [7.5, 75.0, 82.5, 150.0]},
        {"name": "F2", "page": 0, "rect": [7.5, 675.0, 82.5, 750.0]},
        {"name": "F2", "page": 1, "rect": [7.5, m, 82.5, m + 75.0]},
    ]


def test_passthrough_keeps_pages_and_adds_footer():
    out = render.passthrough_pdf(sample_pdf(), "rm-abc234", "Spec")
    doc = pymupdf.open(stream=out, filetype="pdf")
    assert doc.page_count == 1 and "rm-abc234" in doc[0].get_text()
    assert read_id(out) == "rm-abc234"


def test_titles_and_ids():
    assert naming.tablet_title("Spec", "rm-abc234") == "Spec · rm-abc234"


def test_markdown_to_html_renders_tables():
    html = render.markdown_to_html("# T\n\n| a | b |\n|---|---|\n| 1 | 2 |\n", "T")
    assert "<table>" in html and "<h1>T</h1>" in html


def _window(text: str, height: float) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=510, height=height)
    page.insert_text((40, 40), text)
    return doc.tobytes()


def test_stack_windows_makes_one_pdf_with_margins_at_the_cuts():
    plan = render.PagePlan(600, [render.Cut(300, "cap"), render.Cut(500, "cap")])
    out = pymupdf.open(stream=render.stack_windows([_window("one", 300), _window("two", 200), _window("three", 100)], plan),
                       filetype="pdf")
    assert out.page_count == 3
    margin = render.CUT_MARGIN_PX * render.PT_PER_PX
    assert [p.rect.height for p in out] == pytest.approx([300 + margin, 200 + 2 * margin, 100 + margin])
    assert [p.get_text().strip() for p in out] == ["one", "two", "three"]
    assert out[1].search_for("two")[0].y0 > 30  # the content sits below the top margin


def test_cut_at_the_cap_moves_up_to_between_lines():
    # 20 px lines of text on 24 px; the cap falls inside one of them
    lines = [[i * 24 + 2, i * 24 + 22] for i in range(100)]
    [first, *_] = cuts(2400, lines=lines)
    assert first == (984, "cap")  # halfway between 982 and 986
    # side by side with other lines: where neither column has one
    other = [[i * 48 + 10, i * 48 + 36] for i in range(50)]
    assert cuts(2400, lines=lines + other)[0] == (960, "cap")


def test_a_mark_inside_a_line_is_not_cut_at():
    assert cuts(1500, gap=[800, 900], lines=[[890, 910]])[0] == (800, "gap")


def test_lines_that_all_overlap_still_get_a_cut():
    assert [by for _, by in cuts(2500, lines=[[i * 10, i * 10 + 12] for i in range(250)])] == ["cap", "cap"]


def test_freeze_css():
    css = """/* @media x { */ @page { size: A4; @top-left { content: "x" } } @page:first{margin:0}
      .h-50vh, .h-\\[50vh\\] { height: 50vh; margin: -10dvh calc(1px + .5vw) } p { width: 3vhx }
      @media (max-width: 600px) { a { top: 0 } } @media print { b { top: 0 } }"""
    assert render.media_queries(css) == ["(max-width: 600px)", "print"]
    out = " ".join(render.freeze_css(css, {"(max-width: 600px)": False, "print": True}).split())
    assert out == (".h-50vh, .h-\\[50vh\\] { height: 450px; margin: -90px calc(1px + 3.4px) } p { width: 3vhx } "
                   "@media not all { a { top: 0 } } @media all { b { top: 0 } }")


def test_a_plan_of_shrunk_content():
    plan = render.PagePlan(2000, [render.Cut(1200, "h2")], scale=0.5)
    assert plan.print_width_px == 1360
    assert plan.windows == [(0.0, 1200), (1200, 2000.0)]
    assert plan.cuts_mm() == pytest.approx([1200 / 2 / render.PX_PER_MM])
    margin = render.CUT_MARGIN_PX * render.PT_PER_PX
    assert plan.place([100, 1100, 200, 1300]) == [(0, [37.5, 412.5, 75.0, 450.0]), (1, [37.5, margin, 75.0, margin + 37.5])]


def test_marks_are_those_the_browser_measured():
    with pytest.raises(ValueError, match="gaps"):
        render.Marks.from_page({"height": 1, "gaps": []})


def test_obstacles():
    o = render.Obstacles(lines=[[100, 120], [124, 144], [300, 320]], boxes=[[280, 400], [0, 2000]], cap=1000)
    assert o.blocks(110) and o.blocks(130) and o.blocks(350)
    assert not o.blocks(122) and not o.blocks(200)  # between lines; the box taller than a page does not count
    assert o.clear_above(200, 0) == 200  # already clear
    assert o.clear_above(130, 0) == 122  # halfway between two lines
    assert o.clear_above(350, 0) == 280  # the top of the box
    assert o.clear_above(310, 290) == 300  # nothing clear of the box below 290: clear of the line
    assert o.clear_above(110, 105) == 110  # nothing at all


async def test_content_that_changes_after_it_was_measured_is_logged(caplog):
    class Page:
        async def evaluate(self, script, *args):
            return {"height": 500, "width": 680} if "scrollWidth" in script else None

        async def pdf(self, **kw):
            return b"pdf"

    from inkbridge.push.render.page import print_windows

    assert await print_windows(Page(), render.Marks(500), render.PagePlan(500)) == [b"pdf"]
    assert not caplog.records
    await print_windows(Page(), render.Marks(400), render.PagePlan(400))
    assert "changed after it was measured" in caplog.text
