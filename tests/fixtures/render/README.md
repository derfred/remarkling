# Render fixtures

Documents that `tests/test_render_layout.py` pushes through `render.render_tall_pdf` and checks the
PDF of: every page as wide as the tablet's, no blank stretch at the bottom of a page, text at the
size it was written at, nothing lost or repeated across cuts.

They are made up. When a real document renders badly, don't add it here: copy its *shape* (the
elements, how long its lines and words are, how it is nested) into a new fixture with invented text.

Each fixture ends with the marker `END-OF-FIXTURE`, which must come out on the last page.

To look at them: `uv run python tests/rendercheck.py` writes each one's PDF and a PNG per page
to `.render-out/` (or the directory given).
