"""Deterministic cue chunking, prose quality checks, and monotonic alignment.

Used for speaker-less transcripts that carry timeline cues (e.g., Bilibili
AI/CC subtitles, YouTube auto-captions):

1. Group cues into large prose windows at sentence-end or pause boundaries.
2. Check proofread prose for unpunctuated text walls and split overlong
   punctuated paragraphs deterministically.
3. Align proofread paragraphs back onto the chunk's cues via stdlib
   ``difflib.SequenceMatcher`` to recover monotonic timestamps without ever
   fabricating ``00:00:00`` or drifting across chunks.
"""

from bisect import bisect_right
import difflib
import math
import re
from typing import Any, Dict, List, Optional, Tuple
import unicodedata

from ...transcriber.paragraphize import _ends_with_char_in, _is_cjk_char, _smart_join
from ...utils.logging import setup_logger

logger = setup_logger(__name__)

_CHUNK_SENTENCE_END_CHARS = frozenset("。！？…!?.")
_ZH_SENTENCE_END_RE = re.compile(r"[。！？!?…]")
_ZH_CLAUSE_PUNCT_RE = re.compile(r"[，；：、,;:]")
_ZH_PUNCT_SPLIT_RE = re.compile(r"[。！？!?…，；：、,;:]+|(?<!\d)\.(?!\d)")
_EN_SENTENCE_END_RE = re.compile(r"[.!?]+(?=\s|$|[\"'”’)\]}])")
_OVERLONG_SPLIT_RE = re.compile(
    r'(?:[。！？]+["\'”’」』）)\]\}》]*|[.!?]+["\'”’」』）)\]\}》]*(?=\s|$))'
)
_CLAUSE_SPLIT_RE = re.compile(r"[，；：、,;:]+")
# Alignment semantic unit: one run of ASCII letters/digits, or one other char
# (CJK etc.). Used to gate hallucination checks so short legitimate
# replacements (e.g. "哥斯r哦" -> "Cursor") are not rejected.
_ALIGN_UNIT_RE = re.compile(r"[a-z0-9]+|[^a-z0-9]")
_MIN_PARAGRAPH_UNITS = 8
_MAX_UNMATCHED_SPAN_UNITS = 12


def _count_units(norm_text: str) -> int:
    """Count semantic units of an alignment-normalized string."""
    return len(_ALIGN_UNIT_RE.findall(norm_text))


def _slice_original(orig: str, start_frac: float, end_frac: float) -> str:
    """Slice ``orig`` proportionally by ``[start_frac, end_frac]``.

    Adjacent slices ``[0, f]`` and ``[f, 1]`` share the same rounded boundary,
    so concatenating them reproduces ``orig`` exactly (no gap, no overlap).
    """
    total = len(orig)
    lo = int(round(total * min(max(start_frac, 0.0), 1.0)))
    hi = int(round(total * min(max(end_frac, 0.0), 1.0)))
    return orig[lo:max(lo, hi)]


def _split_oversized_cue(
    cue: Dict[str, Any],
    *,
    target_chars: int,
    hard_max_chars: int,
) -> List[Dict[str, Any]]:
    """Split a single cue longer than ``hard_max_chars`` into bounded sub-cues.

    Prefers sentence-end punctuation, then clause punctuation, then whitespace,
    and finally hard-cuts at ``hard_max_chars``. When both original endpoints
    exist, interpolates sub-cue timestamps by character share; missing endpoints
    stay ``None`` (never fabricated). All sub-cues carry ``time_estimated=True``.
    """
    if hard_max_chars <= 0 or target_chars <= 0:
        raise ValueError(
            f"chunk limits must be positive: target_chars={target_chars}, hard_max_chars={hard_max_chars}"
        )
    text = str(cue.get("text", ""))
    total_len = len(text)
    if total_len <= hard_max_chars:
        return [cue]

    orig_start = _cue_start(cue)
    orig_end = _cue_end(cue)
    has_both_times = orig_start is not None and orig_end is not None
    span = max(0.0, orig_end - orig_start) if has_both_times else 0.0

    preferred = max(1, min(target_chars, hard_max_chars))
    spans: List[Tuple[int, int]] = []
    pos = 0
    while pos < total_len:
        if total_len - pos <= hard_max_chars:
            piece = text[pos:total_len]
            if piece.strip():
                spans.append((pos, total_len))
            break

        limit = pos + hard_max_chars
        window = text[pos:limit]
        min_rel = max(1, hard_max_chars // 2)
        cut_rel: Optional[int] = None

        # 1. Sentence-end boundary in [min_rel, hard_max_chars] (closest to preferred).
        sent_ends = [m.end() for m in _OVERLONG_SPLIT_RE.finditer(window) if m.end() >= min_rel]
        if sent_ends:
            cut_rel = min(sent_ends, key=lambda idx: abs(idx - preferred))
        # 2. Clause punctuation boundary.
        if cut_rel is None:
            clause_ends = [m.end() for m in _CLAUSE_SPLIT_RE.finditer(window) if m.end() >= min_rel]
            if clause_ends:
                cut_rel = min(clause_ends, key=lambda idx: abs(idx - preferred))
        # 3. Whitespace boundary.
        if cut_rel is None:
            ws_pos = max((i + 1 for i, ch in enumerate(window) if ch.isspace() and i + 1 >= min_rel), default=0)
            if ws_pos > 0:
                cut_rel = ws_pos
        # 4. Hard cut fallback.
        if cut_rel is None or cut_rel <= 0:
            cut_rel = hard_max_chars

        end_pos = min(total_len, pos + cut_rel)
        if text[pos:end_pos].strip():
            spans.append((pos, end_pos))
        pos = end_pos

    if not spans:
        return []

    has_custom_orig = (
        "original_text" in cue
        and cue["original_text"] is not None
        and str(cue["original_text"]) != text
    )
    orig_str = str(cue["original_text"]) if has_custom_orig else ""
    prev_frac = 0.0

    sub_cues: List[Dict[str, Any]] = []
    last_idx = len(spans) - 1
    for idx, (s_off, e_off) in enumerate(spans):
        sub_text = text[s_off:e_off]
        if has_both_times:
            s_time: Optional[float] = round(orig_start + span * (s_off / total_len), 3)
            e_time: Optional[float] = round(orig_start + span * (e_off / total_len), 3)
        else:
            s_time = orig_start if idx == 0 else None
            e_time = orig_end if idx == last_idx else None

        sub: Dict[str, Any] = {
            k: v
            for k, v in cue.items()
            if k not in ("text", "start", "end", "start_time", "end_time", "duration", "original_text")
        }
        sub["text"] = sub_text
        sub["start_time"] = s_time
        sub["end_time"] = e_time
        if has_custom_orig:
            cur_frac = 1.0 if idx == last_idx else e_off / total_len
            sub["original_text"] = _slice_original(orig_str, prev_frac, cur_frac)
            prev_frac = cur_frac
        else:
            sub["original_text"] = sub_text
        sub["time_estimated"] = True
        if s_time is not None and e_time is not None:
            sub["duration"] = round(max(0.0, e_time - s_time), 3)
        sub_cues.append(sub)

    return sub_cues


def normalize_for_align(text: str) -> str:
    """Normalize text solely for alignment and content-retention checks.

    Applies NFKC, lowercasing, and strips whitespace, punctuation, symbols,
    and control characters. Never use the returned string as display output.
    """
    if not text:
        return ""
    nfkc = unicodedata.normalize("NFKC", text).lower()
    return "".join(
        ch
        for ch in nfkc
        if not ch.isspace() and unicodedata.category(ch)[0] in ("L", "N", "M")
    )


def coerce_cue_time(value: Any) -> Optional[float]:
    """Parse a cue timestamp (seconds or HH:MM:SS / MM:SS) to finite float seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        sec = float(value)
        return sec if math.isfinite(sec) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            if ":" in raw:
                parts = [p.strip() for p in raw.split(":")]
                if len(parts) == 3:
                    hours, minutes, seconds = parts
                elif len(parts) == 2:
                    hours, minutes, seconds = "0", parts[0], parts[1]
                else:
                    return None
                sec = float(hours) * 3600.0 + float(minutes) * 60.0 + float(seconds)
            else:
                sec = float(raw)
        except ValueError:
            return None
        return sec if math.isfinite(sec) else None
    return None


def _cue_start(cue: Dict[str, Any]) -> Optional[float]:
    raw = cue.get("start_time")
    if raw is None:
        raw = cue.get("start")
    return coerce_cue_time(raw)


def _cue_end(cue: Dict[str, Any]) -> Optional[float]:
    raw = cue.get("end_time")
    if raw is None:
        raw = cue.get("end")
    return coerce_cue_time(raw)


def _join_gap_len(prev_text: str, next_text: str) -> int:
    """Return 1 if ``_smart_join`` inserts a space between adjacent cues, else 0."""
    left = prev_text.rstrip()
    right = next_text.lstrip()
    if left and right and not _is_cjk_char(left[-1]) and not _is_cjk_char(right[0]):
        return 1
    return 0


def join_cues_text(cues: List[Dict[str, Any]]) -> str:
    """Join cue texts using CJK-aware spacing from ``paragraphize._smart_join``."""
    parts = [str(c.get("text", "")) for c in cues if str(c.get("text", ""))]
    return _smart_join(parts)


def chunk_cues_for_prose(
    cues: List[Dict[str, Any]],
    *,
    target_chars: int = 2200,
    hard_max_chars: int = 3000,
    min_gap_seconds: float = 0.3,
) -> List[List[Dict[str, Any]]]:
    """Group cues into coarse prose windows for continuous proofreading.

    Within ``[0.8 * target_chars, 1.2 * target_chars]`` (capped at
    ``hard_max_chars``), boundary selection prefers:
    1. A cue ending with sentence-final punctuation (closest to ``target_chars``);
    2. The cue boundary with the largest inter-cue gap ``>= min_gap_seconds``;
    3. The cue boundary closest to ``target_chars``.

    If the remaining cues fit within ``hard_max_chars``, they stay together as
    the final chunk. Any single cue longer than ``hard_max_chars`` is first
    split into bounded sub-cues (with ``time_estimated=True``) so every output
    chunk respects ``hard_max_chars`` including ``_smart_join`` spaces.
    """
    if hard_max_chars <= 0 or target_chars <= 0:
        raise ValueError(
            f"chunk limits must be positive: target_chars={target_chars}, hard_max_chars={hard_max_chars}"
        )

    valid_cues: List[Dict[str, Any]] = []
    for c in cues or []:
        if not isinstance(c, dict) or not str(c.get("text") or "").strip():
            continue
        valid_cues.extend(
            _split_oversized_cue(c, target_chars=target_chars, hard_max_chars=hard_max_chars)
        )
    if not valid_cues:
        return []

    texts = [str(c.get("text", "")) for c in valid_cues]
    lengths = [len(t) for t in texts]
    join_gaps = [0] + [_join_gap_len(texts[i - 1], texts[i]) for i in range(1, len(texts))]
    starts = [_cue_start(c) for c in valid_cues]
    ends = [_cue_end(c) for c in valid_cues]
    n = len(valid_cues)

    win_min = max(1, int(round(target_chars * 0.8)))
    win_max = min(max(win_min, int(round(target_chars * 1.2))), hard_max_chars)

    chunks: List[List[Dict[str, Any]]] = []
    start_idx = 0
    while start_idx < n:
        remaining = sum(lengths[start_idx:]) + sum(join_gaps[start_idx + 1 :])
        if remaining <= hard_max_chars:
            chunks.append(valid_cues[start_idx:])
            break

        cum_len = 0
        last_under_hard: Optional[int] = None
        sent_candidates: List[Tuple[int, int]] = []  # (-abs_dist, end_idx)
        gap_candidates: List[Tuple[float, int, int]] = []  # (gap, -abs_dist, end_idx)
        fallback_candidates: List[Tuple[int, int]] = []  # (-abs_dist, end_idx)

        for end_idx in range(start_idx + 1, n):
            added_gap = join_gaps[end_idx - 1] if end_idx - 1 > start_idx else 0
            cum_len += lengths[end_idx - 1] + added_gap
            if cum_len > hard_max_chars:
                break
            last_under_hard = end_idx
            if win_min <= cum_len <= win_max:
                dist = abs(cum_len - target_chars)
                fallback_candidates.append((-dist, end_idx))
                left_text = texts[end_idx - 1]
                if _ends_with_char_in(left_text, _CHUNK_SENTENCE_END_CHARS):
                    sent_candidates.append((-dist, end_idx))
                left_end = ends[end_idx - 1]
                right_start = starts[end_idx]
                if left_end is not None and right_start is not None:
                    gap = right_start - left_end
                    if gap >= min_gap_seconds:
                        gap_candidates.append((gap, -dist, end_idx))

        if sent_candidates:
            best_end = max(sent_candidates)[1]
        elif gap_candidates:
            best_end = max(gap_candidates)[2]
        elif fallback_candidates:
            best_end = max(fallback_candidates)[1]
        elif last_under_hard is not None:
            best_end = last_under_hard
        else:
            best_end = start_idx + 1

        chunks.append(valid_cues[start_idx:best_end])
        start_idx = best_end

    return chunks


def has_unpunctuated_wall(
    text: str,
    language: str = "zh",
    *,
    min_chars: int = 200,
) -> bool:
    """Detect proofread output that remains a long unpunctuated wall of text."""
    if not text:
        return False
    if language == "zh":
        compact = "".join(text.split())
        if len(compact) < min_chars:
            return False
        sent_ends = len(_ZH_SENTENCE_END_RE.findall(compact))
        clause_punct = len(_ZH_CLAUSE_PUNCT_RE.findall(compact))
        runs = _ZH_PUNCT_SPLIT_RE.split(compact)
        max_run = max((len(part) for part in runs), default=0)
        if max_run >= min_chars:
            return True
        if sent_ends + clause_punct <= 1:
            return True
        if sent_ends == 0 and clause_punct < max(2, len(compact) // 100):
            return True
        return False

    normalized = " ".join(text.split())
    if len(normalized) < min_chars:
        return False
    matches = list(_EN_SENTENCE_END_RE.finditer(normalized))
    if not matches:
        return True
    long_run_limit = max(min_chars * 2, 400)
    if len(normalized) >= long_run_limit:
        prev_end = 0
        for match in matches:
            if match.start() - prev_end >= long_run_limit:
                return True
            prev_end = match.end()
        if len(normalized) - prev_end >= long_run_limit:
            return True
    return False


def split_overlong_paragraph(
    text: str,
    *,
    max_chars: int = 500,
    target_chars: int = 300,
) -> List[str]:
    """Split an overlong punctuated paragraph at sentence-end boundaries.

    English sentence breaks require whitespace or end-of-string after ``.!?``
    (with optional closing quotes/brackets), so decimals like ``0.9`` are
    never split.
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [stripped]

    sentences: List[str] = []
    pos = 0
    for match in _OVERLONG_SPLIT_RE.finditer(stripped):
        end = match.end()
        chunk = stripped[pos:end]
        if chunk.strip():
            sentences.append(chunk)
        pos = end
    tail = stripped[pos:]
    if tail.strip():
        sentences.append(tail)

    if len(sentences) <= 1:
        return [stripped]

    paragraphs: List[str] = []
    current = sentences[0]
    for sent in sentences[1:]:
        if len(current.strip()) >= target_chars or (
            len(current.strip()) + len(sent) > max_chars and current.strip()
        ):
            paragraphs.append(current.strip())
            current = sent
        else:
            current += sent
    if current.strip():
        paragraphs.append(current.strip())
    return paragraphs


def _interpolate_anchors(anchors: List[Tuple[int, int]], cal_pos: int) -> float:
    """Piecewise-linear monotonic map from ``cal_norm`` index to ``raw_norm`` pos."""
    if not anchors:
        return float(cal_pos)
    if cal_pos <= anchors[0][0]:
        return float(anchors[0][1])
    if cal_pos >= anchors[-1][0]:
        return float(anchors[-1][1])

    cal_keys = [a[0] for a in anchors]
    idx = bisect_right(cal_keys, cal_pos) - 1
    if idx >= len(anchors) - 1:
        return float(anchors[-1][1])
    c_lo, r_lo = anchors[idx]
    c_hi, r_hi = anchors[idx + 1]
    if c_hi == c_lo:
        return float(r_lo)
    frac = (cal_pos - c_lo) / (c_hi - c_lo)
    return r_lo + (r_hi - r_lo) * frac


def _locate_cue(
    non_empty_cues: List[Dict[str, Any]],
    end_offsets: List[int],
    raw_pos: float,
    *,
    is_end: bool,
) -> Tuple[int, float]:
    """Map a float position in ``raw_norm`` to ``(cue_list_index, intra_cue_frac)``."""
    if not non_empty_cues:
        return 0, 0.0
    total = float(end_offsets[-1])
    if is_end:
        if raw_pos <= 0.0:
            return 0, 0.0
        if raw_pos >= total:
            return len(non_empty_cues) - 1, 1.0
        probe = raw_pos - 1e-9
        idx = bisect_right(end_offsets, probe)
    else:
        if raw_pos <= 0.0:
            return 0, 0.0
        if raw_pos >= total:
            return len(non_empty_cues) - 1, 1.0
        idx = bisect_right(end_offsets, raw_pos)
    idx = max(0, min(idx, len(non_empty_cues) - 1))
    rec = non_empty_cues[idx]
    span = rec["norm_len"]
    frac = (raw_pos - rec["offset_start"]) / span if span > 0 else 0.0
    return idx, max(0.0, min(1.0, frac))


def _cue_time_at(
    non_empty_cues: List[Dict[str, Any]],
    cue_idx: int,
    frac: float,
    *,
    is_end: bool,
) -> Tuple[Optional[float], bool]:
    """Resolve ``(timestamp, is_estimated)`` without fabricating missing endpoints.

    When both endpoints exist, interpolates by ``frac`` and marks estimated
    whenever ``0 < frac < 1`` on a non-zero span or when the cue itself carries
    ``time_estimated=True``. When an endpoint is missing, returns ``(None, False)``
    instead of borrowing the opposite endpoint or another cue's timestamp.
    """
    rec = non_empty_cues[cue_idx]
    start = rec["start_time"]
    end = rec["end_time"]
    cue_estimated = bool(rec.get("time_estimated"))
    if start is not None and end is not None:
        if end < start:
            end = start
        is_interp = end > start and 0.0 < frac < 1.0
        return start + (end - start) * frac, (cue_estimated or is_interp)
    if is_end:
        if frac == 1.0 and end is not None:
            return end, cue_estimated
        return None, False
    if frac == 0.0 and start is not None:
        return start, cue_estimated
    return None, False


def _proportional_fallback(
    paragraphs: List[str],
    para_norms: List[str],
    cue_records: List[Dict[str, Any]],
    *,
    reason: str,
    coverage: float,
    min_match_ratio: float,
) -> List[Dict[str, Any]]:
    """Distribute a chunk's timeline proportionally across paragraphs."""
    logger.warning(
        f"PLAIN-TIMELINE-ALIGN-LOW-MATCH: {reason} "
        f"(coverage={coverage:.3f}, threshold={min_match_ratio:.3f}, "
        f"paragraphs={len(paragraphs)}, cues={len(cue_records)})"
    )
    chunk_start: Optional[float] = None
    for rec in cue_records:
        if rec["start_time"] is not None:
            chunk_start = rec["start_time"]
            break
    chunk_end: Optional[float] = None
    for rec in reversed(cue_records):
        if rec["end_time"] is not None:
            chunk_end = rec["end_time"]
            break
    if chunk_start is not None and chunk_end is not None and chunk_end < chunk_start:
        chunk_end = chunk_start

    weights = [len(pn) if pn else max(1, len(p)) for p, pn in zip(paragraphs, para_norms)]
    total_weight = float(sum(weights))
    n_cues = len(cue_records)

    results: List[Dict[str, Any]] = []
    cum = 0.0
    prev_start: Optional[float] = None
    prev_end: Optional[float] = None
    for idx, (para, weight) in enumerate(zip(paragraphs, weights)):
        lo_frac = cum / total_weight if total_weight > 0 else 0.0
        cum += weight
        hi_frac = 1.0 if idx == len(paragraphs) - 1 else (cum / total_weight if total_weight > 0 else 1.0)

        if chunk_start is not None and chunk_end is not None:
            span = chunk_end - chunk_start
            s_time = round(chunk_start + span * lo_frac, 3)
            e_time = round(chunk_start + span * hi_frac, 3)
            if prev_start is not None and s_time < prev_start:
                s_time = prev_start
            if e_time < s_time:
                e_time = s_time
            if prev_end is not None and e_time < prev_end:
                e_time = prev_end
            prev_start = s_time
            prev_end = e_time
        else:
            s_time = chunk_start
            e_time = chunk_end

        if n_cues > 0:
            c_lo = min(n_cues - 1, int(lo_frac * n_cues))
            c_hi = max(c_lo, min(n_cues - 1, int(math.ceil(hi_frac * n_cues)) - 1))
            orig_text = _smart_join(
                [r["original_text"] for r in cue_records[c_lo : c_hi + 1]]
            )
        else:
            orig_text = ""

        item: Dict[str, Any] = {
            "text": para,
            "start_time": s_time,
            "end_time": e_time,
            "original_text": orig_text,
            "time_estimated": True,
        }
        if s_time is not None and e_time is not None:
            item["duration"] = round(max(0.0, e_time - s_time), 3)
        results.append(item)
    return results


def _unmatched_span_fallback(
    paragraphs: List[str],
    para_norms: List[str],
    cue_records: List[Dict[str, Any]],
    coverage: float,
    min_match_ratio: float,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Reject a chunk whose calibrated text contains a long unmatched span."""
    items = _proportional_fallback(
        paragraphs,
        para_norms,
        cue_records,
        reason="unmatched_span",
        coverage=coverage,
        min_match_ratio=min_match_ratio,
    )
    return items, {"low_match": True, "coverage": coverage, "reason": "unmatched_span"}


def align_paragraphs_to_cues_with_meta(
    paragraphs: List[str],
    cues: List[Dict[str, Any]],
    *,
    min_match_ratio: float = 0.70,
    min_block_size: int = 3,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Align proofread paragraphs monotonically onto cues and report match meta.

    Returns ``(aligned_items, meta)`` where ``meta`` contains:
    - ``low_match``: ``True`` when normalized text is empty, anchor coverage
      falls below ``min_match_ratio``, a substantive paragraph matches too
      little, or the calibrated text contains a long unmatched span;
    - ``coverage``: float in ``[0.0, 1.0]``;
    - ``reason``: ``None`` on high match, else one of ``empty_normalized_text``,
      ``low_match_coverage``, ``low_paragraph_match``, ``unmatched_span``.

    Hallucination gates (units = 1 CJK char or 1 ASCII letter/digit run):
    1. Whole-chunk ``coverage >= min_match_ratio``;
    2. Per paragraph: any paragraph with ``>= 8`` units must have ``>= 50%`` of
       its normalized characters inside matching blocks;
    3. Cross-paragraph: any unmatched hole in the calibrated text spanning
       ``>= 12`` units is rejected regardless of paragraph boundaries.
    Short legitimate replacements therefore pass: fewer than 8 units in a
    paragraph (``哥斯r哦 -> Cursor``) or in-place fixes (``三千个 -> 3000 个``),
    and local repairs shorter than 12 units.
    """
    clean_paras = [p.strip() for p in (paragraphs or []) if isinstance(p, str) and p.strip()]
    if not clean_paras:
        return [], {"low_match": False, "coverage": 0.0, "reason": "empty_paragraphs"}

    cue_records: List[Dict[str, Any]] = []
    non_empty_cues: List[Dict[str, Any]] = []
    end_offsets: List[int] = []
    raw_parts: List[str] = []
    raw_cursor = 0
    for cue in cues or []:
        if not isinstance(cue, dict):
            continue
        text = str(cue.get("text") or "")
        norm = normalize_for_align(text)
        raw_original = cue.get("original_text")
        rec = {
            "text": text,
            "original_text": str(raw_original) if raw_original is not None else text,
            "norm": norm,
            "norm_len": len(norm),
            "offset_start": raw_cursor,
            "offset_end": raw_cursor + len(norm),
            "start_time": _cue_start(cue),
            "end_time": _cue_end(cue),
            "time_estimated": bool(cue.get("time_estimated")),
        }
        cue_records.append(rec)
        if norm:
            non_empty_cues.append(rec)
            raw_parts.append(norm)
            raw_cursor += len(norm)
            end_offsets.append(raw_cursor)

    para_norms = [normalize_for_align(p) for p in clean_paras]
    raw_norm = "".join(raw_parts)
    cal_norm = "".join(para_norms)

    if not raw_norm or not cal_norm:
        items = _proportional_fallback(
            clean_paras,
            para_norms,
            cue_records,
            reason="empty_normalized_text",
            coverage=0.0,
            min_match_ratio=min_match_ratio,
        )
        return items, {"low_match": True, "coverage": 0.0, "reason": "empty_normalized_text"}

    effective_min_block = (
        1 if min(len(raw_norm), len(cal_norm)) < min_block_size else min_block_size
    )
    matcher = difflib.SequenceMatcher(None, raw_norm, cal_norm, autojunk=False)
    blocks = [b for b in matcher.get_matching_blocks() if b.size >= effective_min_block]
    matched_chars = sum(b.size for b in blocks)
    coverage = matched_chars / max(len(raw_norm), len(cal_norm))

    if not blocks or coverage < min_match_ratio:
        items = _proportional_fallback(
            clean_paras,
            para_norms,
            cue_records,
            reason="low_match_coverage",
            coverage=coverage,
            min_match_ratio=min_match_ratio,
        )
        return items, {"low_match": True, "coverage": coverage, "reason": "low_match_coverage"}

    cal_check_cursor = 0
    for p_norm in para_norms:
        p_start = cal_check_cursor
        p_end = cal_check_cursor + len(p_norm)
        cal_check_cursor = p_end
        if _count_units(p_norm) < _MIN_PARAGRAPH_UNITS:
            continue
        p_matched = 0
        for block in blocks:
            ov_start = max(p_start, block.b)
            ov_end = min(p_end, block.b + block.size)
            if ov_end > ov_start:
                p_matched += ov_end - ov_start
        para_coverage = p_matched / len(p_norm)
        if para_coverage < 0.50:
            items = _proportional_fallback(
                clean_paras,
                para_norms,
                cue_records,
                reason="low_paragraph_match",
                coverage=para_coverage,
                min_match_ratio=0.50,
            )
            return items, {
                "low_match": True,
                "coverage": para_coverage,
                "reason": "low_paragraph_match",
            }

    prev_b = 0
    for block in blocks:
        if _count_units(cal_norm[prev_b:block.b]) >= _MAX_UNMATCHED_SPAN_UNITS:
            return _unmatched_span_fallback(
                clean_paras, para_norms, cue_records, coverage, min_match_ratio
            )
        prev_b = block.b + block.size
    if _count_units(cal_norm[prev_b:]) >= _MAX_UNMATCHED_SPAN_UNITS:
        return _unmatched_span_fallback(
            clean_paras, para_norms, cue_records, coverage, min_match_ratio
        )

    anchors: List[Tuple[int, int]] = [(0, 0)]
    for block in blocks:
        pt_start = (block.b, block.a)
        pt_end = (block.b + block.size, block.a + block.size)
        if pt_start != anchors[-1]:
            anchors.append(pt_start)
        if pt_end != anchors[-1]:
            anchors.append(pt_end)
    final_pt = (len(cal_norm), len(raw_norm))
    if final_pt != anchors[-1]:
        anchors.append(final_pt)

    results: List[Dict[str, Any]] = []
    cal_cursor = 0
    prev_start: Optional[float] = None
    prev_end: Optional[float] = None
    for para, p_norm in zip(clean_paras, para_norms):
        cal_start = cal_cursor
        cal_end = cal_cursor + len(p_norm)
        cal_cursor = cal_end

        raw_start = _interpolate_anchors(anchors, cal_start)
        raw_end = _interpolate_anchors(anchors, cal_end)
        if raw_end < raw_start:
            raw_end = raw_start

        first_cue_idx, first_frac = _locate_cue(
            non_empty_cues, end_offsets, raw_start, is_end=False
        )
        last_cue_idx, last_frac = _locate_cue(
            non_empty_cues, end_offsets, raw_end, is_end=True
        )
        if last_cue_idx < first_cue_idx:
            last_cue_idx = first_cue_idx
            last_frac = first_frac

        s_time, s_est = _cue_time_at(
            non_empty_cues, first_cue_idx, first_frac, is_end=False
        )
        e_time, e_est = _cue_time_at(
            non_empty_cues, last_cue_idx, last_frac, is_end=True
        )

        if s_time is not None:
            s_time = round(s_time, 3)
            if prev_start is not None and s_time < prev_start:
                s_time = prev_start
            prev_start = s_time
        if e_time is not None:
            e_time = round(e_time, 3)
            if s_time is not None and e_time < s_time:
                e_time = s_time
            if prev_end is not None and e_time < prev_end:
                e_time = prev_end
            prev_end = e_time

        # Original text per paragraph: slice the shared cue proportionally so a
        # cue spanning two paragraphs is never attributed twice.
        spanned = non_empty_cues[first_cue_idx : last_cue_idx + 1]
        orig_parts: List[str] = []
        for offset, rec in enumerate(spanned):
            lo = first_frac if offset == 0 else 0.0
            hi = last_frac if offset == len(spanned) - 1 else 1.0
            orig_parts.append(_slice_original(rec["original_text"], lo, hi))
        orig_text = _smart_join([part for part in orig_parts if part])
        item: Dict[str, Any] = {
            "text": para,
            "start_time": s_time,
            "end_time": e_time,
            "original_text": orig_text,
        }
        if s_time is not None and e_time is not None:
            item["duration"] = round(max(0.0, e_time - s_time), 3)
        if s_est or e_est:
            item["time_estimated"] = True
        results.append(item)

    return results, {"low_match": False, "coverage": coverage, "reason": None}


def align_paragraphs_to_cues(
    paragraphs: List[str],
    cues: List[Dict[str, Any]],
    *,
    min_match_ratio: float = 0.70,
    min_block_size: int = 3,
) -> List[Dict[str, Any]]:
    """Align proofread paragraphs monotonically onto a chunk's timeline cues.

    Wrapper around ``align_paragraphs_to_cues_with_meta`` preserving the
    ``List[Dict]`` return shape.
    """
    items, _ = align_paragraphs_to_cues_with_meta(
        paragraphs,
        cues,
        min_match_ratio=min_match_ratio,
        min_block_size=min_block_size,
    )
    return items
