"""无说话人文本处理器"""

import contextvars
from contextlib import nullcontext
from typing import Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures
import re

from ...transcriber.paragraphize import _smart_join, paragraphize_segments
from ...utils.logging import setup_logger
from ...utils.llm_status import CalibrationStatus, derive_calibration_status
from ..core.config import LLMConfig
from ..core.llm_client import LLMClient
from ..core.key_info_extractor import KeyInfoExtractor, KeyInfo
from ..core.usage_context import set_context
from ..validators.unified_quality_validator import UnifiedQualityValidator
from ..segmenters.text_segmenter import TextSegmenter
from ..prompts import (
    CALIBRATE_SYSTEM_PROMPT,
    CALIBRATE_SYSTEM_PROMPT_EN,
    build_calibrate_user_prompt,
)
from ..utils.language_detector import detect_language
from ..utils.timeline_align import (
    align_paragraphs_to_cues_with_meta,
    chunk_cues_for_prose,
    coerce_cue_time,
    has_unpunctuated_wall,
    join_cues_text,
    normalize_for_align,
    split_overlong_paragraph,
)

logger = setup_logger(__name__)


class PlainTextProcessor:
    """无说话人文本处理器"""

    def __init__(
        self,
        config: LLMConfig,
        llm_client: LLMClient,
        key_info_extractor: KeyInfoExtractor,
        quality_validator: UnifiedQualityValidator,
    ):
        """初始化无说话人文本处理器

        Args:
            config: LLM 配置
            llm_client: LLM 客户端
            key_info_extractor: 关键信息提取器
            quality_validator: 质量验证器
        """
        self.config = config
        self.llm_client = llm_client
        self.key_info_extractor = key_info_extractor
        self.quality_validator = quality_validator
        self.segmenter = TextSegmenter(config)

    def process(
        self,
        text: str,
        title: str,
        author: str = "",
        description: str = "",
        platform: str = "",
        media_id: str = "",
        selected_models: Optional[Dict] = None,
        skip_calibration: bool = False,
        publication_guard=nullcontext,
    ) -> Dict:
        """处理无说话人文本

        Args:
            text: 原始文本
            title: 视频标题
            author: 作者
            description: 描述
            platform: 平台标识
            media_id: 媒体 ID
            selected_models: 选定的模型（可选）
            skip_calibration: 是否跳过 LLM 校对（processing_options.calibrate=False 时为 True）。
                跳过时不发起任何 LLM 调用，仅复用 _format_plain_text 做本地格式化，
                calibration_status 标记为 DISABLED（区别于"尝试但失败"的 NONE）。

        Returns:
            处理结果字典
        """
        logger.info(
            f"Start processing plain text: {title}, length: {len(text)}, "
            f"skip_calibration={skip_calibration}"
        )

        if skip_calibration:
            # 校对已禁用：不提取关键信息、不分段、不调用 LLM，直接本地格式化原文。
            # calibrated_text 即为该格式化文本，供下游（校对文件/总结输入）复用。
            formatted_text = self._format_plain_text(text)
            logger.info(
                f"Calibration disabled by request, produced formatted passthrough "
                f"text (length: {len(formatted_text)})"
            )
            return {
                "calibrated_text": formatted_text,
                "key_info": KeyInfo([], [], [], [], [], [], []).to_dict(),
                "stats": {
                    "original_length": len(text),
                    "calibrated_length": len(formatted_text),
                    "segment_count": 0,
                    "total_segments": 0,
                    "calibrated_segments": 0,
                    "fallback_segments": 0,
                    "low_quality_segments": 0,
                    "calibration_status": CalibrationStatus.DISABLED,
                },
            }

        # Preserve the Chinese calibration prompt when the sample has no signal.
        detected_language = detect_language(text) or "zh"
        logger.info(f"Detected language: {detected_language}")

        # 步骤1: 提取关键信息
        key_info = self.key_info_extractor.extract(
            title=title,
            author=author,
            description=description,
        )

        # 步骤2: 分段
        need_segmentation = len(text) > self.config.enable_threshold

        if need_segmentation:
            segments = self.segmenter.segment(text)
            logger.debug(f"Text segmented: {len(segments)} segments")
        else:
            segments = [text] if text.strip() else []
            logger.debug("Text length below threshold, no segmentation")

        # 步骤3: 分段校对
        calibrated_segments, segment_statuses = self._calibrate_segments(
            segments=segments,
            key_info=key_info,
            title=title,
            description=description,
            selected_models=selected_models,
            language=detected_language,
        )

        # 合并校对结果（分段级检查已完成，无需全局检查）
        calibrated_text = "\n\n".join(calibrated_segments)

        logger.info(
            f"Plain text processing completed: "
            f"original length {len(text)}, calibrated length {len(calibrated_text)}"
        )

        # 统计"诚实状态"：区分干净通过(success) / 采用了LLM输出但质量存疑(low_quality) /
        # 完全降级为原文格式化(fallback)三类，避免把 low_quality 段谎报为成功。
        total_segments = len(segment_statuses)
        fallback_segments = segment_statuses.count("fallback")
        low_quality_segments = segment_statuses.count("low_quality")
        # calibrated_segments：采用了 LLM 输出的段数（success + low_quality），
        # 与本方法名 _calibrate_segments 呼应，但注意这里是统计字段，不要与
        # 上面局部变量 calibrated_segments（校对后文本列表）混淆——此处在赋值前先读取计数。
        calibrated_segment_count = total_segments - fallback_segments

        # 统一口径（utils.llm_status.derive_calibration_status）：llm_output_units
        # 为采用了 LLM 输出的段数（success + low_quality），fallback 段无输出。
        calibration_status = derive_calibration_status(
            total_units=total_segments,
            llm_output_units=calibrated_segment_count,
            degraded_units=fallback_segments,
            partial_units=low_quality_segments,
        )

        return {
            "calibrated_text": calibrated_text,
            "key_info": key_info.to_dict(),
            "stats": {
                "original_length": len(text),
                "calibrated_length": len(calibrated_text),
                "segment_count": len(segments),
                "total_segments": total_segments,
                "calibrated_segments": calibrated_segment_count,
                "fallback_segments": fallback_segments,
                "low_quality_segments": low_quality_segments,
                "calibration_status": calibration_status,
            }
        }

    @staticmethod
    def _format_timestamp(seconds: Optional[float]) -> Optional[str]:
        """Format float seconds as HH:MM:SS, preserving None."""
        if seconds is None:
            return None
        total = int(seconds)
        return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"

    @staticmethod
    def _content_ratio(original: str, calibrated: str) -> float:
        """Content retention ratio after stripping punctuation and whitespace."""
        orig_len = len(normalize_for_align(original))
        if orig_len > 0:
            return len(normalize_for_align(calibrated)) / orig_len
        return len(calibrated) / len(original) if original else 0.0

    def _prepare_calibration_context(
        self,
        sample_texts: List[str],
        key_info: KeyInfo,
        title: str,
        description: str,
        language: str,
    ) -> tuple:
        """Build key_info prompt text (with terminology DB) and system prompt."""
        key_info_text = key_info.format_for_prompt()
        try:
            from ...terminology import get_terminology_db
            term_db = get_terminology_db()
            sample_text = f"{title} {description} {' '.join(s[:200] for s in sample_texts[:5])}"
            term_prompt = term_db.format_matched_for_prompt(sample_text)
            if term_prompt:
                key_info_text += f"\n- 专有名词对照表（请使用正确写法）:\n{term_prompt}"
                logger.debug("Injected terminology corrections into prompt")
        except Exception as e:
            logger.warning(f"Failed to load terminology DB: {e}")
        system_prompt = CALIBRATE_SYSTEM_PROMPT_EN if language == "en" else CALIBRATE_SYSTEM_PROMPT
        return key_info_text, system_prompt

    def _calibrate_single_text(
        self,
        index: int,
        original: str,
        *,
        key_info_text: str,
        system_prompt: str,
        model: str,
        reasoning_effort: Optional[str],
        title: str,
        description: str,
        selected_models: Optional[Dict],
        language: str,
        check_unpunctuated: bool,
    ) -> tuple:
        """Calibrate one text chunk with stripped-ratio, punctuation wall, and retry gates."""
        try:
            original_length = len(original)
            pass_ratio = self.config.segmentation_pass_ratio
            force_retry_ratio = self.config.segmentation_force_retry_ratio
            fallback_strategy = self.config.segmentation_fallback_strategy

            user_prompt = build_calibrate_user_prompt(
                transcript=original,
                video_title=title,
                description=description,
                key_info=key_info_text,
                language=language,
            )
            response = self.llm_client.call(
                model=model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                reasoning_effort=reasoning_effort,
                task_type="calibrate_segment",
            )
            calibrated_text = response.text or ""
            ratio = self._content_ratio(original, calibrated_text)
            unpunctuated = check_unpunctuated and has_unpunctuated_wall(
                calibrated_text, language=language
            )

            if ratio >= pass_ratio and not unpunctuated:
                return calibrated_text, "success"

            if ratio < force_retry_ratio or unpunctuated:
                hints = []
                if ratio < force_retry_ratio:
                    if language == "en":
                        hints.append(
                            f"Previous proofread result was too short (content ratio {ratio:.2f}). "
                            f"Please preserve all substantive content without condensing."
                        )
                    else:
                        hints.append(
                            f"上一次校对结果过短（去标点内容保留率 {ratio:.2f}）。"
                            f"请确保保留所有实质性内容，不要大段删减。"
                        )
                if unpunctuated:
                    if language == "en":
                        hints.append(
                            "Previous output still lacked sentence punctuation and paragraph breaks. "
                            "You MUST restore complete punctuation and separate natural paragraphs with blank lines."
                        )
                    else:
                        hints.append(
                            "上一次输出仍缺少标点符号或自然分段。"
                            "必须完整恢复句末与句内标点，并使用空行分隔自然段落。"
                        )
                logger.warning(
                    f"Segment {index + 1} rejected (ratio={ratio:.2f}, unpunctuated={unpunctuated}), retrying..."
                )
                retry_prompt = build_calibrate_user_prompt(
                    transcript=original,
                    video_title=title,
                    description=description,
                    key_info=key_info_text,
                    retry_hint=" ".join(hints),
                    language=language,
                )
                response_retry = self.llm_client.call(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=retry_prompt,
                    reasoning_effort=reasoning_effort,
                    task_type="calibrate_segment_retry",
                )
                calibrated_retry = response_retry.text or ""
                retry_ratio = self._content_ratio(original, calibrated_retry)
                retry_unpunctuated = check_unpunctuated and has_unpunctuated_wall(
                    calibrated_retry, language=language
                )

                if retry_ratio >= pass_ratio and not retry_unpunctuated:
                    return calibrated_retry, "success"
                if retry_unpunctuated:
                    logger.warning(
                        f"Segment {index + 1} retry still unpunctuated (ratio={retry_ratio:.2f}), falling back"
                    )
                    return None, "fallback"
                if retry_ratio < force_retry_ratio:
                    if unpunctuated:
                        logger.warning(
                            f"Segment {index + 1} retry too short after unpunctuated first attempt "
                            f"(ratio={retry_ratio:.2f} < {force_retry_ratio}), falling back"
                        )
                        return None, "fallback"
                    fallback_text = self._fallback_plain_text(
                        original, calibrated_text, calibrated_retry, fallback_strategy
                    )
                    status = self._classify_fallback_result(original, fallback_text)
                    logger.warning(
                        f"Segment {index + 1} retry too short: {retry_ratio:.2f} < {force_retry_ratio}, "
                        f"fallback={fallback_strategy}, status={status}"
                    )
                    return fallback_text, status
                candidate = calibrated_retry
                first_for_fb = None if unpunctuated else calibrated_text
                second_for_fb = candidate
            else:
                candidate = calibrated_text
                first_for_fb = calibrated_text
                second_for_fb = None

            if self.config.segmentation_validation_enabled:
                with set_context(stage="validation"):
                    validation_result = self.quality_validator.validate(
                        original=original,
                        calibrated=candidate,
                        context={"title": title, "author": "", "description": description},
                        selected_models=selected_models,
                    )
                if validation_result.get("passed"):
                    return candidate, "success"
                fallback_text = self._fallback_plain_text(
                    original, first_for_fb, second_for_fb, fallback_strategy, validation_result
                )
                return fallback_text, self._classify_fallback_result(original, fallback_text)
            return candidate, "success"
        except Exception as e:
            logger.error(f"Segment {index + 1} calibration failed: {e}")
            return None, "exception"

    def process_with_segments(
        self,
        segments: List[Dict],
        title: str,
        author: str = "",
        description: str = "",
        platform: str = "",
        media_id: str = "",
        selected_models: Optional[Dict] = None,
        skip_calibration: bool = False,
        publication_guard=nullcontext,
    ) -> Dict:
        """Proofread speaker-less cued transcript as prose chunks and align timestamps."""
        cues: List[Dict] = []
        for seg in segments or []:
            if not isinstance(seg, dict):
                continue
            text = seg.get("text")
            if text in (None, ""):
                continue
            start_raw = seg.get("start_time") if seg.get("start_time") is not None else seg.get("start")
            end_raw = seg.get("end_time") if seg.get("end_time") is not None else seg.get("end")
            cue = {
                "text": str(text),
                "start_time": coerce_cue_time(start_raw),
                "end_time": coerce_cue_time(end_raw),
                "original_text": str(seg["original_text"])
                if seg.get("original_text") is not None
                else str(text),
            }
            if seg.get("duration") is not None:
                cue["duration"] = seg.get("duration")
            if seg.get("time_estimated"):
                cue["time_estimated"] = True
            cues.append(cue)

        def _format_dialogs(items: List[Dict]) -> List[Dict]:
            out: List[Dict] = []
            for item in items:
                dialog: Dict = {
                    "start_time": self._format_timestamp(item.get("start_time")),
                    "end_time": self._format_timestamp(item.get("end_time")),
                    "text": item["text"],
                }
                if "duration" in item:
                    dialog["duration"] = item["duration"]
                if "original_text" in item:
                    dialog["original_text"] = item["original_text"]
                if item.get("time_estimated"):
                    dialog["time_estimated"] = True
                out.append(dialog)
            return out

        def _fallback_dialogs(raw_cues: List[Dict]) -> List[Dict]:
            if not raw_cues:
                return []
            paragraphs = paragraphize_segments(
                raw_cues,
                target_chars=self.config.paragraphization_target_chars,
                hard_max_chars=self.config.paragraphization_hard_max_chars,
                pause_threshold_seconds=self.config.paragraphization_pause_threshold_seconds,
            )
            # paragraphize_segments covers every cue contiguously, so each
            # paragraph's member cues are recovered by consuming cues in order
            # until their joined text reaches the paragraph length.
            dialogs = _format_dialogs(paragraphs)
            cursor = 0
            for dialog, para in zip(dialogs, paragraphs):
                target_len = len(para["text"])
                members: List[Dict] = []
                joined = ""
                while cursor < len(raw_cues) and len(joined) < target_len:
                    members.append(raw_cues[cursor])
                    cursor += 1
                    joined = _smart_join([c["text"] for c in members])
                if any(c.get("time_estimated") for c in members):
                    dialog["time_estimated"] = True
            return dialogs

        note_meta = {"note": "input has no speaker labels; speaker inference skipped"}
        original_text = "\n\n".join(c["text"] for c in cues)

        if skip_calibration or not cues:
            dialogs = _fallback_dialogs(cues) if skip_calibration else []
            calibrated_text = "\n\n".join(d["text"] for d in dialogs)
            status = CalibrationStatus.DISABLED if skip_calibration else CalibrationStatus.NONE
            return {
                "calibrated_text": calibrated_text,
                "structured_data": {
                    "dialogs": dialogs,
                    "speaker_mapping": {},
                    "speaker_inference_meta": note_meta,
                    "segment_overrides": {},
                    "speaker_risk_flags": [],
                },
                "key_info": KeyInfo([], [], [], [], [], [], []).to_dict(),
                "stats": {
                    "original_length": len(original_text),
                    "calibrated_length": len(calibrated_text),
                    "dialog_count": len(dialogs),
                    "chunk_count": 0,
                    "calibration_stats": {
                        "total_chunks": 0,
                        "success_count": 0,
                        "partial_count": 0,
                        "fallback_count": 0,
                        "failed_count": 0,
                        "dialog_counts": {
                            "applied": 0,
                            "kept_original": len(cues) if skip_calibration else 0,
                            "unknown_id": 0,
                            "duplicate_id": 0,
                            "malformed": 0,
                        },
                        "calibration_status": status,
                    },
                    "speaker_inference": note_meta,
                    "speaker_inference_source": "identity_fallback",
                    "speaker_risk_flags": [],
                    "contradiction_scan_status": "skipped",
                },
            }

        detected_language = detect_language(" ".join(c["text"] for c in cues[:50])) or "zh"
        key_info = self.key_info_extractor.extract(
            title=title, author=author, description=description
        )
        raw_max = getattr(self.config, "plain_structured_max_chunk_length", 3000)
        raw_max = 3000 if raw_max is None else int(raw_max)
        if raw_max <= 0:
            raise ValueError(f"plain_structured_max_chunk_length must be positive, got {raw_max}")
        raw_pref = getattr(self.config, "plain_structured_preferred_chunk_length", 2200)
        raw_pref = 2200 if raw_pref is None else int(raw_pref)
        if raw_pref <= 0:
            raise ValueError(
                f"plain_structured_preferred_chunk_length must be positive, got {raw_pref}"
            )
        hard_max_chars = min(raw_max, 3000)
        target_chars = min(raw_pref, 2500, hard_max_chars)
        cue_chunks = chunk_cues_for_prose(
            cues, target_chars=target_chars, hard_max_chars=hard_max_chars
        )
        chunk_texts = [join_cues_text(ch) for ch in cue_chunks]
        model = selected_models["calibrate_model"] if selected_models else self.config.calibrate_model
        reasoning_effort = (
            selected_models.get("calibrate_reasoning_effort")
            if selected_models
            else self.config.calibrate_reasoning_effort
        )
        key_info_text, system_prompt = self._prepare_calibration_context(
            chunk_texts, key_info, title, description, detected_language
        )

        chunk_results: List[tuple] = [("", "fallback")] * len(cue_chunks)
        max_workers = max(1, min(len(cue_chunks), self.config.calibration_concurrent_limit))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    contextvars.copy_context().run,
                    self._calibrate_single_text,
                    i,
                    chunk_text,
                    key_info_text=key_info_text,
                    system_prompt=system_prompt,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    title=title,
                    description=description,
                    selected_models=selected_models,
                    language=detected_language,
                    check_unpunctuated=True,
                ): i
                for i, chunk_text in enumerate(chunk_texts)
            }
            for future in concurrent.futures.as_completed(futures):
                chunk_results[futures[future]] = future.result()

        all_dialogs: List[Dict] = []
        chunk_statuses: List[str] = []
        applied = 0
        kept_original = 0
        for chunk_idx, (chunk_cues, raw_text, (cal_text, seg_status)) in enumerate(
            zip(cue_chunks, chunk_texts, chunk_results)
        ):
            if seg_status in ("fallback", "exception") or not cal_text or (
                seg_status == "low_quality" and cal_text == self._format_plain_text(raw_text)
            ):
                fb_dialogs = _fallback_dialogs(chunk_cues)
                all_dialogs.extend(fb_dialogs)
                kept_original += len(fb_dialogs)
                chunk_statuses.append("failed" if seg_status == "exception" else "fallback")
                continue

            raw_paras = [p.strip() for p in re.split(r"\r?\n\s*\r?\n", cal_text) if p.strip()]
            paragraphs: List[str] = []
            for p in raw_paras:
                paragraphs.extend(split_overlong_paragraph(p, max_chars=500, target_chars=300))

            aligned, align_meta = align_paragraphs_to_cues_with_meta(paragraphs, chunk_cues)
            if not aligned or align_meta.get("low_match"):
                logger.warning(
                    f"Chunk {chunk_idx + 1}/{len(cue_chunks)} calibration rejected due to "
                    f"low alignment coverage (reason={align_meta.get('reason')}, "
                    f"coverage={align_meta.get('coverage', 0.0):.3f}); falling back to original cues"
                )
                fb_dialogs = _fallback_dialogs(chunk_cues)
                all_dialogs.extend(fb_dialogs)
                kept_original += len(fb_dialogs)
                chunk_statuses.append("fallback")
                continue

            dialogs = _format_dialogs(aligned)
            all_dialogs.extend(dialogs)
            applied += len(dialogs)
            chunk_statuses.append("partial" if seg_status == "low_quality" else "success")

        total = len(chunk_statuses)
        success_count = chunk_statuses.count("success")
        partial_count = chunk_statuses.count("partial")
        fallback_count = chunk_statuses.count("fallback")
        failed_count = chunk_statuses.count("failed")
        calibration_status = derive_calibration_status(
            total_units=total,
            llm_output_units=(total - fallback_count - failed_count) if applied > 0 else 0,
            degraded_units=fallback_count + failed_count,
            partial_units=partial_count,
        )
        calibrated_text = "\n\n".join(d["text"] for d in all_dialogs)

        return {
            "calibrated_text": calibrated_text,
            "structured_data": {
                "dialogs": all_dialogs,
                "speaker_mapping": {},
                "speaker_inference_meta": note_meta,
                "segment_overrides": {},
                "speaker_risk_flags": [],
            },
            "key_info": key_info.to_dict(),
            "stats": {
                "original_length": len(original_text),
                "calibrated_length": len(calibrated_text),
                "dialog_count": len(all_dialogs),
                "chunk_count": total,
                "calibration_stats": {
                    "total_chunks": total,
                    "success_count": success_count,
                    "partial_count": partial_count,
                    "fallback_count": fallback_count,
                    "failed_count": failed_count,
                    "dialog_counts": {
                        "applied": applied,
                        "kept_original": kept_original,
                        "unknown_id": 0,
                        "duplicate_id": 0,
                        "malformed": 0,
                    },
                    "calibration_status": calibration_status,
                },
                "speaker_inference": note_meta,
                "speaker_inference_source": "identity_fallback",
                "speaker_risk_flags": [],
                "contradiction_scan_status": "skipped",
            },
        }

    def _calibrate_segments(
        self,
        segments: List[str],
        key_info: KeyInfo,
        title: str,
        description: str,
        selected_models: Optional[Dict],
        language: str = "zh",
    ) -> tuple:
        """校对分段文本（并发处理）"""
        if not segments:
            return [], []

        model = selected_models["calibrate_model"] if selected_models else self.config.calibrate_model
        reasoning_effort = selected_models.get("calibrate_reasoning_effort") if selected_models else self.config.calibrate_reasoning_effort
        key_info_text, system_prompt = self._prepare_calibration_context(
            segments, key_info, title, description, language
        )

        calibrated_segments = [None] * len(segments)
        segment_statuses = [None] * len(segments)

        def calibrate_single_segment(index: int, segment: str):
            text_out, status = self._calibrate_single_text(
                index,
                segment,
                key_info_text=key_info_text,
                system_prompt=system_prompt,
                model=model,
                reasoning_effort=reasoning_effort,
                title=title,
                description=description,
                selected_models=selected_models,
                language=language,
                check_unpunctuated=False,
            )
            if status in ("exception", "fallback") and text_out is None:
                calibrated_segments[index] = self._format_plain_text(segment)
                segment_statuses[index] = "fallback"
            else:
                calibrated_segments[index] = text_out
                segment_statuses[index] = status

        max_workers = min(len(segments), self.config.concurrent_workers)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(
                    contextvars.copy_context().run, calibrate_single_segment, i, seg
                )
                for i, seg in enumerate(segments)
            ]
            for future in concurrent.futures.as_completed(futures):
                future.result()

        return calibrated_segments, segment_statuses

    def _classify_fallback_result(self, original_segment: str, final_text: str) -> str:
        """判定一次降级处理的最终产物是"低质量但仍是LLM输出"还是"彻底原文格式化"。

        只在 _fallback_plain_text 的返回值处调用（另一个判定点是异常兜底路径，
        那里不需要调用本方法，因为异常路径必然是 fallback）。

        判定依据：将最终文本与 _format_plain_text(original_segment) 逐字比较——
        _fallback_plain_text 内部所有分支要么直接返回 _format_plain_text(original)
        （strategy=formatted_original 或无可用 LLM 候选时的兜底），要么返回某个
        LLM 候选文本（strategy=second_attempt / best_quality 选中的候选）。
        二者只要不完全相等，就说明最终展示的是 LLM 产出（哪怕质量存疑），
        应计为 low_quality 而不是谎报为 fallback（完全没有 LLM 贡献）。

        Args:
            original_segment: 该段原始文本
            final_text: _fallback_plain_text 的返回值

        Returns:
            "fallback": 最终文本等于原文格式化结果，没有 LLM 内容留存
            "low_quality": 最终文本是某个 LLM 候选（未清晰通过质量门槛，但保留了校对内容）
        """
        if final_text == self._format_plain_text(original_segment):
            return "fallback"
        return "low_quality"

    def _fallback_plain_text(
        self,
        original: str,
        first_attempt: Optional[str],
        second_attempt: Optional[str],
        fallback_strategy: str,
        validation_result: Optional[Dict] = None,
    ) -> str:
        """处理纯文本分段的降级策略"""
        if fallback_strategy == "formatted_original":
            return self._format_plain_text(original)

        if fallback_strategy == "second_attempt" and second_attempt:
            return second_attempt

        if fallback_strategy == "best_quality":
            if validation_result and validation_result.get("overall_score") is not None:
                return second_attempt or first_attempt or self._format_plain_text(original)

            # 无评分时采用长度更接近原文者
            candidates = [c for c in [first_attempt, second_attempt] if c]
            if candidates:
                return max(candidates, key=lambda c: len(c))

        return self._format_plain_text(original)

    def _format_plain_text(self, text: str) -> str:
        """格式化纯文本，智能调整段落长度以提升可读性

        核心目标：
        1. 段落不能太长（避免文字墙）
        2. 段落不能太短（避免每句一行，浪费屏幕空间）

        处理策略：
        - 类型A：长文本墙（行数很少，平均每行很长）→ 按句子分段
        - 类型B：过度分割（行数很多，平均每行很短）→ 合并成段落
        - 类型C：合理段落（段落长度适中）→ 保持原样

        Args:
            text: 原始文本

        Returns:
            格式化后的文本
        """
        if not text or len(text) < 100:
            return text

        lines = [line.strip() for line in text.split('\n') if line.strip()]
        line_count = len(lines)
        text_length = len(text)
        avg_line_length = text_length / line_count if line_count > 0 else 0

        # 检测是否有段落结构（双换行 \n\n）
        has_paragraph_breaks = '\n\n' in text
        paragraph_count = len(text.split('\n\n')) if has_paragraph_breaks else 0

        logger.info(
            f"Analyzing text structure: {text_length} chars, {line_count} lines, "
            f"avg {avg_line_length:.1f} chars/line, "
            f"paragraph_breaks={has_paragraph_breaks}, paragraphs={paragraph_count}"
        )

        # 类型判断：判断文本结构类型
        # 类型C1：已有段落结构（双换行分隔）
        if has_paragraph_breaks and paragraph_count >= 2:
            logger.debug("Text already has paragraph structure (\\n\\n), skipping formatting")
            return text

        # 类型C2：合理段落（5-50行 且 平均每行50-200字符）
        if 5 <= line_count <= 50 and 50 <= avg_line_length <= 200:
            logger.debug("Text has reasonable line structure, skipping formatting")
            return text

        # 类型B：过度分割（行数多 且 平均每行很短）
        if line_count > 10 and avg_line_length < 50:
            logger.info("Detected over-segmented text, merging into paragraphs")
            return self._merge_into_paragraphs(lines)

        # 类型A：长文本墙（行数很少 且 平均每行很长）
        if line_count <= 3 or avg_line_length > 200:
            logger.info("Detected text wall, splitting into paragraphs")
            return self._split_into_paragraphs(text)

        # 默认：保持原样
        logger.debug("Text structure is acceptable, keeping original")
        return text

    def _merge_into_paragraphs(self, lines: List[str]) -> str:
        """合并过度分割的短行为合理段落

        策略：每2-4句为一段，目标段落长度100-300字符

        Args:
            lines: 短行列表

        Returns:
            合并后的段落文本
        """
        paragraphs = []
        current_para = ""
        sentence_count = 0

        for line in lines:
            # 跳过空行
            if not line:
                continue

            # 累积句子
            current_para += line
            if not line.endswith(('。', '！', '？', '!', '?', '.', ';', '；')):
                current_para += '。'  # 补充标点
            sentence_count += 1

            # 判断是否形成段落：2-4句 或 长度达到100-300字符
            if sentence_count >= 2 and len(current_para) >= 100:
                paragraphs.append(current_para)
                current_para = ""
                sentence_count = 0
            elif sentence_count >= 4 or len(current_para) >= 300:
                # 强制换段（避免段落过长）
                paragraphs.append(current_para)
                current_para = ""
                sentence_count = 0

        # 处理剩余内容
        if current_para:
            paragraphs.append(current_para)

        result = '\n\n'.join(paragraphs)
        logger.info(f"Merged {len(lines)} lines into {len(paragraphs)} paragraphs")
        return result

    def _split_into_paragraphs(self, text: str) -> str:
        """拆分长文本墙为合理段落

        策略：按句子分割，每2-3句为一段

        Args:
            text: 长文本

        Returns:
            分段后的文本
        """
        # 按句子结束标点分割
        pattern = r'([。！？!?]+)'
        parts = re.split(pattern, text)

        # 重新组合句子（文本 + 标点）
        sentences = []
        for i in range(0, len(parts) - 1, 2):
            if parts[i].strip():
                sentence = parts[i].strip() + (parts[i + 1] if i + 1 < len(parts) else '')
                sentences.append(sentence)

        # 处理最后一个片段（可能没有标点）
        if len(parts) % 2 == 1 and parts[-1].strip():
            sentences.append(parts[-1].strip())

        # 按2-3句分组形成段落
        paragraphs = []
        current_para = ""
        sentence_count = 0

        for sentence in sentences:
            current_para += sentence
            sentence_count += 1

            # 每2-3句换段，或长度超过250字符
            if sentence_count >= 2 and len(current_para) >= 100:
                paragraphs.append(current_para)
                current_para = ""
                sentence_count = 0
            elif sentence_count >= 3 or len(current_para) >= 250:
                paragraphs.append(current_para)
                current_para = ""
                sentence_count = 0

        # 处理剩余内容
        if current_para:
            paragraphs.append(current_para)

        result = '\n\n'.join(paragraphs)
        logger.info(f"Split {len(sentences)} sentences into {len(paragraphs)} paragraphs")
        return result
