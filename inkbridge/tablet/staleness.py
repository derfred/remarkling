"""Saying so when an answer is older than it should be.

While the cloud refuses to be asked (its rate limit), reading goes on with the last state seen. That
happens deep inside a request, so it is noted here, and whoever answers the request (the HTTP app, an
MCP tool) reads the notes and marks the answer.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

WHY = "the reMarkable cloud's rate limit is reached; newer changes may be missing"

_notes: ContextVar[list[float] | None] = ContextVar("stale_notes", default=None)


@contextmanager
def watch() -> Iterator[None]:
    """Collect the notes of what runs inside."""
    token = _notes.set([])
    try:
        yield
    finally:
        _notes.reset(token)


def note(age_s: float) -> None:
    """The answer being made is from a state `age_s` seconds old."""
    notes = _notes.get()
    if notes is not None:
        notes.append(time.time() - age_s)


def as_of() -> str | None:
    """When the oldest state noted was current (ISO, UTC); None if nothing was noted."""
    notes = _notes.get()
    if not notes:
        return None
    return datetime.fromtimestamp(min(notes), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def marked(out: dict[str, Any]) -> dict[str, Any]:
    """A JSON answer, with "stale" if it is from an older state."""
    at = as_of()
    return {**out, "stale": {"as_of": at, "why": WHY}} if at else out
