"""Every fixture through the real renderer (Chromium), and every check it asks for on the PDF.
See README.md to add one."""

import os
from functools import cache

import pytest

from .cases import load
from .checks import CHECKS
from .measure import chromium_available, render_document

CASES = load()


@cache
def layout_of(document, cap):
    return render_document(document, cap)[1]


@pytest.mark.parametrize("case, check", [
    pytest.param(case, name, id=f"{case.id}::{name}") for case in CASES for name in case.checks
])
def test_fixture(case, check):
    if not chromium_available():
        # A CI run that checked nothing must not be green.
        (pytest.fail if os.environ.get("CI") else pytest.skip)("Playwright Chromium not available")
    failures = CHECKS[check].run(layout_of(case.document, case.cap), case.checks[check])
    reason = case.known_failure.get(check)
    if reason and failures:
        pytest.xfail(f"{reason}: " + "; ".join(failures))
    if reason:
        pytest.fail(f"{check} passes now: take it out of [known_failure]")
    assert not failures, "\n".join(failures)
