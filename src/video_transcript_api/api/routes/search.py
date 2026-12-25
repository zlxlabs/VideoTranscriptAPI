"""Read-only progressive-disclosure transcript search route.

POST /api/search takes the query in a JSON body so the search term is not
written into reverse-proxy or uvicorn access logs.
"""

import asyncio
import sqlite3
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..context import ApiError, get_audit_logger, get_cache_manager, get_logger, lazy_resource
from ..services.search import search_transcripts
from ..services.transcription import TranscribeResponse, verify_token
from .audit import IsoDate

router = APIRouter(prefix="/api", tags=["search"])

logger = lazy_resource(get_logger)
audit_logger = lazy_resource(get_audit_logger)


class SearchRequest(BaseModel):
    """JSON body for POST /api/search. Query-string ``q`` is not accepted."""

    q: str = Field(..., min_length=1, max_length=200)
    scope: Literal["meta", "summary", "calibrated", "all"] = "all"
    platform: Optional[str] = None
    author: Optional[str] = None
    start_date: Optional[IsoDate] = None
    end_date: Optional[IsoDate] = None
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0)


@router.post("/search")
async def search(
    body: SearchRequest,
    user_info: dict = Depends(verify_token),
):
    """Search the caller's own finished URL transcripts.

    ``snippet`` is a bounded window around the hit, at most 160 original
    characters. Longer bodies are not returned whole; shorter bodies are
    shown as-is. Full text is fetched from /view/<token>.
    """
    user_id = user_info.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        logger.error("search: caller has no user_id, denying access (fail-closed)")
        raise ApiError(401, "caller_identity_missing")
    normalized = body.q.strip()
    if not normalized:
        raise ApiError(400, "invalid_search_query")

    try:
        data = await asyncio.to_thread(
            search_transcripts,
            user_id=user_id,
            query=normalized,
            scope=body.scope,
            platform=body.platform,
            author=body.author,
            start_date=body.start_date,
            end_date=body.end_date,
            limit=body.limit,
            offset=body.offset,
            audit_logger=audit_logger,
            cache_manager=get_cache_manager(),
        )
    except sqlite3.Error as exc:
        logger.error("search unavailable: {}", exc)
        raise ApiError(503, "search_unavailable") from exc

    return TranscribeResponse(code=200, message="搜索成功", data=data)
