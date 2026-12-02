# Render tests

Documents go through the real renderer (`render.render_tall_pdf`, with Chromium) and the PDF is checked. There
are no reference images: a check is a fact about the PDF, or a bound on something measured in it, so it does
not break when fonts or Chromium draw something a pixel off.

    tests/render/
      fixtures/      a document (.html or .md) and, next to it, a .toml with its checks
      defaults.toml  checks every fixture gets
      checks.py      what can be checked, a function each
      measure.py     PDF -> the facts the checks are about
      cases.py       reads the .toml files
      test_fixtures.py, test_checks.py

## Adding a fixture

Fixtures are made up. When a real document renders badly, don't add it here: copy its *shape* (the elements,
how long its lines and words are, how it is nested) into a new fixture with invented text.

```toml
why = "What went wrong once, or could"

[render]
height_caps = ["default", 900]   # rendered and checked with each; px; left out: only the default

[checks]
max_end_whitespace_mm = 30       # instead of the default's
right_margin_mm = false          # not checked here
contains = [
  { text = "Some text", page = "first", times = 1 },
]

[checks_at.900]                  # only with this cap
page_count = { min = 2 }

[known_failure]                  # or [known_failure_at.900]
unbroken = "why it fails"        # fails the test once the check passes
```

Every fixture needs `why` and a `contains` or `contains_matches`. Text nobody lists can disappear unnoticed,
so list what matters. A known failure covers everything in that check: a `contains` known to fail on one text
no longer tells about the others.

## Checks

| Check | Value |
|---|---|
| `pages_match_cuts`, `cuts_where_reported`, `within_height_cap`, `has_doc_id`, `text_within_page` | `true` |
| `no_sliced_lines` (a cut never goes through a line), `footer_not_alone`, `cheap_to_draw` (no soft masks or per-pixel shadings) | `true` |
| `page_count`, `page_width_pt`, `text_scale` (1 = not shrunk) | a number, `{ min, max }` or `{ is, tol }` |
| `max_end_whitespace_mm`, `max_cut_whitespace_mm` | most |
| `right_margin_mm`, `min_text_pt`, `min_contrast` (the last two: footer aside) | least |
| `cut_kinds` | `["page", ["prefer", "h2"]]`: each cut's kind, a list where several are fine |
| `contains` | `[{ text, page, times }]`; `page` (`"first"`, `"last"`, 1...) and `times` optional |
| `not_contains` | `[{ text, page }]` |
| `contains_matches` | `[{ pattern, count, each_once = true }]`: that many different matches |
| `kept_together` | `[["a", "b"]]`: on one page, and on no other |
| `unbroken` | `["text"]`: on one line wherever it appears |
| `answer_area` | `[{ name, encloses, page, height_pt }]` |

Text is compared without whitespace, so it is found however it was wrapped (a `pattern` sees one space instead).
An unknown check or option is an error. A new check needs an entry in `test_checks.py`, where each one is
shown to pass on one PDF and fail on another.

## Looking at them

`uv run python tests/render` writes each fixture's PDF and a PNG per page to `.render-out/` (`--out`) and
prints what fails. Given documents, only those; one from elsewhere gets the default checks (`--cap` cuts its
pages at a height): a quick way to see what is wrong with a real document.

Without Chromium the fixture tests are skipped, but in CI (`CI` set) they fail.
