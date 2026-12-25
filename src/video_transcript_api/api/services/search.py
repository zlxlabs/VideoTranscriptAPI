"""Read-only progressive-disclosure search over the caller's own transcripts.

Candidates come only from audit.db rows the caller owns. Cache files are
opened after that filter, and only for summary/calibrated scopes. Snippets
never include the full summary or calibrated body.
"""

import re
import sqlite3
from typing import Any, Optional

from ...utils.llm_status import SummaryStatus

from ...errors import StorageReadError
from ...utils.logging import setup_logger
from ...utils.timeutil.timezone_helper import (
    format_datetime_with_timezone,
    get_configured_timezone_name,
    local_date_range_to_utc_bounds,
)
from ..routes.audit import (
    _submission_log_join_condition,
    _task_attribution_condition,
)
from .view_token_resolver import ViewTokenResolver

logger = setup_logger("api_search")

# Tests override this. The scan window is the newest N owned URL tasks.
MAX_SCAN_TASKS = 500
SNIPPET_MAX_CHARS = 160

_SCOPE_FIELDS = {
    "meta": ("title", "author", "url"),
    "summary": ("summary",),
    "calibrated": ("calibrated",),
    "all": ("title", "author", "url", "summary", "calibrated"),
}
_FIELD_ORDER = ("title", "author", "url", "summary", "calibrated")
_SNIPPET_PREFERENCE = ("summary", "calibrated", "title", "author", "url")
_BODY_SCOPES = frozenset({"summary", "calibrated", "all"})
_WS_RE = re.compile(r"\s+")
_COLUMNS = (
    "task_id",
    "video_url",
    "request_time",
    "view_token",
    "title",
    "author",
    "platform",
    "status",
    "calibration_status",
    "summary_status",
    "content_expired",
    "created_at",
)


def search_transcripts(
    *,
    user_id: str,
    query: str,
    scope: str,
    platform: Optional[str],
    author: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    limit: int,
    offset: int,
    audit_logger,
    cache_manager,
) -> dict[str, Any]:
    """Return pointer hits inside the bounded scan window.

    sqlite3.Error propagates so the route can fail closed with
    search_unavailable. Cache read failures are counted and skipped.
    """
    # Match and slice on the same whitespace-collapsed, casefolded text.
    needle = _WS_RE.sub(" ", query).strip().casefold()
    if not needle:
        raise ValueError("search query must not be blank")
    active_fields = _SCOPE_FIELDS.get(scope)
    if active_fields is None:
        raise ValueError(f"unsupported search scope: {scope}")

    total_candidates, rows = _load_candidates(
        audit_logger=audit_logger,
        user_id=user_id,
        platform=platform,
        author=author,
        start_date=start_date,
        end_date=end_date,
    )
    needs_body = scope in _BODY_SCOPES
    counters = {"unreadable": 0, "missing": 0}
    resolver = ViewTokenResolver(cache_manager)
    hits: list[dict[str, Any]] = []
    for candidate in rows:
        body = (
            _load_body(candidate, cache_manager, resolver, counters, scope)
            if needs_body
            else {"summary": "", "calibrated": ""}
        )
        values = {
            "title": _collapse(candidate.get("title")),
            "author": _collapse(candidate.get("author")),
            "url": _collapse(candidate.get("video_url")),
            "summary": body["summary"],
            "calibrated": body["calibrated"],
        }
        matched = [
            field
            for field in _FIELD_ORDER
            if field in active_fields and _contains(values[field], needle)
        ]
        if not matched:
            continue
        snippet_field = next(
            field for field in _SNIPPET_PREFERENCE if field in matched
        )
        request_time = candidate.get("request_time")
        hits.append({
            "task_id": candidate["task_id"],
            "view_token": candidate["view_token"],
            "title": candidate.get("title"),
            "author": candidate.get("author"),
            "platform": candidate.get("platform"),
            "created_at": candidate.get("created_at"),
            "request_time_display": (
                format_datetime_with_timezone(request_time)
                if request_time
                else None
            ),
            "status": candidate.get("status"),
            "summary_status": candidate.get("summary_status"),
            "calibration_status": candidate.get("calibration_status"),
            "matched_in": matched,
            "snippet": _build_snippet(values[snippet_field], needle),
        })

    total = len(hits)
    page = hits[offset:offset + limit]
    return {
        "items": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
        "query": query,
        "coverage": {
            "scope": scope,
            "scanned_tasks": len(rows),
            "total_candidates": total_candidates,
            "truncated": total_candidates > MAX_SCAN_TASKS,
            "unreadable_tasks": counters["unreadable"],
            "missing_content_tasks": counters["missing"],
            "excluded_sources": ["local_upload"],
            "timezone": get_configured_timezone_name(),
        },
    }


def _load_candidates(
    *,
    audit_logger,
    user_id: str,
    platform: Optional[str],
    author: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[int, list[dict[str, Any]]]:
    join_sql, join_params = _submission_log_join_condition()
    attribution_sql, attribution_params = _task_attribution_condition(user_id)
    where_parts = [
        attribution_sql,
        "s.status = 'success'",
        "s.view_token IS NOT NULL",
        "(s.platform IS NULL OR s.platform != 'local_upload')",
    ]
    params: list[Any] = [*join_params, *attribution_params]
    if platform:
        where_parts.append("s.platform = ?")
        params.append(platform)
    author_sql, author_params = _author_filter(author)
    if author_sql:
        where_parts.append(author_sql)
        params.extend(author_params)

    outer_parts = ["rn = 1"]
    utc_start, utc_end_exclusive = local_date_range_to_utc_bounds(
        start_date, end_date
    )
    if utc_start:
        outer_parts.append("datetime(request_time) >= ?")
        params.append(utc_start)
    if utc_end_exclusive:
        outer_parts.append("datetime(request_time) < ?")
        params.append(utc_end_exclusive)

    cte = f"""
        WITH raw AS (
            SELECT
                s.task_id AS task_id,
                a.video_url AS video_url,
                COALESCE(a.request_time, s.completed_at, s.archived_at) AS request_time,
                s.view_token AS view_token,
                s.title AS title,
                s.author AS author,
                s.platform AS platform,
                s.status AS status,
                s.calibration_status AS calibration_status,
                s.summary_status AS summary_status,
                s.content_expired AS content_expired,
                COALESCE(s.created_at, s.completed_at, s.archived_at) AS created_at,
                ROW_NUMBER() OVER (
                    PARTITION BY s.task_id
                    ORDER BY COALESCE(a.request_time, s.completed_at, s.archived_at) DESC,
                             a.id DESC
                ) AS rn
            FROM task_audit_snapshots s
            LEFT JOIN api_audit_logs a
                ON a.task_id = s.task_id AND {join_sql}
            WHERE {" AND ".join(where_parts)}
        )
    """
    outer_sql = " AND ".join(outer_parts)
    count_sql = cte + f" SELECT COUNT(*) FROM raw WHERE {outer_sql}"
    scan_sql = cte + f"""
        SELECT task_id, video_url, request_time, view_token, title, author,
               platform, status, calibration_status, summary_status,
               content_expired, created_at
        FROM raw
        WHERE {outer_sql}
        ORDER BY strftime('%Y-%m-%d %H:%M:%f', request_time) DESC,
                 request_time DESC,
                 task_id DESC
        LIMIT ?
    """

    conn = sqlite3.connect(audit_logger.db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA query_only = 1")
        # One read transaction: COUNT and the scan share one snapshot.
        conn.execute("BEGIN")
        cur = conn.cursor()
        cur.execute(count_sql, params)
        total_candidates = int(cur.fetchone()[0])
        cur.execute(scan_sql, [*params, MAX_SCAN_TASKS])
        rows = [_row_dict(row) for row in cur.fetchall()]
    finally:
        conn.rollback()
        conn.close()
    return total_candidates, rows


def _author_filter(author: Optional[str]) -> tuple[str, list[str]]:
    if not author or not author.strip():
        return "", []
    names = [part.strip() for part in author.split(",") if part.strip()]
    if not names:
        return "", []
    if len(names) == 1:
        return "s.author = ?", names
    placeholders = ",".join("?" * len(names))
    return f"s.author IN ({placeholders})", names


def _row_dict(row: tuple) -> dict[str, Any]:
    item = dict(zip(_COLUMNS, row))
    item["content_expired"] = bool(item["content_expired"])
    return item


def _load_body(
    candidate: dict[str, Any],
    cache_manager,
    resolver: ViewTokenResolver,
    counters: dict[str, int],
    scope: str,
) -> dict[str, str]:
    """Read the bodies /view/<token> would export, or count why they are absent."""
    body = {"summary": "", "calibrated": ""}
    if candidate.get("content_expired"):
        _count_missing(counters, scope, body)
        return body
    task_id = candidate["task_id"]
    view_token = candidate["view_token"]
    try:
        # Re-submits of one video share a view_token; the task row is per task_id.
        # One task's cache.db metadata failure must not abort the rest of the scan.
        task_info = cache_manager.get_task_by_id(task_id)
        if task_info is not None and task_info.get("view_token") != view_token:
            task_info = None
        if task_info is None:
            by_token = cache_manager.get_task_by_view_token(view_token)
            task_info = by_token if by_token and by_token.get("task_id") == task_id else None
    except (StorageReadError, sqlite3.Error, OSError) as exc:
        _note_unreadable(counters, task_id, exc)
        return body
    if task_info is None:
        _count_missing(counters, scope, body)
        return body
    platform = task_info.get("platform")
    media_id = task_info.get("media_id")
    if (
        not isinstance(platform, str)
        or not platform
        or not isinstance(media_id, str)
        or not media_id
    ):
        _count_missing(counters, scope, body)
        return body
    try:
        cache = cache_manager.get_cache_strict(
            platform,
            media_id,
            use_speaker_recognition=bool(task_info.get("use_speaker_recognition")),
            exact_variant=True,
            include_optional_card=False,
        )
    except StorageReadError as exc:
        _note_unreadable(counters, task_id, exc)
        return body
    if not cache:
        _count_missing(counters, scope, body)
        return body
    # Same body selection and summary validity as /view/<token>: only a
    # calibrated or structured source answers, a stale structured artifact
    # never wins, and a non-generated summary is never shown.
    source, transcript, _structured = resolver._select_transcript_source(cache)
    if source in ("calibrated", "structured"):
        body["calibrated"] = _collapse(transcript)
    summary_state, summary = resolver._resolve_summary_state(task_info, cache)
    if summary_state == SummaryStatus.GENERATED:
        body["summary"] = _collapse(summary)
    _count_missing(counters, scope, body)
    return body


def _count_missing(counters: dict[str, int], scope: str, body: dict[str, str]) -> None:
    """Count one task when a requested transcript body could not be searched.

    ``all`` counts the task when either summary or calibrated is missing, so a
    partial body is not reported as fully covered. A task is counted at most
    once. ``meta`` does not read bodies.
    """
    if scope == "summary":
        missing = not body["summary"]
    elif scope == "calibrated":
        missing = not body["calibrated"]
    elif scope == "all":
        missing = not body["summary"] or not body["calibrated"]
    else:
        missing = False
    if missing:
        counters["missing"] += 1


def _note_unreadable(counters: dict[str, int], task_id: str, exc: BaseException) -> None:
    counters["unreadable"] += 1
    logger.warning(
        "search cache unreadable task_id={} error_type={}: {}",
        task_id,
        type(exc).__name__,
        exc,
    )


def _collapse(value: Any) -> str:
    return _WS_RE.sub(" ", value).strip() if isinstance(value, str) else ""


def _contains(text: str, needle: str) -> bool:
    if not text or not needle:
        return False
    return needle in text.casefold()


def _casefold_index(text: str) -> tuple[str, list[int]]:
    """Map each casefold code point back to the original character index.

    ``ß``.casefold() is ``ss`` and ``İ``.casefold() is ``i`` plus a combining dot,
    so a folded offset cannot be used to slice the original string.
    """
    parts: list[str] = []
    fold_to_orig: list[int] = []
    for index, char in enumerate(text):
        folded = char.casefold()
        parts.append(folded)
        fold_to_orig.extend([index] * len(folded))
    return "".join(parts), fold_to_orig


def _folded_span_to_orig(
    fold_to_orig: list[int],
    text_len: int,
    match_start: int,
    match_end: int,
) -> tuple[int, int]:
    """Return the original ``[start, end)`` covering a folded match."""
    orig_start = fold_to_orig[match_start]
    if match_end >= len(fold_to_orig):
        orig_end = text_len
    else:
        orig_end = fold_to_orig[match_end]
        # The match can end in the middle of one expanding character.
        if orig_end <= fold_to_orig[match_end - 1]:
            orig_end = fold_to_orig[match_end - 1] + 1
    if orig_end <= orig_start:
        orig_end = min(text_len, orig_start + 1)
    return orig_start, orig_end


def _build_snippet(text: str, needle: str, *, limit: int = SNIPPET_MAX_CHARS) -> str:
    """Keep at most ``limit`` original characters around the first hit.

    ``text`` is already whitespace-collapsed. The match is found on its
    casefold, then mapped back to ``text`` so the window stays on the hit.
    A body that already fits in ``limit`` is that window. A longer summary or
    calibrated body is truncated with ``...`` and is never returned whole.
    """
    if len(text) <= limit:
        return text
    folded, fold_to_orig = _casefold_index(text)
    start = folded.find(needle)
    if start < 0 or not fold_to_orig:
        return text[:limit] + "..."
    orig_start, orig_end = _folded_span_to_orig(
        fold_to_orig, len(text), start, start + len(needle)
    )
    span = orig_end - orig_start
    if span >= limit:
        window_start = orig_start
        window_end = orig_start + limit
    else:
        pad = limit - span
        window_start = max(0, orig_start - pad // 2)
        window_end = min(len(text), orig_end + (pad - pad // 2))
        if window_end - window_start < limit:
            if window_start == 0:
                window_end = min(len(text), limit)
            else:
                window_start = max(0, window_end - limit)
    prefix = "..." if window_start > 0 else ""
    suffix = "..." if window_end < len(text) else ""
    return prefix + text[window_start:window_end] + suffix
