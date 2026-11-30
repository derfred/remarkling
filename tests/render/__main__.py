"""Look at how documents come out: writes a PDF and a PNG per page, and prints the checks that fail.

    uv run python tests/render [--out DIR] [--cap PX] [DOCUMENT ...]

Without documents, every fixture with its own checks and caps. A document outside fixtures/ gets the
checks in defaults.toml.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[0:0] = [str(ROOT), str(ROOT / "tests")]

from render.cases import FIXTURES, Case, default_checks, load  # noqa: E402
from render.checks import CHECKS  # noqa: E402
from render.measure import render_document  # noqa: E402

import pymupdf  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(prog="tests/render", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("documents", nargs="*", type=Path, metavar="DOCUMENT")
    parser.add_argument("--out", type=Path, default=Path(".render-out"))
    parser.add_argument("--cap", type=int, help="cut pages at this height in px (documents outside fixtures/)")
    args = parser.parse_args()

    cases = load()
    if args.documents:
        picked = []
        for d in (d.resolve() for d in args.documents):
            picked += ([c for c in cases if c.document == d] if d.parent == FIXTURES
                       else [Case(d, args.cap, {k: v for k, v in default_checks().items() if v is not False}, {})])
        cases = picked
    args.out.mkdir(parents=True, exist_ok=True)
    bad = False
    for case in cases:
        pdf, layout = render_document(case.document, case.cap)
        name = case.document.stem + (f"-cap{case.cap}" if case.cap else "")
        (args.out / f"{name}.pdf").write_bytes(pdf)
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            for i, page in enumerate(doc, 1):
                page.get_pixmap(dpi=72).save(args.out / f"{name}-{i}.png")
        print(f"{case.id}: {len(layout.pages)} page(s), cuts {layout.cuts}")
        for check, value in case.checks.items():
            for failure in CHECKS[check].run(layout, value):
                known = case.known_failure.get(check)
                bad = bad or not known
                print(f"  {'known' if known else 'FAIL'}  {check}: {failure}")
    print(f"-> {args.out}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
