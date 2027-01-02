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

from collections.abc import Mapping, Sequence
import hashlib
import json
import re
import uuid
from enum import StrEnum
from typing import Any

from .time_parsing import parse_time_to_seconds

MIN_CHAPTER_COUNT = 2
SPEAKER_MAPPING_SCHEMA_VERSION = 2


def generation_layer_language(layer_record: Any) -> str:
    """Return the language stamped on a provenance layer record.

    A missing or empty ``language`` field is treated as ``zh-CN`` so legacy
    artifacts keep their original Chinese meaning without a migration.
    """
    if not isinstance(layer_record, dict):
        return "zh-CN"
    language = layer_record.get("language")
    if not isinstance(language, str) or not language:
        return "zh-CN"
    return language


def has_usable_chapter_anchors(segments: Any) -> bool:
    """Return whether segments satisfy ChaptersProcessor's timeline gates."""
    if not isinstance(segments, list) or not segments:
        return False
    usable_count = 0
    exact_timed = 0
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        usable_count += 1
        if seg.get("time_estimated"):
            continue
        start_raw = seg.get("start_time")
        if start_raw is None:
            start_raw = seg.get("start")
        if parse_time_to_seconds(start_raw) is not None:
            exact_timed += 1
    return usable_count >= MIN_CHAPTER_COUNT and exact_timed >= 1


def compute_segment_fingerprint(indexed_segments: Sequence[tuple[int, Mapping[str, Any]]]) -> str:
    """Compute a stable SHA-1 digest over indexed segments and normalized times."""
    entries: list[dict[str, Any]] = []
    for orig_idx, seg in indexed_segments:
        start_raw = seg.get("start_time")
        if start_raw is None:
            start_raw = seg.get("start")
        end_raw = seg.get("end_time")
        if end_raw is None:
            end_raw = seg.get("end")
        entry: dict[str, Any] = {
            "i": orig_idx,
            "t": seg.get("text") or "",
            "s": parse_time_to_seconds(start_raw),
            "e": parse_time_to_seconds(end_raw),
        }
        if seg.get("time_estimated"):
            entry["te"] = True
        speaker = seg.get("speaker")
        if speaker is not None:
            entry["sp"] = str(speaker)
        entries.append(entry)

    fingerprint_source = json.dumps(
        entries, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha1(fingerprint_source.encode("utf-8")).hexdigest()


def compute_notes_anchor_fingerprint(segments: Sequence[Any]) -> str | None:
    """Compute the same filtered SHA-1 anchor fingerprint as the chapters view."""
    if not segments:
        return None
    filtered_pairs: list[tuple[int, Mapping[str, Any]]] = []
    for original_index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            continue
        text = segment.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        filtered_pairs.append((original_index, segment))
    if not filtered_pairs:
        return None
    return compute_segment_fingerprint(filtered_pairs)


class CalibrationStatus(StrEnum):
    """校对状态: 描述一次校对任务里,内容多大程度上真正经过 LLM 校对成功。

    两条校对路径(纯文本按分段 segment、结构化按分块 chunk)统计口径不同,
    但完成度都收敛到 FULL/PARTIAL/NONE,方便下游(通知、落盘、前端警告条)统一消费。
    PENDING is retained for historical artifacts only.
    """

    FULL = "full"        # 全部内容成功由 LLM 校对，没有任何原文兜底
    PARTIAL = "partial"  # 部分内容降级为原文或低质量输出，部分正常
    NONE = "none"         # 全部内容降级为原文（LLM 校对完全失败）
    PENDING = "pending"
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
        CalibrationStatus: Calibration attempts yield only FULL, PARTIAL or NONE.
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
CALIBRATION_GENERATION_KEY = "calibration_generation"
TRANSCRIPT_SOURCE_FINGERPRINT_KEY = "transcript_source_fingerprint"
CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY = "calibration_transcript_fingerprint"
SUMMARY_TRANSCRIPT_FINGERPRINT_KEY = "summary_transcript_fingerprint"
CHAPTERS_TRANSCRIPT_FINGERPRINT_KEY = "chapters_transcript_fingerprint"
CHAPTERS_TIMELINE_FINGERPRINT_KEY = "chapters_timeline_fingerprint"
LAYER_TRANSCRIPT_FINGERPRINT_KEYS = {
    "calibration": CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY,
    "summary": SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
    "chapters": CHAPTERS_TRANSCRIPT_FINGERPRINT_KEY,
    "notes": "notes_transcript_fingerprint",
}


def mint_calibration_generation(task_id: str | None = None) -> str:
    """Create a unique per-write calibration generation identifier."""
    suffix = uuid.uuid4().hex[:12]
    if isinstance(task_id, str) and task_id.strip():
        return f"{task_id.strip()}:{suffix}"
    return f"calgen:{suffix}"


def _normalize_segment_for_fingerprint(segment: Any) -> Any:
    if isinstance(segment, Mapping):
        return {
            key: _normalize_segment_for_fingerprint(value)
            for key, value in sorted(segment.items(), key=lambda item: str(item[0]))
        }
    if isinstance(segment, list):
        return [_normalize_segment_for_fingerprint(item) for item in segment]
    return segment


def transcript_source_fingerprint(source: Any) -> str | None:
    """Compute a SHA-256 fingerprint for consumed transcript input (plain or FunASR segments)."""
    if source is None:
        return None
    if isinstance(source, str):
        if not source.strip():
            return None
        payload = {"kind": "text", "text": source}
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    segments: Any = None
    if isinstance(source, Mapping):
        segments = source.get("segments")
    elif isinstance(source, (list, tuple)):
        segments = list(source)
    if not isinstance(segments, list) or not segments:
        return None
    normalized = [_normalize_segment_for_fingerprint(seg) for seg in segments]
    payload = {"kind": "segments", "segments": normalized}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_transcript_source_fingerprint(
    *,
    use_speaker_recognition: bool,
    transcription_data: Any,
    transcript: Any,
) -> str | None:
    """Compute transcript source fingerprint via one canonical selection rule."""
    if use_speaker_recognition and transcription_data is not None:
        return transcript_source_fingerprint(transcription_data)
    return transcript_source_fingerprint(transcript)


def resolve_task_transcript_fingerprint(llm_task: Mapping[str, Any]) -> str | None:
    """Resolve transcript source fingerprint from the task's actual consumed transcript input."""
    explicit = llm_task.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return compute_transcript_source_fingerprint(
        use_speaker_recognition=bool(llm_task.get("use_speaker_recognition", False)),
        transcription_data=llm_task.get("transcription_data"),
        transcript=llm_task.get("transcript"),
    )


def snapshot_transcript_fingerprint(cache_data, *, formatted_transcript=None) -> str | None:
    """Identify the original input of the captured cache variant, not its derivatives."""
    original = cache_data.get("transcript_data")
    uses_speakers = bool(cache_data.get("use_speaker_recognition"))
    if cache_data.get("transcript_type") != "funasr":
        return transcript_source_fingerprint(original)
    if not uses_speakers and formatted_transcript is None and isinstance(original, Mapping):
        from ..transcriber.funasr_client import FunASRSpeakerClient

        formatted_transcript = FunASRSpeakerClient().format_transcript_with_speakers(original)
    return compute_transcript_source_fingerprint(
        use_speaker_recognition=uses_speakers,
        transcription_data=original,
        transcript=formatted_transcript,
    )


def snapshot_chapter_timeline(cache_data, *, current_transcript_fingerprint=None) -> tuple[list | None, str]:
    """Select the usable chapter anchors and their kind from the same cache snapshot."""
    dialogs = _mapping(cache_data.get("llm_processed")).get("dialogs")
    if has_usable_chapter_anchors(dialogs) and artifact_layer_source_matches(
        cache_data, layer="calibration", structured=True,
        current_transcript_fingerprint=current_transcript_fingerprint,
    ):
        return dialogs, "cached_dialogs"
    for key in ("segments", "transcription_data", "transcript_data"):
        raw = cache_data.get(key)
        segments = raw.get("segments") if isinstance(raw, Mapping) else raw
        if has_usable_chapter_anchors(segments):
            return segments, "segments"
    return None, "none"


def chapter_timeline_fingerprint(segments: list | None) -> str:
    """Stamp the selected usable chapter anchors, or the absence of a timeline."""
    return compute_notes_anchor_fingerprint(segments or []) or "none"


class LayerValidity(StrEnum):
    """Whether a cached layer meets its completion and source requirements."""

    SATISFIED = "satisfied"
    DISABLED = "disabled"
    REDO = "redo"


CHAPTERS_SKIP_STATUSES = (ChaptersStatus.SKIPPED_SHORT, ChaptersStatus.SKIPPED_NO_TIMELINE)

_TRUSTED_TERMINAL_LAYER_STATUSES = {
    "calibration": frozenset({CalibrationStatus.FULL, CalibrationStatus.PARTIAL}),
    "summary": frozenset({SummaryStatus.GENERATED, SummaryStatus.SKIPPED_SHORT}),
    "chapters": frozenset({ChaptersStatus.GENERATED}),
    "notes": frozenset({NotesStatus.GENERATED}),
}

_LAYER_ARTIFACT_KEYS = {
    "calibration": "llm_calibrated",
    "summary": "llm_summary",
    "chapters": "llm_chapters",
    "notes": "llm_notes",
}


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _fingerprints_conflict(stored, current) -> bool:
    return isinstance(stored, str) and isinstance(current, str) and bool(stored and current and stored != current)


def artifact_layer_source_matches(
    cache_data, *, layer: str, current_transcript_fingerprint: str | None = None,
    structured: bool = False,
) -> bool:
    """Match available provenance; require proof for a declared chapter anchor."""
    status = _mapping(cache_data.get("llm_status"))
    stored_fp = status.get(LAYER_TRANSCRIPT_FINGERPRINT_KEYS[layer])
    if stored_fp is None:
        stored_fp = status.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY)
    processed = _mapping(cache_data.get("llm_processed"))
    structured_fp = processed.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY) if structured else None
    if stored_fp or structured_fp:
        current = current_transcript_fingerprint or snapshot_transcript_fingerprint(cache_data)
        if _fingerprints_conflict(stored_fp, current) or _fingerprints_conflict(structured_fp, current):
            return False

    if layer == "notes":
        # Notes consume the chapter anchors and cannot outlive that source.
        return artifact_layer_source_matches(
            cache_data, layer="chapters",
            current_transcript_fingerprint=current_transcript_fingerprint,
        )
    if layer == "chapters":
        chapter_source = _mapping(_mapping(cache_data.get("llm_chapters")).get("source"))
        kind = chapter_source.get("kind")
        fingerprint = chapter_source.get("fingerprint")
        if not kind or not fingerprint:
            return True  # Historical chapters may not declare an anchor source.
        if isinstance(kind, str):
            kind = kind.lower()
        if kind in ("dialogs", "cached_dialogs", "structured", "plain_structured"):
            if not artifact_layer_source_matches(
                cache_data, layer="calibration", structured=True,
                current_transcript_fingerprint=current_transcript_fingerprint,
            ):
                return False
            segments = processed.get("dialogs")
        elif kind in ("segments", "timeline"):
            segments = cache_data.get("segments")
        else:
            return False
        if not isinstance(segments, list):
            return False
        return compute_notes_anchor_fingerprint(segments) == fingerprint
    return True


def artifact_layer_validity(
    cache_data,
    *,
    layer: str,
    language_mismatch: bool = False,
    current_transcript_fingerprint: str | None = None,
    require_generation_language: bool = True,
) -> LayerValidity:
    """Judge completion against the captured variant's status, artifact and source.

    Readers and downstream generation can use verified artifacts in another
    language without making them a same-language generation cache hit.
    """
    if layer not in _TRUSTED_TERMINAL_LAYER_STATUSES:
        raise ValueError(f"artifact_layer_validity: unknown layer {layer!r}")
    if not isinstance(cache_data, dict):
        return LayerValidity.REDO
    status_data = _mapping(cache_data.get("llm_status"))
    status = status_data.get(f"{layer}_status")
    if status == "disabled":
        return LayerValidity.DISABLED
    if language_mismatch:
        return LayerValidity.REDO
    if layer == "chapters" and status in CHAPTERS_SKIP_STATUSES:
        # A skip has no chapter artifact of its own. A retained chapter file
        # from an older run is not evidence for or against this skip.
        stored = status_data.get(CHAPTERS_TRANSCRIPT_FINGERPRINT_KEY)
        if stored is None:
            stored = status_data.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY)
        if stored is not None:
            current = current_transcript_fingerprint or snapshot_transcript_fingerprint(cache_data)
            if stored != current:
                return LayerValidity.REDO
        segments, _ = snapshot_chapter_timeline(
            cache_data, current_transcript_fingerprint=current_transcript_fingerprint,
        )
        if status == ChaptersStatus.SKIPPED_NO_TIMELINE:
            return LayerValidity.REDO if segments is not None else LayerValidity.SATISFIED
        stored_timeline = status_data.get(CHAPTERS_TIMELINE_FINGERPRINT_KEY)
        if stored_timeline is not None and stored_timeline != chapter_timeline_fingerprint(segments):
            return LayerValidity.REDO
        if segments:
            from .logging.logger import load_config

            threshold = load_config().get("llm", {}).get("min_chapters_threshold", 10000)
            text_length = sum(
                len(text) for seg in segments if isinstance(seg, dict)
                and isinstance(text := seg.get("text"), str) and text.strip()
            )
            if text_length >= threshold:
                return LayerValidity.REDO
        return LayerValidity.SATISFIED
    if not artifact_layer_source_matches(
        cache_data, layer=layer, current_transcript_fingerprint=current_transcript_fingerprint,
    ):
        return LayerValidity.REDO
    value = cache_data.get(_LAYER_ARTIFACT_KEYS[layer])
    if layer == "chapters":
        has_artifact = isinstance(value, dict) and bool(value.get("chapters"))
    else:
        has_artifact = isinstance(value, str) and bool(value.strip())
    if status not in _TRUSTED_TERMINAL_LAYER_STATUSES[layer] or not has_artifact:
        return LayerValidity.REDO
    if require_generation_language and layer != "calibration":
        from ..i18n import get_language

        provenance = _mapping(status_data.get("artifact_provenance"))
        record = None
        if provenance.get("schema_version") == "artifact-provenance-v1":
            record = _mapping(provenance.get("layers")).get(layer)
        if generation_layer_language(record) != get_language():
            return LayerValidity.REDO
    return LayerValidity.SATISFIED
