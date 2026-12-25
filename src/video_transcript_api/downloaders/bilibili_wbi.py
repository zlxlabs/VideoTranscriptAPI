"""Shared Bilibili WBI signing, request headers and key cache."""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Optional
from urllib.parse import urlencode

import requests

from ..utils.logging import setup_logger

logger = setup_logger("bilibili_wbi")

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
WBI_CACHE_SECONDS = 3600.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
_MIXIN_KEY_ORDER = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_WBI_KEYS: Optional[tuple[str, str]] = None
_WBI_KEYS_EXPIRES_AT = 0.0
_WBI_KEYS_FETCHED_AT = float("-inf")
_WBI_LOCK = threading.Lock()


def reset_wbi_shared_state() -> None:
    """Drop the process-wide WBI key cache."""
    global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT, _WBI_KEYS_FETCHED_AT
    with _WBI_LOCK:
        _WBI_KEYS = None
        _WBI_KEYS_EXPIRES_AT = 0.0
        _WBI_KEYS_FETCHED_AT = float("-inf")


def signed_wbi_params(params: dict, img_key: str, sub_key: str, *, wts: int) -> dict:
    """Return WBI parameters with the standard ``wts`` and ``w_rid`` fields."""
    mixin_source = img_key + sub_key
    mixin_key = "".join(mixin_source[index] for index in _MIXIN_KEY_ORDER)[:32]
    signed = dict(params)
    signed["wts"] = wts
    signed = {
        key: "".join(char for char in str(value) if char not in "!'()*")
        for key, value in signed.items()
    }
    query = urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def bilibili_headers(bvid: str, sessdata: Optional[str], buvid3: str) -> dict:
    """Build API headers carrying only SESSDATA and the anonymous buvid3 fingerprint."""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": f"https://www.bilibili.com/video/{bvid}",
        "Accept": "application/json, text/plain, */*",
    }
    anonymous = "buvid3=" + buvid3
    headers["Cookie"] = (
        f"SESSDATA={sessdata}; {anonymous}" if sessdata else anonymous
    )
    return headers


def fetch_wbi_keys(headers: dict) -> tuple[str, str]:
    """Return the cached WBI ``img_key``/``sub_key`` pair, refreshing once on expiry.

    The network call runs outside the cache lock; an older in-flight fetch never
    overwrites keys written by a newer fetch.
    """
    global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT, _WBI_KEYS_FETCHED_AT
    with _WBI_LOCK:
        now = time.monotonic()
        if _WBI_KEYS is not None and now < _WBI_KEYS_EXPIRES_AT:
            return _WBI_KEYS
        started_at = now
    response = requests.get(NAV_URL, headers=headers, timeout=10.0)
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
    with _WBI_LOCK:
        if _WBI_KEYS is None or started_at >= _WBI_KEYS_FETCHED_AT:
            _WBI_KEYS = keys
            _WBI_KEYS_FETCHED_AT = started_at
            _WBI_KEYS_EXPIRES_AT = time.monotonic() + WBI_CACHE_SECONDS
        else:
            keys = _WBI_KEYS
    return keys
