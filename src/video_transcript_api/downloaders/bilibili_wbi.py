"""Shared Bilibili WBI key cache, request signing and browser-like headers.

Both the subtitle fast path and the ``playurl`` audio path sign their
requests with the same official WBI mixin key, so the key cache and signing
helper live here instead of in either consumer.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Optional
from urllib.parse import urlencode

import requests

from ..utils.logging import setup_logger
from ..utils.outbound_request_policy import (
    DOWNLOAD_CHUNK_SIZE,
    DownloadBudget,
    DownloadDeadlineExceeded,
    check_written_bytes,
)

logger = setup_logger("bilibili_wbi")

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
WBI_CACHE_SECONDS = 3600.0
# B 站 JSON 接口（nav / playurl）响应体上限。
JSON_BODY_MAX_BYTES = 2 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
MIXIN_KEY_ORDER = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

_WBI_KEYS: Optional[tuple[str, str]] = None
_WBI_KEYS_EXPIRES_AT = 0.0
_WBI_LOCK = threading.Lock()


def reset_wbi_key_cache() -> None:
    """Clear the process-wide WBI key cache (used by isolated unit tests)."""
    global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT
    with _WBI_LOCK:
        _WBI_KEYS = None
        _WBI_KEYS_EXPIRES_AT = 0.0


def bilibili_headers(
    bvid: str, *, sessdata: Optional[str] = None, buvid3: Optional[str] = None
) -> dict:
    """Build API headers; only SESSDATA is ever forwarded from a cookie string."""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": f"https://www.bilibili.com/video/{bvid}",
        "Accept": "application/json, text/plain, */*",
    }
    cookie_parts = []
    if sessdata:
        cookie_parts.append(f"SESSDATA={sessdata}")
    if buvid3:
        cookie_parts.append("buvid3=" + buvid3)
    if cookie_parts:
        headers["Cookie"] = "; ".join(cookie_parts)
    return headers


def signed_wbi_params(params: dict, img_key: str, sub_key: str, *, wts: int) -> dict:
    """Return WBI parameters with the standard ``wts`` and ``w_rid`` fields."""
    mixin_source = img_key + sub_key
    mixin_key = "".join(mixin_source[index] for index in MIXIN_KEY_ORDER)[:32]
    signed = dict(params)
    signed["wts"] = wts
    signed = {
        key: "".join(char for char in str(value) if char not in "!'()*")
        for key, value in signed.items()
    }
    query = urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def read_json_within_budget(
    url: str, *, headers: dict, budget: DownloadBudget, params: Optional[dict] = None
) -> dict:
    """GET a JSON API under one absolute ``DownloadBudget``.

    ``requests`` timeouts only bound the connect phase and the gap between
    two reads, so a slow-drip body could outlive the deadline.  The body is
    therefore streamed and the budget is checked around every chunk.
    """
    budget.ensure("bilibili")
    response = requests.get(
        url,
        params=params,
        headers=headers,
        stream=True,
        timeout=budget.request_timeout("bilibili"),
    )
    try:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
            budget.ensure("bilibili")
            if not chunk:
                continue
            check_written_bytes(
                "bilibili", len(body) + len(chunk), JSON_BODY_MAX_BYTES
            )
            body.extend(chunk)
            budget.ensure("bilibili")
    except requests.exceptions.Timeout as exc:
        raise DownloadDeadlineExceeded(
            "download-deadline-exceeded: source=bilibili stage=api_json"
        ) from exc
    finally:
        response.close()
    return json.loads(bytes(body))


def fetch_wbi_keys(
    bvid: str,
    *,
    sessdata: Optional[str] = None,
    buvid3: Optional[str] = None,
    timeout: float | tuple[float, float] = 10.0,
    budget: Optional[DownloadBudget] = None,
) -> tuple[str, str]:
    """Return cached WBI (img_key, sub_key), refreshing them when expired.

    With ``budget`` the nav request is streamed under that absolute deadline.
    """
    global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT
    if _WBI_KEYS is not None and time.monotonic() < _WBI_KEYS_EXPIRES_AT:
        return _WBI_KEYS
    headers = bilibili_headers(bvid, sessdata=sessdata, buvid3=buvid3)
    if budget is not None:
        payload = read_json_within_budget(NAV_URL, headers=headers, budget=budget)
    else:
        response = requests.get(NAV_URL, headers=headers, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    wbi_img = (payload.get("data") or {}).get("wbi_img") or {}
    img_url = wbi_img.get("img_url")
    sub_url = wbi_img.get("sub_url")
    if not isinstance(img_url, str) or not isinstance(sub_url, str):
        raise ValueError("WBI keys missing")
    img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
    if not img_key or not sub_key:
        raise ValueError("WBI keys empty")
    keys = (img_key, sub_key)
    if budget is not None:
        budget.ensure("bilibili")
    with _WBI_LOCK:
        _WBI_KEYS = keys
        _WBI_KEYS_EXPIRES_AT = time.monotonic() + WBI_CACHE_SECONDS
    return keys
