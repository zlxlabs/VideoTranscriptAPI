"""非 YouTube API 路径：平台字幕直通 + 媒体下载、音轨准入与 ASR 执行落盘。

自 ``process_transcription`` 内联段拆出，行为与原实现逐字等价：先尝试 YouTube
平台字幕直通（保留 timeline segments），未命中则下载媒体、过共享音轨准入
（issue #159）、按需选择 FunASR / CapsWriter、落缓存并交接 LLM。

门面访问约定：``logger`` / ``cache_manager`` / ``create_downloader`` /
``get_config`` / ``get_runtime`` / ``get_temp_manager`` /
``_ensure_audio_track`` / ``FunASRSpeakerClient`` / ``Transcriber`` /
``_handoff_to_llm_stage`` 都是 ``transcription`` 门面上被测试 monkeypatch 的
属性，本函数一律在**函数体内**通过 ``from . import transcription as _facade``
动态读取。
"""

import inspect
import os
import time
import uuid
from ...cache.variant_isolation import resolve_media_storage_identity
from ...errors import InvalidMediaError
from ...i18n import t
from ...utils.notifications import slow_alert
from ..context import publish_inflight_result
from ..runtime_context import acquire_capswriter_slot
from .audio_admission import (
    _local_upload_write_admission,
    _rebuild_text_from_segments,
)


def _run_standard_download_and_asr(
    *,
    task_id,
    url,
    display_url,
    parse_url,
    download_url,
    platform,
    video_id,
    media_id,
    video_title,
    author,
    description,
    use_speaker_recognition,
    wechat_webhook,
    notification_channel,
    notification_webhooks,
    processing_options,
    tracker,
    task_notifier,
    is_generic_downloader,
    is_from_generic,
    has_separate_download_url,
    metadata_downloader,
    download_downloader,
    download_info_obj,
    local_media_path,
    temp_manager,
    _finalize_presentation_fields,
    _fail_task_and_notify,
    metadata_obj=None,
) -> dict:
    """平台字幕直通或下载 + 音轨准入 + ASR 落盘，并交接 LLM 阶段。

    Returns:
        调用方应直接 return 的响应 dict。
    """
    from . import transcription as _facade

    if has_separate_download_url:
        platform, video_id = resolve_media_storage_identity(
            platform, media_id or video_id, download_url=download_url
        )
        media_id = video_id

    # ========== 原有逻辑（非 YouTube API Server 路径）==========
    # 已在前面完成元数据解析与下载器准备
    original_downloader = None
    if local_media_path is not None:
        original_downloader = None
    elif not download_url:
        # 下载器一律用规范 URL 创建（短链已在受理边界展开，issue #463）
        original_downloader = metadata_downloader or _facade.create_downloader(parse_url)
    else:
        _facade.logger.info("已提供 download_url，使用解析的元数据，跳过传统下载器的 get_video_info")
        is_from_generic = is_from_generic or (platform == 'generic')

    # 根据 use_speaker_recognition 参数决定处理优先级。平台字幕统一走
    # get_subtitle_result，保留 timeline segments 与轻量来源元数据。
    subtitle = None
    subtitle_extra_json = None

    if has_separate_download_url:
        # 提供了 download_url，说明用户已有下载地址
        # 跳过字幕获取，直接使用 download_url 进行下载和转录
        _facade.logger.info(
            f"检测到提供了独立的下载地址，跳过字幕获取，直接使用独立下载源进行转录: "
            f"url={url}, storage={platform}/{media_id}"
        )
        subtitle = None
    elif use_speaker_recognition:
        # 如果需要说话人识别，强制跳过平台字幕，直接进行下载转录
        _facade.logger.info(f"需要说话人识别，跳过平台字幕获取，强制下载转录: {url}")
        subtitle = None
    else:
        # 只有在不需要说话人识别时，才尝试获取平台字幕。BaseDownloader
        # 为无字幕路径的平台提供默认 None，因此无需按具体类名分派。
        subtitle_downloader = metadata_downloader or original_downloader
        get_subtitle_result = getattr(
            subtitle_downloader, "get_subtitle_result", None
        )
        if get_subtitle_result is not None:
            _facade.logger.info(f"不需要说话人识别，尝试获取平台字幕: {url}")
            kwargs = {}
            if platform == "youtube" and metadata_obj is not None:
                # Custom downloaders can still implement the original one-argument API.
                parameters = inspect.signature(get_subtitle_result).parameters
                for key in ("title", "description"):
                    if key in parameters and parameters[key].kind in (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY
                    ):
                        kwargs[key] = getattr(metadata_obj, key)
            subtitle_result = get_subtitle_result(parse_url, **kwargs)
            subtitle_text = getattr(subtitle_result, "text", None)
            subtitle_segments = getattr(subtitle_result, "segments", None)
            if subtitle_result and (
                (isinstance(subtitle_text, str) and subtitle_text.strip())
                or (isinstance(subtitle_segments, list) and subtitle_segments)
            ):
                subtitle = subtitle_text or ""
                # 空 text + 非空 segments 兜底（同 [youtube-api]
                # 快速路径）：纯数字字幕正文被文本提取逻辑跳过而
                # segments 保留时，从 segments 重建非空正文。
                if not subtitle.strip() and subtitle_segments:
                    subtitle = _rebuild_text_from_segments(subtitle_segments)
                if subtitle_segments:
                    subtitle_extra_json = {"segments": subtitle_segments}
                source_metadata = getattr(subtitle_result, "metadata", None) or {}
                for key in ("source", "subtitle_lan", "subtitle_is_ai", "subtitle_decision_reason", "audio_language"):
                    if key in source_metadata:
                        if subtitle_extra_json is None:
                            subtitle_extra_json = {}
                        subtitle_extra_json[key] = source_metadata[key]
                if subtitle_extra_json is None:
                    subtitle_extra_json = {}
                if "source" not in subtitle_extra_json:
                    if platform == "youtube" or "youtube" in type(subtitle_downloader).__name__.lower():
                        subtitle_extra_json["source"] = "youtube_subtitle"
                    else:
                        subtitle_extra_json["source"] = "platform_subtitle"
                _facade.logger.info(
                    f"Platform subtitle result: "
                    f"text_len={len(subtitle)}, "
                    f"segments={len(subtitle_segments) if subtitle_segments else 0}"
                )

    if subtitle is not None and (
        (isinstance(subtitle, str) and subtitle.strip())
        or subtitle_extra_json is not None
    ):
        # 如果有字幕（文本或仅有 segments），直接使用
        _facade.logger.info(f"使用平台提供的字幕: {url}")

        video_title, author, description = _finalize_presentation_fields(video_title, author, description)
        # 使用新的缓存系统保存平台字幕（有 segments 则写侧车 JSON）
        cache_result = publish_inflight_result(_facade.cache_manager, task_id, _facade.cache_manager.save_cache,
            platform=platform,
            url=url,
            media_id=video_id,
            use_speaker_recognition=False,  # 平台字幕没有说话人识别
            transcript_data=subtitle if subtitle is not None else "",
            transcript_type="capswriter",  # 平台字幕按文本格式保存
            title=video_title,
            author=author,
            description=description,
            extra_json_data=subtitle_extra_json,
        )

        if not cache_result:
            error_msg = t(
                "error.task_failure.platform_subtitle_cache_save_failed"
            )
            _facade.logger.error(error_msg)
            # Y4 修复（PR3 review hardening 加固轮，同上游 [youtube-api]
            # 分支的收口原则）：字幕产物未真正落盘，任务却仍会报告成功，
            # 改走既有失败收口 _fail_task_and_notify。
            return _fail_task_and_notify(
                error_msg,
                notify_status="转录结果保存失败",
                title=video_title, author_name=author,
            )

        # 将LLM处理任务加入队列
        handoff_failure = _facade._handoff_to_llm_stage(
            task_id,
            {
                "task_id": task_id,
                "url": url,
                "display_url": display_url,
                "platform": platform,
                "media_id": video_id, "expected_files_loc": cache_result.get("files_loc") if isinstance(cache_result, dict) else None,
                "video_title": video_title,
                "author": author,
                "description": description,
                "transcript": subtitle,
                "use_speaker_recognition": False,  # 平台字幕没有说话人信息
                "is_generic": is_generic_downloader or is_from_generic,
                "wechat_webhook": wechat_webhook,
                "notification_channel": notification_channel,
                "notification_webhooks": notification_webhooks,
                "perf_tracker": tracker,
                "processing_options": processing_options,
            },
            calibrating_status_kwargs={
                "platform": platform,
                "media_id": video_id,
                "title": video_title,
                "author": author,
                "download_url": download_url,
            },
            task_notifier=task_notifier,
            log_context="平台字幕",
            observability=tracker.observation(),
        )
        if handoff_failure is not None:
            return handoff_failure
        _facade.logger.info(
            f"将LLM任务加入队列（平台字幕）: {task_id}, 标题: {video_title}"
        )

        return {
            "status": "success",
            "message": "使用平台字幕成功",
            "data": {
                "video_title": video_title,
                "author": author,
                "transcript": subtitle,
            },
        }
    else:
        # 没有字幕，需要下载音视频并转录
        _facade.logger.info(f"下载视频进行转录: {url}")
        # 下载文件
        local_file = None
        actual_downloader = None
        if local_media_path is not None:
            local_file = local_media_path
            _facade.logger.info("[local-upload] ASR input is the owned upload file")
        elif has_separate_download_url:
            actual_downloader = download_downloader
            actual_download_url = download_url or url
            _facade.logger.info(
                f"使用 GenericDownloader 下载独立下载源: storage={platform}/{media_id}"
            )
            # 从 URL 提取文件名
            from urllib.parse import urlparse, unquote
            parsed_url = urlparse(actual_download_url)
            path = unquote(parsed_url.path)
            filename = os.path.basename(path)
            if not filename:
                filename = f"{platform}_{video_id}.mp4"

            if download_info_obj and download_info_obj.filename:
                filename = download_info_obj.filename

            with tracker.track("download"):
                local_file = download_downloader.download_file(actual_download_url, filename)
        else:
            # 下载信息可能触发真实下载（例如 BBDown），因此只能在已经
            # 通知“正在下载”之后获取，避免预取导致重复下载或长时间无进度。
            if download_info_obj is None and download_downloader:
                try:
                    download_info_obj = download_downloader.get_download_info(parse_url)
                except _facade._TERMINAL_RESOLVER_ERRORS:
                    # P0-1：解析终态异常直达用户，不走默认失败路径
                    _facade.logger.error("[下载信息] 解析终态异常，向用户透传")
                    raise
                except Exception as e:
                    _facade.logger.warning(f"[下载信息] 获取失败: {e}")

            # 检查是否已有本地文件
            if download_info_obj and download_info_obj.downloaded and download_info_obj.local_file:
                local_file = download_info_obj.local_file
                _facade.logger.info(f"使用已下载的本地文件: {local_file}")
            else:
                download_info_url = download_info_obj.download_url if download_info_obj else None
                filename = download_info_obj.filename if download_info_obj else None

                original_downloader = download_downloader or _facade.create_downloader(parse_url)
                actual_downloader = original_downloader
                if hasattr(original_downloader, "download_video_with_priority") and (
                    "youtube.com" in parse_url or "youtu.be" in parse_url
                ):
                    _facade.logger.info(f"YouTube视频，使用优先级下载（yt-dlp优先）: {parse_url}")
                    legacy_video_info = {
                        "video_id": video_id,
                        "video_title": video_title,
                        "author": author,
                        "description": description,
                        "platform": platform,
                        "download_url": download_info_url,
                        "filename": filename,
                    }
                    with tracker.track("download"):
                        local_file = original_downloader.download_video_with_priority(
                            parse_url, legacy_video_info
                        )
                elif download_info_url and filename:
                    with tracker.track("download"):
                        local_file = original_downloader.download_file(download_info_url, filename)
                else:
                    error_msg = t(
                        "error.task_failure.download_info_unavailable",
                        url=url,
                    )
                    _facade.logger.error(error_msg)
                    return _fail_task_and_notify(
                        error_msg,
                        title=video_title, author_name=author,
                    )

        if not local_file:
            error_msg = t(
                "error.task_failure.download_file_failed",
                url=url,
            )
            _facade.logger.error(error_msg)
            return _fail_task_and_notify(
                error_msg,
                title=video_title, author_name=author,
            )

        # 音轨准入（#159）：local_file 就绪、即将进 ASR 的共享准入点，
        # 覆盖 generic / 预下载 / base / YouTube 选择路径的全部落点。
        # 失败文案区分「不含音轨」与「检查失败」，两分支都不继续 ASR。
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
        if local_media_path is not None:
            max_hours = _facade.get_config().get("storage", {}).get("upload_limits", {}).get(
                "max_media_hours"
            )
            if probed_media_duration is None:
                return _fail_task_and_notify(
                    t("error.task_failure.upload_media_duration_unknown"),
                    title=video_title,
                    author_name=author,
                )
            if max_hours is None or probed_media_duration > max_hours * 3600:
                return _fail_task_and_notify(
                    t("error.task_failure.upload_media_duration_limit"),
                    title=video_title,
                    author_name=author,
                )

        # 时长载体（issue #155）：优先取本次准入探测解析出的容器时长。
        # generic / recorder:// 走自实现的 download_file，从不调用
        # base._validate_media_file，last_media_duration 在那条路径上恒为
        # None —— 只读它会让这些任务永远落回 SDK 自动预算（日志里那条
        # duration=unknown fallback=sdk_auto）。探测拿不到时长（容器无
        # format.duration）时回退既有来源，非 generic 路径行为不变。
        media_duration = (
            probed_media_duration
            if probed_media_duration is not None
            else getattr(actual_downloader, "last_media_duration", None)
        )
        # 偏慢提醒（卡 2）：拿到时长即写入观测并重算转录门槛
        #（仍从 worker 开始处理那一刻起算）。
        tracker.set_media_duration(media_duration)
        slow_alert.duration_known(task_id, media_duration, title=video_title)

        try:
            # 开始转录
            _facade.logger.info(f"开始转录音视频: {local_file}")
            # platform 和 video_id 已在前面设置

            # 根据是否需要说话人识别选择转录器（用 PerfTracker 记录转录阶段耗时）
            cache_save_error = None
            try:
                if use_speaker_recognition:
                    with tracker.track("transcription"):
                        # 使用 FunASR 说话人识别服务器
                        _facade.logger.info("使用 FunASR 说话人识别服务器进行转录")
                        funasr_client = _facade.FunASRSpeakerClient()
                        funasr_result = funasr_client.transcribe_sync(local_file)

                        # 获取格式化的转录文本
                        transcript = funasr_result["formatted_text"]
                        transcription_data = funasr_result["transcription_result"]

                        video_title, author, description = _finalize_presentation_fields(video_title, author, description)
                        # 使用新缓存系统保存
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

                        if not cache_result:
                            cache_save_error = t(
                                "error.task_failure.funasr_transcript_cache_save_failed"
                            )
                            _facade.logger.error(cache_save_error)
                            raise RuntimeError(cache_save_error)

                        # 构造与普通转录器兼容的结果
                        transcription_result = {
                            "transcript": transcript,
                            "speaker_recognition": True,
                            "transcription_data": transcription_data,
                        }
                else:
                    # 使用普通 CapsWriter 转录器：产物统一落入本次任务目录，随最外层 finally 清理
                    task_dir = temp_manager.get_task_dir(task_id)
                    if task_dir is None:
                        _facade.logger.warning(
                            f"capswriter-task-dir-missing route=standard task_id={task_id}"
                        )
                        raise RuntimeError(
                            f"capswriter-task-dir-missing: task temp directory missing: {task_id}"
                        )
                    transcriber = _facade.Transcriber(output_dir=str(task_dir))
                    if local_media_path is not None:
                        transcriber.capswriter_client.write_admission = (
                            _local_upload_write_admission(task_id)
                        )
                    temp_output_base = (
                        f"{time.strftime('%y%m%d-%H%M%S')}-{task_id or uuid.uuid4().hex[:8]}"
                    )
                    # 没探测到时长时保持既有的两参调用形状：缺省与 None
                    # 对下游完全等价（都不传 deadline_total）。
                    extra = (
                        {} if media_duration is None
                        else {"media_duration": media_duration}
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

                            # CapsWriter timeline：接通 funasr_json_data 落盘
                            # 为 transcript_capswriter.json（缺省时 None 诚实降级）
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
                                cache_save_error = t(
                                    "error.task_failure.capswriter_transcript_cache_save_failed"
                                )
                                _facade.logger.error(cache_save_error)
                                raise RuntimeError(cache_save_error)

            except RuntimeError:
                if cache_save_error is None:
                    raise
            if cache_save_error:
                return _fail_task_and_notify(
                    cache_save_error,
                    notify_status="转录结果保存失败",
                    title=video_title, author_name=author,
                )

            if local_media_path is not None:
                temp_dir = _facade.get_temp_manager().get_task_dir(task_id)
                observed_temp_bytes = sum(
                    path.stat().st_size
                    for path in temp_dir.rglob("*")
                    if path.is_file()
                )
                budget_mib = _facade.get_config().get("storage", {}).get(
                    "upload_limits", {}
                ).get("upload_temp_budget_mib")
                budget_bytes = int(float(budget_mib) * 1024 * 1024)
                if not _facade.get_runtime().reserve_upload_temp(
                    task_id,
                    observed_temp_bytes,
                    budget_bytes,
                    str(_facade.get_temp_manager().base_dir),
                ):
                    return _fail_task_and_notify(
                        t("error.task_failure.upload_temp_budget_exceeded"),
                        title=video_title,
                        author_name=author,
                    )

            # 获取转录文本
            transcript = transcription_result.get("transcript", "")

            # 将LLM处理任务加入队列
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
                    "is_generic": is_generic_downloader or is_from_generic,
                    "wechat_webhook": wechat_webhook,
                    "notification_channel": notification_channel,
                    "notification_webhooks": notification_webhooks,
                    "perf_tracker": tracker,
                    "processing_options": processing_options,
                },
                calibrating_status_kwargs={
                    "platform": platform,
                    "media_id": video_id,
                    "title": video_title,
                    "author": author,
                    "download_url": download_url,
                },
                task_notifier=task_notifier,
                log_context="常规转录",
                observability=tracker.observation(),
            )
            if handoff_failure is not None:
                return handoff_failure
            _facade.logger.info(
                f"将LLM任务加入队列（常规转录）: {task_id}, 标题: {video_title}"
            )

            # 返回结果
            result = {
                "status": "success",
                "message": "转录成功",
                "data": {
                    "video_title": video_title,
                    "author": author,
                    "transcript": transcript,
                    "speaker_recognition": use_speaker_recognition,
                },
            }
        finally:
            pass
    return result
