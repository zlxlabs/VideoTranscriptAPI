"""协调器模块 - 场景路由和统一入口"""

import contextvars
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from typing import Dict, List, Optional, Any, Union
from dataclasses import asdict

from ..utils.logging import setup_logger
from ..utils.logging.usage_recorder import UsageRecorder
from ..utils.llm_status import CalibrationStatus, ChaptersStatus, SummaryStatus
from .core.config import LLMConfig
from .core.llm_client import LLMClient
from .core.key_info_extractor import KeyInfoExtractor
from .core.speaker_inferencer import SpeakerInferencer
from .core.usage_context import set_context
from .validators.unified_quality_validator import UnifiedQualityValidator
from .processors.plain_text_processor import PlainTextProcessor
from .processors.speaker_aware_processor import SpeakerAwareProcessor
from .processors.summary_processor import (
    SummaryProcessor,
    SummaryResult,
    effective_min_summary_threshold,
)
from .processors.chapters_processor import (
    ChaptersProcessor,
    ChaptersResult,
    has_usable_chapter_anchors,
)
from .processors.share_card_processor import ShareCardProcessor, ShareCardResult

logger = setup_logger(__name__)


def _artifact_input_fingerprint(envelope: Dict[str, Any]) -> str:
    """Hash a versioned input envelope with deterministic JSON and exact text.

    Dict key order is ignored, list order and every string character are kept.
    The returned SHA-256 covers the full envelope, not only transcript bytes.
    """
    canonical_json = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


class LLMCoordinator:
    """LLM 处理协调器

    负责场景路由，统一入口接口，集成两个处理器
    """

    def __init__(
        self,
        config_dict: dict,
        cache_dir: str,
        media_cache_manager,
        usage_recorder: Optional[UsageRecorder] = None,
    ):
        """初始化协调器

        Args:
            config_dict: 完整的配置字典
            cache_dir: 调用方仍传入的存储目录。关键信息不再写入该目录。
            media_cache_manager: 媒体缓存（说话人映射只认这一份）。必传，不得为 None。
            usage_recorder: 可选的 LLM 用量记录器实例；由运行时显式注入。
        """
        if media_cache_manager is None:
            raise TypeError("media_cache_manager is required")
        # 保存完整配置字典
        self.config_dict = config_dict
        self.usage_recorder = usage_recorder

        # 创建配置对象
        self.config = LLMConfig.from_dict(config_dict)

        # 创建核心组件
        self.llm_client = LLMClient(
            api_key=self.config.api_key,
            base_url=self.config.base_url,
            max_retries=self.config.max_retries,
            retry_delay=self.config.retry_delay,
            config=config_dict,  # 传递完整配置，以便读取 JSON 输出模式等设置
            usage_recorder=usage_recorder,
        )

        self.key_info_extractor = KeyInfoExtractor(
            llm_client=self.llm_client,
            model=self.config.key_info_model or self.config.calibrate_model,
            reasoning_effort=self.config.key_info_reasoning_effort,
        )

        self.speaker_inferencer = SpeakerInferencer(
            llm_client=self.llm_client,
            cache_manager=media_cache_manager,
            model=self.config.speaker_model or self.config.calibrate_model,
            reasoning_effort=self.config.speaker_reasoning_effort,
            samples_per_speaker=self.config.speaker_samples_per_speaker,
            max_chars_per_speaker=self.config.speaker_max_chars_per_speaker,
            context_dialogs=self.config.speaker_context_dialogs,
            confidence_threshold=self.config.speaker_confidence_threshold,
            max_total_sample_chars=self.config.speaker_max_total_sample_chars,
        )

        self.quality_validator = UnifiedQualityValidator(
            llm_client=self.llm_client,
            model=self.config.validator_model or self.config.calibrate_model,
            reasoning_effort=self.config.validator_reasoning_effort,
            score_weights=self.config.quality_score_weights,
            overall_score_threshold=self.config.overall_score_threshold,
            minimum_single_score=self.config.minimum_single_score,
        )

        # 创建处理器
        self.plain_text_processor = PlainTextProcessor(
            config=self.config,
            llm_client=self.llm_client,
            key_info_extractor=self.key_info_extractor,
            quality_validator=self.quality_validator,
        )

        self.speaker_aware_processor = SpeakerAwareProcessor(
            config=self.config,
            llm_client=self.llm_client,
            key_info_extractor=self.key_info_extractor,
            speaker_inferencer=self.speaker_inferencer,
            quality_validator=self.quality_validator,
        )

        # 创建总结处理器
        self.summary_processor = SummaryProcessor(
            llm_client=self.llm_client,
            config=self.config,
        )

        # 章节梗概处理器（阶段三；与 summary 对称的诚实状态模型）
        self.chapters_processor = ChaptersProcessor(
            llm_client=self.llm_client,
            config=self.config,
        )

        # 分享卡片文案处理器（og 大图卡片，卡 A；总结成功后的一次小调用，
        # 模型复用 summary_model 配置，失败隔离不影响任务终态）
        self.share_card_processor = ShareCardProcessor(
            llm_client=self.llm_client,
            config=self.config,
        )

        logger.info("LLM Coordinator initialized successfully with summary support")

    def process(
        self,
        content: Union[str, List[Dict]],
        title: str,
        author: str = "",
        description: str = "",
        platform: str = "",
        media_id: str = "",
        skip_summary: bool = False,
        skip_calibration: bool = False,
        speaker_count_hint: Optional[int] = None,
        infer_speaker_names: bool = True,
        contradiction_scan: Optional[bool] = None,
        skip_chapters: bool = False,
        timeline_segments: Optional[List[Dict]] = None,
        timeline_segments_kind: Optional[str] = None,
        publication_guard=nullcontext,
        *,
        expected_files_loc: Optional[str],
        use_speaker_recognition: bool,
    ) -> Dict:
        """处理文本（统一入口）

        Args:
            content: 文本内容（纯文本或对话列表）
            title: 视频标题
            author: 作者
            description: 描述
            platform: 平台标识
            media_id: 媒体 ID
            skip_summary: 是否跳过总结生成（重新校对场景使用；跳过时 summary_status
                保持 None——"本轮未尝试"，由下游合并语义保留旧值）
            skip_calibration: 是否跳过 LLM 校对（processing_options.calibrate=False
                时为 True）。跳过时不发起校对相关 LLM 调用，只做本地格式化/保留说话人
                标注，calibration_status 统一标记为 DISABLED（"用户主动关闭"，区别于
                NONE"尝试但失败"）。
            speaker_count_hint: 调用方已知的说话人数量，提供时直接覆盖
                _extract_speaker_count() 的自动推断结果（codex-review R5 #3）。
                用途：分层缓存"只补总结"场景——为避免重跑说话人分块校对，
                content 会被强制降级为纯文本（transcription_data=None），此时
                _extract_speaker_count() 只能按纯文本判定为单说话人（返回 0），
                即便原始内容其实有多个说话人，导致总结用错单说话人 Prompt、
                丢失结构化对话语境。调用方（llm_ops._handle_llm_task）从缓存的
                llm_processed.json 里读出真实说话人数回传，None 表示"没有更优信息，
                按自动推断走"，不影响其余调用方（保持向后兼容）。
            contradiction_scan: 任务级语义矛盾扫描开关；None 继承全局配置。
            skip_chapters: 是否跳过章节生成（processing_options.chapters=False 或
                分层缓存层已满足时为 True）。跳过时 chapters_status 保持 None——
                "本轮未尝试"，由下游合并语义保留旧值。
            timeline_segments: 章节输入（dialogs 或原始 segments 列表）。由
                llm_ops 按输入梯度解析后传入，保持 llm/ 包不依赖 cache 读盘。
                None/空时 processor 会诚实返回 SKIPPED_NO_TIMELINE。
            timeline_segments_kind: timeline_segments 的真实来源标签（调用方
                已解析的事实，如 ``cached_dialogs`` / ``segments``）。标签会原样
                写进 llm_chapters.json 的 source.kind，notes reader 据此精确复现
                同一份锚点数据，缺失才默认按原始 segments 形态处理。

        Returns:
            处理结果字典:
            {
                "calibrated_text": str,        # 校对后的文本
                "summary_text": Optional[str], # 总结文本（新增）
                "share_card": Optional[dict],  # 分享卡片文案（仅本轮总结 GENERATED 后；
                                               # 形如 {"version": 1, "headline": str,
                                               # "points": [str, ...], "generated_at": str}）
                "share_card_error": Optional[str],  # 卡片失败原因（card 为 None 时非空，
                                               # 供 llm_ops 连同 task_id 记 error 日志）
                "key_info": dict,              # 关键信息
                "stats": dict,                 # 统计信息（含 chapters / chapters_status）
                "structured_data": dict,       # 结构化数据（仅有说话人）
            }
        """
        logger.info(
            f"Processing content for: {title} "
            f"(skip_summary={skip_summary}, skip_calibration={skip_calibration}, "
            f"skip_chapters={skip_chapters})"
        )

        # 获取模型配置（敏感词降级由 llm-compat 自动处理）
        selected_models = self.config.get_models()
        calibration_processor_content = content
        if isinstance(content, dict) and "segments" in content:
            calibration_processor_content = content.get("segments", [])

        # Freeze the exact arguments handed to calibration before a processor
        # can mutate structured input or later stages can observe changed state.
        calibration_envelope = {
            "schema_version": "artifact-input-v1",
            "layer": "calibration",
            "content": calibration_processor_content,
            "title": title,
            "author": author,
            "description": description,
            "platform": platform,
            "media_id": media_id,
            "options": {
                "skip_calibration": skip_calibration,
                "infer_speaker_names": infer_speaker_names,
                "contradiction_scan": contradiction_scan,
                "selected_models": selected_models,
            },
        }
        calibration_source_fingerprint = _artifact_input_fingerprint(
            calibration_envelope
        )

        # 步骤 2: 校对处理（路由到对应处理器）
        logger.info("Step 1/2: Calibration processing")

        # 用 contextvar 标记当前处理阶段为 calibration，供 LLM 调用链路末端的
        # token 用量审计记录使用（跨 ThreadPoolExecutor 需 processor 内部显式
        # copy_context 传播，见 plain_text_processor.py / speaker_aware_processor.py）
        with set_context(stage="calibration"):
            calibration_result = self._route_to_calibration_processor(
                content=content,
                title=title,
                author=author,
                description=description,
                platform=platform,
                media_id=media_id,
                selected_models=selected_models,
                skip_calibration=skip_calibration,
                infer_speaker_names=infer_speaker_names,
                contradiction_scan=contradiction_scan,
                publication_guard=publication_guard,
                expected_files_loc=expected_files_loc,
                use_speaker_recognition=use_speaker_recognition,
            )

        # 提取校对文本和说话人信息
        calibrated_text = calibration_result.get("calibrated_text", "")
        if speaker_count_hint is not None:
            # 调用方提供了更可靠的说话人数（见上方参数文档），跳过自动推断——
            # content 在"只补总结"场景下已被强制降级为纯文本，自动推断在这里
            # 必然得到 0（误判为单说话人），必须以调用方回传的真实值为准。
            speaker_count = speaker_count_hint
            logger.debug(f"Using caller-provided speaker_count_hint: {speaker_count}")
        else:
            speaker_count = self._extract_speaker_count(content, calibration_result)

        # 步骤 3/3.5/4: 总结(+分享卡片) 与 章节 梗概生成。两分支互相独立
        # （chapters 只依赖时间轴锚点，不依赖 summary_text），都未被跳过时并行
        # 执行；summary_status/chapters_status 为 None 表示"本轮未尝试"（仅
        # 跳过场景），下游据此保留上一轮的状态，不误覆盖 GENERATED/FAILED 等。
        summary_text = None
        summary_status: Optional[SummaryStatus] = None
        summary_artifact_source = None
        share_card: Optional[Dict[str, Any]] = None
        share_card_error: Optional[str] = None
        chapters_list: List[Dict[str, Any]] = []
        chapters_status: Optional[ChaptersStatus] = None
        chapters_fingerprint: Optional[str] = None
        chapters_segment_count: int = 0
        chapters_error: Optional[str] = None
        chapters_source_kind: Optional[str] = None

        # 并行启动前在主线程备好两分支各自的只读输入（envelope 指纹、chapters
        # 锚点解析），工作线程内不再读写共享可变状态。
        branch_transcription_data = None
        branch_summary_fingerprint = None
        if not skip_summary:
            branch_transcription_data = self._extract_transcription_data(content)
            branch_summary_fingerprint = _artifact_input_fingerprint(
                {
                    "schema_version": "artifact-input-v1",
                    "layer": "summary",
                    "text": calibrated_text,
                    "title": title,
                    "author": author,
                    "description": description,
                    "speaker_count": speaker_count,
                    "transcription_data": branch_transcription_data,
                    "selected_models": selected_models,
                }
            )
        branch_chapters_input = None
        branch_chapters_source_kind = None
        if not skip_chapters:
            # notes_anchor_kind_truth: source.kind 必须是「实际喂给 chapters 的
            # 锚点数据」的真实来源，而不是「入参长什么样」。调用方 llm_ops 按输入
            # 梯度解析种子时已经知道它是缓存 dialogs 还是原始 segments，这里直接
            # 采用调用方的事实；本轮 structured dialogs 覆盖种子时改写为 dialogs。
            # 两者都是真实锚点，notes reader 才能据此精确复现（#227）。
            branch_chapters_input = timeline_segments
            branch_chapters_source_kind = (
                (timeline_segments_kind or "segments") if timeline_segments else "none"
            )
            if (
                not has_usable_chapter_anchors(branch_chapters_input)
                and isinstance(calibration_processor_content, list)
                and has_usable_chapter_anchors(calibration_processor_content)
            ):
                branch_chapters_input = calibration_processor_content
                branch_chapters_source_kind = "segments"
            structured_for_chapters = calibration_result.get("structured_data")
            if isinstance(structured_for_chapters, dict):
                dialogs = structured_for_chapters.get("dialogs")
                if isinstance(dialogs, list) and dialogs:
                    if has_usable_chapter_anchors(dialogs) or not branch_chapters_input:
                        branch_chapters_input = dialogs
                        branch_chapters_source_kind = "dialogs"

        def _summary_branch(transcription_data, source_fingerprint) -> None:
            """Branch A: summary, then share card when GENERATED (mirrors the
            former serial step 2/3.5 blocks; share card keeps its synchronous
            same-round contract; helper-absorbed exceptions -> FAILED/error)."""
            nonlocal summary_text, summary_status, summary_artifact_source
            nonlocal share_card, share_card_error
            logger.info("Step 2/2: Summary generation")
            with set_context(stage="summary"):
                summary_result = self._generate_summary_if_needed(
                    text=calibrated_text,
                    title=title,
                    author=author,
                    description=description,
                    speaker_count=speaker_count,
                    transcription_data=transcription_data,
                    selected_models=selected_models,
                )
            summary_text = summary_result.text
            summary_status = summary_result.status
            if summary_status == SummaryStatus.GENERATED:
                summary_generation_kind = "llm"
            elif summary_status == SummaryStatus.SKIPPED_SHORT:
                summary_generation_kind = "copied_calibration"
            else:
                summary_generation_kind = "unknown"
            summary_artifact_source = {
                "recipe_version": "summary-v1",
                "source_fingerprint": source_fingerprint,
                "generation_kind": summary_generation_kind,
                "requested_model": selected_models.get("summary_model", "unknown"),
            }
            if summary_status == SummaryStatus.GENERATED and summary_text:
                with set_context(stage="share_card"):
                    share_card_result = self._generate_share_card_if_needed(
                        summary_text=summary_text,
                        title=title,
                        author=author,
                        platform=platform,
                        selected_models=selected_models,
                    )
                share_card = share_card_result.card
                share_card_error = share_card_result.error

        def _chapters_branch(chapters_input, source_kind) -> None:
            """Branch B: chapters generation (former serial step 4 block);
            exceptions stay contained inside _generate_chapters_if_needed."""
            nonlocal chapters_list, chapters_status, chapters_fingerprint
            nonlocal chapters_segment_count, chapters_error, chapters_source_kind
            logger.info("Step 3/3: Chapters generation")
            with set_context(stage="chapters"):
                chapters_result = self._generate_chapters_if_needed(
                    segments=chapters_input,
                    title=title,
                    author=author,
                    description=description,
                    selected_models=selected_models,
                )
            chapters_status = chapters_result.status
            chapters_fingerprint = chapters_result.fingerprint
            chapters_segment_count = chapters_result.segment_count
            chapters_error = chapters_result.error
            chapters_source_kind = source_kind
            if chapters_status == ChaptersStatus.GENERATED:
                chapters_list = [asdict(ch) for ch in chapters_result.chapters]

        if skip_summary:
            logger.info("Step 2/2: Summary generation SKIPPED (skip_summary=True)")
        if skip_chapters:
            logger.info("Step 3/3: Chapters generation SKIPPED (skip_chapters=True)")

        if not skip_summary and not skip_chapters:
            # 双分支并行：worker 线程不继承 contextvars（task_id/stage 审计
            # 上下文），每分支各自 copy_context 显式传播（同 plain_text_processor
            # .py）。with 退出前两个 future 均已收敛，分支内异常互不传播。
            with ThreadPoolExecutor(max_workers=2) as executor:
                summary_future = executor.submit(
                    contextvars.copy_context().run,
                    _summary_branch,
                    branch_transcription_data,
                    branch_summary_fingerprint,
                )
                chapters_future = executor.submit(
                    contextvars.copy_context().run,
                    _chapters_branch,
                    branch_chapters_input,
                    branch_chapters_source_kind,
                )
                summary_future.result()
                chapters_future.result()
        elif not skip_summary:
            # 单分支轮次：不开线程池，原地同步执行，行为与既有串行一致
            _summary_branch(branch_transcription_data, branch_summary_fingerprint)
        elif not skip_chapters:
            _chapters_branch(branch_chapters_input, branch_chapters_source_kind)

        # 步骤 5: 合并结果
        # calibration_status/calibration_stats 统一提升到 stats 顶层：
        # - 纯文本路径：calibration_status 与统计字段(total_segments 等)本来就在 stats 顶层
        # - 结构化路径：calibration_status 与统计字段都嵌在 stats["calibration_stats"] 里
        # 这里做一次归一化，让下游（llm_ops/cache_manager/模板）只需读 stats["calibration_status"]
        # 和 stats["calibration_stats"] 两个统一位置，不用关心是哪条路径产出的。
        calibration_stats_raw = calibration_result.get("stats", {})
        calibration_status = calibration_stats_raw.get("calibration_status")
        calibration_stats_detail = calibration_stats_raw.get("calibration_stats")
        if calibration_status is None and calibration_stats_detail:
            calibration_status = calibration_stats_detail.get("calibration_status")

        if calibration_status == CalibrationStatus.FULL:
            calibration_generation_kind = "llm"
        elif calibration_status == CalibrationStatus.PARTIAL:
            calibration_generation_kind = "mixed_llm_and_fallback"
        elif calibration_status == CalibrationStatus.NONE:
            calibration_generation_kind = "formatted_fallback"
        elif calibration_status == CalibrationStatus.DISABLED:
            calibration_generation_kind = "disabled_local_format"
        else:
            calibration_generation_kind = "unknown"

        if calibration_stats_detail is None and "total_segments" in calibration_stats_raw:
            # 纯文本路径的统计字段是扁平的，这里合成一份 nested 视图，
            # 使 llm_status.json / 通知警告 / 模板渲染可以统一从 calibration_stats 读取
            calibration_stats_detail = {
                "total_segments": calibration_stats_raw.get("total_segments"),
                "calibrated_segments": calibration_stats_raw.get("calibrated_segments"),
                "fallback_segments": calibration_stats_raw.get("fallback_segments"),
                "low_quality_segments": calibration_stats_raw.get("low_quality_segments"),
            }

        return {
            "calibrated_text": calibrated_text,
            "summary_text": summary_text,
            "share_card": share_card,
            "share_card_error": share_card_error,
            "key_info": calibration_result.get("key_info"),
            "stats": {
                **calibration_stats_raw,
                "summary_length": len(summary_text) if summary_text else 0,
                "calibration_status": calibration_status,
                "calibration_stats": calibration_stats_detail,
                "summary_status": summary_status,
                "chapters": chapters_list,
                "chapters_status": chapters_status,
                "chapters_fingerprint": chapters_fingerprint,
                "chapters_segment_count": chapters_segment_count,
                "chapters_error": chapters_error,
                "chapters_source_kind": chapters_source_kind,
            },
            "structured_data": calibration_result.get("structured_data"),
            "models_used": selected_models,
            "artifact_sources": {
                "calibration": {
                    "recipe_version": "calibration-v1",
                    "source_fingerprint": calibration_source_fingerprint,
                    "generation_kind": calibration_generation_kind,
                    "requested_model": selected_models.get("calibrate_model", "unknown"),
                },
                **(
                    {"summary": summary_artifact_source}
                    if summary_artifact_source is not None
                    else {}
                ),
            },
        }

    def _route_to_calibration_processor(
        self,
        content: Union[str, List[Dict]],
        title: str,
        author: str,
        description: str,
        platform: str,
        media_id: str,
        selected_models: Dict,
        skip_calibration: bool = False,
        infer_speaker_names: bool = True,
        contradiction_scan: Optional[bool] = None,
        publication_guard=nullcontext,
        *,
        expected_files_loc: Optional[str],
        use_speaker_recognition: bool,
    ) -> Dict:
        """路由到对应的校对处理器

        Args:
            content: 文本内容（纯文本或对话列表）
            title: 视频标题
            author: 作者
            description: 描述
            platform: 平台标识
            media_id: 媒体 ID
            selected_models: 选定的模型
            skip_calibration: 是否跳过 LLM 校对，透传给具体处理器

        Returns:
            校对结果字典
        """
        if isinstance(content, str):
            # 纯文本 - 使用 PlainTextProcessor
            logger.debug("Routing to PlainTextProcessor")
            return self.plain_text_processor.process(
                text=content,
                title=title,
                author=author,
                description=description,
                platform=platform,
                media_id=media_id,
                selected_models=selected_models,
                skip_calibration=skip_calibration,
                publication_guard=publication_guard,
            )
        elif isinstance(content, list):
            # 对话列表 - 使用 SpeakerAwareProcessor
            logger.debug(f"Routing to SpeakerAwareProcessor (dialog count: {len(content)})")
            return self.speaker_aware_processor.process(
                dialogs=content,
                title=title,
                author=author,
                description=description,
                platform=platform,
                media_id=media_id,
                selected_models=selected_models,
                skip_calibration=skip_calibration,
                infer_speaker_names=infer_speaker_names,
                contradiction_scan=contradiction_scan,
                publication_guard=publication_guard,
                expected_files_loc=expected_files_loc,
                use_speaker_recognition=use_speaker_recognition,
            )
        elif isinstance(content, dict):
            # 如果传入字典，尝试提取 segments 字段
            if "segments" in content:
                logger.warning(
                    "Received dict with 'segments' key. Extracting segments list. "
                    "Please pass segments directly instead of the full dict."
                )
                segments = content.get("segments", [])
                return self.speaker_aware_processor.process(
                    dialogs=segments,
                    title=title,
                    author=author,
                    description=description,
                    platform=platform,
                    media_id=media_id,
                    selected_models=selected_models,
                    skip_calibration=skip_calibration,
                    infer_speaker_names=infer_speaker_names,
                    contradiction_scan=contradiction_scan,
                    publication_guard=publication_guard,
                    expected_files_loc=expected_files_loc,
                    use_speaker_recognition=use_speaker_recognition,
                )
            else:
                raise ValueError(
                    f"Unsupported content type: dict without 'segments' key. "
                    f"Available keys: {list(content.keys())}"
                )
        else:
            raise ValueError(
                f"Unsupported content type: {type(content)}. "
                f"Expected str (plain text) or list (dialogs)."
            )

    def _extract_speaker_count(
        self,
        content: Union[str, List[Dict]],
        calibration_result: Dict,
    ) -> int:
        """提取说话人数量

        Args:
            content: 原始内容
            calibration_result: 校对结果

        Returns:
            说话人数量（0 表示单说话人，>= 2 表示多说话人）
        """
        # 纯文本 → 单说话人
        if isinstance(content, str):
            return 0

        # 有说话人 → 从结果中提取
        structured_data = calibration_result.get("structured_data", {})
        speaker_mapping = structured_data.get("speaker_mapping", {})
        speaker_count = len(speaker_mapping)

        logger.debug(f"Detected speaker count: {speaker_count}")
        return speaker_count

    def _extract_transcription_data(
        self,
        content: Union[str, List[Dict]],
    ) -> Optional[Dict]:
        """提取原始转录数据（用于辅助总结）

        Args:
            content: 原始内容

        Returns:
            转录数据字典（如果是有说话人文本）
        """
        if isinstance(content, list):
            # 有说话人 → 构建 transcription_data
            return {"segments": content}
        else:
            return None

    def _generate_chapters_if_needed(
        self,
        segments: Optional[List[Dict]],
        title: str,
        author: str,
        description: str,
        selected_models: Dict,
    ) -> ChaptersResult:
        """Generate chapter outline when timeline segments are available.

        Input resolution (dialogs vs raw segments) is the caller's job
        (llm_ops input gradient); this method only invokes ChaptersProcessor
        and maps exceptions to FAILED so the pipeline never crashes.

        Args:
            segments: Timeline list (dialogs or segments); may be None/empty.
            title: Video title.
            author: Author / channel.
            description: Video description.
            selected_models: Model selection dict (may include chapters_model).

        Returns:
            ChaptersResult with honest status (GENERATED / SKIPPED_* / FAILED).
        """
        try:
            result = self.chapters_processor.process(
                segments=segments,
                title=title,
                author=author,
                description=description,
                selected_models=selected_models,
            )
            logger.info(
                f"Chapters generation finished: status={result.status}, "
                f"count={len(result.chapters)}, segments={result.segment_count}"
            )
            return result
        except Exception as e:
            logger.error(f"Chapters generation failed: {e}", exc_info=True)
            return ChaptersResult(
                chapters=[],
                status=ChaptersStatus.FAILED,
                error=str(e),
                fingerprint=None,
                segment_count=0,
            )

    def _generate_summary_if_needed(
        self,
        text: str,
        title: str,
        author: str,
        description: str,
        speaker_count: int,
        transcription_data: Optional[Dict],
        selected_models: Dict,
    ) -> SummaryResult:
        """生成总结（如果需要）

        Args:
            text: 校对后的文本
            title: 视频标题
            author: 作者
            description: 描述
            speaker_count: 说话人数量
            transcription_data: 原始转录数据
            selected_models: 选定的模型

        Returns:
            SummaryResult: text 为 None 时通过 status 区分是"文本过短跳过"
            还是"生成失败"，不再用裸 None 二义（详见 SummaryResult 定义）。

        Note:
            这里的长度预检是对 SummaryProcessor 内部同一检查的前置优化
            （避免不必要的函数调用/日志），SummaryProcessor.process() 本身
            仍保留完整检查作为独立调用时的兜底，两者判定口径一致。
        """
        # 检查长度阈值（与 SummaryProcessor.process() 内部检查口径一致）
        min_summary_threshold = effective_min_summary_threshold(self.config)
        if len(text) < min_summary_threshold:
            logger.info(
                f"Text too short for summary: {len(text)} < {min_summary_threshold}"
            )
            return SummaryResult(text=None, status=SummaryStatus.SKIPPED_SHORT)

        # 调用总结处理器
        logger.info(f"Generating summary (text length: {len(text)}, speaker_count: {speaker_count})")

        try:
            result = self.summary_processor.process(
                text=text,
                title=title,
                author=author,
                description=description,
                speaker_count=speaker_count,
                transcription_data=transcription_data,
                selected_models=selected_models,
            )

            if result.text:
                logger.info(f"Summary generated successfully (length: {len(result.text)})")
            else:
                logger.warning(f"Summary generation did not produce text (status={result.status})")

            return result

        except Exception as e:
            logger.error(f"Summary generation failed: {e}", exc_info=True)
            return SummaryResult(text=None, status=SummaryStatus.FAILED)

    def _generate_share_card_if_needed(
        self,
        *,
        summary_text: str,
        title: str,
        author: str,
        platform: str,
        selected_models: Dict,
    ) -> ShareCardResult:
        """Generate share-card copy right after a GENERATED summary round.

        Input gate (GENERATED + non-empty summary) is the caller's job;
        this method only invokes ShareCardProcessor and, mirroring
        _generate_chapters_if_needed, contains any unexpected exception so
        a share-card failure can never flip the task's terminal status.

        Args:
            summary_text: This round's generated summary body.
            title: Video title.
            author: Author / channel.
            platform: Platform identifier.
            selected_models: Model selection dict (summary_model reuse).

        Returns:
            ShareCardResult with card=None + error reason on failure.
        """
        try:
            result = self.share_card_processor.process(
                summary_text=summary_text,
                title=title,
                author=author,
                platform=platform,
                selected_models=selected_models,
            )
            if result.error:
                logger.warning(
                    f"Share card generation did not produce a card: {result.error}"
                )
            return result
        except Exception as e:
            logger.error(f"Share card generation failed: {e}", exc_info=True)
            return ShareCardResult(card=None, error=f"{type(e).__name__}: {e}")
