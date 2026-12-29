"""LLM 内容准备、标题生成与通知文案渲染（从 llm_ops.py 拆分）。

包含：
- `_provenance_layers` / `log_language_mismatch_regenerate`：产物 provenance 与语言错配日志
- `_requires_llm_title` / `_generate_title_if_needed`：标题生成
- plain 结构化校对的开关与 segments 解析（`_structured_calibration_for_plain_enabled` /
  `_plain_structured_calibrate_requested` / `_resolve_plain_structured_segments`）
- `_prepare_llm_content` / `_build_result_dict`：协调器入参与结果适配
- `_restore_cached_summary_for_notification`：通知用的缓存总结回填
- `_render_completion_body` / `_build_calibration_warning`：完成通知正文渲染

被测试 monkeypatch 的门面属性（logger / config / llm_coordinator /
cache_manager / normalize_processing_options）一律在函数体内经 `_facade.<attr>`
动态读取，不在本模块顶层早绑定。
"""

from typing import Any, Optional

from ...llm.core.usage_context import set_context
from ...utils.llm_status import (
    CalibrationStatus,
    NotesStatus,
    SummaryStatus,
    derive_calibration_status_from_stats,
)
from ...utils.notifications import format_llm_config_markdown


def _provenance_layers(llm_status: Any) -> dict:
    if not isinstance(llm_status, dict):
        return {}
    provenance = llm_status.get("artifact_provenance")
    if (
        isinstance(provenance, dict)
        and provenance.get("schema_version") == "artifact-provenance-v1"
        and isinstance(provenance.get("layers"), dict)
    ):
        return provenance["layers"]
    return {}


def log_language_mismatch_regenerate(layer: str, old_language: str, new_language: str) -> None:
    """Emit the locked LANGUAGE-MISMATCH-REGENERATE warning."""
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger

    logger.warning(
        f"LANGUAGE-MISMATCH-REGENERATE layer={layer} old={old_language} new={new_language}"
    )


def _requires_llm_title(
    processing_options: dict, *, use_speaker_recognition: bool
) -> bool:
    """Return whether any feature that can actually run for this task needs LLM.

    Chapters alone does NOT trigger title generation (design §5.2 / R7): a
    chapters-only request must not pay an extra title LLM call.
    """
    return bool(
        processing_options.get("calibrate")
        or processing_options.get("summarize")
        or (
            processing_options.get("infer_speaker_names")
            and use_speaker_recognition
        )
    )


def _generate_title_if_needed(llm_task: dict, video_title: str, transcript: str) -> str:
    """通用下载器场景下使用 LLM 生成标题

    Args:
        llm_task: LLM 任务字典
        video_title: 当前标题
        transcript: 转录文本

    Returns:
        str: 标题（可能是生成的或原始的）
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    config = _facade.config
    llm_coordinator = _facade.llm_coordinator

    if video_title != "":
        return video_title

    is_generic = llm_task.get("is_generic", False)
    if not is_generic:
        return video_title

    logger.info("通用下载器文件没有标题，使用LLM生成")
    title_prompt = (
        "请根据以下音视频转录文本，生成一个简洁的标题（不超过20个字）。\n"
        "只返回标题文本，不要有任何其他说明或标点符号。\n"
        "如果无法从内容中提取有意义的标题，请返回'自定义文件总结'。\n\n"
        "转录文本：\n" + transcript[:1000]
    )

    try:
        config_llm = config.get("llm", {})
        # 复用应用级单例 LLMCoordinator 已配置好的 LLMClient（api_key/base_url/
        # 重试策略均已就绪），而不是直接调用底层 call_llm_api()——避免重复拼装
        # 配置参数，同时天然获得 LLMClient.call() 内置的 token 用量审计记录。
        # set_context(stage="title") 只细化 stage，task_id 沿用 _handle_llm_task
        # 入口处 bind_task_id() 绑定的当前任务 ID。
        with set_context(stage="title"):
            response = llm_coordinator.llm_client.call(
                model=config_llm.get("summary_model"),
                system_prompt="You are a helpful assistant.",
                user_prompt=title_prompt,
                task_type="title",
            )
        generated_title = response.text

        generated_title = (
            generated_title.strip()
            .strip('"')
            .strip("'")
            .strip("。")
            .strip("，")
        )

        if generated_title and len(generated_title) <= 30:
            logger.info(f"LLM生成的标题: {generated_title}")
            return generated_title
        else:
            logger.warning("LLM生成的标题不合规，使用默认标题")
            return "自定义文件总结"
    except Exception as exc:
        # 标题生成失败是合理的降级路径（退默认标题），但仍需 warning 级别留痕，
        # 避免真实故障（如模型配置错误、鉴权失败）被彻底静默、无从排查。
        logger.warning(f"LLM生成标题失败，使用默认标题兜底: {exc}")
        return "自定义文件总结"


def _structured_calibration_for_plain_enabled() -> bool:
    """读取 llm.structured_calibration_for_plain 开关（默认 True，T9 验收后翻正）。

    配置缺键按 True（与 LLMConfig 默认值一致）；读取异常按 False 兜底——
    失败必须倒向旧 plain 路径行为。
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    config = _facade.config

    try:
        llm_cfg = config.get("llm", {}) or {}
        return bool(llm_cfg.get("structured_calibration_for_plain", True))
    except Exception as exc:
        logger.warning(
            f"Failed to read llm.structured_calibration_for_plain: {exc}"
        )
        return False


def _plain_structured_calibrate_requested(llm_task: dict) -> bool:
    """本轮是否为「plain 源 + 开关开 + 请求校对」的结构化校对（T8 S4）。

    仅 calibrate_requested=True（含 recalibrate/calibrate_only——两者都会在
    processing_options 里显式携带 calibrate=True）才允许走结构化路由；
    calibrate=false 的补层任务必须维持纯文本输入——否则本轮未校准的段落
    会覆盖章节输入，并与缓存里已校准段落的指纹永久 mismatch（永久 nolink）。
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    normalize_processing_options = _facade.normalize_processing_options

    if not _structured_calibration_for_plain_enabled():
        return False
    processing_options = normalize_processing_options(
        llm_task.get("processing_options")
    )
    return bool(processing_options.get("calibrate", True))


def _resolve_plain_structured_segments(llm_task: dict) -> Optional[list]:
    """为 plain 源（无说话人识别）任务解析可用于结构化校对的 segments。

    来源梯度：
      1. llm_task["transcription_data"]（dict 取 "segments" / 本身为 list）——
         当前各入队点对 plain 任务都置 None，保留此分支与说话人路径形态对齐；
      2. 缓存时间线侧车：cache_manager.get_cache() 返回的 "segments"
         （transcript_capswriter.json 经 load_segments 规范化后的产物）。

    命中 funasr 缓存行（同一媒体另有说话人缓存，get_cache 对
    use_speaker_recognition=False 不过滤行类型且 funasr 行优先）时返回
    None：那里的 segments 带 speaker，不属于 plain 源。无 segments 的老
    plain 缓存同样返回 None——调用方继续走纯文本降级（规格硬要求：老缓存
    行为不变）。任何读取失败都按 None 兜底。
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager

    transcription_data = llm_task.get("transcription_data")
    if isinstance(transcription_data, dict):
        segments = transcription_data.get("segments")
        if isinstance(segments, list) and segments:
            return segments
        return None
    if isinstance(transcription_data, list):
        return transcription_data or None

    platform = llm_task.get("platform")
    media_id = llm_task.get("media_id")
    if not (platform and media_id):
        return None
    try:
        cache_snapshot = cache_manager.get_cache_strict(
            platform,
            media_id,
            use_speaker_recognition=False,
            exact_variant=True,
            include_optional_card=False,
        )
    except Exception as exc:
        logger.warning(
            f"CACHE-READ-DEGRADED-PLAIN-SEGMENTS {platform}/{media_id}: "
            f"{type(exc).__name__}: {exc}"
        )
        return None
    if not cache_snapshot:
        return None
    if cache_snapshot.get("transcript_type") == "funasr":
        return None
    segments = cache_snapshot.get("segments")
    if isinstance(segments, list) and segments:
        return segments
    return None


def _prepare_llm_content(llm_task: dict, transcript: str, use_speaker_recognition: bool):
    """准备 LLM 协调器的输入内容

    Args:
        llm_task: LLM 任务字典
        transcript: 转录文本
        use_speaker_recognition: 是否使用说话人识别

    Returns:
        内容参数（字符串或列表）
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger

    if use_speaker_recognition and llm_task.get("transcription_data"):
        transcription_data = llm_task.get("transcription_data")
        if isinstance(transcription_data, dict):
            return transcription_data.get("segments", [])
        elif isinstance(transcription_data, list):
            return transcription_data
        else:
            logger.warning(
                f"Unexpected transcription_data type: {type(transcription_data)}, "
                f"falling back to formatted text"
            )
            return transcript
    # T8 S4：plain 源结构化校对（开关门控，仅 calibrate 请求轮）。协调器对
    # list 输入的 isinstance 路由自然走 SpeakerAwareProcessor，has_speaker
    # 自动判定为 False。
    if not use_speaker_recognition and _plain_structured_calibrate_requested(llm_task):
        segments = _resolve_plain_structured_segments(llm_task)
        if segments:
            return segments
    return transcript


def _build_result_dict(coordinator_result: dict) -> dict:
    """将协调器结果适配为统一格式

    Args:
        coordinator_result: LLM 协调器返回的结果

    Returns:
        dict: 统一格式的结果字典
    """
    calibrated_text = coordinator_result.get("calibrated_text", "")
    summary_text = coordinator_result.get("summary_text")
    should_skip_summary = summary_text is None
    stats = coordinator_result.get("stats", {})

    # calibrate_success 改为派生值（不再硬编码 True）：只有当校对"诚实状态"为
    # NONE（全部内容都降级为原文，LLM 校对完全失败）时才视为失败。
    # calibration_status 缺失（旧/未接入的调用方）时保守视为成功，保持历史行为。
    calibration_status = stats.get("calibration_status")
    calibrate_success = calibration_status != CalibrationStatus.NONE

    result_dict = {
        "校对文本": calibrated_text,
        "内容总结": summary_text,
        "skip_summary": should_skip_summary,
        "stats": stats,
        "models_used": coordinator_result.get("models_used", {}),
        "calibrate_success": calibrate_success,
        "summary_success": summary_text is not None,
        # summary_status 为 None 表示协调器本轮未尝试生成总结（calibrate_only 且
        # 未触发 backfill），_save_llm_results 会据此保留上一轮已落盘的状态，不误覆盖。
        "summary_status": stats.get("summary_status"),
        # chapters_status 为 None 表示本轮未尝试章节（skip_chapters）；仅 GENERATED
        # 时 chapters 列表非空。
        "chapters_status": stats.get("chapters_status"),
        "chapters": stats.get("chapters") or [],
        "chapters_fingerprint": stats.get("chapters_fingerprint"),
        "chapters_segment_count": stats.get("chapters_segment_count"),
        "chapters_source_kind": stats.get("chapters_source_kind"),
    }

    if "structured_data" in coordinator_result:
        result_dict["structured_data"] = coordinator_result["structured_data"]
    if coordinator_result.get("speaker_mapping_write") is not None:
        result_dict["speaker_mapping_write"] = coordinator_result["speaker_mapping_write"]
    if "artifact_sources" in coordinator_result:
        result_dict["artifact_sources"] = coordinator_result["artifact_sources"]
    if "share_card" in coordinator_result:
        result_dict["share_card"] = coordinator_result["share_card"]
        result_dict["share_card_error"] = coordinator_result.get("share_card_error")

    return result_dict


def _restore_cached_summary_for_notification(result_dict: dict, merged_snapshot: Optional[dict]) -> None:
    """分层缓存"只补校对"场景下，用缓存里已有的总结文本回填通知用的结果字典。

    背景（codex-review R8 #1）：coordinator 本轮若因
    processing_options.summarize=False 而跳过总结（例如缓存已有
    llm_summary.txt，本轮只补校对层），_build_result_dict() 产出的
    result_dict["内容总结"] 仍是 None、skip_summary=True——这只反映"本轮
    是否重新生成"，不反映"总结是否存在"。_save_llm_results 内部对
    llm_status.json 的合并语义是对的（保留旧值），但随后完成正文渲染
    直接消费这份内存态的 result_dict，会把缓存里真实存在的总结误报成
    "总结未生成"。

    只在"本轮确实没有产出总结文本 + 缓存里确实有真实落盘的总结"两个条件都
    满足时才回填：调用方（_handle_llm_task）已经把本次调用限定在
    summary_status 合并前为 None（本轮未触碰该层）的分支里，因此这里不会
    把"本轮真实尝试但失败"（FAILED，缓存不会有 llm_summary.txt）误伪装成
    成功。

    修复（codex-review R9 P2）：仅"llm_summary.txt 存在"不足以证明它是一份
    真正的总结——诚实状态模型里 summary_status=SKIPPED_SHORT 时，
    llm_summary.txt 存的是"文本过短，保存校对文本作为总结"的兜底内容（完整
    校对文本，不是真总结，见 _save_llm_results 的 SKIPPED_SHORT 分支）。
    若不区分，只补校对的请求会把这份兜底内容当"内容总结"回填进通知，既误导
    用户，又绕开了校对文本通知路径自身的 5000 字截断（"总结"分支不做长度
    截断）。因此这里额外核实合并后（llm_status.json）的 summary_status
    必须是 GENERATED 才回填；SKIPPED_SHORT/FAILED/DISABLED/PENDING 均维持
    "未生成"语义不变，交由完成正文渲染按各自既有文案处理。

    Args:
        result_dict: _build_result_dict() 的输出，原地修改（补回总结文本、
            skip_summary 与 stats.summary_length）
        merged_snapshot: cache_manager.get_cache(...) 返回的合并后缓存快照，
            可能为 None（缓存未命中）
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger

    if result_dict.get("内容总结") is not None:
        return
    if not merged_snapshot or "llm_summary" not in merged_snapshot:
        return

    merged_llm_status = merged_snapshot.get("llm_status") or {}
    if merged_llm_status.get("summary_status") != SummaryStatus.GENERATED:
        return

    cached_summary_text = merged_snapshot.get("llm_summary") or ""
    if not cached_summary_text:
        return

    result_dict["内容总结"] = cached_summary_text
    result_dict["skip_summary"] = False
    result_dict.setdefault("stats", {})["summary_length"] = len(cached_summary_text)
    logger.info("本轮未生成总结，已从缓存回填真实总结文本用于通知")


def _render_completion_body(
    result_dict: dict,
    view_url: str,
    use_speaker_recognition: bool = False,
    calibrate_only: bool = False,
) -> str:
    """Render the persisted completion result for the terminal notification."""
    if not result_dict:
        # 空结果按缺失处理（N2）：渲染不出统计与总结，正文给可见降级提示，
        # 让用户知道去网页看，而不是发出一条没有解释的空壳消息。
        degraded = "⚠️ 总结未能载入，请在网页查看"
        if view_url:
            degraded += f"\n\n🔗 查看：{view_url}"
        return degraded

    if calibrate_only:
        return f"🌐 网页查看：{view_url}"

    calibrated_text = result_dict.get("校对文本", "")
    summary_text = result_dict.get("内容总结")
    notes_text = result_dict.get("详细笔记")
    skip_summary = result_dict.get("skip_summary", False)
    stats = result_dict.get("stats", {})
    models_used = result_dict.get("models_used", {})

    original_length = stats.get("original_length", 0)
    calibrated_length = stats.get("calibrated_length", 0)
    summary_length = stats.get("summary_length", 0)

    calibration_warning = _build_calibration_warning(stats)

    speaker_info = "（含说话人识别）" if use_speaker_recognition else ""
    model_config_text = format_llm_config_markdown(models_used)

    # 通知里的总结状态文案：failed 时明确写"生成失败"，disabled 时明确写
    # "未启用"（用户主动关闭，不是失败）——避免和"文本过短未生成"这种正常路径
    # 混为一谈（诚实状态模型的一部分）。缺失/其他 summary_status 时（legacy
    # 调用方或分层缓存"本轮未触碰、保留旧值"的 None）保持历史文案"未生成"不变。
    summary_status = stats.get("summary_status")
    if summary_status == SummaryStatus.FAILED:
        summary_status_label = "生成失败"
    elif summary_status == SummaryStatus.DISABLED:
        summary_status_label = "未启用"
    else:
        summary_status_label = "未生成"

    # 校对文本超过此阈值时，不发送全文到通知渠道（避免刷屏）
    NOTIFICATION_TEXT_THRESHOLD = 5000

    notes_generated = (
        stats.get("notes_status") == NotesStatus.GENERATED
        and isinstance(notes_text, str)
        and bool(notes_text.strip())
    )
    if notes_generated:
        notes_length = stats.get("notes_length", len(notes_text))
        notes_chapter_count = stats.get("notes_chapter_count", 0)
        full_message = f"""## 详细笔记已生成
🌐 网页查看：{view_url}
📄 直接获取：{view_url}?raw=notes

## 笔记统计
共 {notes_chapter_count:,} 章 | {notes_length:,} 字

{model_config_text}"""
    elif skip_summary:
        if len(calibrated_text) <= NOTIFICATION_TEXT_THRESHOLD:
            full_message = f"""## 总结和校对
🌐 网页查看：{view_url}
📄 直接获取：{view_url}?raw=calibrated

## 转录统计
原始 {original_length:,} 字 | 校对 {calibrated_length:,} 字 | 总结 {summary_status_label}{calibration_warning}

{model_config_text}

## 校对文本{speaker_info}
{calibrated_text}"""
        else:
            full_message = f"""## 总结和校对
🌐 网页查看：{view_url}
📄 直接获取：{view_url}?raw=calibrated

## 转录统计
原始 {original_length:,} 字 | 校对 {calibrated_length:,} 字 | 总结 {summary_status_label}{calibration_warning}

{model_config_text}

⚠️ 校对文本过长（{calibrated_length:,} 字），请点击上方链接在网页中查看完整内容。"""
    else:
        full_message = f"""## 总结和校对
🌐 网页查看：{view_url}
📄 直接获取：{view_url}?raw=calibrated

## 转录统计
原始 {original_length:,} 字 | 校对 {calibrated_length:,} 字 | 总结 {summary_length:,} 字{calibration_warning}

{model_config_text}

## 总结{speaker_info}
{summary_text}"""

    return full_message


def _build_calibration_warning(stats: dict) -> str:
    """构建校准质量警告文本（触发条件基于统一派生的 calibration_status）。

    口径与 utils.llm_status.derive_calibration_status 同源：DISABLED → 未启用
    提示；NONE（没有任何单元获得有效 LLM 修正/输出）→ 完全失败；PARTIAL
    （存在降级/失败/低覆盖/低质量）→ 部分异常；FULL → 无警告。本函数不再
    自行用计数推导状态：状态优先读 stats["calibration_status"]（coordinator
    已归一化），缺失时用 derive_calibration_status_from_stats 从
    calibration_stats 计数现派生。PARTIAL 详情文案仍按 cal_stats 字段名
    分辨路径（chunk/segment 口径），仅用于展示计数。

    Args:
        stats: 统计信息字典（coordinator.process() 返回的 stats，
            stats["calibration_stats"] 为 None 或缺失时视为无统计可用）

    Returns:
        str: 警告文本（空字符串表示无警告）
    """
    status = stats.get("calibration_status")
    if status == CalibrationStatus.DISABLED:
        return (
            "\n⚠️ **AI 校对未启用**：当前显示为未经校对的原始语音识别文本"
            "（可能含错别字、断句错误）。"
        )

    cal_stats = stats.get("calibration_stats")
    if not cal_stats:
        return ""

    if status is None:
        status = derive_calibration_status_from_stats(cal_stats)
    if status == CalibrationStatus.NONE:
        return (
            "\n⚠️ **校准完全失败**：LLM API 超时，"
            "当前显示为未校准的原始语音识别文本，质量较低。"
            "建议稍后重新提交。"
        )
    if status == CalibrationStatus.PARTIAL:
        if "total_chunks" in cal_stats:
            # 结构化路径（说话人识别）：chunk 口径
            success = cal_stats.get("success_count", 0)
            total = cal_stats.get("total_chunks", 0)
            detail = f"{success}/{total} 段校准成功"
            partial = cal_stats.get("partial_count", 0)
            if partial:
                detail += f"，{partial} 段覆盖率不足"
            detail += (
                f"，{cal_stats.get('fallback_count', 0)} 段降级，"
                f"{cal_stats.get('failed_count', 0)} 段失败"
            )
        else:
            # 纯文本路径：segment 口径
            total = cal_stats.get("total_segments", 0)
            calibrated = cal_stats.get("calibrated_segments", 0)
            fallback = cal_stats.get("fallback_segments", 0)
            low_quality = cal_stats.get("low_quality_segments", 0)
            detail = f"{calibrated}/{total} 段校准成功，{fallback} 段降级为原文"
            if low_quality:
                detail += f"，其中 {low_quality} 段质量存疑"
        return f"\n⚠️ **校准部分异常**：{detail}。部分内容为未校准文本。"
    return ""
