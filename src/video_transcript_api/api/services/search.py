"""Read-only progressive-disclosure search over the caller's own transcripts.

Candidates come only from audit.db rows the caller owns. Cache files are
opened after that filter, and only for summary/calibrated scopes. Snippets
never include the full summary or calibrated body.
"""

import re
import sqlite3
from typing import Any, Optional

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
    needle = query.casefold()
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
    hits: list[dict[str, Any]] = []
    for candidate in rows:
        body = (
            _load_body(candidate, cache_manager, counters)
            if needs_body
            else {}
        )
        values = {
            "title": candidate.get("title") or "",
            "author": candidate.get("author") or "",
            "url": candidate.get("video_url") or "",
            "summary": body.get("summary") or "",
            "calibrated": body.get("calibrated") or "",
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
        cur = conn.cursor()
        cur.execute(count_sql, params)
        total_candidates = int(cur.fetchone()[0])
        cur.execute(scan_sql, [*params, MAX_SCAN_TASKS])
        rows = [_row_dict(row) for row in cur.fetchall()]
    finally:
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


def _load_body(candidate: dict[str, Any], cache_manager, counters: dict[str, int]) -> dict[str, str]:
    task_id = candidate["task_id"]
    if candidate.get("content_expired"):
        counters["missing"] += 1
        return {}
    try:
        task_info = cache_manager.get_task_by_view_token(candidate["view_token"])
    except StorageReadError as exc:
        _note_unreadable(counters, task_id, exc)
        return {}
    if not task_info or task_info.get("task_id") != task_id:
        counters["missing"] += 1
        return {}
    platform = task_info.get("platform")
    media_id = task_info.get("media_id")
    if (
        not isinstance(platform, str)
        or not platform
        or not isinstance(media_id, str)
        or not media_id
    ):
        counters["missing"] += 1
        return {}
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
        return {}
    if not cache:
        counters["missing"] += 1
        return {}
    return {
        "summary": _text(cache.get("llm_summary")),
        "calibrated": _text(cache.get("llm_calibrated")),
    }


def _note_unreadable(counters: dict[str, int], task_id: str, exc: BaseException) -> None:
    counters["unreadable"] += 1
    logger.warning(
        "search cache unreadable task_id={} error_type={}: {}",
        task_id,
        type(exc).__name__,
        exc,
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _contains(text: str, needle: str) -> bool:
    if not text or not needle:
        return False
    return needle in text.casefold()


def _casefold_map(text: str) -> tuple[str, list[int]]:
    parts: list[str] = []
    index_map: list[int] = []
    for index, char in enumerate(text):
        folded = char.casefold()
        parts.append(folded)
        index_map.extend([index] * len(folded))
    return "".join(parts), index_map


def _build_snippet(text: str, needle: str, *, limit: int = SNIPPET_MAX_CHARS) -> str:
    """Collapse whitespace and keep at most ``limit`` characters around the hit."""
    collapsed = _WS_RE.sub(" ", text).strip()
    if len(collapsed) <= limit:
        return collapsed
    folded, index_map = _casefold_map(collapsed)
    found = folded.find(needle)
    if found < 0 or not index_map:
        return collapsed[:limit] + "..."
    start = index_map[found]
    end = index_map[min(found + len(needle), len(index_map)) - 1] + 1
    if end - start >= limit:
        window_start = start
        window_end = start + limit
    else:
        pad = limit - (end - start)
        window_start = max(0, start - pad // 2)
        window_end = min(len(collapsed), end + (pad - pad // 2))
        if window_end - window_start < limit:
            if window_start == 0:
                window_end = min(len(collapsed), limit)
            else:
                window_start = max(0, window_end - limit)
    prefix = "..." if window_start > 0 else ""
    suffix = "..." if window_end < len(collapsed) else ""
    return prefix + collapsed[window_start:window_end] + suffix
