"""阶段 2：分层缓存命中判定、部分层回补排队与缓存全命中通知。

自 ``process_transcription`` 内联的「``if cache_data:``」整段拆出，行为与原实现
逐字等价：分层命中判定矩阵、部分层回补的排队载荷组装、以及缓存全命中时
「先写终态并检查 CAS、赢了才发通知」的收口都在这里。

门面访问约定：``logger`` / ``cache_manager`` / ``FunASRSpeakerClient`` /
``finalize_terminal_status_and_notify`` / ``_handoff_to_llm_stage`` 都是
``transcription`` 门面上被测试 monkeypatch 的属性，本函数一律在**函数体内**
通过 ``from . import transcription as _facade`` 动态读取。
"""

from ...utils.llm_status import (
    ARTIFACT_VALIDITY_NOT_SATISFIED,
    CalibrationStatus,
    LayerValidity,
    artifact_layer_validity,
)
from ...utils.task_status import TaskStatus
from .audio_admission import _extract_speaker_labels
from .fast_track import CALIBRATION_BACKFILL_INFLIGHT_PREFIX
from .media_metadata import finalize_presentation_metadata


def _try_handle_cache_hit(
    *,
    task_id,
    url,
    display_url,
    parse_url,
    cache_data,
    processing_options,
    metadata_override,
    download_url,
    wechat_webhook,
    notification_channel,
    notification_webhooks,
    tracker,
    task_notifier,
    is_generic_downloader,
) -> dict:
    """处理分层缓存命中：全命中直接置终态 success，部分命中则补层排队。

    Args:
        task_id: 任务 ID。
        url: 平台链接（原始入参，用于交接载荷）。
        display_url: 通知使用的展示 URL。
        parse_url: 归一化后的解析 URL（展示字段定稿用）。
        cache_data: ``cache_manager.get_cache`` 返回的缓存记录。
        processing_options: 本次请求的深度开关（已 normalize）。
        metadata_override: 用户提供的元数据覆盖。
        download_url: 实际下载地址（可能为 None）。
        wechat_webhook: 企业微信 webhook（向后兼容）。
        notification_channel: 指定通知渠道。
        notification_webhooks: 任务的全部通知目标。
        tracker: 本任务的 PerfTracker。
        task_notifier: 绑定了通知渠道的任务通知器。
        is_generic_downloader: 平台是否为 generic（决定交接载荷的 is_generic）。

    Returns:
        调用方应直接 return 的响应 dict（含 "status"/"message"/"data"）。
    """
    from . import transcription as _facade

    _facade.logger.info("[缓存检测] ✅ 缓存命中，直接返回")
    _facade.logger.info("找到已存在的缓存记录，跳过下载和转录步骤")
    video_title = cache_data.get("title", "已缓存视频")
    author = cache_data.get("author", "")
    description = cache_data.get("description", "")
    has_speaker_recognition = bool(cache_data.get("use_speaker_recognition", False))
    # 缓存命中时，is_from_generic 必然是 False（第 365 行条件保证了 generic 不会被缓存）
    is_from_generic = False

    transcription_data = None
    if cache_data["transcript_type"] == "funasr":
        transcription_data = cache_data["transcript_data"]
        funasr_client = _facade.FunASRSpeakerClient()
        transcript = funasr_client.format_transcript_with_speakers(
            transcription_data
        )
        _facade.logger.info("使用 FunASR 缓存，包含说话人信息")
    else:
        transcript = cache_data["transcript_data"]
        _facade.logger.info("使用 CapsWriter 缓存文本")

    has_llm_calibrated = "llm_calibrated" in cache_data
    from ...cache.cache_manager import language_mismatched_generation_layers

    mismatched_generation_layers = {
        name
        for name, _old, _new in language_mismatched_generation_layers(
            cache_data
        )
    }

    # ---- 分层缓存命中判定（相对本次请求的 processing_options）----
    # 缓存产物只增不减：required = {transcript} ∪ (calibrate→calibrated) ∪
    # (summarize→summary)。transcript 已保证存在（否则不会进到这个分支）。
    #
    # calibrated / summary 两层「要不要重做」全部交给
    # utils.llm_status.artifact_layer_validity 这唯一判定者：它只读当前媒体/
    # 变体的可信终态（llm_status.json）与来源指纹，不看文件是否存在。因此
    # calibrate=False 轮写出的 disabled 占位文本、全降级 NONE 的兜底原文、
    # 快轨留下的 PENDING 占位（后台补校对入队失败/崩溃/队列随进程丢失）、
    # 以及状态文件缺失的半提交产物，都不会再被当成已完成而永久短路（#417）。
    # DISABLED 与状态缺失在这里都算「不满足」：本轮请求显式要求该层时按用户
    # 意图真跑一次；recalibrate 语义不同，见 llm_ops 里的调用点。
    cached_llm_status = cache_data.get("llm_status") or {}
    cached_calibration_status = cached_llm_status.get("calibration_status")
    calibrate_requested = processing_options.get("calibrate", True)

    # A live fast-track backfill owns the PENDING calibration layer. Its
    # synthetic inflight ID is independent from the already-SUCCESS original
    # task's ID, and remains registered from enqueue until the backfill future
    # completes. Check only whether that registration exists: if live, return
    # the cached result immediately with pending calibration_status (no queue
    # wait, no post-wait cache re-read, no duplicate calibration round); if
    # absent (enqueue failure/crash/restart, or arrival in the tiny window
    # before registration), treat PENDING as REDO (worst case: one extra
    # calibration, never stale or wrong).
    live_backfill_id = None
    if (
        cached_calibration_status == CalibrationStatus.PENDING
        and calibrate_requested
    ):
        registered_ids = _facade.get_inflight_registry().all_task_ids()
        for registered_id in sorted(registered_ids):
            if not registered_id.startswith(CALIBRATION_BACKFILL_INFLIGHT_PREFIX):
                continue
            original_task_id = registered_id.removeprefix(
                CALIBRATION_BACKFILL_INFLIGHT_PREFIX
            )
            original_task = _facade.cache_manager.get_task_by_id(original_task_id)
            if not original_task:
                continue
            if (
                original_task.get("platform") == cache_data.get("platform")
                and original_task.get("media_id") == cache_data.get("media_id")
                and bool(original_task.get("use_speaker_recognition", False))
                == has_speaker_recognition
            ):
                live_backfill_id = registered_id
                break

    calibration_validity = artifact_layer_validity(
        cache_data, layer="calibration", artifact_present=has_llm_calibrated,
    )
    calibrated_layer_satisfied = calibration_validity is LayerValidity.SATISFIED
    calibration_backfill_inflight = live_backfill_id is not None
    if calibration_backfill_inflight:
        _facade.logger.info(
            f"FAST_TRACK_BACKFILL_PENDING_HIT task_id={task_id} "
            f"backfill_inflight_id={live_backfill_id}"
        )
    need_calibrated = (
        calibrate_requested
        and not calibrated_layer_satisfied
        and not calibration_backfill_inflight
    )
    if need_calibrated:
        _facade.logger.info(
            f"{ARTIFACT_VALIDITY_NOT_SATISFIED} task_id={task_id} "
            f"layer=calibration validity={calibration_validity}"
        )
    cached_summary_status = cached_llm_status.get("summary_status")
    summary_validity = artifact_layer_validity(
        cache_data,
        layer="summary",
        artifact_present=bool(cache_data.get("llm_summary", "").strip()),
        generation_mismatch="summary" in mismatched_generation_layers,
    )
    summary_layer_satisfied = summary_validity is LayerValidity.SATISFIED
    need_summary = processing_options.get("summarize", True) and not summary_layer_satisfied
    if need_summary:
        _facade.logger.info(
            f"{ARTIFACT_VALIDITY_NOT_SATISFIED} task_id={task_id} "
            f"layer=summary validity={summary_validity}"
        )
    # need_chapters：状态敏感（设计 §5.1 / R3）。满足态：
    # - GENERATED 且 llm_chapters.json 存在
    # - SKIPPED_SHORT / SKIPPED_NO_TIMELINE（诚实终态，不必重跑）
    # 不满足（可重跑）：FAILED / DISABLED（仅当本轮 chapters=true）/
    # 状态缺省 / 文件与状态不一致（仅有文件无状态或仅有状态无文件）。
    from ...utils.llm_status import ChaptersStatus

    chapters_requested = processing_options.get("chapters", True)
    cached_chapters_status = cached_llm_status.get("chapters_status")
    has_llm_chapters = "llm_chapters" in cache_data
    if "chapters" in mismatched_generation_layers:
        chapters_layer_satisfied = False
    elif cached_chapters_status == ChaptersStatus.GENERATED and has_llm_chapters:
        chapters_layer_satisfied = True
    elif cached_chapters_status in (
        ChaptersStatus.SKIPPED_SHORT,
        ChaptersStatus.SKIPPED_NO_TIMELINE,
    ):
        chapters_layer_satisfied = True
    else:
        # FAILED / DISABLED / 缺省 / 文件与状态不一致 → 不满足
        chapters_layer_satisfied = False
    need_chapters = chapters_requested and not chapters_layer_satisfied
    infer_speaker_names_requested = processing_options.get(
        "infer_speaker_names", True
    )
    need_speaker_names = False
    if infer_speaker_names_requested and has_speaker_recognition:
        from ...llm.core.speaker_inferencer import SpeakerInferencer
        from .llm_ops import (
            structured_artifact_is_refreshable,
            structured_dialogs_consistent_with_mapping,
        )

        dialogs = (
            transcription_data.get("segments", [])
            if isinstance(transcription_data, dict)
            else (transcription_data or [])
        )
        speakers = _extract_speaker_labels(dialogs)
        if speakers:
            # 指纹纳入元数据与裁决规则版本（card-vta-261015-speaker-evidence）：
            # video_title/author/description 与 infer() 写侧、llm_ops
            # 读侧同源（都取自 cache_data 的同一份元数据），三者任一
            # 不一致都会让 speaker_mapping.json 判 miss 走重算。
            fingerprint = SpeakerInferencer.input_fingerprint(
                speakers,
                dialogs,
                title=video_title,
                author=author,
                description=description,
            )
            current_speaker_mapping = _facade.cache_manager.get_speaker_mapping(
                cache_data.get("platform"),
                cache_data.get("media_id"),
                expected_files_loc=cache_data.get("files_loc"),
                use_speaker_recognition=has_speaker_recognition,
                input_fingerprint=fingerprint,
                speakers=speakers,
            )
            cached_structured_for_names = cache_data.get("llm_processed")
            structured_refreshable = structured_artifact_is_refreshable(
                cached_structured_for_names
            )
            # need_speaker_names 判定条件表（映射状态 × 结构化产物可刷新性 ×
            # 校对完成状态 → 是否排队）。这个判定改了很多轮
            # （X1/G2/H2/J1/J2……），历史论证已归档进各自的
            # commit/复盘文档，这里只保留对下一个读者有用的最终结论：
            #
            # structured_refreshable 现在由
            # llm_ops.structured_artifact_is_refreshable 的 schema 层计算
            # （J2 修复，本地增量复核第 3 轮）：不再是简单的
            # isinstance(x, dict)——还要求 speaker_mapping/
            # dialogs 字段完整、dialogs 非空、且每条 dialog 都带非空
            # speaker_id。与 llm_ops._refresh_speaker_names_in_existing_
            # structured_artifact 真正尝试写入前的判定共用同一份实现，排队
            # 侧因此不会再对"存在但不可刷新"的产物（空
            # dict、缺字段、旧 schema、混合 schema、空 dialogs）误判为
            # 可刷新——那种误判此前会排队烧一次 LLM 推断，
            # helper 侧再静默跳过，结果永远不可见。
            # mapping 层校验（speaker_id 是否能在新映射里解析出姓名）依赖
            # 本轮尚未推断出的映射，只有 helper 侧真正拿到映射后
            # 才判定得了，排队侧不传 mapping，只做 schema 层判定。
            #
            # 1. 映射缺失（current_speaker_mapping is None，本轮需要真实
            #    LLM 推断新映射）：
            #    a. 结构化产物可刷新（structured_refreshable）→ 排队。新
            #       推断出的映射有落点可写（下游
            #       _refresh_speaker_names_in_existing_structured_artifact
            #       会原子刷新 dialogs 展示名），值得花这次 LLM 调用。
            #    b. 结构化产物不可刷新（缺失/空/旧格式/混合 schema）→ 不
            #       排队（J1 修复：不管校对是否确认 FULL，继续排队都只会
            #       换来一次没有任何落点的说话人推断——白烧 LLM token 且
            #       结果永远不可见，合并成同一条"无落点不排队"规则）。
            #       J2 修复进一步把"结构化产物存在"的判据从 naive 的
            #       isinstance(x, dict) 收紧为 structured_refreshable
            #       （schema 层），"存在但不可刷新"的产物现在也会落进这
            #       条不排队分支，不再需要排队后靠 helper 侧静默跳过来
            #       兜底。legacy 缺口交给用户显式 recalibrate 触发全流程
            #       处理，不在这里自动垫付。
            #
            # 2. 映射存在（fingerprint 命中，本轮不需要真实
            #    LLM 推断，零成本）：
            #    a. 结构化产物可刷新但与映射不一致（分叉）→ 排队，K5 刷新
            #       分支只改展示名、不动已校对内容，零成本安全。
            #    b. 结构化产物可刷新且一致 → 不排队，无事可做。
            #    c. 结构化产物不可刷新 + 校对层未满足（calibrated_layer_
            #       satisfied 为 False，即 DISABLED/NONE/状态缺失）→ 排队，
            #       Q3 原有保护，未变。这条腿本身零 LLM 成本（映射已知，
            #       cache_hit 来源，不受 J1 删除隐式升级影响）；
            #       queued_calibrate 现在纯由 need_calibrated 决定，
            #       calibrate_requested=True 时 need_calibrated 天然为 True
            #       （校对层未满足），照样触发一次真实完整校对自愈缺口；
            #       用户显式 calibrate=false 时按其意图保留 False，这一轮
            #       说话人补层因为仍无落点会在 helper 侧被
            #       structured_artifact_is_refreshable 挡下、不写入，但也
            #       不产生额外 LLM 成本，无需在这里单独收紧。
            #    d. 结构化产物不可刷新 + 校对层已满足（FULL 或 PARTIAL）→
            #       不排队（X1，未变）。映射本身没变，缺口只是历史展示层
            #       空洞，渲染层本有平文本回退，不值得为一个纯展示问题
            #       触发重建。
            #
            #    1b 与 2c/2d 的判定口径故意不同（前者只看
            #    structured_refreshable，后者仍用更宽松的
            #    calibrated_layer_satisfied，含 PARTIAL）：1 这条腿一旦
            #    排队必然真烧一次 LLM 推断，只有确认有落点
            #    （structured_refreshable）才划算；2 这条腿排队与否都不
            #    产生新的 LLM 推断（映射已就位，只差展示层重建），沿用 X1
            #    已验证过的更宽松判定即可，不需要收紧。
            if current_speaker_mapping is None:
                if structured_refreshable:
                    need_speaker_names = True
            elif structured_refreshable:
                if not structured_dialogs_consistent_with_mapping(
                    cached_structured_for_names,
                    current_speaker_mapping.get("mapping"),
                ):
                    need_speaker_names = True
            elif not calibrated_layer_satisfied and not calibration_backfill_inflight:
                need_speaker_names = True

    # need_calibrated=False 不代表校对层已经有任何产物——calibrate=False
    # 会无条件把它压成 False，即便 llm_calibrated 压根不存在（比如只有
    # transcript 层的旧缓存，或该媒体第一次请求、LLM 从未跑过一次）。
    # 这种情况下 calibrate_requested=False 是唯一让 need_calibrated=False
    # 的原因，has_llm_calibrated 仍是 False——不能把它和"层已满足"混为
    # 一谈，否则下面会把从未存在的 llm_calibrated 读成空字符串，发出
    # 空校对通知，任务行也不会被标记为 disabled（codex-review R5 #2）。
    # 总结层不满足时，即使本轮不要求补跑，也只展示校对内容而非残留总结。
    calibration_effectively_missing = not calibrate_requested and not has_llm_calibrated

    if (
        not need_calibrated
        and not need_summary
        and not need_chapters
        and not need_speaker_names
        and not calibration_effectively_missing
    ):
        _facade.logger.info("缓存中已有 LLM 结果，直接使用")
        calibrated_text = cache_data.get("llm_calibrated", "")
        summary_text = (
            cache_data["llm_summary"] if summary_layer_satisfied else calibrated_text
        )
        skip_summary = not summary_layer_satisfied or summary_text == calibrated_text
        completion_result = {
            "校对文本": calibrated_text,
            "内容总结": summary_text,
            "skip_summary": skip_summary,
            "stats": {
                "original_length": len(transcript),
                "calibrated_length": len(calibrated_text),
                "summary_length": len(summary_text),
                "calibration_status": cached_calibration_status,
                "summary_status": cached_summary_status,
            },
            "models_used": {},
        }

        # 缓存全命中（含 LLM 结果）：无后续 LLM 工作，直接置终态 success。
        # 把本次已读到的 llm_status.json 快照（cached_llm_status，见上方
        # 分层缓存命中判定）镜像进这条新建的 task_status 行——否则
        # create_task 建出的行 calibration_status/summary_status 默认为
        # NULL，/api/audit/history 对全命中任务会返回空状态，与缓存目录
        # 里的真实状态不一致（codex-review R2）。请求可以关闭某一层，
        # 因此全命中不代表每层都有状态。与 llm_ops 读回未触碰层一样，
        # 这里只镜像已读的值。旧缓存或半提交若没有状态，保留 None，
        # 不从校对文件推断 FULL，也不从总结文件推断 GENERATED 或
        # SKIPPED_SHORT。

        # 先写终态、检查 CAS 返回值，赢了才发送通知（本地 codex review
        # 第 7 轮 H2）：update_task_status 是 compare-and-set，终态黏性会
        # 拒绝覆盖一个已经处于 success/failed 的任务行——例如任务已被
        # 关闭清算或恢复流程判定为 failed。此前这里先发"任务完成"
        # 通知、再写 CAS 且忽略返回值——CAS 落败时用户已经收到了通知，
        # 日志却从不提示矛盾。改为先写、检查结果，只有真正赢得
        # 终态写入时才发送。
        tracker.count("cache_hit")
        status_written = _facade.finalize_terminal_status_and_notify(
            task_id,
            TaskStatus.SUCCESS,
            url=display_url,
            title=video_title,
            author=author,
            platform=cache_data.get("platform"),
            media_id=cache_data.get("media_id"),
            cache_id=cache_data.get("cache_id"),
            download_url=download_url,
            calibration_status=cached_calibration_status,
            summary_status=cached_summary_status,
            terminal_snapshot={
                "title": video_title,
                "author": author,
                "platform": cache_data.get("platform"),
                "media_id": cache_data.get("media_id"),
                "calibration_status": cached_calibration_status,
                "summary_status": cached_summary_status,
                "result": completion_result,
                "use_speaker_recognition": has_speaker_recognition,
                "processing_options": processing_options,
                "observability": tracker.observation(),
            },
            cache_manager=_facade.cache_manager,
            notify_via=task_notifier,
        )

        if not status_written:
            current_task = _facade.cache_manager.get_task_by_id(task_id)
            current_status = current_task.get("status") if current_task else "unknown"
            _facade.logger.warning(
                f"任务状态 CAS 写入 success 失败(任务已处于终态 {current_status}，"
                f"可能已被关闭清算/恢复流程判定)，跳过完成通知: {task_id}"
            )
        # 缓存完全命中（含 LLM 结果），输出性能摘要
        tracker.log_summary()

        return {
            "status": "success",
            "message": "使用已有缓存成功",
            "data": {
                "video_title": video_title,
                "author": author,
                "transcript": transcript,
                "cached": True,
                "speaker_recognition": has_speaker_recognition,
                "calibration_status": cached_calibration_status,
            },
        }

    # 缓存部分命中（transcript 已在，但请求的层里至少一层缺失），记录计数
    tracker.count("cache_hit_partial")

    # 只在"强制降级为纯文本"的 else 分支里才需要：读缓存里已落盘的说话人
    # 结构化数据（llm_processed.json，见 cache_manager.get_cache），在不
    # 重跑说话人分块校对的前提下把真实说话人数回传给协调器，供总结环节
    # 选择正确的多/单说话人 Prompt（codex-review R5 #3，详见下方 else
    # 分支注释）。没有说话人识别、或缓存里还没有结构化产物（比如说话人
    # 识别但从未真正过一次 LLM 校对）时保持 None——协调器会退回自己的
    # 自动推断，不引入新的失败模式。
    cached_speaker_count = None
    if has_speaker_recognition:
        cached_structured = cache_data.get("llm_processed") or {}
        cached_speaker_mapping = cached_structured.get("speaker_mapping")
        if cached_speaker_mapping:
            cached_speaker_count = len(cached_speaker_mapping)

    if need_calibrated or need_speaker_names:
        # 校对层缺失，需要真实（重新）校对：沿用原始转录内容
        queued_transcript = transcript
        queued_transcription_data = transcription_data if has_speaker_recognition else None
        queued_use_speaker_recognition = bool(has_speaker_recognition)
    else:
        # need_calibrated=False 到这里有两种情况：
        # 1) 校对层已满足，只缺总结：复用已有校对文本作为总结输入（而非
        #    原始转录，质量更高），并强制走纯文本路径
        #    （transcription_data=None）避免二次说话人推断浪费 LLM 调用
        #    ——_prepare_llm_content 在 transcription_data 为空时会回退
        #    到纯文本分支，与 use_speaker_recognition 是否为 True 无关。
        #    强制纯文本会让协调器的说话人数自动推断失真（纯文本必然判
        #    成单说话人），所以上面读出 cached_speaker_count 随任务一起
        #    传下去，由协调器覆盖这个误判（而不是重新推断一次说话人，
        #    那样就违背了"避免二次说话人推断"的初衷）。
        # 2) calibration_effectively_missing 命中（calibrate=False 且
        #    校对层从未存在过，need_summary 可能同时为 False——两层都
        #    从未处理过；也可能为 True——只是校对层缺失、总结层本身
        #    还需要真实生成）：cache_data.get("llm_calibrated") 取不到
        #    值，回退到原始转录——这个分支本身就是把请求交给 llm_ops
        #    的 skip_calibration 本地格式化路径去产出 disabled 占位
        #    产物，语义上仍然正确。
        queued_transcript = cache_data.get("llm_calibrated") or transcript
        queued_transcription_data = None
        queued_use_speaker_recognition = bool(has_speaker_recognition)

    # J1 修复（本地增量复核第 3 轮）：此前这里还会在
    # need_speaker_names=True 且校对未确认 FULL 时（G2 修复）把
    # queued_calibrate 强制升级为 True——即便用户本次请求显式
    # 传了 calibrate=false，也会被系统偷偷改写成一次真实付费
    # 校对，违反 ProcessingOptions 每个开关都必须相互独立
    # 、用户显式传值必须被尊重的设计合同。
    #
    # G2 当初这么做是为了避免"生肉发布"：need_speaker_names 排
    # 队后若仍以 calibrate=False 运行，SpeakerAwareProcessor 会
    # skip_calibration=True 产出未经校对的原始 dialogs，一旦被
    # _refresh_speaker_names_in_existing_structured_artifact 当作
    # 结构化产物首次落盘，会被 DialogRenderer 无条件优先渲
    # 染，用生肉冒充/覆盖已有的（哪怕只是部分）真实校
    # 对文本。但这条首次落盘路径已经被 H2（本地增量
    # 复核）整段删除——没有旧产物可刷新时，helper 现在只
    # 记日志、不做任何写入，生肉不再有机会伪装成结构化
    # 产物。原本"校对未确认 FULL + 结构化产物缺失 + 要
    # 姓名"的场景，也已经并入上面 need_speaker_names 条件表 1b
    # 分支的"无落点不排队"：结构化产物缺失时压根不会
    # 排队 need_speaker_names，queued_calibrate 也就不再
    # 需要为它兜底升级。
    #
    # 现在 queued_calibrate 纯粹反映用户意图 + 缓存层状态
    # （need_calibrated 的既有计算已经如实综合了 calibrate_requested
    # 与 calibrated_layer_satisfied），不再有任何隐式升级。
    queued_calibrate = need_calibrated
    queued_processing_options = {
        "calibrate": queued_calibrate,
        "summarize": need_summary,
        "infer_speaker_names": need_speaker_names,
        "chapters": need_chapters,
    }
    if "contradiction_scan" in processing_options:
        queued_processing_options["contradiction_scan"] = processing_options[
            "contradiction_scan"
        ]

    # Seed chapters timeline when only chapters (or chapters+summary)
    # need backfill: prefer cached dialogs / segments so coordinator
    # does not depend on re-running calibration for timeline.
    timeline_segments_seed = None
    timeline_segments_kind = None
    if need_chapters:
        processed = cache_data.get("llm_processed") or {}
        if isinstance(processed, dict) and isinstance(
            processed.get("dialogs"), list
        ) and processed["dialogs"]:
            timeline_segments_seed = processed["dialogs"]
            timeline_segments_kind = "cached_dialogs"
        else:
            file_path = cache_data.get("file_path")
            if file_path:
                try:
                    from ...transcriber.segments import load_segments

                    timeline_segments_seed = load_segments(file_path)
                    if timeline_segments_seed:
                        timeline_segments_kind = "segments"
                except Exception as segs_exc:
                    _facade.logger.warning(
                        f"load_segments for chapters handoff failed: {segs_exc}"
                    )

    video_title, author, description = finalize_presentation_metadata(
        downloader=None,
        url=parse_url,
        metadata_override=metadata_override,
        title=video_title,
        author=author,
        description=description,
    )

    handoff_payload = {
        "task_id": task_id,
        "url": url,
        "display_url": display_url,
        "platform": cache_data.get("platform"),
        "media_id": cache_data.get("media_id"), "expected_files_loc": cache_data.get("files_loc"),
        "video_title": video_title,
        "author": author,
        "description": description,
        "transcript": queued_transcript,
        "use_speaker_recognition": queued_use_speaker_recognition,
        "transcription_data": queued_transcription_data,
        "cached_speaker_count": cached_speaker_count,
        "is_generic": is_generic_downloader or is_from_generic,
        "wechat_webhook": wechat_webhook,
        "notification_channel": notification_channel,
        "notification_webhooks": notification_webhooks,
        "perf_tracker": tracker,
        "processing_options": queued_processing_options,
    }
    if timeline_segments_seed is not None:
        handoff_payload["timeline_segments"] = timeline_segments_seed
        if timeline_segments_kind:
            handoff_payload["timeline_segments_kind"] = timeline_segments_kind

    handoff_failure = _facade._handoff_to_llm_stage(
        task_id,
        handoff_payload,
        calibrating_status_kwargs={
            "platform": cache_data.get("platform"),
            "media_id": cache_data.get("media_id"),
            "title": video_title,
            "author": author,
            "download_url": download_url,
        },
        task_notifier=task_notifier,
        log_context="缓存",
        observability=tracker.observation(),
    )
    if handoff_failure is not None:
        return handoff_failure

    _facade.logger.info(
        f"将LLM任务加入队列: {task_id}, 标题: {video_title}, "
        f"说话人识别: {has_speaker_recognition}, "
        f"需补层: calibrate={need_calibrated}, summarize={need_summary}, "
        f"chapters={need_chapters}, "
        f"infer_speaker_names={need_speaker_names}"
    )

    response_data = {
        "video_title": video_title,
        "author": author,
        "transcript": transcript,
        "cached": True,
        "speaker_recognition": has_speaker_recognition,
    }
    if calibration_backfill_inflight:
        response_data["calibration_status"] = cached_calibration_status
    return {
        "status": "success",
        "message": "使用已有缓存成功",
        "data": response_data,
    }
