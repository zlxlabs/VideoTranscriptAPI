"""LLM 队列处理与任务执行模块（门面）

从 transcription.py 拆分而来，负责：
- LLM 队列消费 (process_llm_queue)
- 单个 LLM 任务处理 (_handle_llm_task)
  - 标题生成（通用下载器场景）
  - LLM 协调器调用（校对+总结）
  - 结果缓存保存
  - 企微通知发送

Phase 3 拆分后本文件只保留队列消费泵与单任务入口；笔记生成、说话人姓名
刷新、结果落盘与文案渲染分别迁到 llm_notes / speaker_refresh /
llm_persistence / llm_presentation，并在下方显式 re-export——既有调用方与
测试的 `llm_ops.<name>` 访问路径保持不变（被测试 patch 的名字必须在门面可达，
迁出的子模块在函数体内动态回读门面属性）。
"""

import queue
import time
from collections.abc import Mapping
from functools import partial
from typing import Any

from ..context import (
    get_cache_manager,
    get_config,
    get_llm_coordinator,
    get_llm_executor,
    get_llm_queue,
    get_logger,
    get_runtime,
    inflight_result_guard,
    publish_inflight_result,
    run_inflight_with_runtime,
    task_lock,
    lazy_resource,
)
from ..processing_options import normalize_processing_options
from ...llm.core.usage_context import bind_task_id
from ...llm.processors.notes_processor import NotesProcessor
from ...utils.notifications import get_notification_router, slow_alert
from ...utils.perf_tracker import PerfTracker
from ...utils.task_status import TaskStatus
from .llm_handoff import LLMJob
from .terminal_status import (
    bind_completion_body_renderer,
    deliver_terminal_notification,
    finalize_terminal_status_and_notify,
    load_task_targets,
)
from ...utils.llm_status import (
    ARTIFACT_VALIDITY_NOT_SATISFIED, TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
    CalibrationStatus, ChaptersStatus, LayerValidity, NotesStatus, artifact_layer_validity,
    calibration_content_fingerprint, resolve_task_transcript_fingerprint,
)
from ...i18n import t
from ...cache.cache_manager import language_mismatched_generation_layers
from ...cache.variant_isolation import CacheGenerationMismatch, require_cache_generation

# ---- Facade wrappers (keep llm_ops.<name> compatible with zero back-imports) ----
from .llm_notes import (
    _NOTES_STALE_CHAPTERS_ERROR,
    _handle_notes_generation as _impl_handle_notes_generation,
    _resolve_chapters_timeline_segments as _impl_resolve_chapters_timeline_segments,
    _validate_notes_commit_fingerprint,
)
from .speaker_refresh import (
    _refresh_speaker_names_in_existing_structured_artifact as _impl_refresh_speaker_names,
    _replace_speaker_labels_in_text,
    _restore_real_names_after_identity_fallback as _impl_restore_real_names,
    structured_artifact_is_refreshable,
    structured_dialogs_consistent_with_mapping,
)
from .llm_persistence import (
    CalibrationPublishDowngrade,
    _atomic_write_json,
    _save_llm_results as _impl_save_llm_results,
)
from .llm_presentation import (
    _build_calibration_warning,
    _build_result_dict,
    _generate_title_if_needed as _impl_generate_title_if_needed,
    _plain_structured_calibrate_requested as _impl_plain_structured_calibrate_requested,
    _prepare_llm_content as _impl_prepare_llm_content,
    _provenance_layers,
    _render_completion_body,
    _requires_llm_title,
    _resolve_plain_structured_segments as _impl_resolve_plain_structured_segments,
    _restore_cached_summary_for_notification as _impl_restore_cached_summary_for_notification,
    _structured_calibration_for_plain_enabled as _impl_structured_calibration_for_plain_enabled,
    log_language_mismatch_regenerate as _impl_log_language_mismatch_regenerate,
)


class _LlmOpsFacade:
    """Live attribute view over llm_ops globals so monkeypatches stay visible."""

    @property
    def logger(self):
        return logger

    @property
    def config(self):
        return config

    @property
    def cache_manager(self):
        return cache_manager

    @property
    def llm_coordinator(self):
        return llm_coordinator

    @property
    def NotesProcessor(self):
        return NotesProcessor

    @property
    def finalize_terminal_status_and_notify(self):
        return finalize_terminal_status_and_notify

    @property
    def get_notification_router(self):
        return get_notification_router

    @property
    def normalize_processing_options(self):
        return normalize_processing_options

    @property
    def log_language_mismatch_regenerate(self):
        return log_language_mismatch_regenerate

    @property
    def _atomic_write_json(self):
        return _atomic_write_json

    @property
    def _refresh_speaker_names_in_existing_structured_artifact(self):
        return _refresh_speaker_names_in_existing_structured_artifact

    @property
    def _replace_speaker_labels_in_text(self):
        return _replace_speaker_labels_in_text

    @property
    def _restore_real_names_after_identity_fallback(self):
        return _restore_real_names_after_identity_fallback


_LLM_OPS_FACADE = _LlmOpsFacade()


def _resolve_chapters_timeline_segments(*args, **kwargs):
    return _impl_resolve_chapters_timeline_segments(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


def _handle_notes_generation(*args, **kwargs):
    return _impl_handle_notes_generation(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def _refresh_speaker_names_in_existing_structured_artifact(*args, **kwargs):
    return _impl_refresh_speaker_names(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def _restore_real_names_after_identity_fallback(*args, **kwargs):
    return _impl_restore_real_names(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def _save_llm_results(*args, **kwargs):
    return _impl_save_llm_results(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def log_language_mismatch_regenerate(*args, **kwargs):
    return _impl_log_language_mismatch_regenerate(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


def _generate_title_if_needed(*args, **kwargs):
    return _impl_generate_title_if_needed(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def _structured_calibration_for_plain_enabled(*args, **kwargs):
    return _impl_structured_calibration_for_plain_enabled(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


def _plain_structured_calibrate_requested(*args, **kwargs):
    return _impl_plain_structured_calibrate_requested(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


def _resolve_plain_structured_segments(*args, **kwargs):
    return _impl_resolve_plain_structured_segments(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


def _prepare_llm_content(*args, **kwargs):
    return _impl_prepare_llm_content(*args, _facade=_LLM_OPS_FACADE, **kwargs)


def _restore_cached_summary_for_notification(*args, **kwargs):
    return _impl_restore_cached_summary_for_notification(
        *args, _facade=_LLM_OPS_FACADE, **kwargs
    )


bind_completion_body_renderer(
    lambda *args, **kwargs: _render_completion_body(*args, **kwargs)
)

logger = lazy_resource(get_logger)
config = lazy_resource(get_config)
cache_manager = lazy_resource(get_cache_manager)
llm_coordinator = lazy_resource(get_llm_coordinator)
llm_task_queue = lazy_resource(get_llm_queue)
llm_executor = lazy_resource(get_llm_executor)


def _handle_llm_submit_failure(
    *,
    runtime,
    inflight_registry,
    submit_slots,
    job: LLMJob,
    task_id: str,
    exc: Exception,
) -> None:
    logger.exception(f"提交LLM任务失败: {exc}")
    # 提交失败意味着 _handle_llm_task 永远不会运行——此前转录阶段
    # 写入的 calibrating 中间态不会再被任何路径推进为终态；不在此处
    # 补写 failed，任务会永久停留在 calibrating（客户端持续轮询）。
    # 终态写入本身也可能失败（如 DB 异常），必须单独兜住：不能让它
    # 抛出后跳过下面的 task_done()、或把整个队列处理器循环带崩——与该
    # 循环既有的外层"LLM队列处理器异常"语义一致，记录后继续消费下一项。
    #
    # 在途任务登记表释放（本地 codex review 第 12 轮 P1）：future 未创建
    # 或未启动时，track_future 的完成回调（release 的主挂点）不会触发，
    # 必须在这里显式释放，否则这个 task_id 占用的 "llm" 桶名额永久无法
    # 回收。release 本身幂等，未登记过也只是静默 no-op。
    inflight_registry.release("llm", task_id)
    submit_slots.release()
    try:
        fail_status_written = finalize_terminal_status_and_notify(
            task_id,
            TaskStatus.FAILED,
            error_message=t(
                "error.task_failure.llm_executor_submit_failed",
                error=str(exc),
            ),
            url=job.display_url or job.url,
            title=job.video_title,
            channel_name=job.notification_channel,
            webhooks=job.notification_webhooks,
            cache_manager=cache_manager,
            router=get_notification_router(),
        )
        if fail_status_written:
            logger.info(
                f"任务状态已更新为 failed: {task_id} (提交LLM任务失败)"
            )
        else:
            current_task = cache_manager.get_task_by_id(task_id)
            current_status = current_task.get("status") if current_task else "unknown"
            logger.warning(
                f"任务状态 CAS 写入 failed 失败(任务已处于终态 {current_status}，"
                f"未被本次异常覆盖): {task_id} (提交LLM任务失败)"
            )
        terminal_write_failed = False
    except Exception:
        logger.exception(f"写入LLM任务提交失败终态时再次异常: {task_id}")
        terminal_write_failed = True
    llm_task_queue.task_done()
    if terminal_write_failed:
        # Retry the terminal write in maintenance, not in the pump.
        runtime.register_terminal_write_pending(task_id)


def process_llm_queue():
    """Pump LLM jobs without moving backlog out of the bounded input queue.

    The submit permit is independent of the inflight registry, which also
    counts jobs still waiting in the input queue. A successful submission
    transfers the permit to the future's completion callback.
    """
    logger.info("启动LLM队列处理器")
    runtime = get_runtime()
    inflight_registry = runtime.inflight_registry
    submit_slots = runtime.llm_submit_semaphore

    while not runtime.llm_stop_event.is_set():
        try:
            if not submit_slots.acquire(timeout=0.2):
                continue
            if runtime.llm_stop_event.is_set():
                submit_slots.release()
                return

            try:
                payload = llm_task_queue.get(timeout=0.2)
            except queue.Empty:
                submit_slots.release()
                continue
            if payload is None or runtime.llm_stop_event.is_set():
                if payload is not None:
                    logger.info("LLM队列处理器在出队后收到停止信号，放弃提交并退出")
                submit_slots.release()
                llm_task_queue.task_done()
                return

            try:
                job = LLMJob.from_mapping(payload)
            except Exception:
                submit_slots.release()
                llm_task_queue.task_done()
                raise

            task_id = job.task_id
            try:
                logger.info(f"LLM任务出队: {task_id}，提交到线程池")
                future = llm_executor.submit(
                    run_inflight_with_runtime, runtime, "llm", task_id,
                    _handle_llm_task, job,
                )
            except Exception as exc:
                _handle_llm_submit_failure(
                    runtime=runtime,
                    inflight_registry=inflight_registry,
                    submit_slots=submit_slots,
                    job=job,
                    task_id=task_id,
                    exc=exc,
                )
                continue

            try:
                runtime.track_future(future, kind="llm", task_id=task_id)
            except Exception as track_exc:
                logger.exception(
                    f"登记LLM任务 future 失败: {task_id}, 错误: {track_exc}"
                )
                if future.cancel():
                    _handle_llm_submit_failure(
                        runtime=runtime,
                        inflight_registry=inflight_registry,
                        submit_slots=submit_slots,
                        job=job,
                        task_id=task_id,
                        exc=track_exc,
                    )
                else:
                    def _release_on_done(_done_future, _task_id=task_id):
                        inflight_registry.release("llm", _task_id)
                        submit_slots.release()

                    try:
                        future.add_done_callback(_release_on_done)
                    except Exception:
                        logger.exception(
                            f"为LLM任务 future 注册释放回调失败: {task_id}"
                        )
                        inflight_registry.release("llm", task_id)
                        submit_slots.release()
        except Exception as exc:
            logger.exception(f"LLM队列处理器异常: {exc}")
            time.sleep(1)


def _handle_llm_task(llm_task: Mapping[str, Any]):
    """Worker entry for processing a single LLM job or legacy mapping."""
    job = LLMJob.from_mapping(llm_task)
    task_id = job.task_id
    # 绑定 task_id 到当前 worker 线程的审计上下文（token 用量按任务/阶段落库用），
    # 线程池会复用线程处理后续任务，每次任务入口都重新绑定即可，无需成对 reset
    bind_task_id(task_id)

    # 从 transcription 阶段传递过来的性能追踪器，若无则创建新实例。
    # 该键同时是偏慢提醒（261007-notify-slim 卡 2）的"流水线任务"判据：
    # 只有转录 worker 交接的 payload 带 perf_tracker，routes/tasks.py 的
    # recalibrate / resummarize 直接构造的 llm_task 没有它。
    tracker_from_transcription = job.perf_tracker
    tracker: PerfTracker = tracker_from_transcription or PerfTracker(task_id=task_id)

    try:
        with task_lock(task_id):
            url = job["url"]
            display_url = job.get("display_url", url)
            platform = job.platform
            media_id = job.media_id
            video_title = job["video_title"]
            transcript = job["transcript"]
            use_speaker_recognition = bool(job.use_speaker_recognition)
            notification_channel = job.notification_channel
            logger.info(f"开始处理LLM任务: {task_id}, 标题: {video_title}")

            notes_attempted = False
            notes_outcome = {}
            try:
                notification_webhooks = load_task_targets(cache_manager, task_id)
                raw_processing_options = job.processing_options or {}
                expected_files_loc = job.expected_files_loc
                if platform and media_id:
                    expected_files_loc = require_cache_generation(
                        expected_files_loc, platform, media_id, caller="_handle_llm_task",
                    )
                if raw_processing_options.get("notes") is True:
                    notes_attempted = True
                    _handle_notes_generation(
                        llm_task=job,
                        tracker=tracker,
                        processing_options=raw_processing_options,
                        expected_files_loc=expected_files_loc,
                        notes_outcome=notes_outcome,
                    )
                    tracker.log_summary()
                    return

                processing_options = normalize_processing_options(
                    raw_processing_options
                )
                calibrate_requested = processing_options.get("calibrate", True)
                summarize_requested = processing_options.get("summarize", True)
                chapters_requested = processing_options.get("chapters", True)
                infer_speaker_names_requested = processing_options.get(
                    "infer_speaker_names", True
                )
                contradiction_scan_requested = processing_options.get(
                    "contradiction_scan"
                )

                # 通用下载器无标题时使用 LLM 生成
                if _requires_llm_title(
                    processing_options,
                    use_speaker_recognition=use_speaker_recognition,
                ):
                    video_title = _generate_title_if_needed(
                        job, video_title, transcript
                    )

                # 使用新 LLM 协调器处理任务（用 PerfTracker 记录 LLM 处理耗时）
                logger.info(f"开始使用 LLM 协调器处理任务: {task_id}")

                # 准备内容参数
                content = _prepare_llm_content(job, transcript, use_speaker_recognition)
                round_content_fingerprint = calibration_content_fingerprint(transcript)
                transcript_source_fp = (
                    job.transcript_source_fingerprint
                    or (
                        resolve_task_transcript_fingerprint(job)
                        if calibrate_requested
                        else None
                    )
                )

                # T8 S4：本轮是否命中 plain 结构化路由（与 _prepare_llm_content
                # 的 list 路由同一谓词——非说话人识别时既有代码从不返回 list，
                # 能走到 list 必然是 plain 结构化分支）。显式透传给
                # _save_llm_results 扩展结构化落盘 gate 与 provenance 打标。
                plain_structured_active = (
                    not use_speaker_recognition and isinstance(content, list)
                )

                # 是否为仅校对模式（重新校对场景）
                calibrate_only = job.calibrate_only

                # 偏慢提醒（卡 2）接入大模型阶段：计时从本 worker 开始处理
                # 起算，LLM 队列排队时间不计入。notes 生成分支已在上方
                # return；recalibrate（calibrate_only）与 resummarize（无
                # perf_tracker）按卡面非目标不接入。
                if tracker_from_transcription is not None and not calibrate_only:
                    slow_alert.track_llm(task_id, title=video_title)

                # 处理深度开关（只转录/转录+校对/全流程）：缺失时按全流程兜底，
                # 与 processing_options.normalize_processing_options(None) 语义一致。
                # recalibrate 场景不设置该键，天然落到全流程默认，不影响既有行为。
                # 仅校对模式下，若缓存里 llm_summary.txt 缺失/为空，顺手补跑一次 summary
                # 避免老任务卡在 view 页的 "总结处理中..." 状态
                summary_backfill = False
                force_chapters_recompute = False
                cache_snapshot_for_flags = None
                if calibrate_only and platform and media_id:
                    cache_snapshot_for_flags = cache_manager.get_cache_strict(
                        platform, media_id,
                        use_speaker_recognition=use_speaker_recognition, exact_variant=True,
                        include_optional_card=False,
                    )
                    if cache_snapshot_for_flags is not None:
                        summary_validity = artifact_layer_validity(
                            cache_snapshot_for_flags, layer="summary",
                        )
                        summary_status = (cache_snapshot_for_flags.get("llm_status") or {}).get("summary_status")
                        legacy_summary = cache_snapshot_for_flags.get("llm_summary")
                        preserve_legacy = (
                            summary_status is None
                            and isinstance(legacy_summary, str)
                            and bool(legacy_summary.strip())
                        )
                        if summary_validity is LayerValidity.REDO and not preserve_legacy:
                            summary_backfill = True
                            logger.warning(
                                f"{ARTIFACT_VALIDITY_NOT_SATISFIED} task_id={task_id} "
                                f"layer=summary validity={summary_validity}"
                            )
                    # R6: recalibrate forces chapters recompute when prior
                    # chapters_status was GENERATED (unlike summary backfill).
                    old_status = (
                        (cache_snapshot_for_flags or {}).get("llm_status") or {}
                    ).get("chapters_status")
                    if old_status == ChaptersStatus.GENERATED:
                        force_chapters_recompute = True
                        logger.info(
                            f"recalibrate: prior chapters GENERATED for {task_id}, "
                            f"force recompute"
                        )

                # 协调器需要知道是否跳过 summary：backfill 时强制跑 summary；
                # 请求本身关闭 summarize 时同样跳过（两个互不相关的"跳过"原因
                # OR 到同一个协调器参数——协调器不需要关心具体原因，产出的
                # None 状态由 _save_llm_results 按 processing_options 归一化为
                # "保留旧值" 或 "disabled"，见该函数内的三态判定注释）。
                skip_summary_for_coordinator = (
                    (calibrate_only and not summary_backfill) or not summarize_requested
                )
                # chapters 跳过判定（R6）：
                # - calibrate_only（recalibrate）：路由（tasks.py）用
                #   normalize_processing_options(None) 写入默认 processing_options，
                #   chapters_requested 恒为 True，不能据此决定是否跑章节——
                #   仅旧状态为 GENERATED（force_chapters_recompute=True）时强制
                #   重算，SKIPPED_*/FAILED/DISABLED/无状态一律跳过，避免对旧
                #   状态任务产生非预期的章节 LLM 调用费用。
                # - 非 calibrate_only（正常 transcribe 路径）：仅由本轮
                #   processing_options.chapters 决定（此时 force_chapters_recompute
                #   恒为 False——它只在 calibrate_only 分支内置 True）。
                if calibrate_only:
                    skip_chapters_for_coordinator = not force_chapters_recompute
                else:
                    skip_chapters_for_coordinator = not chapters_requested

                lang_cache = cache_snapshot_for_flags
                if lang_cache is None and platform and media_id:
                    lang_cache = cache_manager.get_cache_strict(
                        platform,
                        media_id,
                        use_speaker_recognition=use_speaker_recognition, exact_variant=True,
                        include_optional_card=False,
                    )
                language_mismatches = language_mismatched_generation_layers(lang_cache)
                if not calibrate_only:
                    for layer_name, _old_language, _new_language in language_mismatches:
                        if layer_name == "summary" and summarize_requested:
                            skip_summary_for_coordinator = False
                        elif layer_name == "chapters" and chapters_requested:
                            skip_chapters_for_coordinator = False
                for layer_name, old_language, new_language in language_mismatches:
                    will_generate = (
                        layer_name == "summary" and not skip_summary_for_coordinator
                    ) or (
                        layer_name == "chapters" and not skip_chapters_for_coordinator
                    )
                    if will_generate:
                        log_language_mismatch_regenerate(
                            layer_name, old_language, new_language
                        )

                # Cache-side chapters seed (this-round dialogs preferred inside
                # coordinator after calibration). Keep llm/ package pure.
                timeline_segments_seed = None
                chapters_seed_kind = "none"
                if not skip_chapters_for_coordinator:
                    cached_calibration_status = (
                        ((lang_cache or {}).get("llm_status") or {}).get("calibration_status")
                    )
                    if calibrate_requested and cached_calibration_status == CalibrationStatus.PENDING:
                        # The new dialogs take precedence in the coordinator. If they
                        # have no usable timeline, use raw segments, not the old draft.
                        timeline_segments_seed = lang_cache.get("segments") or None
                        if timeline_segments_seed:
                            chapters_seed_kind = "segments"
                    else:
                        timeline_segments_seed, chapters_seed_kind = (
                            _resolve_chapters_timeline_segments(
                                llm_task=job,
                                platform=platform,
                                media_id=media_id,
                                use_speaker_recognition=use_speaker_recognition,
                            )
                        )
                    logger.info(
                        f"chapters timeline seed for {task_id}: kind={chapters_seed_kind}"
                    )

                # 调用新架构（包含校对、总结、章节）；观测名 llm_processing 锁定，用户可见 llm。
                with tracker.track("llm_processing", publish_as="llm"):
                    coordinator_result = llm_coordinator.process(
                        content=content,
                        title=video_title,
                        author=job.get("author", ""),
                        description=job.get("description", ""),
                        platform=platform or "",
                        media_id=media_id or "",
                        skip_summary=skip_summary_for_coordinator,
                        skip_calibration=not calibrate_requested,
                        infer_speaker_names=infer_speaker_names_requested,
                        contradiction_scan=contradiction_scan_requested,
                        # 分层缓存"只补总结"场景：transcription.py 把 content 强制
                        # 降级为纯文本（transcription_data=None，避免重跑说话人
                        # 分块校对），协调器自身的说话人数自动推断因此必然判成单
                        # 说话人（0）。cached_speaker_count 是 transcription.py 从
                        # 缓存的 llm_processed.json 里读回的真实说话人数，回传给
                        # 协调器覆盖这个误判，让总结仍然使用多说话人 Prompt
                        # （codex-review R5 #3）。None 表示没有更优信息，协调器按
                        # 自身推断走，不影响其余调用方。
                        speaker_count_hint=job.cached_speaker_count,
                        skip_chapters=skip_chapters_for_coordinator,
                        timeline_segments=timeline_segments_seed,
                        timeline_segments_kind=chapters_seed_kind,
                        publication_guard=partial(inflight_result_guard, cache_manager, task_id),
                        expected_files_loc=expected_files_loc,
                        use_speaker_recognition=use_speaker_recognition,
                    )

                # 适配返回格式
                result_dict = {
                    **_build_result_dict(coordinator_result),
                    "expected_files_loc": expected_files_loc,
                    "calibration_content_fingerprint": round_content_fingerprint,
                }
                if transcript_source_fp:
                    result_dict[TRANSCRIPT_SOURCE_FINGERPRINT_KEY] = transcript_source_fp

                logger.info(f"LLM处理完成，开始保存结果和发送微信通知: {task_id}")

                # 保存结果到缓存。返回值是本轮实际落盘的"有效"状态（分层缓存场景下，
                # 本轮未真正处理的层会被抑制为 None，避免污染已有的真实状态）——
                # 用它覆盖 result_dict.stats，确保随后的通知与任务状态更新看到的是
                # 一致的、真实反映落盘结果的状态，而不是协调器这一轮的原始输出。
                effective_status = publish_inflight_result(
                    cache_manager, task_id, _save_llm_results,
                    task_id=task_id,
                    platform=platform,
                    media_id=media_id,
                    use_speaker_recognition=use_speaker_recognition,
                    result_dict=result_dict,
                    calibrate_only=calibrate_only,
                    summary_backfill=summary_backfill,
                    processing_options=processing_options,
                    plain_structured_active=plain_structured_active,
                )
                if effective_status:
                    # setdefault 而非直接下标：result_dict["stats"] 在真实
                    # _build_result_dict() 产出中恒定存在，这里用 setdefault 只是
                    # 防御测试/未来调用方传入不含 stats 键的精简 result_dict。
                    result_stats = result_dict.setdefault("stats", {})
                    calibration_status = effective_status.get("calibration_status")
                    summary_status = effective_status.get("summary_status")
                    chapters_status = effective_status.get("chapters_status")

                    # effective_status 里某一层为 None 表示"本轮未触碰该层，
                    # llm_status.json 按合并语义原样保留旧值"（见 _save_llm_results
                    # 文档）——但 task_status 表这一行是本次请求刚创建的全新任务行
                    # （create_task 建表时 calibration_status/summary_status 即为
                    # NULL），不像 llm_status.json 那样有"旧值"可保留：直接把 None
                    # 传给 update_task_status 只会被它自身的 `is not None` 判断
                    # 跳过更新，导致该列永久留空，与缓存里的真实状态不符（历史 API
                    # 因此会返回 calibration_status: null）。
                    # 修复：某一层为 None 时，从刚写盘的 llm_status.json（本轮
                    # _save_llm_results 内部已调用 save_llm_status 完成合并）里
                    # 把"未触碰层"的合并后真实状态读回来，保证任务行与缓存一致。
                    if (
                        (
                            calibration_status is None
                            or summary_status is None
                            or chapters_status is None
                        )
                        and platform and media_id
                    ):
                        merged_snapshot = cache_manager.get_cache_strict(
                            platform, media_id,
                            use_speaker_recognition=use_speaker_recognition, exact_variant=True,
                            include_optional_card=False,
                        )
                        merged_llm_status = (merged_snapshot or {}).get("llm_status") or {}
                        if calibration_status is None:
                            calibration_status = merged_llm_status.get("calibration_status")
                        if summary_status is None:
                            summary_status = merged_llm_status.get("summary_status")
                            # 通知误报修复（codex-review R8 #1）：summary_status
                            # 为 None 说明本轮压根没碰总结层（例如分层缓存"只补
                            # 校对"，processing_options.summarize=False），但缓存
                            # 里可能已经有真实落盘的总结——result_dict["内容总结"]
                            # 此时仍是协调器本轮的 None，若不回填，随后的完成通知
                            # 会把"缓存里真实存在的总结"误报成"总结未生成"，丢失
                            # 用户本该看到的内容。
                            _restore_cached_summary_for_notification(
                                result_dict, merged_snapshot,
                            )
                        if chapters_status is None:
                            chapters_status = merged_llm_status.get("chapters_status")

                    result_stats["calibration_status"] = calibration_status
                    result_stats["summary_status"] = summary_status
                    result_stats["chapters_status"] = chapters_status

                logger.info(f"LLM任务处理完成: {task_id}, 标题: {video_title}")

                # 任务成功完成，输出完整性能摘要
                tracker.log_summary()

                # LLM 阶段拥有终态：产物已通过 _save_llm_results 落盘，此时才置 success
                # （对所有任务生效，不再仅限 calibrate_only；终态由本阶段统一写回）
                # 同时把诚实状态模型镜像写入 task_status 表两列，供 /api/audit/history 查询消费。
                #
                # 先写终态、再决定是否通知（本地 codex review 第 7 轮 H2）：
                # update_task_status 是 compare-and-set，终态黏性会拒绝覆盖一个已经
                # 处于 success/failed 的任务行——例如任务已被关闭清算或恢复流程判定
                # 为 failed（超时/异常）。此前的顺序是"先发完成通知、再写 CAS、且忽略
                # 返回值"：CAS 落败时用户已经收到了"任务完成"通知，日志也无条件打印
                # "已更新为 success"，两者都是谎言——数据库和审计快照记录的其实是
                # failed。改为先写 CAS、检查返回值，只有真正赢得这次终态写入时才发送
                # 完成通知；落败时记录 warning（附带当前的真实终态）且不再通知。
                # 成功路径先建 outbox，但延后内联投递到内容通知之后，保证终态状态
                # 消息入队时是本次任务的最后一条；内容通知异常时仍会继续投递终态。
                done_message = "重新校对完成" if calibrate_only else "校对完成"
                final_stats = result_dict.get("stats", {})
                notification_router = get_notification_router()
                status_written = finalize_terminal_status_and_notify(
                    task_id,
                    TaskStatus.SUCCESS,
                    url=display_url,
                    title=video_title,
                    author=job.get("author", ""),
                    platform=platform,
                    media_id=media_id,
                    calibration_status=final_stats.get("calibration_status"),
                    summary_status=final_stats.get("summary_status"),
                    chapters_status=final_stats.get("chapters_status"),
                    terminal_snapshot={
                        "result": result_dict,
                        "use_speaker_recognition": use_speaker_recognition,
                        "calibrate_only": calibrate_only,
                        "processing_options": processing_options,
                        "observability": tracker.observation(),
                    },
                    cache_manager=cache_manager,
                    router=notification_router,
                    channel_name=notification_channel,
                    webhooks=notification_webhooks,
                    defer_delivery=True,
                )
                if status_written:
                    logger.info(f"任务状态已更新为 success: {task_id} ({done_message})")
                    # 发送通知（多渠道）——只在真正赢得终态写入时才通知用户"完成"。
                    #
                    # K3 修复（本地 codex review 第 8 轮）：H2 把 CAS 提到通知
                    # 之前是对的，但通知调用此前仍在外层通用失败处理的
                    # try/except（下面的 `except Exception as exc:`）覆盖范围
                    # 内——success 已经落库后，完成正文渲染抛出的任何
                    # 异常（通知渠道超时/限流等）都会被那个 except 当成"任务
                    # 失败"处理：返回值上把任务判成失败、发一条误导性的
                    # "【LLM API调用异常】"通知、且无条件声称"已更新为
                    # failed"（即使 FAILED CAS 被终态黏性拒绝，因为任务其实
                    # 已经是 success）。这里用独立的 try/except 兜住通知本身
                    # 的异常：通知失败只记日志，不影响已经写定的任务结果，
                    # 也不会误触发失败通知/失败日志。
                    deliver_terminal_notification(
                        task_id,
                        TaskStatus.SUCCESS,
                        url=display_url,
                        title=video_title,
                        author=job.get("author", ""),
                        cache_manager=cache_manager,
                        router=notification_router,
                        channel_name=notification_channel,
                        webhooks=notification_webhooks,
                    )
                else:
                    current_task = cache_manager.get_task_by_id(task_id)
                    current_status = current_task.get("status") if current_task else "unknown"
                    logger.warning(
                        f"任务状态 CAS 写入 success 失败(任务已处于终态 {current_status}，"
                        f"可能已被关闭清算/恢复流程判定)，跳过完成通知: {task_id}"
                    )

            except Exception as exc:
                logger.exception(f"LLM任务处理异常: {task_id}, 错误: {exc}")
                # LLM 处理失败时输出已记录的性能摘要
                tracker.log_summary()

                # 终态由 LLM 阶段统一写回（对所有任务生效，修复普通任务 LLM 失败被静默的问题）
                #
                # R2 修复（PR3 review hardening）：此前失败通知排在 FAILED CAS
                # 之前——通知调用
                # 抛出的异常（webhook 超时/限流等）会直接跳出这层 except，
                # 既不会被下面的 try/except 兜住，也不会走到 finally 之外的
                # 任何终态写入，任务永久停在 calibrating（非终态），客户端
                # 一直轮询却再也等不到结果。与 K3（成功侧改为先 CAS、后拿
                # 独立 try/except 包住通知）同一套顺序：先写 FAILED CAS 并
                # 检查返回值，终态落定后再尝试通知；通知异常只记日志，不
                # 影响已经写定的 failed 结果。
                fail_message = t(
                    "error.task_failure.recalibration_failed"
                    if job.calibrate_only
                    else "error.task_failure.llm_processing_failed",
                    error=str(exc),
                )
                failure_snapshot = {"observability": tracker.observation()}
                if notes_attempted:
                    failure_snapshot["result"] = {
                        "notes_status": notes_outcome.get(
                            "notes_status", NotesStatus.FAILED
                        ),
                    }
                try:
                    # CAS-gated status notify lives in
                    # finalize_terminal_status_and_notify. The previous
                    # `finally: send_text(...)` fired even when the FAILED
                    # write lost the CAS or raised, producing a second
                    # "task failed" message after another path already
                    # finalized the task.
                    fail_status_written = finalize_terminal_status_and_notify(
                        task_id,
                        TaskStatus.FAILED,
                        error_message=fail_message,
                        url=display_url,
                        title=video_title,
                        notify_error=(
                            str(exc)
                            if isinstance(exc, (CacheGenerationMismatch, CalibrationPublishDowngrade))
                            else f"【LLM API调用异常】{exc}"
                        ),
                        terminal_snapshot=failure_snapshot,
                        channel_name=notification_channel,
                        cache_manager=cache_manager,
                        router=get_notification_router(),
                    )
                except Exception:
                    logger.exception(
                        f"收敛 failed 终态写入异常: {task_id} ({fail_message})"
                    )
                    raise

                if fail_status_written:
                    logger.info(f"任务状态已更新为 failed: {task_id} ({fail_message})")
                else:
                    current_task = cache_manager.get_task_by_id(task_id)
                    current_status = current_task.get("status") if current_task else "unknown"
                    logger.warning(
                        f"任务状态 CAS 写入 failed 失败(任务已处于终态 {current_status}，"
                        f"未被本次异常覆盖): {task_id} ({fail_message})"
                    )
    finally:
        llm_task_queue.task_done()
