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
from ...cache.variant_isolation import CacheGenerationMismatch
from ...errors import StorageReadError
from ...i18n import get_language
from ...llm.core.usage_context import set_context
from ...llm.processors.chapters_processor import has_usable_chapter_anchors
from ...llm.processors.notes_processor import (
    compute_notes_anchor_fingerprint,
    load_notes_source_segments,
)
from ...utils.llm_status import NotesStatus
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
    """Resolve cache-side chapters input gradient (§5.1) for coordinator seed.

    This-round structured dialogs are preferred *inside* the coordinator after
    calibration. Here we only resolve what llm_ops can see before process():

      1. Explicit llm_task["timeline_segments"] (layered handoff / tests); the
         real source kind recorded at seed-resolve time travels in
         llm_task["timeline_segments_kind"] (legacy callers default "segments")
      2. Cached llm_processed.json dialogs
      3. Cached raw segments (get_cache["segments"] or load_segments)
      4. None → coordinator/processor returns SKIPPED_NO_TIMELINE

    Returns:
        (segments_or_none, source_kind) where source_kind is one of
        ``cached_dialogs`` / ``segments`` / ``none``.
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager

    task_segments = llm_task.get("timeline_segments")
    if isinstance(task_segments, list) and task_segments:
        # The kind label must match the seed's actual source (issue #227):
        # transcription records it at resolve time; fall back to "segments"
        # for legacy callers/tests that pass a bare list.
        return task_segments, llm_task.get("timeline_segments_kind") or "segments"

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
                processed = cache_snapshot.get("llm_processed") or {}
                cached_dialogs = (
                    processed.get("dialogs")
                    if isinstance(processed, dict)
                    else None
                )
                has_cached_dialogs = (
                    isinstance(cached_dialogs, list) and bool(cached_dialogs)
                )
                if has_cached_dialogs and has_usable_chapter_anchors(cached_dialogs):
                    return cached_dialogs, "cached_dialogs"

                segs = cache_snapshot.get("segments")
                if not (isinstance(segs, list) and segs):
                    file_path = cache_snapshot.get("file_path")
                    if file_path:
                        try:
                            from ...transcriber.segments import load_segments

                            loaded = load_segments(file_path)
                            if isinstance(loaded, list) and loaded:
                                segs = loaded
                        except Exception as exc:
                            logger.warning(
                                f"load_segments failed for chapters gradient: {exc}"
                            )
                            segs = None

                if isinstance(segs, list) and segs:
                    if not has_cached_dialogs or has_usable_chapter_anchors(segs):
                        return segs, "segments"

                if has_cached_dialogs:
                    return cached_dialogs, "cached_dialogs"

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
    cache_dir = (cache_manager.cache_dir / expected_files_loc).resolve()
    if not cache_dir.is_relative_to(cache_manager.cache_dir.resolve()):
        raise CacheGenerationMismatch(
            f"CACHE-GENERATION-MISMATCH: cache_dir outside cache root: {cache_dir!r}"
        )

    notes_status_snapshot = cache_manager.get_cache_strict(
        platform,
        media_id,
        use_speaker_recognition=use_speaker_recognition, exact_variant=True,
        include_optional_card=False,
    )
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

        # Keep the commit-time anchor recheck, notes artifact write, and honest
        # status merge in the existing per-media critical section. Normal
        # chapters writers use this same lock, so they cannot change the source
        # snapshot between this check and the notes commit.
        with inflight_result_guard(cache_manager, task_id), cache_manager.media_lock(platform, media_id):
            _validate_notes_commit_fingerprint(
                cache_dir=cache_dir,
                generated_fingerprint=notes_result.fingerprint,
            )
            notes_cache = cache_manager.get_cache_strict(
                platform,
                media_id,
                use_speaker_recognition=use_speaker_recognition, exact_variant=True,
                include_optional_card=False,
            )
            if not cache_manager.save_llm_result(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                llm_type="notes",
                content=notes_result.text,
            ):
                raise OSError("Failed to persist detailed notes artifact")

            notes_layers = dict(
                _provenance_layers((notes_cache or {}).get("llm_status"))
            )
            notes_record = notes_layers.get("notes")
            if not isinstance(notes_record, dict):
                notes_record = {}
            else:
                notes_record = dict(notes_record)
            notes_record["language"] = get_language()
            notes_layers["notes"] = notes_record
            cache_manager.save_llm_status(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition,
                notes_status=NotesStatus.GENERATED, expected_files_loc=expected_files_loc,
                artifact_provenance={
                    "schema_version": "artifact-provenance-v1",
                    "layers": notes_layers,
                },
            )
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
        if notes_outcome.get("notes_status") != NotesStatus.GENERATED:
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
