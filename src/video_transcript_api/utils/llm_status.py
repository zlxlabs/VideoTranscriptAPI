"""校对 / 总结 "诚实状态模型" 常量.

背景:
    校对有两条路径(纯文本 PlainTextProcessor / 说话人结构化 SpeakerAwareProcessor),
    过去只有结构化路径产出质量统计,纯文本路径的降级完全不可见;
    总结失败与"文本过短跳过"共用同一个 None 返回值,导致失败被误判为正常跳过,
    进而在 cache_manager 里被当成"文件缺失=处理中"，在前端永久显示"总结处理中...".

    本模块集中定义这两类状态的取值,作为 processor -> coordinator -> llm_ops
    -> cache_manager -> 前端 这条链路上的统一契约,避免裸字符串散落各处。
    风格与 utils/task_status.py 的 TaskStatus 保持一致(StrEnum,可直接当字符串用)。

放置位置:
    与 task_status.py 同级(utils 包),而不是 llm 包内 —— 这样 cache 包(cache_manager.py)
    和 llm 包都能引用而不产生 llm <-> cache 的循环依赖(cache_manager.py 已经在用
    utils/task_status.py 的先例)。
"""

import hashlib
import json
import re
from enum import StrEnum


class CalibrationStatus(StrEnum):
    """校对状态: 描述一次校对任务里,内容多大程度上真正经过 LLM 校对成功。

    两条校对路径(纯文本按分段 segment、结构化按分块 chunk)统计口径不同,
    但完成度都收敛到 FULL/PARTIAL/NONE,方便下游(通知、落盘、前端警告条)统一消费。
    PENDING 与 SummaryStatus.PENDING / ChaptersStatus.PENDING 对称,表示校对阶段
    尚未执行完成,不由 derive_calibration_status 派生。
    """

    FULL = "full"        # 全部内容成功由 LLM 校对，没有任何原文兜底
    PARTIAL = "partial"  # 部分内容降级为原文或低质量输出，部分正常
    NONE = "none"         # 全部内容降级为原文（LLM 校对完全失败）
    PENDING = "pending"   # 校对阶段尚未执行完成（任务仍在处理中）
    DISABLED = "disabled"  # 用户通过 processing_options.calibrate=False 主动关闭校对
                            # （区别于 NONE：NONE 是"尝试了但失败"，DISABLED 是"根本没尝试"）


def derive_calibration_status(
    *,
    total_units: int,
    llm_output_units: int,
    degraded_units: int,
    partial_units: int,
) -> CalibrationStatus:
    """校对完成度的唯一派生口径（全仓四处调用点共用，禁再各自重写公式）。

    单元指校对粒度：结构化路径为 chunk，纯文本路径为 segment。

    Args:
        total_units: 校对单元总数。
        llm_output_units: 实际采用了有效 LLM 修正/输出的单元数。
        degraded_units: 整体降级为原文(fallback)或失败的单元数。
        partial_units: 采用了 LLM 输出但覆盖率不足/质量存疑的单元数
            （结构化 chunk 口径的 partial / 纯文本 segment 口径的 low_quality）。

    Returns:
        CalibrationStatus: 按锁定口径返回 FULL/PARTIAL/NONE（DISABLED 与 PENDING 只能由
        调用方直接赋值，与本函数无关）。
    """
    if total_units <= 0:
        # 没有任何校对单元，谈不上完成度。
        return CalibrationStatus.NONE
    if llm_output_units <= 0:
        # 没有任何单元获得有效 LLM 修正/输出：全部 fallback/failed，
        # 或结构化 corrections 全空(applied==0，chunk 状态是 partial 但一个修正都没应用)。
        return CalibrationStatus.NONE
    if degraded_units > 0 or partial_units > 0:
        # 任一单元降级/失败/低覆盖/低质量 → 只能算部分完成。
        return CalibrationStatus.PARTIAL
    return CalibrationStatus.FULL


def derive_calibration_status_from_stats(
    cal_stats: dict,
) -> CalibrationStatus | None:
    """从持久化的 calibration_stats 字典按统一口径派生校对完成度。

    消费者：llm_ops 通知警告构造、views 旧缓存(无 llm_status.json)读取。
    结构化(chunk)口径尊重显式的 dialog_counts.applied==0 信号（corrections
    全空 → 无任何单元获得有效修正）；缺失该字段时按接受过合并结果的单元
    (total - degraded) 默认计入输出，避免旧数据被误判为 NONE。

    Args:
        cal_stats: calibration_stats 字典（chunk 或 segment 口径）。

    Returns:
        CalibrationStatus 取值；字典不含任何已知口径字段时返回 None。
    """
    if "total_chunks" in cal_stats:
        total = cal_stats.get("total_chunks", 0)
        degraded = (
            cal_stats.get("fallback_count", 0) + cal_stats.get("failed_count", 0)
        )
        applied = (cal_stats.get("dialog_counts") or {}).get("applied")
        return derive_calibration_status(
            total_units=total,
            llm_output_units=(total - degraded) if applied != 0 else 0,
            degraded_units=degraded,
            partial_units=cal_stats.get("partial_count", 0),
        )
    if "total_segments" in cal_stats:
        total = cal_stats.get("total_segments", 0)
        fallback = cal_stats.get("fallback_segments", 0)
        return derive_calibration_status(
            total_units=total,
            llm_output_units=cal_stats.get("calibrated_segments", total - fallback),
            degraded_units=fallback,
            partial_units=cal_stats.get("low_quality_segments", 0),
        )
    return None


class SummaryStatus(StrEnum):
    """总结状态: 区分"未触发生成"(正常路径)和"触发了但失败"，避免二义 None。

    历史 bug: SummaryProcessor.process() 失败也返回 None，协调器判断文本过短
    也返回 None，两种 None 在下游完全无法区分，最终表现为"总结处理中..."永久占位。
    """

    GENERATED = "generated"          # 总结成功生成
    SKIPPED_SHORT = "skipped_short"  # 原文过短，未触发总结生成（正常路径，非失败）
    FAILED = "failed"                # 触发了生成但失败（LLM 异常或输出过短/为空）
    PENDING = "pending"              # 总结阶段尚未执行完成（任务仍在处理中）
    DISABLED = "disabled"            # 用户通过 processing_options.summarize=False 主动关闭总结
                                      # （区别于 SKIPPED_SHORT：SKIPPED_SHORT 是"想生成但文本太短"，
                                      # DISABLED 是"用户压根不想要总结"）


class ChaptersStatus(StrEnum):
    """章节梗概状态：与 SummaryStatus 并列的"诚实状态模型"，语义一一对应。

    章节生成比总结多一种正常跳过路径：SKIPPED_NO_TIMELINE ——
    输入根本没有可用的时间轴信息（segments 为 None/空），既不算"过短"也不算"失败"，
    是从一开始就不具备生成条件的正常路径。这一路径同样覆盖"过滤后有效 segment
    数少于 2 个"的情形（哪怕单个 segment 的文本长度已超过 min_chapters_threshold）：
    单块时间轴没有任何内部边界可供切分，结构上不可能产出章节功能要求的至少 2
    个章节，对导航毫无锚定价值，语义上等同于"没有可用的时间轴"——必须在调用
    LLM 之前就判定为 SKIPPED_NO_TIMELINE，而不是让 LLM 调用注定因步骤 3 的章节
    数量下限校验失败（FAILED 在分层补跑语义里是"可重试"，会导致这种结构上永远
    不可能成功的输入被反复重试、反复消耗 LLM 调用）。
    """

    GENERATED = "generated"                    # 章节成功生成
    SKIPPED_SHORT = "skipped_short"             # 原文过短，未触发章节生成（正常路径，非失败）
    SKIPPED_NO_TIMELINE = "skipped_no_timeline"  # 没有可用的分段时间轴，无法生成章节（正常路径，非失败）；
                                                  # 含"有效 segment 数 < 2"这种结构上不可能分章的情形
    FAILED = "failed"                           # 触发了生成但失败（LLM 异常、输出不合法或结构校验不通过）
    PENDING = "pending"                         # 章节阶段尚未执行完成（任务仍在处理中）
    DISABLED = "disabled"                       # 用户主动关闭章节生成
                                                 # （区别于 SKIPPED_SHORT/SKIPPED_NO_TIMELINE：
                                                 # 那两者是"想生成但条件不满足"，DISABLED 是"用户压根不想要"）


class NotesStatus(StrEnum):
    """Status persisted for chapter-detailed notes artifacts."""

    GENERATED = "generated"
    FAILED = "failed"


_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


def _valid_sha256_hex(value) -> str | None:
    if isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None:
        return value
    return None


def calibration_content_fingerprint(content) -> str | None:
    """Compute a SHA-256 fingerprint from raw transcript content only.

    Excludes models, prompts, processing options, and presentation metadata so
    the publish monotonicity guard protects published drafts across model or
    configuration changes while still allowing replacement when the transcript
    content itself changes.
    """
    if not isinstance(content, str):
        return None
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def transcript_source_fingerprint(content) -> str | None:
    """Hash the persisted plain-text or structured transcript source.

    This is deliberately separate from ``calibration_content_fingerprint``:
    the latter remains the text-only publish-guard contract, while cache
    validity must compare FunASR segment payloads before formatting them.
    """
    if isinstance(content, str):
        serialized = content
    elif isinstance(content, (dict, list)):
        serialized = json.dumps(
            content,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    else:
        return None
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _stored_calibration_content_fingerprint(cache_data) -> str | None:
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
    return _valid_sha256_hex(record.get("content_fingerprint"))


def calibration_content_matches_published(
    cache_data, *, round_content_fingerprint: str | None,
) -> bool:
    """Publish-guard predicate comparing only raw transcript content fingerprints.

    Conservative direction: if either the published draft (legacy or pre-change)
    or the incoming round lacks a valid content fingerprint, treat them as the
    same input so a worse round cannot overwrite a published FULL/PARTIAL draft.
    """
    incoming = _valid_sha256_hex(round_content_fingerprint)
    if incoming is None:
        return True
    stored = _stored_calibration_content_fingerprint(cache_data)
    if stored is None:
        return True
    return stored == incoming


ARTIFACT_VALIDITY_NOT_SATISFIED = "artifact-validity-not-satisfied"


class LayerValidity(StrEnum):
    """唯一判定口径：缓存里的某一层产物是否还算「已完成」。

    取值语义（消费者不得再各自重写判定）：

    * ``SATISFIED`` —— 当前媒体/变体的可信终态 + 产物本身都在：该层无需
      任何后续工作，请求可以直接命中。
    * ``REDO`` —— 没有任何可信终态说明该层已完成：PENDING 占位（快轨把校对
      延后到后台，后台入队失败/崩溃/队列随进程丢失时占位就永久留在了磁盘上）、
      FAILED、全降级 NONE、状态缺失（半提交或早于诚实状态模型的旧缓存）、
      来源指纹已被新的转录内容取代、或语言错配。请求如果需要该层，就必须真跑。
    * ``DISABLED`` —— 用户上一轮显式关闭该层（区别于 NONE：NONE 是尝试了但
      失败）。它不是完成态，但也不该被系统偷偷重新打开：由调用方按「本轮请求
      是否要求该层」决定是重做还是保持关闭（recalibrate 保持关闭，显式请求
      该层则重做）。
    """

    SATISFIED = "satisfied"
    REDO = "redo"
    DISABLED = "disabled"


_TRUSTED_TERMINAL_LAYER_STATUSES = {
    "calibration": frozenset({CalibrationStatus.FULL, CalibrationStatus.PARTIAL}),
    "summary": frozenset({SummaryStatus.GENERATED, SummaryStatus.SKIPPED_SHORT}),
}

_DISABLED_LAYER_STATUSES = {
    "calibration": frozenset({CalibrationStatus.DISABLED}),
    "summary": frozenset({SummaryStatus.DISABLED}),
}


def _layer_status(cache_data, layer: str):
    status = cache_data.get("llm_status") if isinstance(cache_data, dict) else None
    if not isinstance(status, dict):
        return None
    return status.get(f"{layer}_status")


def _stored_transcript_source_fingerprint(cache_data, layer: str) -> str | None:
    status = cache_data.get("llm_status") if isinstance(cache_data, dict) else None
    provenance = status.get("artifact_provenance") if isinstance(status, dict) else None
    if (
        not isinstance(provenance, dict)
        or provenance.get("schema_version") != "artifact-provenance-v1"
        or not isinstance(provenance.get("layers"), dict)
    ):
        return None
    record = provenance["layers"].get(layer)
    if not isinstance(record, dict):
        return None
    stored = _valid_sha256_hex(record.get("transcript_source_fingerprint"))
    if stored is not None:
        return stored
    if layer == "calibration":
        # Caches written before the structured-source field used the text-only
        # content fingerprint as the validity source for calibration.
        return _valid_sha256_hex(record.get("content_fingerprint"))
    return None


def _layer_source_valid(cache_data, layer: str) -> bool:
    """检查该层记录的来源指纹是否与当前纯文本或结构化转录一致。

    * calibration：已记录来源指纹且与当前转录不一致时判失效；旧缓存缺失
      来源指纹时保持兼容，沿用可信终态。
    * summary：只用总结层自身的 transcript_source_fingerprint 与当前转录
      比对，不依赖校对层指纹；旧总结缺少该字段或快照缺少转录数据时按
      「无法证明」处理，返回 False（触发 redo）。
    """
    if not isinstance(cache_data, dict):
        return False
    stored = _stored_transcript_source_fingerprint(cache_data, layer)
    current = transcript_source_fingerprint(cache_data.get("transcript_data"))
    if layer == "summary":
        return stored is not None and current is not None and current == stored
    if stored is None:
        return True
    return current is None or current == stored


def artifact_layer_validity(
    cache_data,
    *,
    layer: str,
    artifact_present: bool,
    generation_mismatch: bool = False,
) -> LayerValidity:
    """判定缓存里某一层产物「要不要重做」的唯一入口（#417 #442）。

    只读当前媒体/变体缓存快照里的可信终态与该层自身的来源指纹，不看文件是否
    存在：文件存在但状态缺失的产物（半提交、旧缓存、快轨 PENDING 占位）一律
    不算完成，文件缺失但状态可信的层也不会因此被重跑；总结层必须用总结自身
    记录的 transcript_source_fingerprint 证明与当前转录同源，缺失该字段的旧
    总结按「无法证明」判 redo。

    Args:
        cache_data: ``cache_manager.get_cache(...)`` 的同一个媒体/变体快照。
        layer: ``"calibration"`` 或 ``"summary"``（其余层由各自的卡处理）。
        artifact_present: 该层产物是否在缓存快照里可见（调用方从快照判定，
            例如 ``"llm_summary" in cache_data``）。
        generation_mismatch: 该层产物的语言与当前语言不一致（代次需重生成）。

    Returns:
        LayerValidity: 见该枚举文档。

    Raises:
        ValueError: layer 不是本判定者负责的层（fail fast，禁止静默放行）。
    """
    if layer not in _TRUSTED_TERMINAL_LAYER_STATUSES:
        raise ValueError(f"artifact_layer_validity: unknown layer {layer!r}")
    status = _layer_status(cache_data, layer)
    if status in _DISABLED_LAYER_STATUSES[layer]:
        return LayerValidity.DISABLED
    if generation_mismatch:
        return LayerValidity.REDO
    if not _layer_source_valid(cache_data, layer):
        return LayerValidity.REDO
    if artifact_present and status in _TRUSTED_TERMINAL_LAYER_STATUSES[layer]:
        return LayerValidity.SATISFIED
    return LayerValidity.REDO
