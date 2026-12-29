"""Protect URLs while notification text is sanitized."""

import re


def _protect_urls(content: str) -> tuple:
    """Extract and protect URLs from risk control processing."""
    if not content:
        return content, {}
    urls = re.findall(r'https?://[^\s\u4e00-\u9fff]+', content)
    url_map = {}
    protected = content
    for i, url in enumerate(urls):
        placeholder = f"__URL_PLACEHOLDER_{i}__"
        url_map[placeholder] = url
        protected = protected.replace(url, placeholder, 1)
    return protected, url_map


def _restore_urls(content: str, url_map: dict) -> str:
    """Restore protected URLs."""
    for placeholder, url in url_map.items():
        content = content.replace(placeholder, url)
    return content
