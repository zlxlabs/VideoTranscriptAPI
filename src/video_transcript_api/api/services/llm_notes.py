"""分章详细笔记生成与锚点指纹校验（从 llm_ops.py 拆分）。

包含：
- `_resolve_chapters_timeline_segments`：协调器 chapters 种子的缓存侧输入梯度
- `_validate_notes_commit_fingerprint`：笔记提交前的章节锚点指纹复核
- `_handle_notes_generation`：仅笔记任务（notes-only）的生成与落盘

被测试 monkeypatch 的门面属性（cache_manager / logger / llm_coordinator /
NotesProcessor / finalize_terminal_status_and_notify / get_notification_router /
log_language_mismatch_regenerate）一律在函数体内经 `_facade.<attr>` 动态读取，
不在本模块顶层早绑定——保证 `llm_ops` 上的 patch 100% 生效。
"""

import json
from pathlib import Path
from typing import Optional

from ...cache.cache_manager import language_mismatched_generation_layers
from ...cache.variant_isolation import CacheGenerationMismatch, resolve_variant_artifact_dir
from ...errors import StorageReadError
from ...i18n import get_language
from ...llm.core.usage_context import set_context
from ...llm.processors.notes_processor import (
    compute_notes_anchor_fingerprint,
    load_notes_source_segments,
)
from ...utils.llm_status import NotesStatus, snapshot_chapter_timeline
from ...utils.perf_tracker import PerfTracker
from ...utils.task_status import TaskStatus
from ..context import inflight_result_guard, publish_inflight_result
from .llm_presentation import _provenance_layers

_NOTES_STALE_CHAPTERS_ERROR = (
    "chapters changed during notes generation, "
    "notes discarded to avoid misalignment"
)


def _resolve_chapters_timeline_segments(
    *,
    llm_task: dict,
    platform: Optional[str],
    media_id: Optional[str],
    use_speaker_recognition: bool,
) -> tuple[Optional[list], str]:
    """Resolve the pre-coordinator seed; this-round dialogs have priority there."""
    task_kind = llm_task.get("timeline_segments_kind")
    if task_kind == "none":
        return None, "none"
    task_segments = llm_task.get("timeline_segments")
    if isinstance(task_segments, list) and task_segments:
        return task_segments, task_kind or "segments"

    # Resolve facade dependencies at call time so tests can patch them.
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager

    if platform and media_id:
        get_cache = getattr(cache_manager, "get_cache_strict", None)
        if callable(get_cache):
            try:
                cache_snapshot = get_cache(
                    platform,
                    media_id,
                    use_speaker_recognition=use_speaker_recognition,
                    exact_variant=True,
                    include_optional_card=False,
                )
            except Exception as exc:
                logger.warning(
                    f"CACHE-READ-DEGRADED-CHAPTERS-GRADIENT {platform}/{media_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                cache_snapshot = None
            if cache_snapshot:
                return snapshot_chapter_timeline(cache_snapshot)

    return None, "none"


def _validate_notes_commit_fingerprint(
    *,
    cache_dir: str,
    generated_fingerprint: Optional[str],
) -> None:
    """Reject notes generated against a chapter anchor that is no longer current."""
    try:
        chapters_payload = json.loads(
            (Path(cache_dir) / "llm_chapters.json").read_text(encoding="utf-8")
        )
        source = chapters_payload.get("source")
        stored_fingerprint = source.get("fingerprint")
        source_kind = source.get("kind")
        current_segments, _ = load_notes_source_segments(
            cache_dir,
            source_kind=source_kind,
        )
        current_fingerprint = compute_notes_anchor_fingerprint(
            current_segments or []
        )
    except Exception as exc:
        raise RuntimeError(_NOTES_STALE_CHAPTERS_ERROR) from exc

    if (
        not generated_fingerprint
        or generated_fingerprint != stored_fingerprint
        or generated_fingerprint != current_fingerprint
    ):
        raise RuntimeError(_NOTES_STALE_CHAPTERS_ERROR)


def _handle_notes_generation(
    *,
    llm_task: dict,
    tracker: PerfTracker,
    processing_options: dict,
    expected_files_loc: str,
    notes_outcome: dict,
) -> Optional[dict]:
    """Run and persist a notes-only task without touching existing LLM layers."""
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager
    llm_coordinator = _facade.llm_coordinator
    NotesProcessor = _facade.NotesProcessor
    finalize_terminal_status_and_notify = _facade.finalize_terminal_status_and_notify
    get_notification_router = _facade.get_notification_router
    log_language_mismatch_regenerate = _facade.log_language_mismatch_regenerate

    task_id = llm_task["task_id"]
    platform = llm_task.get("platform")
    media_id = llm_task.get("media_id")
    use_speaker_recognition = bool(llm_task.get("use_speaker_recognition", False))
    if not platform or not media_id:
        raise ValueError("Detailed notes task requires platform and media_id")
    variant = dict(use_speaker_recognition=use_speaker_recognition)
    with cache_manager.media_lock(platform, media_id):
        cache_dir = resolve_variant_artifact_dir(
            cache_manager, platform, media_id, **variant,
            expected_files_loc=expected_files_loc, caller="_handle_notes_generation",
        )
        if cache_dir is None:
            raise FileNotFoundError(f"exact cache variant not found for {platform}/{media_id}")
        cache_dir = cache_dir.resolve()
        if not cache_dir.is_relative_to(cache_manager.cache_dir.resolve()):
            raise CacheGenerationMismatch(
                f"CACHE-GENERATION-MISMATCH: cache_dir outside cache root: {cache_dir!r}"
            )
        notes_status_snapshot = cache_manager.get_cache_strict(
            platform, media_id, **variant, exact_variant=True, include_optional_card=False,
        )
        expected_files_loc = notes_status_snapshot["lineage"] or notes_status_snapshot["files_loc"]
    for layer_name, old_language, new_language in language_mismatched_generation_layers(
        notes_status_snapshot,
    ):
        if layer_name == "notes":
            log_language_mismatch_regenerate(layer_name, old_language, new_language)

    chapter_count = 0
    try:
        chapters_payload = json.loads(
            (Path(cache_dir) / "llm_chapters.json").read_text(encoding="utf-8")
        )
        chapters = (
            chapters_payload.get("chapters")
            if isinstance(chapters_payload, dict)
            else None
        )
        if isinstance(chapters, list):
            chapter_count = len(chapters)
        else:
            logger.warning("Detailed notes chapters payload is missing a chapter list: {}", task_id)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read detailed notes chapter count for {}: {}", task_id, exc)

    def write_notes_progress(done: int, total: int) -> None:
        """Persist notes progress without interrupting the notes generation flow."""
        try:
            written = cache_manager.update_task_progress(
                task_id,
                progress={"stage": "notes", "done": done, "total": total},
            )
            if not written:
                logger.warning("Detailed notes progress update was rejected: {}", task_id)
        except Exception:
            logger.exception("Failed to persist detailed notes progress: {}", task_id)

    write_notes_progress(0, chapter_count)

    committing = False
    try:
        notes_processor = NotesProcessor(
            llm_client=llm_coordinator.llm_client,
            config=llm_coordinator.config,
        )
        selected_models = llm_coordinator.config.get_models()
        cache_manager.update_task_llm_config(task_id, dict(selected_models))
        with tracker.track("llm_processing"), set_context(stage="notes"):
            notes_result = notes_processor.process(
                cache_dir=cache_dir,
                selected_models=selected_models,
                progress_callback=write_notes_progress,
            )
            if (
                notes_result.status != NotesStatus.GENERATED
                or not isinstance(notes_result.text, str)
                or not notes_result.text.strip()
            ):
                error_message = (
                    notes_result.error
                    or "Detailed notes processor returned no complete artifact"
                )
                raise RuntimeError(error_message)

        committing = True
        with inflight_result_guard(cache_manager, task_id), cache_manager.media_lock(platform, media_id):
            current = resolve_variant_artifact_dir(
                cache_manager, platform, media_id, **variant,
                expected_files_loc=expected_files_loc, caller="_handle_notes_generation",
            )
            if current is None:
                raise FileNotFoundError(f"exact cache variant not found for {platform}/{media_id}")
            notes_cache = cache_manager.get_cache_strict(
                platform, media_id, **variant, exact_variant=True, include_optional_card=False,
            )
            _validate_notes_commit_fingerprint(
                cache_dir=current,
                generated_fingerprint=notes_result.fingerprint,
            )
            notes_layers = dict(_provenance_layers(notes_cache.get("llm_status")))
            notes_record = notes_layers.get("notes")
            notes_layers["notes"] = {
                **(notes_record if isinstance(notes_record, dict) else {}),
                "language": get_language(),
            }
            with cache_manager.stage_llm_publication(
                platform, media_id, **variant, expected_files_loc=expected_files_loc,
            ) as staged:
                cache_manager.write_llm_artifact(staged, "notes", notes_result.text)
                cache_manager.write_llm_status(staged, {
                    "notes_status": NotesStatus.GENERATED,
                    "artifact_provenance": {
                        "schema_version": "artifact-provenance-v1",
                        "layers": notes_layers,
                    },
                })
        notes_outcome["notes_status"] = NotesStatus.GENERATED
        status_written = finalize_terminal_status_and_notify(
            task_id,
            TaskStatus.SUCCESS,
            url=llm_task.get("display_url") or llm_task.get("url"),
            title=llm_task.get("video_title", ""),
            author=llm_task.get("author", ""),
            platform=platform,
            media_id=media_id,
            terminal_snapshot={
                "result": {
                    "详细笔记": notes_result.text,
                    "notes_status": NotesStatus.GENERATED,
                    "stats": {
                        "notes_status": NotesStatus.GENERATED,
                        "notes_length": len(notes_result.text),
                        "notes_chapter_count": notes_result.chapter_count,
                    },
                    "models_used": selected_models,
                },
                "use_speaker_recognition": use_speaker_recognition,
                "processing_options": processing_options,
                "observability": tracker.observation(),
            },
            cache_manager=cache_manager,
            router=get_notification_router(),
            channel_name=llm_task.get("notification_channel"),
            webhooks=llm_task.get("notification_webhooks"),
        )
        if status_written:
            logger.info(f"详细笔记任务状态已更新为 success: {task_id}")
            return {
                "详细笔记": notes_result.text,
                "stats": {
                    "notes_status": NotesStatus.GENERATED,
                    "notes_length": len(notes_result.text),
                    "notes_chapter_count": notes_result.chapter_count,
                },
                "models_used": selected_models,
            }
        else:
            current_task = cache_manager.get_task_by_id(task_id)
            current_status = current_task.get("status") if current_task else "unknown"
            logger.warning(
                f"详细笔记任务 success CAS 被已有终态拒绝({current_status}): {task_id}"
            )
            return None
    except (CacheGenerationMismatch, StorageReadError):
        raise
    except Exception:
        if not committing:
            try:
                publish_inflight_result(
                    cache_manager, task_id, cache_manager.save_llm_status,
                    platform=platform,
                    media_id=media_id,
                    use_speaker_recognition=use_speaker_recognition,
                    notes_status=NotesStatus.FAILED,
                    expected_files_loc=expected_files_loc,
                )
            except CacheGenerationMismatch:
                raise
            except Exception:
                logger.exception(f"详细笔记 failed 状态落盘失败: {task_id}")
        raise
