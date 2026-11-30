"""How rendered documents come out: every fixture in tests/fixtures/render goes through the real renderer
(Chromium) and its PDF is measured. See tests/fixtures/render/README.md to add one."""

import pytest

from inkbridge.push import render
from rendercheck import END_MARK, FOOTER_PT, chromium_available, fixture_html, fixtures, measure, render_fixture

pytestmark = pytest.mark.skipif(not chromium_available(), reason="Playwright Chromium not available")

PAGE_WIDTH_PT = render.VIEWPORT_WIDTH_PX * render.PT_PER_PX
MM = 72 / 25.4
# The body's bottom padding (PRINT_CSS) is room left on purpose under the footer; a little more for rounding.
LAST_PAGE_BLANK_PT = 46 * MM
# Above a cut: the cut margin and the space between two blocks.
CUT_PAGE_BLANK_PT = 25 * MM
# Fixtures with a block that sets its own width: nothing can wrap it, so the whole page is shrunk.
SHRINKS = {"fixed_width"}


@pytest.fixture(params=fixtures(), ids=lambda p: p.name)
def fixture(request):
    return request.param


async def test_fixture_fills_its_pages(fixture):
    pdf, cuts, _ = await render_fixture(fixture)
    layout = measure(pdf)
    assert len(layout.pages) == len(cuts) + 1
    for i, page in enumerate(layout.pages):
        last = i == len(layout.pages) - 1
        assert page.width_pt == pytest.approx(PAGE_WIDTH_PT, abs=1)
        assert page.text_right_pt <= page.width_pt
        # A blank stretch at the bottom means the page was measured at one size and drawn at another.
        assert page.blank_bottom_pt <= (LAST_PAGE_BLANK_PT if last else CUT_PAGE_BLANK_PT), (
            f"page {i + 1} of {len(layout.pages)}: {page.blank_bottom_pt:.0f} pt blank at the bottom of {page.height_pt:.0f}")
    assert END_MARK in layout.texts[-1]


async def test_fixture_text_keeps_its_size(fixture):
    pdf, _, _ = await render_fixture(fixture)
    footer = measure(pdf).footer_pt
    if fixture.stem in SHRINKS:
        assert footer < FOOTER_PT - 0.5
    else:
        # Wide content wraps instead of making Chromium shrink the page to fit.
        assert footer == pytest.approx(FOOTER_PT, abs=0.1)


@pytest.mark.parametrize("cap", [1500, 2000, 2500, 3000, 4000])
@pytest.mark.parametrize("block_width", [500, 1100], ids=["fits", "too-wide"])
async def test_cuts_lose_or_repeat_no_line(monkeypatch, cap, block_width):
    # Each cap puts the cuts somewhere else; too-wide also shrinks the pages to fit.
    monkeypatch.setattr(render, "HEIGHT_CAP_PX", cap)
    wide = f"<div style='width: {block_width}px; border: 1px solid #000'>a block of its own width</div>"
    lines = "".join(f"<p>Line {i} of filler text.</p>" for i in range(150))
    pdf, cuts, _ = await render.render_tall_pdf("rm-test00", "Wide", html=f"<h1>Wide</h1>{wide}{lines}<p>{END_MARK}</p>")
    layout = measure(pdf)
    assert len(layout.pages) == len(cuts) + 1
    text = "".join(layout.texts)
    assert all(text.count(f"Line {i} of filler text.") == 1 for i in range(150))
    assert END_MARK in layout.texts[-1]
    for page in layout.pages[:-1]:
        assert page.blank_bottom_pt <= CUT_PAGE_BLANK_PT
        assert page.height_pt <= cap * render.PT_PER_PX + 1


def test_fixtures_are_html_or_markdown():
    assert fixtures() and all("<" in fixture_html(p) for p in fixtures())
