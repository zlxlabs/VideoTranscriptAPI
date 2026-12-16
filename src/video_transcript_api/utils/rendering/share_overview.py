"""Resolve the share-summary paragraph for web and notifications."""

from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser
from typing import Any, Mapping, Optional

from .markdown_renderer import render_markdown_to_html

_OVERVIEW_TITLE_RE = re.compile(
    r"(?:概述|overview|概述\s*[（(]\s*overview\s*[）)]"
    r"|overview\s*[（(]\s*概述\s*[）)])",
    re.IGNORECASE,
)
_HEADINGS = frozenset(f"h{level}" for level in range(1, 7))


def _is_overview_heading(title: str) -> bool:
    # Test before trimming each suffix: the closing parenthesis can belong
    # to a valid bilingual title rather than being decorative punctuation.
    title = title.strip()
    while title and (unicodedata.category(title[0])[0] in "MNPSZC" or title[0] in "一二三四五六七八九十"):
        title = title[1:]
    while title:
        if _OVERVIEW_TITLE_RE.fullmatch(title):
            return True
        if unicodedata.category(title[-1])[0] not in "MNPSZC":
            break
        title = title[:-1]
    return False


class _OverviewParser(HTMLParser):
    """Find the first nonempty paragraph in the first overview section."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.heading = None
        self.heading_parts = []
        self.in_section = False
        self.in_paragraph = False
        self.paragraph_parts = []
        self.result = ""
        self.finished = False

    def handle_starttag(self, tag, _attrs):
        if self.finished:
            return
        if tag in _HEADINGS:
            if self.in_section:
                self.finished = True
            elif tag in {"h2", "h3", "h4"}:
                self.heading = tag
                self.heading_parts = []
        elif self.in_section and tag == "p":
            self.in_paragraph = True
            self.paragraph_parts = []
        elif self.in_paragraph and tag == "br":
            self.paragraph_parts.append("\n")

    def handle_endtag(self, tag):
        if self.finished:
            return
        if tag == self.heading:
            self.in_section = _is_overview_heading("".join(self.heading_parts))
            self.heading = None
        elif tag == "p" and self.in_paragraph:
            lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(self.paragraph_parts).splitlines())
            self.result = "\n".join(line for line in lines if line)
            self.in_paragraph = False
            self.finished = bool(self.result)

    def handle_data(self, data):
        if self.heading:
            self.heading_parts.append(data)
        elif self.in_paragraph and not self.finished:
            self.paragraph_parts.append(data)


def extract_overview_paragraph(summary_markdown: Any) -> str:
    """Return the first paragraph under an Overview heading, or an empty string."""
    if not isinstance(summary_markdown, str) or not summary_markdown:
        return ""
    parser = _OverviewParser()
    parser.feed(render_markdown_to_html(summary_markdown))
    parser.close()
    return parser.result


def resolve_share_overview(
    summary_markdown: Any,
    share_card: Optional[Mapping[str, Any]] = None,
) -> str:
    """Resolve the share-summary paragraph: card overview, else heading."""
    if isinstance(share_card, Mapping):
        overview = share_card.get("overview")
        if isinstance(overview, str) and overview.strip():
            return re.sub(r"\s+", " ", overview).strip()
    return extract_overview_paragraph(summary_markdown)
