"""Single source for the share-summary paragraph used by web and notifications.

Resolution order (locked decision 4):
1. the share card's structured ``overview`` field;
2. the first paragraph under an Overview heading in the summary Markdown;
3. otherwise no paragraph (never fall back to the first paragraph).
"""

from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser
from typing import Any, Mapping, Optional

from .markdown_renderer import render_markdown_to_html

# ATX heading lines only (H2-H4 for the overview heading itself; range is
# checked separately). Fenced code blocks are skipped while scanning.
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
# Leading numbering such as "1.", "1、", "1)", "(1)", "第1章" style prefixes
# are stripped as punctuation/number runs before the overview check.
_LEADING_JUNK_RE = re.compile(
    r"^[\s0-9０-９一二三四五六七八九十\.、\)\]）】:：\-—–·•・*#_~`\"'“”‘’\(\[（【\u3000\ufe0f\u200d\u200c]+"
)
# After prefix stripping the whole title must be exactly one of these
# forms (a trailing colon is allowed): 概述 / Overview, or either word
# with the other in a parenthetical, e.g. 概述（Overview）.
_OVERVIEW_TITLE_RE = re.compile(
    r"^(?:概述|overview|概述\s*[（(]\s*overview\s*[）)]"
    r"|overview\s*[（(]\s*概述\s*[）)])\s*[:：]?\s*$",
    re.IGNORECASE,
)


class _ParagraphText(HTMLParser):
    """Collect visible text of the first rendered paragraph."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.started = False
        self.finished = False
        self.depth = 0
        self.parts = []

    def handle_starttag(self, tag, _attrs):
        if tag == "p" and not self.started:
            self.started = True
            self.depth = 1
        elif self.started and not self.finished and self.depth:
            if tag == "br":
                self.parts.append("\n")
            elif tag == "p":
                self.depth += 1

    def handle_endtag(self, tag):
        if self.started and not self.finished and tag == "p":
            self.depth -= 1
            if self.depth == 0:
                self.finished = True

    def handle_data(self, data):
        if self.started and not self.finished and self.depth:
            self.parts.append(data)

    def visible_text(self) -> str:
        lines = [
            re.sub(r"\s+", " ", line).strip()
            for line in "".join(self.parts).splitlines()
        ]
        return "\n".join(line for line in lines if line).strip()


def _strip_heading_prefix(text: str) -> str:
    cleaned = text.strip().rstrip("#").strip()
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    # Variation selectors and joiners trail many emoji (e.g. the map emoji
    # is base char + U+FE0F); they are invisible and never part of a title.
    cleaned = cleaned.replace("\ufe0f", "").replace("\u200d", "").replace("\u200c", "")
    # Drop leading emoji/symbols and numbering repeatedly, e.g.
    # "📌 1. 概述（Overview）" -> "概述（Overview）".
    while True:
        stripped = cleaned.lstrip()
        stripped = _LEADING_JUNK_RE.sub("", stripped, count=1)
        if stripped and unicodedata.category(stripped[0]).startswith("S"):
            stripped = stripped[1:]
        if stripped == cleaned:
            return stripped.strip()
        cleaned = stripped


def _is_overview_heading(line: str) -> bool:
    match = _HEADING_RE.match(line)
    if not match:
        return False
    level = len(match.group(1))
    if not 2 <= level <= 4:
        return False
    title = _strip_heading_prefix(match.group(2))
    return bool(_OVERVIEW_TITLE_RE.match(title))


def _visible_paragraph(markdown: str) -> str:
    if not markdown.strip():
        return ""
    parser = _ParagraphText()
    parser.feed(render_markdown_to_html(markdown))
    parser.close()
    return parser.visible_text()


def extract_overview_paragraph(summary_markdown: Any) -> str:
    """Return the first paragraph under an Overview heading, or ""."""
    if not isinstance(summary_markdown, str) or not summary_markdown:
        return ""
    lines = summary_markdown.splitlines()
    in_fence = False
    for index, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or not _is_overview_heading(line):
            continue
        block: list[str] = []
        for following in lines[index + 1:]:
            if _HEADING_RE.match(following):
                break
            if not following.strip():
                if block:
                    break
                continue
            block.append(following)
        return _visible_paragraph("\n".join(block)) if block else ""
    return ""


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
