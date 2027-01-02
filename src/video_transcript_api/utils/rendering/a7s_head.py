"""A7s analytics head tag rendering helpers (pure leaf, no api imports)."""

from __future__ import annotations

import os
import re

from ..logging import setup_logger

_SITE_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HEAD_CLOSE_RE = re.compile(r"</head>", flags=re.IGNORECASE)
_logger = setup_logger("a7s")


def get_a7s_site_key() -> str:
    site_key = os.environ.get("A7S_SITE_KEY", "").strip()
    if site_key and not _SITE_KEY_RE.fullmatch(site_key):
        _logger.warning("A7S-SITE-KEY-INVALID")
        return ""
    return site_key


def render_a7s_head_snippet(site_key: str | None = None) -> str:
    if site_key is None:
        site_key = get_a7s_site_key()
    if not site_key or not _SITE_KEY_RE.fullmatch(site_key):
        return ""
    return (
        "<script>window.a7s=window.a7s||function(){(window.a7s.q=window.a7s.q||[]).push(arguments)};</script>\n"
        f'<script defer data-site="{site_key}" data-api="/api/event" '
        "data-scroll-depth data-outbound-links data-file-downloads "
        'data-form-submissions data-hash-routing src="/js/a7s.js"></script>'
    )


def inject_a7s_head(html: str, site_key: str | None = None) -> str:
    snippet = render_a7s_head_snippet(site_key)
    if not snippet:
        return html
    match = _HEAD_CLOSE_RE.search(html)
    if match is None:
        return html
    return html[: match.start()] + snippet + "\n" + html[match.start() :]
