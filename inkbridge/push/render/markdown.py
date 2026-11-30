"""Markdown -> HTML to render."""

from __future__ import annotations

import html as html_lib

from markdown_it import MarkdownIt

from .resources import css


def markdown_to_html(markdown: str, title: str) -> str:
    md = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": True}).enable(
        ["table", "strikethrough"]
    )
    body = md.render(markdown)
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html_lib.escape(title)}</title>"
        f"<style>{css("markdown")}</style></head><body>{body}</body></html>"
    )
