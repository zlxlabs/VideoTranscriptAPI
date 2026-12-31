"""Original-audio subtitle admission, independent of network providers."""

import re
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import parse_qs, urlsplit


# Transport words name a translation, not the spoken language. Any one of them
# makes a title useless as original-language evidence.
_TRANSLATION_TITLE_MARKERS = ("中文字幕", "中字", "双语", "熟肉", "翻译", "机翻", "字幕版")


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
    if not isinstance(title, str) or not title:
        return None
    if re.fullmatch(r"youtube_[\w-]+", title) or any(marker in title for marker in _TRANSLATION_TITLE_MARKERS):
        return None
    words = re.findall(r"[A-Za-z]+", title.lower())
    kana = re.findall(r"[\u3041-\u30fa\uff66-\uff9f]", title)
    hangul = re.findall(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]", title)
    han = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", title)
    if kana or hangul or han:
        # Any Latin word, or two different CJK scripts, makes the spoken language a guess.
        if (kana and hangul) or words:
            return None
        # Han alone cannot separate Mandarin from Cantonese; choose_subtitle accepts both.
        return "ja" if kana else "ko" if hangul else "han"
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
    if audio_family is not None:
        allowed = {audio_family}
    else:
        script_lang = infer_script_language(title, description)
        if script_lang is None:
            return None
        # Han alone cannot separate Mandarin from Cantonese.
        allowed = {"zh", "yue"} if script_lang == "han" else {script_lang}
    candidates = []
    for track in tracks:
        language = re.sub(r"-orig$", "", re.sub(r"^a\.", "", track.language, flags=re.I), flags=re.I)
        family = language_family(language)
        if family not in allowed or track.is_translated or is_translated_track({}, track.url):
            continue
        candidates.append((track, language, family))
    # Both Mandarin and Cantonese listings means the Han title did not identify one.
    if len({family for _, _, family in candidates}) != 1:
        return None
    track, language, _family = min(candidates, key=lambda entry: entry[0].is_auto)
    if policy == "manual_only" and track.is_auto:
        return None
    reason = "audio_language_match" if audio_family is not None else "script_language_match"
    return track, {
        "source": "youtube_subtitle",
        "subtitle_lan": language,
        "subtitle_is_ai": track.is_auto,
        "subtitle_decision_reason": reason,
        "audio_language": audio_language if audio_family is not None else None,
    }
