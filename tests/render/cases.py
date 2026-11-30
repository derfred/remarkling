"""Reading the fixtures: a document (.html or .md) in fixtures/ and, next to it, the .toml with its checks."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .checks import CHECKS

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
DOCUMENT_SUFFIXES = (".html", ".md")


class FixtureError(Exception):
    pass


@dataclass
class Case:
    """One document, rendered with one height cap, and what to check."""

    document: Path
    cap: int | None  # px; None is the renderer's own
    checks: dict
    known_failure: dict[str, str]  # check -> why it fails

    @property
    def id(self) -> str:
        return self.document.stem + (f"[cap={self.cap}]" if self.cap else "")


def _validate_checks(where: str, checks: dict) -> dict:
    for name, value in checks.items():
        if name not in CHECKS:
            raise FixtureError(f"{where}: no check called {name!r}")
        if value is False:  # turned off
            continue
        try:
            CHECKS[name].validate(value)
        except ValueError as e:
            raise FixtureError(f"{where}: {name}: {e}") from None
    return checks


def default_checks() -> dict:
    data = tomllib.loads((HERE / "defaults.toml").read_text())
    if set(data) != {"checks"}:
        raise FixtureError("defaults.toml: expected only [checks]")
    return _validate_checks("defaults.toml", data["checks"])


def parse(document: Path, toml: str, defaults: dict) -> list[Case]:
    where = document.with_suffix(".toml").name
    try:
        data = tomllib.loads(toml)
    except tomllib.TOMLDecodeError as e:
        raise FixtureError(f"{where}: {e}") from None
    if unknown := set(data) - {"why", "render", "checks", "checks_at", "known_failure", "known_failure_at"}:
        raise FixtureError(f"{where}: unknown {sorted(unknown)}")
    why = data.get("why")
    if not isinstance(why, str) or not why.strip():
        raise FixtureError(f"{where}: say why the fixture is there (why = ...)")
    if unknown := set(data.get("render", {})) - {"height_caps"}:
        raise FixtureError(f"{where}: [render]: unknown {sorted(unknown)}")
    caps = data.get("render", {}).get("height_caps", ["default"])
    if not caps or not all(c == "default" or (type(c) is int and c > 0) for c in caps) or len(set(caps)) < len(caps):
        raise FixtureError(f"{where}: height_caps must be different numbers of px, or \"default\"")
    own = _validate_checks(where, data.get("checks", {}))
    if not (own.get("contains") or own.get("contains_matches")):
        raise FixtureError(f"{where}: needs a contains or contains_matches")
    for table in ("checks_at", "known_failure_at"):
        if unknown := set(data.get(table, {})) - {str(c) for c in caps}:
            raise FixtureError(f"{where}: [{table}]: {sorted(unknown)} not among height_caps")
    cases = []
    for cap in caps:
        extra = _validate_checks(f"{where}: [checks_at.{cap}]", data.get("checks_at", {}).get(str(cap), {}))
        checks = {k: v for k, v in {**defaults, **own, **extra}.items() if v is not False}
        known = {**data.get("known_failure", {}), **data.get("known_failure_at", {}).get(str(cap), {})}
        for name, reason in known.items():
            if name not in checks or not isinstance(reason, str) or not reason.strip():
                raise FixtureError(f"{where}: [known_failure]: {name!r} must be a check that is run, with a reason")
        cases.append(Case(document, None if cap == "default" else cap, checks, known))
    return cases


def load(directory: Path = FIXTURES) -> list[Case]:
    defaults = default_checks()
    files = sorted(p for p in directory.iterdir() if p.is_file())
    documents = [p for p in files if p.suffix in DOCUMENT_SUFFIXES]
    stems = [p.stem for p in documents]
    if len(set(stems)) < len(stems):
        raise FixtureError(f"{directory}: two documents with the same name")
    for p in files:
        if p.suffix == ".toml" and p.stem not in stems:
            raise FixtureError(f"{p.name}: no document next to it")
        if p.suffix not in (*DOCUMENT_SUFFIXES, ".toml"):
            raise FixtureError(f"{p.name}: neither a document nor a .toml")
    cases = []
    for d in documents:
        toml = d.with_suffix(".toml")
        if not toml.exists():
            raise FixtureError(f"{d.name}: no {toml.name} next to it")
        cases += parse(d, toml.read_text(), defaults)
    if not cases:
        raise FixtureError(f"{directory}: no fixtures")
    return cases
