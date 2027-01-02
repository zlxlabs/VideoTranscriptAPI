import asyncio
import json
from pathlib import Path
from typing import Optional, Any

from fastapi import Header, Request

from ..processing_options import ProcessingOptions, normalize_processing_options
from .request_models import (
    GenerateNotesRequest,
    MetadataOverride,
    NotificationConfig,
    RecalibrateRequest,
    ResummarizeRequest,
    TranscribeRequest,
)

from ..context import (
    get_audit_logger,
    get_cache_manager,
    get_config,
    get_executor,
    get_inflight_registry,
    get_llm_queue,
    get_logger,
    get_runtime,
    get_task_queue,
    get_temp_manager,
    get_user_manager,
    lazy_resource,
    run_inflight_with_runtime,
)
from ...downloaders import create_downloader
from ...transcriber import FunASRSpeakerClient, Transcriber
from ...errors import (
    InvalidMediaError,
    NonVideoContentError,
    ResolverAuthError,
    InvalidURLError,
    ResolverResolveError,
    ResolverResponseError,
    StorageReadError,
)


# P0-1：解析终态异常需直达用户提示，不能被 try/except 吞掉走默认失败路径。
_TERMINAL_RESOLVER_ERRORS = (
    NonVideoContentError,
    ResolverAuthError,
    InvalidURLError,
    ResolverResolveError,
    ResolverResponseError,
    StorageReadError,
)

from ...cache.artifact_store import (
    CacheGenerationCorruptError,
    CacheGenerationMissingError,
)
from ...cache.variant_isolation import resolve_media_storage_identity
from ...utils.notifications import get_notification_router, slow_alert
from ...utils.perf_tracker import PerfTracker
from ...utils.task_status import TaskStatus
from ...i18n import t
from .terminal_status import (
    _resolve_view_url,
    finalize_terminal_status_and_notify,
    load_task_targets,
)
from .audio_admission import (
    _AUDIO_ADMISSION_NO_TRACK_MSG,
    _AUDIO_ADMISSION_PROBE_FAILED_MSG,
    _AUDIO_ADMISSION_PROBE_TIMEOUT,
    _bounded_stderr_head,
    _ensure_audio_track as _impl_ensure_audio_track,
    _extract_speaker_labels,
    _local_upload_write_admission as _impl_local_upload_write_admission,
    _probe_media_duration,
    _rebuild_text_from_segments,
)
from .llm_handoff import (
    _handoff_to_llm_stage as _impl_handoff_to_llm_stage,
    _register_llm_handoff as _impl_register_llm_handoff,
)
from .media_metadata import (
    TranscribeResponse,
    extract_filename_from_url,
    finalize_presentation_metadata as _impl_finalize_presentation_metadata,
    generate_media_id_from_url,
    merge_metadata as _impl_merge_metadata,
    normalize_presentation_fields,
    verify_token as _impl_verify_token,
)
from .transcription_asr_runner import (
    _run_standard_download_and_asr as _impl_run_standard_download_and_asr,
)
from .transcription_cache_hit import (
    _try_handle_cache_hit as _impl_try_handle_cache_hit,
)
from .transcription_youtube_fast_path import (
    _run_youtube_api_fast_path as _impl_run_youtube_api_fast_path,
)


class _TranscriptionFacade:
    """Live attribute view over transcription globals so monkeypatches stay visible."""

    @property
    def logger(self):
        return logger

    @property
    def cache_manager(self):
        return cache_manager

    @property
    def llm_task_queue(self):
        return llm_task_queue

    @property
    def user_manager(self):
        return user_manager

    @property
    def get_config(self):
        return get_config

    @property
    def get_runtime(self):
        return get_runtime

    @property
    def get_temp_manager(self):
        return get_temp_manager

    @property
    def get_inflight_registry(self):
        return get_inflight_registry

    @property
    def create_downloader(self):
        return create_downloader

    @property
    def FunASRSpeakerClient(self):
        return FunASRSpeakerClient

    @property
    def Transcriber(self):
        return Transcriber

    @property
    def _TERMINAL_RESOLVER_ERRORS(self):
        return _TERMINAL_RESOLVER_ERRORS

    @property
    def _ensure_audio_track(self):
        return _ensure_audio_track

    @property
    def _handoff_to_llm_stage(self):
        return _handoff_to_llm_stage

    @property
    def _register_llm_handoff(self):
        return _register_llm_handoff

    @property
    def finalize_terminal_status_and_notify(self):
        return finalize_terminal_status_and_notify


_TRANSCRIPTION_FACADE = _TranscriptionFacade()


def _ensure_audio_track(*args, **kwargs):
    return _impl_ensure_audio_track(*args, _facade=_TRANSCRIPTION_FACADE, **kwargs)


def _local_upload_write_admission(*args, **kwargs):
    return _impl_local_upload_write_admission(
        *args, _facade=_TRANSCRIPTION_FACADE, **kwargs
    )


def _handoff_to_llm_stage(*args, **kwargs):
    return _impl_handoff_to_llm_stage(*args, _facade=_TRANSCRIPTION_FACADE, **kwargs)


def _register_llm_handoff(*args, **kwargs):
    return _impl_register_llm_handoff(*args, _facade=_TRANSCRIPTION_FACADE, **kwargs)


def merge_metadata(*args, **kwargs):
    return _impl_merge_metadata(*args, _facade=_TRANSCRIPTION_FACADE, **kwargs)


def finalize_presentation_metadata(*args, **kwargs):
    return _impl_finalize_presentation_metadata(
        *args, _facade=_TRANSCRIPTION_FACADE, **kwargs
    )


async def verify_token(authorization: str = Header(None), request: Request = None):
    return await _impl_verify_token(
        authorization=authorization, request=request, _facade=_TRANSCRIPTION_FACADE
    )


def _run_standard_download_and_asr(*args, **kwargs):
    return _impl_run_standard_download_and_asr(
        *args, _facade=_TRANSCRIPTION_FACADE, **kwargs
    )


def _try_handle_cache_hit(*args, **kwargs):
    return _impl_try_handle_cache_hit(*args, _facade=_TRANSCRIPTION_FACADE, **kwargs)


def _run_youtube_api_fast_path(*args, **kwargs):
    return _impl_run_youtube_api_fast_path(
        *args, _facade=_TRANSCRIPTION_FACADE, **kwargs
    )

# 阶段模块在本文件只做 re-export：对外 API 与全部既有 monkeypatch 目标不变。
logger = lazy_resource(get_logger)
config = lazy_resource(get_config)
user_manager = lazy_resource(get_user_manager)
audit_logger = lazy_resource(get_audit_logger)
cache_manager = lazy_resource(get_cache_manager)
task_queue = lazy_resource(get_task_queue)
llm_task_queue = lazy_resource(get_llm_queue)
executor = lazy_resource(get_executor)

# ASR provenance. Runners write asr_capswriter; the result page also recognizes
# asr_funasr. The bare names are the same family and are not platform subtitles.
_ASR_TRANSCRIPT_SOURCES = (
    "asr_capswriter", "asr_funasr", "capswriter", "funasr", "asr",
)


async def process_task_queue():
    """处理任务队列的后台任务"""
    logger.info("启动任务队列处理器")

    while True:
        try:
            task = await task_queue.get()
            task_id = task["id"]
            url = task["url"]
            preparsed_url = task.get("preparsed_url")
            url_parse_attempted = task.get("url_parse_attempted", False)
            use_speaker_recognition = task.get("use_speaker_recognition", False)
            wechat_webhook = task.get("wechat_webhook")
            notification_channel = task.get("notification_channel")
            notification_webhooks = task.get("notification_webhooks") or {}
            download_url = task.get("download_url")
            metadata_override = task.get("metadata_override")
            # 处理深度开关：task dict 缺失时按全流程兜底（同 normalize(None)）。
            processing_options = normalize_processing_options(task.get("processing_options"))

            try:
                local_upload = None
                local_media_path = None
                local_media_id = None
                if task.get("platform") == "local_upload":
                    local_upload = cache_manager.get_admitted_local_upload_by_task(task_id)
                    temp_manager = get_temp_manager()
                    task_dir = temp_manager.base_dir / f"task_{task_id}"
                    candidate = Path(local_upload["media_path"]) if local_upload else None
                    resolved_task_dir = task_dir.resolve()
                    valid_mapping = bool(
                        local_upload
                        and candidate
                        and candidate.name == "upload-source.bin"
                        and candidate.is_file()
                        and candidate.resolve(strict=True).is_relative_to(resolved_task_dir)
                    )
                    if not valid_mapping:
                        logger.error(
                            "local upload stale admission rejected before ASR: task_id={}", task_id
                        )
                        cache_manager.update_task_status(
                            task_id,
                            TaskStatus.FAILED,
                            platform="local_upload",
                            error_message=t(
                                "error.task_failure.local_upload_mapping_missing"
                            ),
                            suppress_terminal_notification=True,
                        )
                        get_runtime().inflight_registry.release("transcription", task_id)
                        get_runtime().release_upload_temp(task_id)
                        temp_manager.clean_up_task(task_id)
                        if task_dir.exists():
                            raise OSError(f"failed to remove stale upload media directory: {task_dir}")
                        continue
                    local_media_path = str(candidate.resolve(strict=True))
                    local_media_id = local_upload["media_id"]
                    metadata = json.loads(local_upload["request_metadata"])
                    metadata_override = {"title": metadata.get("title") or local_upload["filename"]}
                    url = local_upload["source_url"] or ""

                cache_manager.update_task_status(task_id, TaskStatus.PROCESSING, download_url=download_url)

                runtime = get_runtime()

                def run_and_finalize(
                    task_id=task_id,
                    url=url,
                    preparsed_url=preparsed_url,
                    url_parse_attempted=url_parse_attempted,
                    use_speaker_recognition=use_speaker_recognition,
                    wechat_webhook=wechat_webhook,
                    download_url=download_url,
                    metadata_override=metadata_override,
                    notification_channel=notification_channel,
                    processing_options=dict(processing_options),
                    local_media_path=local_media_path,
                    local_media_id=local_media_id,
                ):
                    try:
                        process_transcription(
                            task_id,
                            url,
                            use_speaker_recognition,
                            wechat_webhook,
                            download_url,
                            metadata_override,
                            notification_channel=notification_channel,
                            processing_options=processing_options,
                            preparsed_url=preparsed_url,
                            url_parse_attempted=url_parse_attempted,
                            local_media_path=local_media_path,
                            local_media_id=local_media_id,
                        )
                        logger.info(f"任务完成: {task_id}")
                    except Exception as exc:
                        failure_label = (
                            "UPLOAD_PROCESSING_FAILED: "
                            if local_media_path is not None else ""
                        )
                        logger.exception(
                            f"{failure_label}任务处理失败: {task_id}, URL: {url}, 错误: {exc}"
                        )
                        finalize_terminal_status_and_notify(
                            task_id,
                            TaskStatus.FAILED,
                            error_message=t(
                                "error.task_failure.transcription_failed",
                                failure_label=failure_label,
                                error=str(exc),
                            ),
                            url=url,
                            notify_error=str(exc),
                            channel_name=notification_channel,
                            webhooks=notification_webhooks,
                            cache_manager=cache_manager,
                            router=get_notification_router(),
                        )

                future = executor.submit(
                    run_inflight_with_runtime,
                    runtime, "transcription", task_id,
                    run_and_finalize,
                )
                runtime.track_future(future, task_id=task_id)
                logger.info(f"任务已提交到线程池: {task_id}, URL: {url}")
            except Exception as exc:
                logger.exception(
                    f"提交任务到线程池失败: {task_id}, URL: {url}, 错误: {exc}"
                )
                # Y1：release 提到 update_task_status 之前——release() 幂等不抛异常，而 CAS 写入故障
                # 会跳过后面的 release；future 从未创建、回调无法补救，连续故障会把桶名额耗尽。
                try:
                    get_runtime().inflight_registry.release("transcription", task_id)
                    get_runtime().release_upload_temp(task_id)
                except Exception:
                    logger.exception(f"释放在途任务登记表名额失败: {task_id}")
                if task.get("platform") == "local_upload":
                    temp_manager = get_temp_manager()
                    task_dir = temp_manager.base_dir / f"task_{task_id}"
                    temp_manager.clean_up_task(task_id)
                    if task_dir.exists():
                        raise OSError(f"failed to remove unsubmitted upload media directory: {task_dir}")
                # G1：终态写库异常记日志后重新抛出——task_done() 由 finally 保护，不会破坏队列记账
                # （llm_ops 的 process_llm_queue 保留 log-only），异常最终传到最外层泵循环兜底。
                try:
                    finalize_terminal_status_and_notify(
                        task_id,
                        TaskStatus.FAILED,
                        error_message=t(
                            "error.task_failure.transcription_submit_failed",
                            error=str(exc),
                        ),
                        url=url,
                        channel_name=notification_channel,
                        webhooks=notification_webhooks,
                        cache_manager=cache_manager,
                        router=get_notification_router(),
                    )
                except Exception:
                    logger.exception(f"提交失败后写入 failed 终态异常: {task_id}")
                    raise
            finally:
                task_queue.task_done()
        except Exception as exc:
            logger.exception(f"任务队列处理器异常: {exc}")
            await asyncio.sleep(1)

def process_transcription(
    task_id, url, use_speaker_recognition=False, wechat_webhook=None,
    download_url=None, metadata_override=None, notification_channel=None,
    processing_options=None, preparsed_url=None,
    url_parse_attempted=False, local_media_path=None, local_media_id=None,
):
    """
    处理视频转录（主编排骨架；各阶段实现见同目录的阶段模块）。

    参数:
        task_id: 任务ID；url: 平台链接（元数据解析、view_token、缓存查询）
        use_speaker_recognition: 是否使用说话人识别
        wechat_webhook: 企业微信webhook（向后兼容）
        download_url: 实际下载地址（可选，提供则优先使用）
        metadata_override: 元数据覆盖（dict）
        notification_channel: 指定通知渠道（wechat/feishu/None=全部）
        processing_options: 深度开关 dict；None 时按全流程兜底（向后兼容）
        preparsed_url: API 预解析的 ParsedURL；提供时复用其 canonical URL
        url_parse_attempted: 为 True 时 worker 直接走 generic 回退而不跳转短链
    """
    processing_options = normalize_processing_options(processing_options)
    tracker = PerfTracker(task_id=task_id)
    tracker.attach_progress_sink(
        lambda document: cache_manager.stage_progress_sink(task_id)(document)
    )

    # ---- 临时文件生命周期（评审决议 D10/D11/codex#1,#9）：产物由最外层 finally 清理，覆盖所有 early return。
    temp_manager = get_temp_manager()
    temp_manager.mark_active(task_id)
    temp_manager.set_current_task(task_id)
    temp_manager.create_task_dir(task_id)
    try:
        temp_manager.maybe_sweep()
    except Exception as sweep_exc:
        logger.warning(f"惰性清扫失败（不影响主流程）: {sweep_exc}")

    try:
        notification_webhooks = load_task_targets(cache_manager, task_id)
        # 规范化 download_url：将空字符串转换为 None
        if download_url is not None and isinstance(download_url, str):
            download_url = download_url.strip() or None

        # SSRF 防护：验证 download_url 安全性
        if download_url:
            from ...utils.url_validator import validate_url_safe, URLValidationError
            try:
                validate_url_safe(download_url)
            except URLValidationError as e:
                logger.warning(f"download_url SSRF check failed: reason={e}")
                raise ValueError(f"download_url is not allowed: {e}")

        logger.info(
            f"开始处理转录任务: {task_id}, URL: {url}, "
            f"has_download_url: {download_url is not None}"
        )

        # url 本身就是平台链接，直接使用
        display_url = url
        logger.info(f"通知将使用URL: {display_url}")

        # 偏慢提醒从转录 worker 起算；先解析 view_url，因为计时回调线程无法查库。
        slow_alert.track_transcription(
            task_id,
            url=display_url,
            channel_name=notification_channel,
            webhooks=notification_webhooks,
            view_url=_resolve_view_url(cache_manager, task_id),
        )

        _router = get_notification_router()

        class _TaskNotifier:
            """Bind the task's router; use the delivery attempt's remaining targets."""
            def notify_task_status(
                self, url, status, error=None, title=None, author=None,
                transcript=None, view_url=None, task_id=None, completion_body=None,
                completion_receipt=None, *, webhooks,
            ):
                return _router.notify_task_status(
                    url=url, status=status, error=error, title=title,
                    author=author, transcript=transcript, view_url=view_url,
                    task_id=task_id, completion_body=completion_body,
                    completion_receipt=completion_receipt,
                    channel_name=notification_channel, webhooks=webhooks,
                )

        task_notifier = _TaskNotifier()

        def _fail_task_and_notify(
            error_message: str, *,
            notify_status: str = "下载失败",
            title: Optional[str] = None, author_name: Optional[str] = None,
        ) -> dict:
            """终态写入 + 失败通知的统一顺序（W5/G1/L1/M1 修复；与最外层 except 同一套
            顺序原则）：先写 FAILED 终态并检查 CAS 返回值，终态落定后才尝试通知；写入
            本身抛异常则记日志后重新抛出；CAS 返回 False 时读回既有终态，已是 success
            则不发失败通知并如实返回。

            Returns:
                调用方应直接 return 的响应 dict：CAS 写入成功时为 {"status": "failed", ...}；CAS
                返回 False 且既有终态已是 success 时为 {"status": "success", ...}；抛异常则不返回。"""
            if local_media_path is not None:
                error_message = t(
                    "error.task_failure.upload_processing_prefix",
                    reason=error_message,
                )
                logger.error(
                    "UPLOAD_PROCESSING_FAILED task_id={} reason=processing_failed",
                    task_id,
                )
            try:
                fail_status_written = finalize_terminal_status_and_notify(
                    task_id,
                    TaskStatus.FAILED,
                    download_url=download_url,
                    error_message=error_message,
                    url=display_url,
                    title=title,
                    author=author_name,
                    terminal_snapshot={"observability": tracker.observation()},
                    cache_manager=cache_manager,
                    notify_via=task_notifier,
                )
            except Exception:
                logger.exception(f"收敛 failed 终态写入异常: {task_id} ({error_message})")
                raise

            if fail_status_written:
                logger.info(f"任务状态已更新为 failed: {task_id} ({error_message})")
                return {"status": "failed", "message": error_message}

            # M1：CAS 返回 False 无法区分「已是终态」与「任务行不存在」，除 success 外不再发失败通知。
            current_task = cache_manager.get_task_by_id(task_id)
            current_status = current_task.get("status") if current_task else "unknown"
            logger.warning(
                f"任务状态 CAS 写入 failed 失败(任务已处于终态 {current_status}，"
                f"未被本次异常覆盖，跳过失败通知): {task_id} ({error_message})"
            )
            if current_status == TaskStatus.SUCCESS:
                return {
                    "status": TaskStatus.SUCCESS,
                    "message": f"任务已被并发流程标记为 success，跳过失败通知（当前状态: {current_status}）",
                }
            return {"status": "failed", "message": error_message}

        # 阶段1: URL 解析（提取 platform 和 video_id）
        from ...utils.url_parser import URLParser
        check_url = url
        parse_url = url
        logger.info(f"[URL解析] 开始解析 URL: {check_url[:100]}")

        with tracker.track("url_parse"):
            if local_media_path is not None:
                platform = "local_upload"
                video_id = local_media_id
                parse_url = url
                logger.info("[local-upload] using durable server-owned media id={}", video_id)
            elif preparsed_url is not None:
                platform = preparsed_url.platform
                video_id = preparsed_url.video_id
                parse_url = preparsed_url.normalized_url or url
                logger.info(
                    f"[URL解析] 复用 API 预解析结果: platform={platform}, "
                    f"video_id={video_id}, is_short_url={preparsed_url.is_short_url}"
                )
            elif url_parse_attempted:
                # API 已尝试解析但无结果：常规 API 路径不得在 worker 中重新跳转短链。
                platform = "generic"
                video_id = generate_media_id_from_url(url)
                logger.warning(
                    "[URL解析] API 预解析失败，worker 直接使用 generic 模式"
                )
            else:
                try:
                    url_parser = URLParser()
                    parsed_url = url_parser.parse(check_url)

                    platform = parsed_url.platform
                    video_id = parsed_url.video_id
                    parse_url = parsed_url.normalized_url or url

                    logger.info(
                        f"[URL解析] 解析成功: platform={platform}, video_id={video_id}, "
                        f"is_short_url={parsed_url.is_short_url}"
                    )

                except Exception as e:
                    # URL 解析失败，回退到 generic 模式
                    logger.warning(f"[URL解析] 解析失败: {e}，使用 generic 模式")
                    platform = 'generic'
                    video_id = generate_media_id_from_url(url)
                    logger.info(f"[URL解析] 回退到通用标识: platform={platform}, video_id={video_id}")

        # 阶段2: 缓存检测（在创建下载器之前）
        cache_data = None
        has_separate_download_url = download_url is not None
        is_generic_downloader = platform == 'generic'
        platform, video_id = resolve_media_storage_identity(
            platform, video_id, download_url=download_url
        )

        with tracker.track("cache_check"):
            if (
                video_id
                and platform
                and (has_separate_download_url or not is_generic_downloader)
                and platform != "local_upload"
            ):
                logger.info(
                    f"[缓存检测] 检查缓存: platform={platform}, video_id={video_id}, "
                    f"use_speaker_recognition={use_speaker_recognition}"
                )
                try:
                    cache_data = cache_manager.get_cache_strict(
                        platform=platform,
                        media_id=video_id,
                        use_speaker_recognition=use_speaker_recognition,
                        exact_variant=True,
                        include_optional_card=False,
                    )
                # #559 refinement: degrade only CacheGenerationMissingError
                # (generation dir missing at entry) and CacheGenerationCorruptError
                # (bad UTF-8/JSON/schema or missing primary transcript) to a cache
                # miss so the same URL can be re-submitted and save_cache rebuilds.
                # Transient/infrastructure StorageReadError (PermissionError,
                # OSError/EIO, sqlite3.Error, mid-read FileNotFoundError) stays
                # fail-fast and must not download+ASR or overwrite an intact generation.
                except CacheGenerationMissingError as exc:
                    logger.warning(
                        f"CACHE-GENERATION-DIR-MISSING-DEGRADED-TO-MISS "
                        f"task_id={task_id} platform={platform} media_id={video_id} "
                        f"use_speaker_recognition={use_speaker_recognition} "
                        f"error={exc}"
                    )
                    cache_data = None
                except CacheGenerationCorruptError as exc:
                    logger.error(
                        f"CACHE-GENERATION-CORRUPT-DEGRADED-TO-MISS "
                        f"task_id={task_id} platform={platform} media_id={video_id} "
                        f"use_speaker_recognition={use_speaker_recognition} "
                        f"error={exc}"
                    )
                    cache_data = None
            else:
                logger.info(
                    f"[缓存检测] 跳过缓存检查 (platform={platform}, is_generic={is_generic_downloader})"
                )

        if platform == "youtube" and cache_data:
            raw_meta = cache_data.get("transcript_meta")
            transcript_meta = raw_meta if isinstance(raw_meta, dict) else {}
            source = transcript_meta.get("source")
            reason = transcript_meta.get("subtitle_decision_reason")
            asr_cache = (
                cache_data.get("transcript_type") == "funasr"
                or transcript_meta.get("has_capswriter_signature")
                or (isinstance(source, str) and source in _ASR_TRANSCRIPT_SOURCES)
            )
            if not asr_cache:
                subtitle_policy = get_config().get("youtube", {}).get("subtitle_policy", "original_only")
                if not (isinstance(reason, str) and reason.strip()):
                    logger.info(
                        "YOUTUBE-LEGACY-SUBTITLE-CACHE-MISS task_id={} media_id={} use_speaker_recognition={}",
                        task_id, video_id, use_speaker_recognition,
                    )
                    cache_data = None
                elif subtitle_policy == "off" or (
                    subtitle_policy == "manual_only" and transcript_meta.get("subtitle_is_ai") is not False
                ):
                    cache_data = None

        if cache_data:
            return _try_handle_cache_hit(
                task_id=task_id,
                url=url,
                display_url=display_url,
                parse_url=parse_url,
                cache_data=cache_data,
                processing_options=processing_options,
                metadata_override=metadata_override,
                download_url=download_url,
                wechat_webhook=wechat_webhook,
                notification_channel=notification_channel,
                notification_webhooks=notification_webhooks,
                tracker=tracker,
                task_notifier=task_notifier,
                is_generic_downloader=is_generic_downloader,
            )
        else:
            logger.info("[缓存检测] ❌ 缓存未命中，准备下载和转录")

            # 阶段3: 元数据获取（创建下载器实例）
            parsed_metadata = None
            metadata_downloader = None
            metadata_obj = None
            download_info_obj = None

            # url 可能是外部系统提供的不透明标识符（如 recorder://...）：对它发起元数据请求必然被
            # SSRF 校验以 "Unsupported URL scheme" 拒绝并抛 InvalidURLError（会被下方 except 透传）。
            from urllib.parse import urlparse
            url_scheme = urlparse(url).scheme.lower()

            if local_media_path is not None or url_scheme not in ("http", "https"):
                logger.info(
                    f"[元数据获取] URL scheme 非 http/https（{url_scheme or '空'}），"
                    f"跳过元数据探测，直接使用 metadata_override 兜底: {parse_url}"
                )
            else:
                try:
                    with tracker.track("metadata"):
                        logger.info(f"[元数据获取] 创建下载器实例: {parse_url}")
                        metadata_downloader = create_downloader(parse_url)
                        logger.info(
                            f"[元数据获取] 下载器类型: {metadata_downloader.__class__.__name__}"
                        )

                        metadata_obj = metadata_downloader.get_metadata(parse_url)
                        parsed_metadata = {
                            "video_id": metadata_obj.video_id,
                            "video_title": metadata_obj.title,
                            "title": metadata_obj.title,
                            "author": metadata_obj.author,
                            "description": metadata_obj.description,
                            "platform": metadata_obj.platform,
                        }
                        logger.info(
                            f"[元数据获取] 成功: platform={metadata_obj.platform}, "
                            f"video_id={metadata_obj.video_id}, "
                            f"title={metadata_obj.title[:50]}"
                        )
                except _TERMINAL_RESOLVER_ERRORS:
                    # P0-1：解析终态异常直达用户，不走默认失败路径
                    logger.error("[元数据获取] 解析终态异常，向用户透传")
                    raise
                except Exception as e:
                    logger.warning(f"[元数据获取] 失败: {e}")
                    parsed_metadata = None
                    metadata_obj = None

            # 合并元数据（metadata_override 作为补充或覆盖）
            if parsed_metadata:
                final_metadata = merge_metadata(parsed_metadata, metadata_override, url)
                video_title = final_metadata.get('title') or final_metadata.get('video_title', '')
                author = final_metadata.get('author', '')
                description = final_metadata.get('description', '')
                if has_separate_download_url:
                    is_from_generic = (final_metadata.get('platform') == 'generic')
                else:
                    # 更新 platform 和 video_id（用完整数据覆盖 URLParser 提取的值）
                    platform = final_metadata.get('platform', platform)
                    video_id = final_metadata.get('video_id', video_id)
                    is_from_generic = (platform == 'generic')
                logger.info(f"[元数据合并] 元数据解析成功，metadata_override 作为补充")
            else:
                # Metadata probe failed: keep only non-empty metadata_override values.
                final_metadata = metadata_override or {}
                video_title = (
                    final_metadata.get("title")
                    or final_metadata.get("video_title")
                    or ""
                )
                author = final_metadata.get("author") or ""
                description = final_metadata.get("description") or ""
                # issue #484：这条路径不经过 merge_metadata，而 video_title 在
                # finalize 之前就会被下载失败通知使用，所以先就地归一化；原文
                # （多行的 override 标题）同样保底进 description。
                video_title, author, description = normalize_presentation_fields(
                    video_title, author, description
                )
                final_metadata = {
                    **final_metadata,
                    "title": video_title,
                    "author": author,
                    "description": description,
                }
                is_from_generic = (
                    is_generic_downloader
                    if has_separate_download_url
                    else (platform == 'generic')
                )
                logger.info(
                    "[元数据合并] 元数据解析失败，保留 metadata_override 非空字段，"
                    "占位符延后至写边界定稿"
                )

            media_id = video_id
            logger.info(
                f"[元数据合并] 最终元数据: platform={platform}, video_id={video_id}, "
                f"title={video_title[:50]}, author={author}"
            )

            # 下载器准备
            from ...downloaders.generic import GenericDownloader
            download_downloader = None
            if local_media_path is not None:
                download_downloader = None
            elif has_separate_download_url:
                download_downloader = GenericDownloader()
            elif metadata_downloader:
                download_downloader = metadata_downloader
            else:
                # 规范化 URL（短链已在受理边界展开）：下游不得拿原始 url 重建下载器
                download_downloader = create_downloader(parse_url)

            def _finalize_presentation_fields(
                title: str,
                author_name: str,
                description_text: str,
                downloader_for_retry: Optional[Any] = None,
            ) -> tuple[str, str, str]:
                """写边界处定稿展示字段；返回值由阶段模块回写自己的局部变量（原实现以
                nonlocal 回写 process_transcription 的闭包变量）。"""
                retry_downloader = (
                    downloader_for_retry
                    if downloader_for_retry is not None
                    else metadata_downloader or download_downloader
                )
                return finalize_presentation_metadata(
                    downloader=retry_downloader,
                    url=parse_url,
                    metadata_override=metadata_override,
                    title=title,
                    author=author_name,
                    description=description_text,
                )

            fast_path_result = _run_youtube_api_fast_path(
                task_id=task_id,
                url=url,
                display_url=display_url,
                download_url=download_url,
                metadata_override=metadata_override,
                metadata_downloader=metadata_downloader,
                has_separate_download_url=has_separate_download_url,
                use_speaker_recognition=use_speaker_recognition,
                processing_options=processing_options,
                wechat_webhook=wechat_webhook,
                notification_channel=notification_channel,
                notification_webhooks=notification_webhooks,
                tracker=tracker,
                task_notifier=task_notifier,
                _finalize_presentation_fields=_finalize_presentation_fields,
                _fail_task_and_notify=_fail_task_and_notify,
            )
            if fast_path_result is not None:
                return fast_path_result
            return _run_standard_download_and_asr(
                task_id=task_id,
                url=url,
                display_url=display_url,
                parse_url=parse_url,
                download_url=download_url,
                platform=platform,
                video_id=video_id,
                media_id=media_id,
                video_title=video_title,
                author=author,
                description=description,
                use_speaker_recognition=use_speaker_recognition,
                wechat_webhook=wechat_webhook,
                notification_channel=notification_channel,
                notification_webhooks=notification_webhooks,
                processing_options=processing_options,
                tracker=tracker,
                task_notifier=task_notifier,
                is_generic_downloader=is_generic_downloader,
                is_from_generic=is_from_generic,
                has_separate_download_url=has_separate_download_url,
                metadata_downloader=metadata_downloader,
                download_downloader=download_downloader,
                download_info_obj=download_info_obj,
                metadata_obj=metadata_obj,
                local_media_path=local_media_path,
                temp_manager=temp_manager,
                _finalize_presentation_fields=_finalize_presentation_fields,
                _fail_task_and_notify=_fail_task_and_notify,
            )
    except Exception as exc:
        logger.exception(f"转录处理异常: {exc}")
        tracker.log_summary()
        display_url = url
        # 先写终态再通知（与 run_and_finalize 的 except 分支顺序一致）：通知悬挂/失败不得延迟终态
        # 写入。K3：CAS 终态黏性可能拒绝这次 FAILED 写入，必须检查返回值；L1：写入抛异常则重抛。
        failure_message = t(
            "error.task_failure.worker_unhandled_error",
            failure_label=(
                "UPLOAD_PROCESSING_FAILED: "
                if local_media_path is not None else ""
            ),
            error=str(exc),
        )
        if local_media_path is not None:
            logger.error("UPLOAD_PROCESSING_FAILED task_id={} reason=unhandled_worker_error", task_id)
        try:
            failed_status_written = finalize_terminal_status_and_notify(
                task_id,
                TaskStatus.FAILED,
                download_url=download_url,
                error_message=failure_message,
                url=display_url,
                notify_error=str(exc),
                channel_name=notification_channel,
                terminal_snapshot={"observability": tracker.observation()},
                cache_manager=cache_manager,
                router=get_notification_router(),
            )
        except Exception:
            logger.exception(f"收敛 failed 终态写入异常: {task_id}")
            raise

        if failed_status_written:
            return {
                "status": "failed",
                "message": failure_message,
                "error": str(exc),
            }

        # M1：CAS 返回 False 无法区分「已是终态」与「任务行不存在」，除 success 外不再发失败通知。
        current_task = cache_manager.get_task_by_id(task_id)
        current_status = current_task.get("status") if current_task else "unknown"
        logger.warning(
            f"任务状态 CAS 写入 failed 失败(任务已处于终态 {current_status}，"
            f"未被本次异常覆盖，跳过失败通知): {task_id}"
        )
        if current_status == TaskStatus.SUCCESS:
            return {
                "status": TaskStatus.SUCCESS,
                "message": "任务已被并发流程标记为 success，跳过失败通知",
            }
        return {
            "status": "failed",
            "message": failure_message,
            "error": str(exc),
        }
    finally:
        # 终态清理：删除本任务在 temp 下的全部文件（codex#9：转录段结束即可清，不依赖 LLM 阶段
        # 终态）；失败打 WARNING 不中断主流程；务必 clear_current_task 避免线程复用串号（codex#1）。
        try:
            if local_media_path is not None:
                temp_manager.clean_up_task(task_id)
            else:
                try:
                    temp_manager.clean_up_task(task_id)
                except Exception as cleanup_exc:
                    logger.warning(
                        f"清理任务临时文件失败（不影响主流程）: {task_id}, 错误: {cleanup_exc}"
                    )
        finally:
            temp_manager.clear_current_task()
            temp_manager.mark_done(task_id)


def process_llm_queue():
    """处理LLM队列的后台任务（委托给 llm_ops 模块）"""
    from .llm_ops import process_llm_queue as _process_llm_queue
    _process_llm_queue()


def _handle_llm_task(llm_task: dict):
    """Worker entry for processing a single LLM task（委托给 llm_ops 模块）"""
    from .llm_ops import _handle_llm_task as _handle
    _handle(llm_task)
