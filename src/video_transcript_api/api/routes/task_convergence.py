"""Shared idempotent admission for recalibration, summaries, and notes.

Output language is process-global: the reprocess requests do not carry a
per-request language, so attaching to a running task cannot mix languages.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any, Callable, Literal

from fastapi import HTTPException, Request

from ...cache.variant_isolation import CacheGenerationMismatch, generation_from_exact_snapshot
from ...utils.llm_status import LayerValidity, artifact_layer_validity
from ...utils.task_status import TaskStatus
from ..context import ApiError
from ..services.transcription import TranscribeResponse

ConvergenceLayer = Literal["notes", "summary", "recalibrate"]

# Recalibration and ordinary transcription can have identical processing
# options. Keep the operation in the opaque ID, not in the feature gates.
RECALIBRATE_TASK_ID_PREFIX = "task_recalibrate_"


def recalibrate_task_id_prefix(lineage: str) -> str:
    """Return the task ID prefix scoping recalibration coalescing to ``lineage``."""
    if not lineage:
        raise ValueError("recalibration lineage must be non-empty")
    return f"{RECALIBRATE_TASK_ID_PREFIX}{hashlib.sha256(lineage.encode('utf-8')).hexdigest()[:12]}_"

_ALREADY_EXISTS_MESSAGES: dict[ConvergenceLayer, str] = {
    "notes": "详细笔记已存在",
    "summary": "总结已存在",
}
_COALESCED_MESSAGES: dict[ConvergenceLayer, str] = {
    "notes": "已有进行中的详细笔记任务",
    "summary": "已有进行中的总结生成任务",
    "recalibrate": "已有进行中的重新校对任务",
}
_LAYER_LABELS: dict[ConvergenceLayer, str] = {
    "notes": "详细笔记",
    "summary": "总结生成",
    "recalibrate": "重新校对",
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
            """SELECT task_id, processing_options, use_speaker_recognition,
                      submitted_by, notify_targets FROM task_status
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
            """SELECT task_id, processing_options, use_speaker_recognition,
                      submitted_by, notify_targets FROM task_status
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
        if matcher(task_row):
            return task_row["task_id"]
    return None


def find_inflight_notes_task(cursor: Any, view_token: str) -> str | None:
    """Find an in-flight notes-only task for ``view_token``."""
    return _find_inflight_task(
        cursor, view_token, lambda row: is_notes_task_options(row["processing_options"]),
    )


def find_inflight_summary_task(cursor: Any, view_token: str) -> str | None:
    """Find an in-flight summary-only task for ``view_token``."""
    return _find_inflight_task(
        cursor, view_token, lambda row: is_summary_task_options(row["processing_options"]),
    )


def _find_inflight_layer_task(
    layer: ConvergenceLayer,
    cursor: Any,
    view_token: str,
    variant: bool,
    user_id: str | None,
    webhooks: dict[str, Any],
    expected_lineage: str | None = None,
) -> str | None:
    if layer == "notes":
        return find_inflight_notes_task(cursor, view_token)
    if layer == "summary":
        return find_inflight_summary_task(cursor, view_token)
    prefix = recalibrate_task_id_prefix(expected_lineage or "")
    # Compare the resolved destinations as mappings, not JSON text. SQL NULL
    # is a legacy row with live defaults, not a stored empty destination map.
    return _find_inflight_task(
        cursor, view_token,
        lambda row: row["task_id"].startswith(prefix)
        and bool(row["use_speaker_recognition"]) == variant
        and row["submitted_by"] == user_id
        and row["notify_targets"] is not None
        and json.loads(row["notify_targets"]) == webhooks,
    )


def _require_current_lineage(cursor: Any, cache_data: dict[str, Any]) -> Any:
    platform, media_id = cache_data["platform"], cache_data["media_id"]
    variant = int(bool(cache_data["use_speaker_recognition"]))
    row = cursor.execute(
        "SELECT files_loc, lineage, use_speaker_recognition FROM video_cache "
        "WHERE platform = ? AND media_id = ? AND use_speaker_recognition = ?",
        (platform, media_id, variant),
    ).fetchone()
    expected_lineage = generation_from_exact_snapshot(cache_data)
    if row is None or not expected_lineage or row["lineage"] != expected_lineage:
        raise CacheGenerationMismatch(
            f"CACHE-GENERATION-MISMATCH: cache lineage superseded for {platform}/{media_id} "
            f"variant={variant} expected={expected_lineage!r} "
            f"current={row['lineage'] if row is not None else None!r}"
        )
    return row


def _is_fresh_layer_generated(
    layer: ConvergenceLayer, cursor: Any, cache_manager: Any, cache_data: dict[str, Any],
) -> bool:
    row = _require_current_lineage(cursor, cache_data)
    # BEGIN IMMEDIATE pins the publication. Writers acquire media_lock before
    # SQLite, so read the immutable directory without taking that lock here.
    fresh_cache = cache_manager._read_cache_row(row, include_optional_card=False)
    fresh_status = fresh_cache.get("llm_status") or {}
    # Explicit regeneration does not converge on an intentional skip.
    return (
        fresh_status.get(f"{layer}_status") == "generated"
        and artifact_layer_validity(fresh_cache, layer=layer) is LayerValidity.SATISFIED
    )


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
    record_task_in_audit: bool,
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
        # History counts submission audit rows with a task ID. Attaching to a
        # recalibration is still an API call, but not a second submission.
        task_id=task_id if record_task_in_audit else None,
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

    Order inside one ``BEGIN IMMEDIATE`` transaction: upload gate, recalibrate
    lineage check, in-flight attach, fresh artifact (summary/notes only), then
    ``admit`` and INSERT. Explicit recalibration reruns unless compatible work
    is already in flight.
    Convergence returns without taking a registry slot or busy lock. A slot
    (and the busy lock taken with it, see ``inflight_registry.admit_new_task``)
    acquired before a failed INSERT is released here before the error propagates.

    ``admit`` returns None when the new task may proceed, otherwise the API
    error code the caller must reject with (capacity full or deploy busy).
    """
    label = _LAYER_LABELS[layer]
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
                expected_lineage: str | None = None
                if layer == "recalibrate":
                    expected_lineage = _require_current_lineage(cursor, cache_data)["lineage"]
                inflight_task_id = _find_inflight_layer_task(
                    layer, cursor, view_token, bool(cache_data.get("use_speaker_recognition")),
                    user_id, webhooks, expected_lineage=expected_lineage,
                )
            except HTTPException:
                raise
            except Exception as exc:
                if layer == "recalibrate":
                    raise
                logger.error(f"查询在途{label}任务失败(fail-closed 拒绝): {exc}")
                if layer == "notes":
                    raise ApiError(503, "notes_status_unavailable") from exc
                raise ApiError(503, "service_unavailable") from exc
            if inflight_task_id is None:
                generated_during_admission = layer != "recalibrate" and _is_fresh_layer_generated(
                    layer, cursor, cache_manager, cache_data,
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
        if layer == "summary":
            raise ApiError(500, "resummary_creation_failed", error=str(exc)) from exc
        raise ApiError(500, "recalibration_creation_failed", error=str(exc)) from exc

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
            record_task_in_audit=layer != "recalibrate",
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
