"""What a caller did wrong, whichever way it came in. server/app.py says which HTTP status each is."""

from __future__ import annotations


class NotFound(LookupError):
    """No such document, page or version: HTTP 404."""


class Conflict(Exception):
    """The request cannot be applied to what is there now: HTTP 409."""


class Ambiguous(Conflict):
    """More than one document fits the name."""


class BadRequest(ValueError):
    """HTTP 400."""
