"""The recognizer interface: what turns ink into transcripts, and the wire format an HTTP one uses.

The bridge ships one recognizer, the default HTTP one (http_recognizer.HttpRecognizer, selected by
TRANSCRIBER_URL), and a deployment can add its own with `Settings.transcriber`
("TRANSCRIBER=module:attr", see transcribe.load_recognizer); the poller then has it read pages whose
ink is new. A recognizer may run a model in-process or call one elsewhere over HTTP: the interface
does not care, and nothing here is about models.

A recognizer reads a whole page as of one ink version (`PageJob`) and answers with one `Reading` per
transcript kind it writes. The bridge stores each reading keyed by that ink, so reading the same ink
again overwrites, and older ink goes stale for readers (see transcripts.py).

`job_to_dict`/`readings_from_json` are the wire helpers of the HTTP contract (protocol version
PROTOCOL): what http_recognizer sends as the "job" part and reads back as "readings".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable

# One sample of a stroke: x, y, pressure, speed, width, direction (as the reader's "strokes" gives them).
Point = tuple[float, float, float, float, float, float]
# A rectangle of a highlight: x0, y0, x1, y1.
Rect = tuple[float, float, float, float]


@dataclass
class StrokeItem:
    """One live pen item of a page, in .rm units. The items of `PageJob.strokes` are in write order:
    by first-seen time, then the tablet's own order (the item ID's counter)."""

    item_id: str  # "<author>:<counter>", stable across syncs
    kind: str  # "stroke" | "highlight"
    tool: int  # rmscene Pen; 0 for a highlight
    color: str  # rmscene PenColor name
    rgba: list[int] | None  # [r, g, b, a], if the page gives a colour the palette lacks
    rgb: list[float] | None  # the palette colour, when there is no rgba
    thickness: float
    hidden: bool  # on a hidden layer
    anchor: str | None  # ID of the text character its group hangs from
    bbox: tuple[float, float, float, float]  # x0, y0, x1, y1
    points: list[Point] | None  # per sample, for a stroke
    rects: list[Rect] | None  # per rectangle, for a highlight
    text: str | None  # the highlighted text
    ink: str  # the .rm hash the item was first seen in
    at: float  # when the bridge first saw it (not pen time)
    origin: str  # sync | import


@dataclass
class PageJob:
    """One page of one document, as of its strokes file `ink`: what a recognizer reads."""

    rm_uuid: str
    page_id: str
    page: int | None  # the page's number, None if it is not in the document's page order
    ink: str  # the page's current .rm hash: the version this job reads
    since_ink: str | None  # the ink this page's kinds were last read at, if ever
    width: float  # the rendered page's size, in points (the image's coordinate space); 0 if it can no longer be rendered
    height: float
    unit_scale: float  # .rm units -> points of the rendered page: pt = unit * unit_scale + unit_origin
    unit_origin: tuple[float, float]  # where the .rm space's origin sits on the page, in points
    strokes: list[StrokeItem]  # the page's live pen items (erased ones are not included), in .rm units
    print_text: str  # the printed text of the page (of the PDF/EPUB behind it), "" if none or not indexed
    typed: str  # text typed on the page, "" if none or not indexed
    highlights: list[str]  # the page's highlighted passages
    image: bytes | None  # the page as a PNG, ink included; None if the page can no longer be rendered
    meta: dict[str, Any] = field(default_factory=dict)  # the document's info (title, location, tags, context, ...)


@dataclass
class Reading:
    """What a recognizer read of a page: one transcript row per kind."""

    kind: str = "text"
    text: str = ""
    data: Any = None  # anything the recognizer adds; kept with the text


@runtime_checkable
class Recognizer(Protocol):
    """Turns a page's ink into readings.

    `kinds` are the transcript kinds `read` writes. A page is due to be read again when any of them
    has no transcript at the page's current ink; `read` is expected to answer with all of them.
    """

    name: str  # kept as the transcripts' author
    kinds: tuple[str, ...]

    async def read(self, job: PageJob) -> list[Reading]: ...


# The version of the job JSON an HTTP recognizer receives (see http_recognizer).
PROTOCOL = 1


def job_to_dict(job: PageJob) -> dict[str, Any]:
    """A PageJob as the JSON of the "job" part of an HTTP recognizer's request: everything but the
    image (sent as its own part), plus the protocol version."""
    d = asdict(job)
    d.pop("image", None)
    d["protocol"] = PROTOCOL
    return d


def readings_from_json(body: Any) -> list[Reading]:
    """The "readings" of an HTTP recognizer's answer: `{"readings": [{"kind", "text", "data"?}]}`.
    Anything else is a protocol error (ValueError)."""
    if not isinstance(body, dict) or not isinstance(body.get("readings"), list):
        raise ValueError(f'not a {{"readings": [...]}} answer: {str(body)[:200]}')
    out = []
    for item in body["readings"]:
        if (not isinstance(item, dict) or not isinstance(item.get("kind"), str)
                or not isinstance(item.get("text", ""), str)):
            raise ValueError(f"not a reading: {str(item)[:200]}")
        out.append(Reading(kind=item["kind"], text=item.get("text", ""), data=item.get("data")))
    return out
