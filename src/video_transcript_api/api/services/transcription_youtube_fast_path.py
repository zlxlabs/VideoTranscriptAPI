"""YouTube API Server 快速路径（自 ``process_transcription`` 内联段拆出）。

行为与原实现逐字等价：一次 ``fetch_for_transcription`` 拿到字幕或音频；字幕分支
直接落缓存并交接 LLM，转录分支先过共享音轨准入（issue #159）再按是否需要说话人
识别选择 FunASR / CapsWriter，最后落缓存并交接 LLM。API Server 失败一律不降级。

门面访问约定：``logger`` / ``cache_manager`` / ``_ensure_audio_track`` /
``FunASRSpeakerClient`` / ``Transcriber`` / ``_handoff_to_llm_stage`` 都是
``transcription`` 门面上被测试 monkeypatch 的属性，本函数一律在**函数体内**
通过 ``from . import transcription as _facade`` 动态读取。
"""

import time
import uuid
from typing import Optional

from ...errors import InvalidMediaError
from ...i18n import t
from ...utils.notifications import slow_alert
from ..context import publish_inflight_result
from ..runtime_context import acquire_capswriter_slot
from .audio_admission import _rebuild_text_from_segments
from .media_metadata import merge_metadata


def _run_youtube_api_fast_path(
    *,
    task_id,
    url,
    display_url,
    download_url,
    metadata_override,
    metadata_downloader,
    has_separate_download_url,
    use_speaker_recognition,
    processing_options,
    wechat_webhook,
    notification_channel,
    notification_webhooks,
    tracker,
    task_notifier,
    _finalize_presentation_fields,
    _fail_task_and_notify,
    _facade,
) -> Optional[dict]:
    """跑 YouTube API Server 快速路径。

    Returns:
        处理完成时的响应 dict；``None`` 表示本路径不适用（调用方继续走常规下载
        与 ASR 路径）。
    """
    # ========== YouTube API Server 快速路径 ==========
    # 如果提供了 download_url，则跳过 API Server，强制使用 download_url 下载
    if has_separate_download_url:
        _facade.logger.info("[youtube-api] download_url provided; skip API Server fast path")
    # 如果是 YouTube URL 且启用了 API Server，使用一次请求获取所有资源
    elif (
        metadata_downloader
        and metadata_downloader.__class__.__name__ == "YoutubeDownloader"
        and hasattr(metadata_downloader, "use_api_server")
        and metadata_downloader.use_api_server
    ):
        _facade.logger.info(f"[youtube-api] Using API Server for: {url}")
        try:
            from ...downloaders.youtube_api_errors import YouTubeApiError

            # 一次 API 请求获取所有信息（含下载）
            with tracker.track("download"):
                api_result = metadata_downloader.fetch_for_transcription(
                    url, use_speaker_recognition
                )

            # 将 API 返回的数据作为 parsed_metadata，与 metadata_override 合并
            api_metadata = {
                'video_id': api_result["video_id"],
                'video_title': api_result["video_title"],
                'title': api_result["video_title"],  # 字段名标准化
                'author': api_result["author"],
                'description': api_result["description"],
                'platform': api_result["platform"],
            }
            youtube_merged = merge_metadata(
                api_metadata, metadata_override, url, _facade=_facade
            )

            video_title = youtube_merged.get('title', '')
            author = youtube_merged.get('author', '')
            description = youtube_merged.get('description', '')
            platform = youtube_merged.get('platform', 'youtube')
            media_id = youtube_merged.get('video_id', '')

            if not api_result["need_transcription"]:
                # 有平台字幕，直接使用
                transcript = api_result["transcript"]
                # fetch_for_transcription 在解析 SRT 时尽力保留
                # segments；缺省时仍写入 source 侧车标记字幕来源
                yt_api_segments = api_result.get("transcript_segments")
                # 空 text + 非空 segments 兜底：纯数字字幕正文会被
                # 文本提取逻辑当作序号行跳过，而 segments 按"文本
                # 永不丢失"保留——从 segments 重建非空正文再写缓存
                # /送 LLM，否则任务成功了正文却是空串。
                if not (transcript or "").strip() and yt_api_segments:
                    transcript = _rebuild_text_from_segments(yt_api_segments)
                if not (transcript or "").strip():
                    return _fail_task_and_notify(
                        t("error.task_failure.youtube_subtitles_empty"),
                        notify_status="转录失败",
                        title=video_title,
                        author_name=author,
                    )
                yt_api_extra_json = {"source": "youtube_subtitle", **(api_result.get("transcript_metadata") or {})}
                if yt_api_segments:
                    yt_api_extra_json["segments"] = yt_api_segments
                _facade.logger.info(
                    f"[youtube-api] Using platform transcript, length={len(transcript)}, "
                    f"segments={len(yt_api_segments) if yt_api_segments else 0}"
                )

                video_title, author, description = _finalize_presentation_fields(video_title, author, description)
                cache_result = publish_inflight_result(_facade.cache_manager, task_id, _facade.cache_manager.save_cache,
                    platform=platform,
                    url=url,
                    media_id=media_id,
                    use_speaker_recognition=False,
                    transcript_data=transcript,
                    transcript_type="capswriter",
                    title=video_title,
                    author=author,
                    description=description,
                    extra_json_data=yt_api_extra_json,
                )
                if not cache_result:
                    error_msg = t(
                        "error.task_failure.youtube_transcript_cache_save_failed"
                    )
                    _facade.logger.error(error_msg)
                    # Y4 修复（PR3 review hardening 加固轮）：save_cache 失败
                    # 不能只记日志继续走 handoff/通知/success——转录产物根本
                    # 没有落盘，任务却仍会报告成功，进程重启后正文永久不可
                    # 恢复（没有缓存文件、没有可供 /view 页面读取的产物），
                    # 终态快照与实际缓存状态不一致。改走既有的失败收口
                    # （_fail_task_and_notify）：写 FAILED 终态 + 快照、发
                    # 失败通知、不再继续下面的 LLM handoff。
                    return _fail_task_and_notify(
                        error_msg,
                        notify_status="转录结果保存失败",
                        title=video_title, author_name=author,
                    )

                # 加入 LLM 处理队列
                handoff_failure = _facade._handoff_to_llm_stage(
                    task_id,
                    {
                        "task_id": task_id,
                        "url": url,
                        "display_url": display_url,
                        "platform": platform,
                        "media_id": media_id, "expected_files_loc": cache_result.get("files_loc") if isinstance(cache_result, dict) else None,
                        "video_title": video_title,
                        "author": author,
                        "description": description,
                        "transcript": transcript,
                        "use_speaker_recognition": False,
                        "is_generic": False,
                        "wechat_webhook": wechat_webhook,
                        "notification_channel": notification_channel,
                        "notification_webhooks": notification_webhooks,
                        "perf_tracker": tracker,
                        "processing_options": processing_options,
                    },
                    calibrating_status_kwargs={
                        "platform": platform,
                        "media_id": media_id,
                        "title": video_title,
                        "author": author,
                        "download_url": download_url,
                    },
                    task_notifier=task_notifier,
                    log_context="youtube-api",
                    observability=tracker.observation(),
                )
                if handoff_failure is not None:
                    return handoff_failure
                _facade.logger.info(f"[youtube-api] LLM task queued: {task_id}")

                return {
                    "status": "success",
                    "message": "使用 YouTube API Server 获取字幕成功",
                    "data": {
                        "video_title": video_title,
                        "author": author,
                        "transcript": transcript,
                    },
                }
            else:
                # 需要转录，使用已下载的音频
                local_file = api_result["audio_path"]
                _facade.logger.info(
                    f"[youtube-api] Audio downloaded, need transcription: {local_file}"
                )

                # 音轨准入（#159）：youtube-api 分支直调 ASR 前的共享准入点。
                # 准入失败则整条 ASR 链路零调用，任务按具名原因失败。
                # 准入那一次 ffprobe 已经解析出容器时长，一并接住供 #155 的
                # 转录时限预算用——不新增探测（该分支无 actual_downloader，
                # 没有 last_media_duration 可回退，拿不到就是 None）。
                try:
                    probed_media_duration = _facade._ensure_audio_track(local_file)
                except InvalidMediaError as admission_exc:
                    return _fail_task_and_notify(
                        t(
                            "error.task_failure.media_admission_failed",
                            error=str(admission_exc),
                        ),
                        title=video_title, author_name=author,
                    )
                # 偏慢提醒（卡 2）：拿到时长即写入观测并重算转录门槛
                #（仍从 worker 开始处理那一刻起算）。
                tracker.set_media_duration(probed_media_duration)
                slow_alert.duration_known(
                    task_id, probed_media_duration, title=video_title,
                )

                # 根据是否需要说话人识别选择转录器
                if use_speaker_recognition:
                    with tracker.track("transcription"):
                        _facade.logger.info("[youtube-api] Using FunASR for transcription")
                        funasr_client = _facade.FunASRSpeakerClient()
                        funasr_result = funasr_client.transcribe_sync(local_file)
                        transcript = funasr_result["formatted_text"]
                        transcription_data = funasr_result["transcription_result"]

                        video_title, author, description = _finalize_presentation_fields(video_title, author, description)
                        cache_result = publish_inflight_result(_facade.cache_manager, task_id, _facade.cache_manager.save_cache,
                            platform=platform,
                            url=url,
                            media_id=media_id,
                            use_speaker_recognition=True,
                            transcript_data=transcription_data,
                            transcript_type="funasr",
                            title=video_title,
                            author=author,
                            description=description,
                        )
                        transcription_result = {
                            "transcript": transcript,
                            "speaker_recognition": True,
                            "transcription_data": transcription_data,
                        }
                else:
                    _facade.logger.info(
                        "[youtube-api] Using CapsWriter for transcription"
                    )
                    task_dir = _facade.get_temp_manager().get_task_dir(task_id)
                    if task_dir is None:
                        _facade.logger.warning(
                            f"capswriter-task-dir-missing route=youtube-api task_id={task_id}"
                        )
                        raise RuntimeError(
                            f"capswriter-task-dir-missing: task temp directory missing: {task_id}"
                        )
                    transcriber = _facade.Transcriber(output_dir=str(task_dir))
                    temp_output_base = (
                        f"{time.strftime('%y%m%d-%H%M%S')}-{task_id or uuid.uuid4().hex[:8]}"
                    )
                    # 没探测到时长时保持既有的两参调用形状：缺省与 None
                    # 对下游完全等价（都不传 deadline_total），且既有
                    # 调用形状有外部 mock 锁着，不得无条件传 None。
                    extra = (
                        {} if probed_media_duration is None
                        else {"media_duration": probed_media_duration}
                    )
                    # 仅包裹真正执行 CapsWriter 转写的窄窗口；拿到槽位后再进入 transcription 阶段，
                    # 转写结束立即释放槽位（缓存落盘仍在 transcription 阶段内但位于闸门外）。
                    with acquire_capswriter_slot(_facade, tracker) as release_slot:
                        with tracker.track("transcription"):
                            try:
                                transcription_result = transcriber.transcribe(
                                    local_file, temp_output_base, **extra
                                )
                            finally:
                                release_slot()
                            transcript = transcription_result.get("transcript", "")

                            # CapsWriter timeline：Transcriber 已从
                            # *_funasr.json 读入 funasr_json_data，接通
                            # extra_json_data 落盘为 transcript_capswriter.json
                            video_title, author, description = _finalize_presentation_fields(video_title, author, description)
                            cache_result = publish_inflight_result(_facade.cache_manager, task_id, _facade.cache_manager.save_cache,
                                platform=platform,
                                url=url,
                                media_id=media_id,
                                use_speaker_recognition=False,
                                transcript_data=transcript,
                                transcript_type="capswriter",
                                title=video_title,
                                author=author,
                                description=description,
                                extra_json_data={
                                    **(transcription_result.get("funasr_json_data") or {}),
                                    "source": "asr_capswriter",
                                },
                            )

                if not cache_result:
                    error_msg = t(
                        "error.task_failure.youtube_transcript_cache_save_failed"
                    )
                    _facade.logger.error(error_msg)
                    # Y4 修复（PR3 review hardening 加固轮，同 [youtube-api]
                    # 平台字幕分支的收口原则）：转录产物未真正落盘，任务却
                    # 仍会报告成功，改走既有失败收口 _fail_task_and_notify。
                    return _fail_task_and_notify(
                        error_msg,
                        notify_status="转录结果保存失败",
                        title=video_title, author_name=author,
                    )

                # 加入 LLM 处理队列
                handoff_failure = _facade._handoff_to_llm_stage(
                    task_id,
                    {
                        "task_id": task_id,
                        "url": url,
                        "display_url": display_url,
                        "platform": platform, "media_id": media_id,
                        "video_title": video_title,
                        "author": author,
                        "description": description,
                        "transcript": transcript,
                        "use_speaker_recognition": use_speaker_recognition,
                        "expected_files_loc": cache_result.get("files_loc") if isinstance(cache_result, dict) else None,
                        "transcription_data": transcription_result.get(
                            "transcription_data"
                        )
                        if use_speaker_recognition
                        else None,
                        "is_generic": False,
                        "wechat_webhook": wechat_webhook,
                        "notification_channel": notification_channel,
                        "notification_webhooks": notification_webhooks,
                        "perf_tracker": tracker,
                        "processing_options": processing_options,
                    },
                    calibrating_status_kwargs={
                        "platform": platform,
                        "media_id": media_id,
                        "title": video_title,
                        "author": author,
                        "download_url": download_url,
                    },
                    task_notifier=task_notifier,
                    log_context="youtube-api",
                    observability=tracker.observation(),
                )
                if handoff_failure is not None:
                    return handoff_failure
                _facade.logger.info(f"[youtube-api] LLM task queued: {task_id}")

                return {
                    "status": "success",
                    "message": "使用 YouTube API Server 下载并转录成功",
                    "data": {
                        "video_title": video_title,
                        "author": author,
                        "transcript": transcript,
                        "speaker_recognition": use_speaker_recognition,
                    },
                }

        except YouTubeApiError as api_error:
            # API Server 失败，不降级，直接返回错误
            error_msg = t(
                "error.task_failure.youtube_api_failed",
                code=api_error.code,
                error=api_error.message,
            )
            _facade.logger.error("[youtube-api] {}", error_msg)
            return _fail_task_and_notify(error_msg)

        except Exception as exc:
            # 其他异常也不降级
            error_msg = t(
                "error.task_failure.youtube_api_unexpected",
                error=str(exc),
            )
            _facade.logger.exception("[youtube-api] {}", error_msg)
            return _fail_task_and_notify(error_msg)
    return None
