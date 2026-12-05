"""When strokes were written: estimates inside the window the cloud allows.

The tablet records no time per stroke, only their order. What is known is a window per batch (the
strokes first seen together on a page): written after the page's previous change and before its
latest, both by the tablet's clock (see strokes.py). A strategy places each stroke of a batch in it.
Strategies are named, so estimates say which one made them and can be made again with another
(`inkbridge strokes retime`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from ..document.scene import StrokeRecord
from ..errors import BadRequest


@dataclass(frozen=True)
class Batch:
    start: float  # written after this (epoch seconds)
    end: float  # and before this; start <= end
    strokes: Sequence[StrokeRecord]  # in the order they were written


class Strategy(Protocol):
    name: str

    def estimate(self, batch: Batch) -> list[tuple[float, float]]:
        """(t_start, t_end) per stroke of the batch, in its order, inside its window."""
        ...


class Uniform:
    """The window cut into equal slots, one per stroke, in order. Knows nothing of how long a stroke
    takes or of pauses: the simplest guess, and right on average."""

    name = "uniform"

    def estimate(self, batch: Batch) -> list[tuple[float, float]]:
        n = len(batch.strokes)
        if not n:
            return []
        slot = (batch.end - batch.start) / n
        return [(batch.start + i * slot, batch.start + (i + 1) * slot) for i in range(n)]


STRATEGIES: dict[str, Strategy] = {s.name: s for s in (Uniform(),)}
DEFAULT = "uniform"


def strategy(name: str | None = None) -> Strategy:
    try:
        return STRATEGIES[name or DEFAULT]
    except KeyError:
        raise BadRequest(f"unknown timing strategy {name!r}; there are {', '.join(STRATEGIES)}") from None
