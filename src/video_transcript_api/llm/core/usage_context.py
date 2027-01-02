"""Backward-compatible re-export of ``video_transcript_api.llm.usage_context``.

Canonical implementation lives at ``llm/usage_context.py`` so ``llm/llm.py``
can record usage snapshots without initializing ``llm/core/__init__.py``.
"""

from ..usage_context import (
    ChatUsageSnapshot,
    _DEFAULT_CALL_CONTEXT,
    _call_context,
    _chat_usage_log,
    bind_task_id,
    get_context,
    peek_chat_result_usage,
    pop_chat_result_usage,
    record_chat_result_usage,
    reset_context_for_testing,
    set_context,
)

__all__ = [
    "ChatUsageSnapshot",
    "bind_task_id",
    "get_context",
    "peek_chat_result_usage",
    "pop_chat_result_usage",
    "record_chat_result_usage",
    "reset_context_for_testing",
    "set_context",
]
