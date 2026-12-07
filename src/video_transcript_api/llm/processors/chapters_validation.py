"""Structural validation and output-language observation for generated chapters."""

import bisect
from typing import Any, Dict, List, Optional

from ...utils.logging import setup_logger
from ..utils.language_detector import detect_language

logger = setup_logger(__name__)

_RETRY_HINT_VALUE_MAX_CHARS = 200
_RETRY_HINT_VALUE_TRUNCATE_TO = 199
_RETRY_HINT_MAX_CHARS = 1000
_RETRY_HINT_TRUNCATE_TO = 999
CHAPTERS_OUTPUT_LANGUAGE_WARNING = "CHAPTERS-OUTPUT-LANGUAGE-WARNING"


def _truncate_repr_for_hint(
    value: Any,
    max_chars: int = _RETRY_HINT_VALUE_MAX_CHARS,
    truncate_to: int = _RETRY_HINT_VALUE_TRUNCATE_TO,
) -> str:
    """Bound the repr of untrusted values before including them in errors/logs."""
    text = repr(value)
    if len(text) <= max_chars:
        return text
    return text[:truncate_to] + "…"


def _count_moved_entries(chapters: List[Dict[str, Any]]) -> int:
    """Count entries whose positions change when sorted by start_seg."""
    sorted_segs = sorted(c["start_seg"] for c in chapters)
    return sum(
        1 for c, target in zip(chapters, sorted_segs) if c["start_seg"] != target
    )


def _longest_increasing_subsequence(values: List[int]) -> int:
    """Return the strict LIS length using the O(n log n) patience algorithm."""
    tails: List[int] = []
    for value in values:
        pos = bisect.bisect_left(tails, value)
        if pos == len(tails):
            tails.append(value)
        else:
            tails[pos] = value
    return len(tails)


def _validate_and_normalize_start_segs(
    raw_chapters: Any,
    survived_indices: List[int],
) -> tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """Validate chapter fields, anchors, and ordering.

    Returns normalized chapters and no error on success; structural errors
    retain the existing semantic retry behavior. Language drift is observed
    separately by `observe_chapters_output_language` (warning only, never
    blocking).
    """
    if not isinstance(raw_chapters, list) or not raw_chapters:
        return None, "chapters field is missing, not a list, or empty"

    survived_set = set(survived_indices)
    min_survived = survived_indices[0]

    items: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_chapters):
        if not isinstance(item, dict):
            return None, f"chapters[{idx}] is not an object"

        start_seg = item.get("start_seg")
        if isinstance(start_seg, bool):
            coerced = None
        elif isinstance(start_seg, int):
            coerced = start_seg
        elif isinstance(start_seg, float) and start_seg.is_integer():
            coerced = int(start_seg)
        elif isinstance(start_seg, str):
            try:
                coerced = int(start_seg.strip())
            except ValueError:
                coerced = None
        else:
            coerced = None
        if coerced is None:
            return None, (
                f"chapters[{idx}].start_seg is not an int: "
                f"{_truncate_repr_for_hint(start_seg)}"
            )
        start_seg = coerced
        if start_seg not in survived_set:
            return None, (
                f"chapters[{idx}].start_seg={start_seg} out of range (not among the "
                f"{len(survived_indices)} surviving segment indices in "
                f"[{survived_indices[0]}, {survived_indices[-1]}])"
            )

        raw_title = item.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            return None, (
                f"chapters[{idx}].title is missing, not a string, or blank: "
                f"{_truncate_repr_for_hint(raw_title)}"
            )

        raw_gist = item.get("gist")
        if not isinstance(raw_gist, str) or not raw_gist.strip():
            return None, (
                f"chapters[{idx}].gist is missing, not a string, or blank: "
                f"{_truncate_repr_for_hint(raw_gist)}"
            )

        items.append({
            "title": raw_title.strip(),
            "gist": raw_gist.strip(),
            "start_seg": start_seg,
        })

    seen: set = set()
    deduped: List[Dict[str, Any]] = []
    for item in items:
        if item["start_seg"] in seen:
            continue
        seen.add(item["start_seg"])
        deduped.append(item)

    is_sorted = all(
        curr["start_seg"] > prev["start_seg"]
        for prev, curr in zip(deduped, deduped[1:])
    )
    if not is_sorted:
        moved = _count_moved_entries(deduped)
        lis_len = _longest_increasing_subsequence([d["start_seg"] for d in deduped])
        logger.warning(
            f"[CHAPTERS] start_seg sequence not strictly increasing after dedup; "
            f"normalizing by sorting: moved {moved}/{len(deduped)} chapters, "
            f"LIS {lis_len}/{len(deduped)}, "
            f"before {[d['start_seg'] for d in deduped]}"
        )
        deduped.sort(key=lambda c: c["start_seg"])

    if deduped[0]["start_seg"] > min_survived:
        logger.info(
            f"[CHAPTERS] Clamping first chapter start_seg from "
            f"{deduped[0]['start_seg']} to {min_survived} "
            "(smallest surviving segment index)"
        )
        deduped[0] = {**deduped[0], "start_seg": min_survived}

    return deduped, None


def observe_chapters_output_language(
    chapters: List[Dict[str, Any]], *, expected_language: str
) -> Optional[str]:
    """观测整份章节输出的语言跑偏：只记 WARNING，不阻断交付。

    标题天然混排英文专有名词/歌名，按字符占比判语言对短中英混排标题系统性
    偏英文（生产 4/4 误杀全部落在 title 字段），逐字段语言硬闸因此移除；
    改为交付前对全部 gist 拼接做一次全量观测（sample_size=None，不受 2000
    字符采样截断），只看 gist 不看 title。检出语言与 expected_language 不
    一致时记一条 WARNING；无语言信号（纯数字/符号）不告警。无论是否告警，
    调用方均照常交付 GENERATED，且不触发任何额外 LLM 调用。

    Returns:
        检出语言（"zh"/"en"）；无语言信号时返回 None。
    """
    joined = " ".join(chapter.get("gist") or "" for chapter in chapters)
    detected = detect_language(joined, sample_size=None)
    if detected is not None and detected != expected_language:
        logger.warning(
            f"[CHAPTERS] {CHAPTERS_OUTPUT_LANGUAGE_WARNING}: "
            f"expected={expected_language} detected={detected} "
            f"chapters={len(chapters)}"
        )
    return detected
