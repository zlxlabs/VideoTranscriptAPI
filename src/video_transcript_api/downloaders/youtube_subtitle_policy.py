"""Original-audio subtitle admission, independent of network providers."""

import re
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class SubtitleTrack:
    language: str
    url: str = ""
    is_auto: bool = False
    is_translated: bool = False


def language_family(language: str | None) -> str | None:
    if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", language, re.I):
        return None
    family = language.split("-", 1)[0].lower()
    if family in {"und", "mul", "zxx"}:
        return None
    return "zh" if family == "cmn" else family


def infer_script_language(title: str, description: str = "") -> str | None:
    # Descriptions can be localized independently and are not original-language evidence.
    if re.fullmatch(r"youtube_[\w-]+", title):
        return None
    words = re.findall(r"[A-Za-z]+", title.lower())
    kana = re.findall(r"[\u3041-\u30fa\uff66-\uff9f]", title)
    hangul = re.findall(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]", title)
    han = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", title)
    cjk_count = len(kana) + len(hangul) + len(han)
    if cjk_count:
        # A short initialism can appear in a CJK title; a Latin word or phrase makes it ambiguous.
        if (kana and hangul) or (words and (len(words) > 1 or len(words[0]) > 2 or len(words[0]) >= cjk_count)):
            return None
        return "ja" if kana else "ko" if hangul else "zh"
    # Latin alone cannot distinguish English from e.g. an ASCII Spanish title.
    if not any(ch.isalpha() and not ch.isascii() for ch in title) and len(words) >= 2 and set(words) & {
        "english", "hello", "learn", "learning", "the", "this", "these", "those", "with",
        "about", "from", "what", "when", "where", "why", "how", "you", "your", "and", "are",
    }:
        return "en"
    return None


def is_translated_track(data: dict, url: str) -> bool:
    return (
        "tlang" in parse_qs(urlsplit(url).query, keep_blank_values=True)
        or any(data.get(key) for key in (
            "is_translated", "isTranslated", "translated", "tlang", "translation_language", "translationLanguage"
        ))
        or str(data.get("kind", "")).lower() in {"translated", "translation"}
    )


def choose_subtitle(
    tracks: Iterable[SubtitleTrack], *, audio_language: str | None = None,
    title: str = "", description: str = "", policy: str = "original_only",
) -> tuple[SubtitleTrack, dict] | None:
    """Return the selected track and cache-sidecar provenance, or reject it."""
    if policy == "off":
        return None
    audio_family = language_family(audio_language)
    target = audio_family or infer_script_language(title, description)
    if target is None:
        return None
    candidates = []
    for track in tracks:
        language = re.sub(r"-orig$", "", re.sub(r"^a\.", "", track.language, flags=re.I), flags=re.I)
        if language_family(language) != target or track.is_translated or is_translated_track({}, track.url):
            continue
        if track.is_auto and policy == "manual_only":
            continue
        candidates.append((track, language))
    if not candidates:
        return None
    track, language = min(candidates, key=lambda entry: entry[0].is_auto)
    reason = "audio_language_match" if audio_family else "script_language_match"
    return track, {
        "source": "youtube_subtitle",
        "subtitle_lan": language,
        "subtitle_is_ai": track.is_auto,
        "subtitle_decision_reason": reason,
        "audio_language": audio_language,
    }
