"""Pure-Python Bilibili WBI subtitle fast path and deterministic quality gates."""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import unicodedata
from collections import Counter
from typing import Optional
from urllib.parse import urlencode, urlparse

import requests

from ..transcriber.segments import parse_time_to_seconds
from ..utils.logging import setup_logger
from ..utils.outbound_request_policy import managed_request
from .bilibili_cookie import (
    extract_sessdata,
    get_cookiecloud_client,
    reset_cookiecloud_clients,
)
from .subtitle_types import SubtitleResult, sanitize_time_pair

logger = setup_logger("bilibili_subtitle")

_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_PLAYER_URL = "https://api.bilibili.com/x/player/wbi/v2"
_WBI_CACHE_SECONDS = 3600.0
_SUBTITLE_MAX_BYTES = 10 * 1024 * 1024
_USER_AGENT = (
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
_CJK_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_WORD_PATTERN = re.compile(r"[A-Za-z0-9]+(?:['\u2019-][A-Za-z0-9]+)*")
_MUSIC_MARK_PATTERN = re.compile(r"[\(【\[]\s*(?:music|音乐)\s*[\)】\]]|[♪♫♬♩♭♯]", re.IGNORECASE)
_CHINESE_LANGUAGES = {"zh-cn", "zh-hans", "zh-hant", "zh", "ai-zh"}
_ENGLISH_LANGUAGES = {"en", "en-us", "ai-en"}
_WBI_KEYS: Optional[tuple[str, str]] = None
_WBI_KEYS_EXPIRES_AT = 0.0
_WBI_LOCK = threading.Lock()


def reset_bilibili_subtitle_shared_state() -> None:
    """Reset process-wide subtitle state between isolated unit tests."""
    global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT
    with _WBI_LOCK:
        _WBI_KEYS = None
        _WBI_KEYS_EXPIRES_AT = 0.0
    reset_cookiecloud_clients()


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


def _is_ai_track(track: dict) -> bool:
    language = str(track.get("lan", "")).lower()
    ai_type = track.get("ai_type")
    return (
        language.startswith("ai-")
        or track.get("type") == 1
        or ai_type not in (None, 0, "0")
    )


def rank_subtitle_tracks(tracks: object, title: str) -> list[dict]:
    """Rank original-language CC/AI tracks, excluding translations."""
    if not isinstance(tracks, list):
        return []
    candidates = [track for track in tracks if isinstance(track, dict)]
    prefer_chinese = _CJK_PATTERN.search(title or "") is not None
    cc_languages = _CHINESE_LANGUAGES if prefer_chinese else _ENGLISH_LANGUAGES
    ai_languages = cc_languages if prefer_chinese else (
        _ENGLISH_LANGUAGES | {"ai-zh"}
    )
    language_order = (
        {"zh-cn": 0, "zh-hans": 0, "zh-hant": 1, "zh": 2, "ai-zh": 2}
        if prefer_chinese
        else {"en": 0, "en-us": 0, "ai-en": 0, "ai-zh": 1}
    )
    matching = []
    for track in candidates:
        language = str(track.get("lan", "")).lower()
        url = track.get("subtitle_url")
        if not isinstance(url, str) or not url or language not in language_order:
            continue
        if _is_ai_track(track):
            # Only explicitly tagged original-sound AI tracks; never translations.
            if track.get("ai_type") not in (0, "0") or language not in ai_languages:
                continue
        elif language not in cc_languages:
            continue
        matching.append(track)
    return sorted(
        matching,
        key=lambda track: (
            _is_ai_track(track),
            language_order[str(track.get("lan", "")).lower()],
        ),
    )


def select_subtitle_track(tracks: object, title: str) -> Optional[dict]:
    ranked = rank_subtitle_tracks(tracks, title)
    return ranked[0] if ranked else None


def validated_subtitle_url(url: str) -> Optional[str]:
    """Accept only HTTPS Bilibili/CDN hosts, including API protocol-relative URLs."""
    if url.startswith("//"):
        url = "https:" + url
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme.lower() != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or not any(
                hostname == suffix or hostname.endswith("." + suffix)
                for suffix in ("hdslb.com", "bilibili.com")
            )
        ):
            return None
        # Accessing port here rejects malformed values before any request is made.
        parsed.port
    except ValueError:
        return None
    return url


def _quality_text(text: str) -> str:
    without_music = _MUSIC_MARK_PATTERN.sub("", text)
    return "".join(
        char for char in without_music
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    )


def subtitle_quality_rejection(
    cues: list[dict], duration: float, language: str
) -> Optional[str]:
    """Return the failed M1--M4 gate name, or ``None`` for an accepted track."""
    text = "\n".join(cue["text"] for cue in cues)
    if not any(char.isalnum() for char in _quality_text(text)):
        return "M1_empty"

    if duration >= 60:
        minutes = duration / 60.0
        is_cjk = language.lower() in _CHINESE_LANGUAGES
        if is_cjk:
            density = len(_CJK_PATTERN.findall(text)) / minutes
            if density < 15:
                return "M2_cjk_density"
        else:
            density = len(_WORD_PATTERN.findall(text)) / minutes
            if density < 8:
                return "M2_word_density"

    if duration >= 180:
        end_times = [
            cue["end_time"] for cue in cues
            if isinstance(cue.get("end_time"), (int, float))
            and math.isfinite(cue["end_time"])
        ]
        max_end_time = max(end_times, default=0.0)
        if max_end_time > duration + 30:
            return "M3_out_of_bounds"
        if max_end_time / duration < 0.75:
            return "M3_truncated"
        intervals = sorted(
            (max(0.0, cue["start_time"]), min(duration, cue["end_time"]))
            for cue in cues
            if isinstance(cue.get("start_time"), (int, float))
            and isinstance(cue.get("end_time"), (int, float))
            and math.isfinite(cue["start_time"])
            and math.isfinite(cue["end_time"])
        )
        coverage = 0.0
        end = 0.0
        for start, stop in intervals:
            coverage += max(0.0, stop - max(start, end))
            end = max(end, stop)
        if coverage / duration < 0.50:
            return "M3_sparse"

    if len(cues) >= 10:
        normalized = [_quality_text(cue["text"]).casefold() for cue in cues]
        most_common = Counter(normalized).most_common(1)[0][1]
        if most_common / len(cues) > 0.5:
            return "M4_repetition"
    return None


def _parse_cues(payload: dict) -> list[dict]:
    body = payload.get("body")
    if not isinstance(body, list):
        return []
    cues = []
    for item in body:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        start_time, end_time = sanitize_time_pair(
            parse_time_to_seconds(item.get("from")),
            parse_time_to_seconds(item.get("to")),
        )
        cues.append({
            "start_time": start_time,
            "end_time": end_time,
            "text": content.strip(),
        })
    return cues


def _selected_page(metadata: dict, page_number: int) -> Optional[tuple[int, float]]:
    pages = metadata.get("pages")
    if not isinstance(pages, list):
        return None
    page = next(
        (
            item for item in pages
            if isinstance(item, dict) and item.get("page") == page_number
        ),
        None,
    )
    if page is None:
        return None
    cid = page.get("cid")
    duration = page.get("duration")
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
        return None
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not math.isfinite(duration)
        or duration <= 0
    ):
        return None
    return cid, float(duration)


class BilibiliSubtitleClient:
    """Fetch and validate subtitles for one downloader's configuration."""

    def __init__(self, config: dict, metadata_fetcher, buvid3: str):
        self._config = config
        self._metadata_fetcher = metadata_fetcher
        self._buvid3 = buvid3
        cookiecloud = config.get("cookiecloud") or {}
        self._cookiecloud = (
            get_cookiecloud_client(cookiecloud) if cookiecloud.get("enabled") else None
        )

    def get_subtitle_result(self, url: str) -> Optional[SubtitleResult]:
        if self._config.get("subtitle_enabled", True) is False:
            return None
        bvid_match = re.search(r"BV(\w+)", url)
        if not bvid_match:
            return None
        bvid = "BV" + bvid_match.group(1)
        page_match = re.search(r"[?&]p=(\d+)", url)
        page_number = int(page_match.group(1)) if page_match else 1
        try:
            metadata = self._metadata_fetcher(bvid)
            selected = _selected_page(metadata, page_number)
            aid = metadata.get("aid")
            if selected is None or not isinstance(aid, int) or isinstance(aid, bool):
                return None
            cid, duration = selected
            sessdata = self._resolve_sessdata()
            for attempt in range(2):
                payload = self._fetch_player(bvid, aid, cid, sessdata)
                if payload is None:
                    return None
                data = payload.get("data")
                if not isinstance(data, dict):
                    data = {}
                subtitle_data = data.get("subtitle")
                if not isinstance(subtitle_data, dict):
                    subtitle_data = {}
                code = payload.get("code")
                need_login = bool(
                    data.get("need_login_subtitle")
                    or subtitle_data.get("need_login_subtitle")
                )
                expired = bool(sessdata) and (
                    code in (-101, -352) or data.get("login_mid") == 0 or need_login
                )
                if expired:
                    logger.warning(
                        "bilibili-sessdata-expired "
                        f"bvid={bvid} code={code} need_login_subtitle={need_login}"
                    )
                    if attempt == 1:
                        return None
                    sessdata = self._force_refresh()
                    if sessdata is None:
                        return None
                    continue
                if code != 0:
                    logger.warning(
                        f"bilibili-subtitle-fetch-failed bvid={bvid} code={code}"
                    )
                    return None
                tracks = rank_subtitle_tracks(
                    subtitle_data.get("subtitles"), str(metadata.get("title", ""))
                )
                for track in tracks:
                    language = str(track["lan"])
                    try:
                        cues = self._fetch_cues(track["subtitle_url"])
                    except (
                        requests.RequestException,
                        json.JSONDecodeError,
                        ValueError,
                    ):
                        logger.warning(
                            f"bilibili-subtitle-rejected bvid={bvid} reason=fetch_error"
                        )
                        continue
                    reason = subtitle_quality_rejection(cues, duration, language)
                    if reason is not None:
                        logger.warning(
                            f"bilibili-subtitle-rejected bvid={bvid} reason={reason}"
                        )
                        continue
                    return SubtitleResult(
                        text="\n".join(cue["text"] for cue in cues),
                        segments=cues,
                        metadata={
                            "source": "bilibili_wbi",
                            "subtitle_lan": language,
                            "subtitle_is_ai": _is_ai_track(track),
                        },
                    )
                return None
            return None
        except Exception as exc:
            # All subtitle failures fall back to the existing audio/ASR path.
            logger.warning(
                "bilibili-subtitle-fetch-failed "
                f"bvid={bvid} error={type(exc).__name__}"
            )
            return None

    def _resolve_sessdata(self) -> Optional[str]:
        if self._cookiecloud is not None:
            sessdata = self._cookiecloud.get_sessdata()
            if sessdata:
                return sessdata
        return extract_sessdata(self._config.get("bilibili_cookie"))

    def _force_refresh(self) -> Optional[str]:
        if self._cookiecloud is None:
            return None
        return self._cookiecloud.get_sessdata(force_refresh=True)

    def _headers(self, bvid: str, sessdata: Optional[str]) -> dict:
        headers = {
            "User-Agent": _USER_AGENT,
            "Referer": f"https://www.bilibili.com/video/{bvid}",
            "Accept": "application/json, text/plain, */*",
        }
        headers["Cookie"] = (
            f"SESSDATA={sessdata}; buvid3={self._buvid3}"
            if sessdata
            else f"buvid3={self._buvid3}"
        )
        return headers

    def _fetch_wbi_keys(self, bvid: str, sessdata: Optional[str]) -> tuple[str, str]:
        global _WBI_KEYS, _WBI_KEYS_EXPIRES_AT
        with _WBI_LOCK:
            now = time.monotonic()
            if _WBI_KEYS is not None and now < _WBI_KEYS_EXPIRES_AT:
                return _WBI_KEYS
            response = requests.get(
                _NAV_URL, headers=self._headers(bvid, sessdata), timeout=10.0
            )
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
            _WBI_KEYS = (img_key, sub_key)
            _WBI_KEYS_EXPIRES_AT = time.monotonic() + _WBI_CACHE_SECONDS
            return _WBI_KEYS

    def _fetch_player(
        self, bvid: str, aid: int, cid: int, sessdata: Optional[str]
    ) -> Optional[dict]:
        img_key, sub_key = self._fetch_wbi_keys(bvid, sessdata)
        params = signed_wbi_params(
            {"aid": aid, "bvid": bvid, "cid": cid},
            img_key,
            sub_key,
            wts=int(time.time()),
        )
        response = requests.get(
            _PLAYER_URL,
            params=params,
            headers=self._headers(bvid, sessdata),
            timeout=15.0,
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None

    def _fetch_cues(self, subtitle_url: str) -> list[dict]:
        url = validated_subtitle_url(subtitle_url)
        if url is None:
            logger.warning("bilibili-subtitle-rejected reason=unsafe_subtitle_url")
            return []
        response = managed_request(
            "GET",
            url,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            stream=True,
            timeout=(10.0, 30.0),
            allow_redirects=False,
        )
        try:
            if 300 <= response.status_code < 400:
                return []
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length is not None and int(content_length) > _SUBTITLE_MAX_BYTES:
                logger.warning("bilibili-subtitle-rejected reason=size_limit")
                return []
            chunks = []
            received = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                received += len(chunk)
                if received > _SUBTITLE_MAX_BYTES:
                    logger.warning("bilibili-subtitle-rejected reason=size_limit")
                    return []
                chunks.append(chunk)
            payload = json.loads(b"".join(chunks).decode("utf-8-sig"))
            return _parse_cues(payload) if isinstance(payload, dict) else []
        finally:
            response.close()
