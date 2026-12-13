"""Render a task source value as a link only for http and https.

Other values stay visible as plain text. Callers that show a source on a
view page or export page use this helper instead of writing href directly.
"""

import html
import unicodedata
from urllib.parse import urlsplit

_ALLOWED_SOURCE_SCHEMES = frozenset({"http", "https"})


def is_http_source_url(source_url: object) -> bool:
    """Return True when source_url is an absolute http or https URL."""
    if not isinstance(source_url, str) or not source_url:
        return False
    if any(char.isspace() or unicodedata.category(char) == "Cc" for char in source_url):
        return False
    try:
        parsed = urlsplit(source_url)
        hostname = parsed.hostname
        parsed.port  # Access validates the port.
    except ValueError:
        return False
    return parsed.scheme.lower() in _ALLOWED_SOURCE_SCHEMES and bool(parsed.netloc) and bool(hostname)


def render_source_link_html(
    source_url: object,
    label: str,
    *,
    extra_attributes: str = 'rel="noopener"',
) -> str:
    """Return an anchor for http(s) sources, otherwise escaped plain text.

    An empty source returns an empty string so callers can omit the row.
    """
    if source_url is None:
        return ""
    if not isinstance(source_url, str):
        source_url = str(source_url)
    if not source_url:
        return ""
    safe_label = html.escape(label, quote=True)
    safe_source = html.escape(source_url, quote=True)
    if is_http_source_url(source_url):
        attributes = f" {extra_attributes}" if extra_attributes else ""
        return f'<a href="{safe_source}"{attributes}>{safe_label}</a>'
    return f'<span class="source-link-text">{safe_source}</span>'
