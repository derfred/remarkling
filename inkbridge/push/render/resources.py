"""The scripts and stylesheets that go into a page, from the files next to this one."""

from functools import cache
from pathlib import Path

HERE = Path(__file__).parent


@cache
def js(name: str) -> str:
    return (HERE / "js" / f"{name}.js").read_text()


@cache
def css(name: str) -> str:
    return (HERE / f"{name}.css").read_text()
