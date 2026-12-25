"""Read-only progressive-disclosure transcript search route."""

import asyncio
import sqlite3
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query

from ..context import ApiError, get_audit_logger, get_cache_manager, get_logger, lazy_resource
from ..services.search import search_transcripts
from ..services.transcription import TranscribeResponse, verify_token
from .audit import IsoDate

router = APIRouter(prefix="/api", tags=["search"])

logger = lazy_resource(get_logger)
audit_logger = lazy_resource(get_audit_logger)


@router.get("/search")
async def search(
    q: str = Query(..., min_length=1, max_length=200),
    scope: Literal["meta", "summary", "calibrated", "all"] = Query("all"),
    platform: Optional[str] = Query(None),
    author: Optional[str] = Query(None),
    start_date: Optional[IsoDate] = Query(None),
    end_date: Optional[IsoDate] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_info: dict = Depends(verify_token),
):
    """Search the caller's own finished URL transcripts. Never returns full text."""
    user_id = user_info.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        logger.error("search: caller has no user_id, denying access (fail-closed)")
        raise ApiError(401, "caller_identity_missing")
    normalized = q.strip()
    if not normalized:
        raise ApiError(400, "invalid_search_query")

    try:
        data = await asyncio.to_thread(
            search_transcripts,
            user_id=user_id,
            query=normalized,
            scope=scope,
            platform=platform,
            author=author,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
            audit_logger=audit_logger,
            cache_manager=get_cache_manager(),
        )
    except sqlite3.Error as exc:
        logger.error("search unavailable: {}", exc)
        raise ApiError(503, "search_unavailable") from exc

    return TranscribeResponse(code=200, message="搜索成功", data=data)
