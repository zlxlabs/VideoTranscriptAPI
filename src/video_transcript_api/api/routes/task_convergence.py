"""Shared idempotent state-convergence helpers for /api/generate_notes and /api/resummarize.

Output language is the process-global ``i18n.get_language()`` value. Neither
``GenerateNotesRequest`` nor ``ResummarizeRequest`` carries a per-request
language, so every in-flight task in this process targets that same language.
Attaching one does not mix generation languages.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import HTTPException, Request

from ...cache.cache_manager import language_mismatched_generation_layers
from ...utils.llm_status import NotesStatus, SummaryStatus
from ...utils.task_status import TaskStatus
from ..context import ApiError
from ..services.transcription import TranscribeResponse

ConvergenceLayer = Literal["notes", "summary"]

_ALREADY_EXISTS_MESSAGES: dict[ConvergenceLayer, str] = {
    "notes": "详细笔记已存在",
    "summary": "总结已存在",
}
_COALESCED_MESSAGES: dict[ConvergenceLayer, str] = {
    "notes": "已有进行中的详细笔记任务",
    "summary": "已有进行中的总结生成任务",
}
_LAYER_LABELS: dict[ConvergenceLayer, str] = {
    "notes": "详细笔记",
    "summary": "总结生成",
}


def is_notes_task_options(value: Any) -> bool:
    """Return whether persisted processing options identify a notes-only task."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return False
    return isinstance(value, dict) and value.get("notes") is True


def is_summary_task_options(value: Any) -> bool:
    """Return whether persisted processing options identify a summary-only task."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return False
    return (
        isinstance(value, dict)
        and value.get("summarize") is True
        and value.get("calibrate") is False
        and value.get("infer_speaker_names") is False
        and value.get("chapters") is False
        and value.get("notes") is not True
    )


def _find_inflight_task(
    cursor: Any,
    view_token: str,
    matcher: Callable[[Any], bool],
) -> str | None:
    """Find an in-flight task matching ``matcher`` without grouping uploads by blank alias.

    The matched task uses the same process-global ``i18n.get_language()`` as
    this request: these endpoints have no per-request language override.
    """
    if view_token.startswith("upload_"):
        cursor.execute(
            "SELECT media_id FROM local_uploads WHERE view_token = ?",
            (view_token,),
        )
        upload = cursor.fetchone()
        if upload is None:
            return None
        cursor.execute(
            """SELECT task_id, processing_options FROM task_status
               WHERE platform = 'local_upload' AND media_id = ?
                 AND status IN (?, ?, ?)
               ORDER BY created_at DESC""",
            (
                upload["media_id"],
                TaskStatus.QUEUED,
                TaskStatus.PROCESSING,
                TaskStatus.CALIBRATING,
            ),
        )
    else:
        cursor.execute(
            """SELECT task_id, processing_options FROM task_status
               WHERE view_token = ? AND status IN (?, ?, ?)
               ORDER BY created_at DESC""",
            (
                view_token,
                TaskStatus.QUEUED,
                TaskStatus.PROCESSING,
                TaskStatus.CALIBRATING,
            ),
        )
    for task_row in cursor.fetchall():
        if matcher(task_row["processing_options"]):
            return task_row["task_id"]
    return None


def find_inflight_notes_task(cursor: Any, view_token: str) -> str | None:
    """Find an in-flight notes-only task for ``view_token``."""
    return _find_inflight_task(cursor, view_token, is_notes_task_options)


def find_inflight_summary_task(cursor: Any, view_token: str) -> str | None:
    """Find an in-flight summary-only task for ``view_token``."""
    return _find_inflight_task(cursor, view_token, is_summary_task_options)


def read_fresh_llm_status(cache_dir: str | None) -> dict[str, Any] | None:
    """Read the authoritative llm_status.json object from the cache directory.

    Missing file returns None. Invalid JSON or a non-object payload raises
    (fail-loud).
    """
    if not cache_dir:
        raise ValueError("LLM cache directory is unavailable")
    status_file = Path(cache_dir) / "llm_status.json"
    if not status_file.exists():
        return None
    status_payload = json.loads(status_file.read_text(encoding="utf-8"))
    if not isinstance(status_payload, dict):
        raise ValueError("llm_status.json must contain a JSON object")
    return status_payload


def read_fresh_artifact_text(cache_dir: str | None, filename: str) -> str:
    """Read a text artifact from the cache directory; missing file returns empty string."""
    if not cache_dir:
        raise ValueError("LLM cache directory is unavailable")
    artifact_file = Path(cache_dir) / filename
    if not artifact_file.exists():
        return ""
    return artifact_file.read_text(encoding="utf-8")


def _has_language_mismatch(cache_data: dict[str, Any], layer: str) -> bool:
    return any(
        mismatched_layer == layer
        for mismatched_layer, _old, _new in language_mismatched_generation_layers(
            cache_data
        )
    )


def is_notes_already_generated(cache_data: dict[str, Any]) -> bool:
    """Return whether non-empty notes are already generated for the active language."""
    existing_notes = (cache_data.get("llm_notes") or "").strip()
    notes_status = (cache_data.get("llm_status") or {}).get("notes_status")
    if not existing_notes or notes_status != NotesStatus.GENERATED:
        return False
    return not _has_language_mismatch(cache_data, "notes")


def is_summary_already_generated(cache_data: dict[str, Any]) -> bool:
    """Return whether a non-empty summary is already generated for the active language."""
    existing_summary = (cache_data.get("llm_summary") or "").strip()
    existing_summary_status = (cache_data.get("llm_status") or {}).get("summary_status")
    if not existing_summary or existing_summary_status != SummaryStatus.GENERATED:
        return False
    return not _has_language_mismatch(cache_data, "summary")


def _is_layer_already_generated(layer: ConvergenceLayer, cache_data: dict[str, Any]) -> bool:
    if layer == "notes":
        return is_notes_already_generated(cache_data)
    return is_summary_already_generated(cache_data)


def _find_inflight_layer_task(layer: ConvergenceLayer, cursor: Any, view_token: str) -> str | None:
    if layer == "notes":
        return find_inflight_notes_task(cursor, view_token)
    return find_inflight_summary_task(cursor, view_token)


def _is_fresh_layer_generated(layer: ConvergenceLayer, cache_file_path: str | None) -> bool:
    fresh_status = read_fresh_llm_status(cache_file_path)
    fresh_cache: dict[str, Any] = {
        "llm_status": fresh_status or {},
        "file_path": cache_file_path,
    }
    if layer == "summary":
        fresh_cache["llm_summary"] = read_fresh_artifact_text(
            cache_file_path, "llm_summary.txt"
        )
    else:
        fresh_cache["llm_notes"] = read_fresh_artifact_text(
            cache_file_path, "llm_notes.txt"
        )
    return _is_layer_already_generated(layer, fresh_cache)


def log_and_build_already_exists_response(
    *,
    audit_logger: Any,
    api_key: str | None,
    user_id: str | None,
    endpoint: str,
    request: Request,
    start_time: datetime.datetime,
    view_token: str,
    message: str,
) -> TranscribeResponse:
    """Audit and return an idempotent already_exists convergence response."""
    processing_time_ms = int(
        (datetime.datetime.now() - start_time).total_seconds() * 1000
    )
    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint=endpoint,
        processing_time_ms=processing_time_ms,
        status_code=200,
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )
    return TranscribeResponse(
        code=200,
        message=message,
        data={"view_token": view_token, "status": "already_exists"},
    )


def log_and_build_coalesced_response(
    *,
    audit_logger: Any,
    api_key: str | None,
    user_id: str | None,
    endpoint: str,
    request: Request,
    start_time: datetime.datetime,
    view_token: str,
    task_id: str,
    message: str,
) -> TranscribeResponse:
    """Audit and return an attached in-flight task convergence response."""
    processing_time_ms = int(
        (datetime.datetime.now() - start_time).total_seconds() * 1000
    )
    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint=endpoint,
        processing_time_ms=processing_time_ms,
        status_code=202,
        task_id=task_id,
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )
    return TranscribeResponse(
        code=202,
        message=message,
        data={
            "task_id": task_id,
            "view_token": view_token,
            "coalesced": True,
        },
    )


def _release_registered_slot(
    release_registration: Callable[[], None] | None,
    *,
    registered: bool,
    layer: ConvergenceLayer,
    logger: Any,
) -> None:
    if not registered or release_registration is None:
        return
    try:
        release_registration()
    except Exception as exc:
        logger.error(f"释放{_LAYER_LABELS[layer]}在途槽位失败: {exc}")
        raise


def admit_or_converge_task(
    *,
    layer: ConvergenceLayer,
    cache_manager: Any,
    admit_upload: Callable[..., str],
    view_token: str,
    user_id: str | None,
    api_key: str | None,
    cache_data: dict[str, Any],
    task_id: str,
    task_info: dict[str, Any],
    processing_options: dict[str, Any],
    webhooks: dict[str, Any],
    audit_logger: Any,
    endpoint: str,
    request: Request,
    start_time: datetime.datetime,
    logger: Any,
    admit: Callable[[], str | None],
    release_registration: Callable[[], None] | None = None,
) -> tuple[TranscribeResponse | None, bool]:
    """Serialize admission, convergence, capacity, and task INSERT.

    Order inside one ``BEGIN IMMEDIATE`` transaction: upload gate, in-flight
    attach, fresh non-empty artifact, then ``admit`` and INSERT. Convergence
    returns without taking a registry slot or a busy lock, so attaching to an
    existing task never occupies either. A slot (and the busy lock taken with
    it, see ``inflight_registry.admit_new_task``) acquired before a failed
    INSERT is released here before the error propagates.

    ``admit`` returns None when the new task may proceed, otherwise the API
    error code the caller must reject with (capacity full or deploy busy).
    """
    label = _LAYER_LABELS[layer]
    cache_file_path = cache_data.get("file_path")
    inflight_task_id: str | None = None
    generated_during_admission = False
    registered = False

    try:
        with cache_manager._get_cursor() as cursor:
            # Serialize check + insert so concurrent requests cannot both
            # observe "no in-flight task" and enqueue duplicates.
            cursor.execute("BEGIN IMMEDIATE")
            try:
                child_view_token = admit_upload(cursor, view_token, user_id, cache_data)
                inflight_task_id = _find_inflight_layer_task(layer, cursor, view_token)
            except HTTPException:
                raise
            except Exception as exc:
                logger.error(f"查询在途{label}任务失败(fail-closed 拒绝): {exc}")
                if layer == "notes":
                    raise ApiError(503, "notes_status_unavailable") from exc
                raise ApiError(503, "service_unavailable") from exc
            if inflight_task_id is None:
                generated_during_admission = _is_fresh_layer_generated(
                    layer, cache_file_path
                )
                if not generated_during_admission:
                    denial = admit()
                    if denial == "service_busy":
                        logger.warning(
                            f"busy lock denied, reject {label} task: {view_token}"
                        )
                        raise ApiError(503, "service_busy")
                    if denial is not None:
                        logger.warning(
                            f"在途 LLM 任务已达受理上限，拒绝{label}任务: {view_token}"
                        )
                        raise ApiError(503, "task_capacity_reached")
                    registered = True
                    cursor.execute(
                        """
                        INSERT INTO task_status
                        (task_id, view_token, url, platform, media_id,
                         use_speaker_recognition, status, title, author,
                         processing_options, submitted_by, notify_targets)
                        VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            child_view_token,
                            task_info.get("url", ""),
                            cache_data.get("platform"),
                            cache_data.get("media_id"),
                            cache_data.get("use_speaker_recognition", False),
                            cache_data.get("title", ""),
                            cache_data.get("author", ""),
                            json.dumps(processing_options, sort_keys=True),
                            user_id,
                            json.dumps(webhooks, sort_keys=True),
                        ),
                    )
    except HTTPException:
        _release_registered_slot(
            release_registration, registered=registered, layer=layer, logger=logger
        )
        raise
    except Exception as exc:
        _release_registered_slot(
            release_registration, registered=registered, layer=layer, logger=logger
        )
        logger.error(f"创建{label}任务失败: {exc}")
        if layer == "notes":
            raise ApiError(500, "notes_creation_failed", error=str(exc)) from exc
        raise ApiError(500, "resummary_creation_failed", error=str(exc)) from exc

    if inflight_task_id is not None:
        logger.info(
            f"准入期间发现已有在途{label}任务，附着返回: "
            f"view_token={view_token}, task_id={inflight_task_id}"
        )
        return log_and_build_coalesced_response(
            audit_logger=audit_logger,
            api_key=api_key,
            user_id=user_id,
            endpoint=endpoint,
            request=request,
            start_time=start_time,
            view_token=view_token,
            task_id=inflight_task_id,
            message=_COALESCED_MESSAGES[layer],
        ), False
    if generated_during_admission:
        logger.info(f"{label}产物已在准入期间生成，幂等收敛返回 already_exists: {view_token}")
        return log_and_build_already_exists_response(
            audit_logger=audit_logger,
            api_key=api_key,
            user_id=user_id,
            endpoint=endpoint,
            request=request,
            start_time=start_time,
            view_token=view_token,
            message=_ALREADY_EXISTS_MESSAGES[layer],
        ), False
    return None, registered
