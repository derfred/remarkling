"""What a pushed document is called on the tablet: its title, and the doc ID after it."""

from __future__ import annotations

import re

ID_PATTERN = re.compile(r"\brm-[a-z2-7]{6}(?:\.\d+)?\b")
# What tablet_title() appends: " (2/3) · rm-abc123.2". Stripped from titles found in content, so a
# document exported from the tablet and pushed again does not carry its old ID in its new name.
_TABLET_SUFFIX = re.compile(r"(?:\s*\(\d+/\d+\))?\s*·\s*" + ID_PATTERN.pattern + r"\s*$")


def tablet_title(title: str, doc_id: str, part: int = 0, parts: int = 1) -> str:
    suffix = f" ({part}/{parts})" if parts > 1 else ""
    return f"{title}{suffix} · {doc_id}"


def id_from_title(name: str) -> str | None:
    m = ID_PATTERN.search(name)
    return m.group(0) if m else None


def clean_title(title: str | None) -> str | None:
    """A title as a person would give it: whitespace trimmed, no tablet ID suffix; None if empty."""
    title = _TABLET_SUFFIX.sub("", (title or "").strip()).strip()
    return title or None
