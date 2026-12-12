"""阶段 2：分层缓存命中判定、部分层回补排队与缓存全命中通知。

自 ``process_transcription`` 内联的「``if cache_data:``」整段拆出，行为与原实现
逐字等价：分层命中判定矩阵、部分层回补的排队载荷组装、以及缓存全命中时
「先写终态并检查 CAS、赢了才发通知」的收口都在这里。

门面访问约定：``logger`` / ``cache_manager`` / ``FunASRSpeakerClient`` /
``finalize_terminal_status_and_notify`` / ``_handoff_to_llm_stage`` 都是
``transcription`` 门面上被测试 monkeypatch 的属性，本函数一律在**函数体内**
通过 ``from . import transcription as _facade`` 动态读取。
"""

from ...llm.coordinator import _artifact_input_fingerprint
from ...utils.llm_status import CalibrationStatus, SummaryStatus
from ...utils.task_status import TaskStatus
from .audio_admission import _extract_speaker_labels
from .media_metadata import finalize_presentation_metadata


def _stored_calibration_fingerprint(cache_data) -> str | None:
    """已发布校对层的 source_fingerprint；没有则旧缓存仍按状态判定。"""
    status = cache_data.get("llm_status") if isinstance(cache_data, dict) else None
    provenance = status.get("artifact_provenance") if isinstance(status, dict) else None
    if (
        not isinstance(provenance, dict)
        or provenance.get("schema_version") != "artifact-provenance-v1"
        or not isinstance(provenance.get("layers"), dict)
    ):
        return None
    record = provenance["layers"].get("calibration")
    if not isinstance(record, dict):
        return None
    fingerprint = record.get("source_fingerprint")
    if isinstance(fingerprint, str) and len(fingerprint) == 64:
        return fingerprint
    return None


def _calibration_content_from_cache(cache_data):
    """与校对入口相同的内容：说话人走 segments，plain 走文本或结构化段落。"""
    transcript_data = cache_data.get("transcript_data")
    if cache_data.get("use_speaker_recognition"):
        if isinstance(transcript_data, dict) and isinstance(transcript_data.get("segments"), list):
            return transcript_data.get("segments")
        if isinstance(transcript_data, list):
            return transcript_data
    from .llm_presentation import _structured_calibration_for_plain_enabled

    if (
        not cache_data.get("use_speaker_recognition")
        and cache_data.get("transcript_type") != "funasr"
        and _structured_calibration_for_plain_enabled()
    ):
        segments = cache_data.get("segments")
        if isinstance(segments, list) and segments:
            return segments
    if isinstance(transcript_data, str):
        return transcript_data
    return ""


def calibration_input_fingerprints(cache_data, processing_options) -> list[str]:
    """当前这份输入在「校对输入指纹」口径下的全部候选值。

    这份 envelope 必须和协调器写进 ``artifact_provenance.layers.calibration.
    source_fingerprint`` 的那一份逐字段一致（``llm/coordinator.py`` 的
    ``calibration_envelope``）：同一份输入在落盘侧和读取侧必须算出同一个
    hash，否则指纹永远对不上，「是不是同一份输入」就无从判断。
    ``tests/integration/test_calibration_publish_monotonic.py`` 的指纹漂移
    用例用真流水线写出的指纹锁住这条一致性。

    候选多于一个只是因为请求没写 ``contradiction_scan`` 时要接受静默补校对
    记下的 ``False``（见 ``published_calibration_matches_current_input``）。
    """
    from . import llm_ops as llm_facade

    content = _calibration_content_from_cache(cache_data)
    if isinstance(content, dict) and "segments" in content:
        content = content.get("segments") or []
    selected_models = llm_facade.llm_coordinator.config.get_models()
    infer_speaker_names = processing_options.get("infer_speaker_names", True)
    requested_scan = processing_options.get("contradiction_scan", None)
    scan_values = [requested_scan]
    if requested_scan is None:
        scan_values.append(False)
    envelope = {
        "schema_version": "artifact-input-v1",
        "layer": "calibration",
        "content": content,
        "title": cache_data.get("title") or "",
        "author": cache_data.get("author") or "",
        "description": cache_data.get("description") or "",
        "platform": cache_data.get("platform") or "",
        "media_id": cache_data.get("media_id") or "",
    }
    return [
        _artifact_input_fingerprint(
            {
                **envelope,
                "options": {
                    "skip_calibration": False,
                    "infer_speaker_names": infer_speaker_names,
                    "contradiction_scan": contradiction_scan,
                    "selected_models": selected_models,
                },
            }
        )
        for contradiction_scan in scan_values
    ]


def published_calibration_matches_current_input(cache_data, processing_options) -> bool:
    """命中判定：已发布的校对稿能否证明就是当前这份输入。

    只能往保守的方向答错：没有来源指纹的旧稿（指纹机制上线前落盘的）、
    缓存记录缺失、指纹核实不了，一律判「不是同一份输入」，让调用方真正跑
    一次校对，而不是把一份来历不明的稿子当成已校对结果复用。多跑一次校对
    是一次性代价；复用来历不明的产物是错误产物。

    发布保护（``llm_persistence._save_llm_results``）**不**复用本函数：它的
    保守方向正好相反（证明不了不同就不许覆盖），见
    ``calibration_round_matches_published``。
    """
    if not isinstance(cache_data, dict):
        return False
    stored = _stored_calibration_fingerprint(cache_data)
    if stored is None:
        return False
    return stored in calibration_input_fingerprints(cache_data, processing_options)


def calibration_round_matches_published(cache_data, *, round_fingerprint) -> bool:
    """发布保护：本轮校对稿是否可能来自与已发布稿相同的输入。

    判据是「无法证明不同就不许覆盖」（issues #417 / #418）：
    - 本轮没有来源指纹（旧调用方/未接指纹的链路）：证明不了不同，按同一
      输入处理，保护已发布结果不被更差的本轮覆盖；
    - 已发布稿没有来源指纹（指纹机制上线前的旧稿）：同理按同一输入处理；
    - 两者都有：只有逐字节相等才算同一输入。

    与命中判定的 ``published_calibration_matches_current_input`` 是两个方向
    相反的保守判断题，各自一个消费者，故意不合并成一个带开关的函数。
    """
    if not isinstance(cache_data, dict):
        return True
    if not round_fingerprint:
        return True
    stored = _stored_calibration_fingerprint(cache_data)
    if stored is None:
        return True
    return stored == round_fingerprint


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
    # calibrated 层的"已满足"判定不能只看文件是否存在——如果上一轮请求
    # calibrate=False，llm_calibrated.txt 仍会被写入（内容是本地格式化的
    # 原文，calibration_status=disabled），此时若本轮请求 calibrate=True，
    # 必须视为"缺失"以触发真实校对，而不是把 disabled 占位文本误当成
    # 已完成的校对结果直接返回。总结层同样不能只看文件：即使状态
    # 已被撤销或变为 failed，之前写入的 llm_summary.txt 仍可能残留。
    #
    # NONE 与 disabled 同理需要排除（codex-review R4 #2）：全降级 NONE 现在
    # 也会落盘一份兜底格式化文本（见 llm_ops._save_llm_results 的
    # calibrated_saved），但那是"尝试但完全失败"的产物，不是真正完成的
    # 校对结果——必须允许后续请求（或 /api/recalibrate）把它当作"缺失"
    # 触发真实重试，而不是被当成已满足的层直接短路返回，否则一次失败会
    # 永久锁死在失败状态。
    cached_llm_status = cache_data.get("llm_status") or {}
    cached_calibration_status = cached_llm_status.get("calibration_status")
    # llm_status.json 是 _save_llm_results 整个多文件落盘序列里最后
    # 才写入的那一个（校对文本 -> 总结 -> 结构化数据 -> 状态文件），
    # 天然就是这次 LLM 处理“已完整提交”的标记。中途失败（例如状态
    # 文件写入本身失败，或更早的某个产物写入失败直接中止了整段
    # 保存）都会让本轮的 llm_calibrated.txt 停留在磁盘上，却永远等
    # 不到这份状态文件——has_llm_calibrated=True 但
    # cached_calibration_status 仍是 None。此前的判定只看文件是否
    # 存在，会把这种半提交产物（甚至可能是全降级 NONE 的兜底格式化
    # 原文）误判为“层已满足”，永久跳过重试（本地 codex review 第 16
    # 轮 Q2）。
    #
    # 兼容性说明：llm_status.json（诚实状态模型）晚于
    # llm_calibrated.txt 落地——在它上线之前保存成功的旧缓存也会
    # 呈现“calibrated 存在、status 缺失”这同一种文件形状，与半提交
    # 在磁盘上完全无法区分（没有时间戳/版本标记可用；但上线前的旧
    # 代码从不会在校对全降级为 NONE 时落盘任何文件，所以旧数据只
    # 可能是真实的 full/partial 结果，不会是伪装成成功的失败产物）。
    # 这里没有引入按 llm_processed.json 等尾部产物反推“是不是旧
    # 数据”的第二套判定——那套推断本身也不可靠（比如从未启用过说话
    # 人识别的普通任务压根不会有 llm_processed.json 可供参照），
    # 刻意选择统一保守处理：状态文件缺失一律视为未确认完成，触发
    # 一次真实重新校对。旧缓存因此最多被重新校对一次，且这一次会
    # 自然补写 llm_status.json，之后同一媒体的请求即可正常命中——
    # 是一次性代价，不是数据损坏。
    # 只有已完成的 FULL/PARTIAL 才算命中。CalibrationStatus.PENDING 是快轨占位，
    # 后台补校对丢失或失败后必须允许下一次显式校对真正执行。
    # 指纹对不上当前输入（含换代后拷贝的旧稿）时同样不算已校对；没有来源指纹
    # 的旧稿也算不上——证明不了它对应这份输入，就重新校对一次。
    calibrated_layer_satisfied = (
        has_llm_calibrated
        and cached_calibration_status in (
            CalibrationStatus.FULL,
            CalibrationStatus.PARTIAL,
        )
        and published_calibration_matches_current_input(cache_data, processing_options)
    )
    calibrate_requested = processing_options.get("calibrate", True)
    need_calibrated = calibrate_requested and not calibrated_layer_satisfied
    cached_summary_status = cached_llm_status.get("summary_status")
    summary_layer_satisfied = (
        cached_summary_status in (SummaryStatus.GENERATED, SummaryStatus.SKIPPED_SHORT)
        and "llm_summary" in cache_data
        and "summary" not in mismatched_generation_layers
    )
    need_summary = processing_options.get("summarize", True) and not summary_layer_satisfied
    if need_summary:
        _facade.logger.info(
            "CACHE-LAYER-UNSATISFIED "
            f"task_id={task_id} layer=summary status={cached_summary_status}"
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
            elif not calibrated_layer_satisfied:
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

    return {
        "status": "success",
        "message": "使用已有缓存成功",
        "data": {
            "video_title": video_title,
            "author": author,
            "transcript": transcript,
            "cached": True,
            "speaker_recognition": has_speaker_recognition,
        },
    }
