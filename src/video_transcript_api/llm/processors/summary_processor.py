"""Content summary processor with budget-aware generation and compression retry."""

from dataclasses import dataclass
from typing import Dict, Optional

from ...i18n import get_language
from ...utils.logging import setup_logger
from ...utils.llm_status import SummaryStatus
from ..core.config import LLMConfig
from ..core.llm_client import LLMClient, LLMResponse, LLMUsage
from ..llm import LLMTruncatedError
from ..core.summary_budget import (
    SummaryBudget,
    compute_summary_budget,
    resolve_summary_max_tokens,
)
from ..prompts import en as en_prompts
from ..prompts.localized import (
    build_summary_user_prompt,
    is_english,
    length_budget_coefficient,
    summary_system_prompt,
)
from ..utils.language_detector import detect_language

logger = setup_logger(__name__)


def effective_min_summary_threshold(config: LLMConfig) -> int:
    """Return the configured minimum transcript length for the current output language."""
    return int(config.min_summary_threshold * length_budget_coefficient())


_SUMMARY_BUDGET_RETRY_SUFFIX = (
    "警告：你上一次的输出字数为 {actual_len} 字，超过了篇幅上限 {hard_cap} 字。"
    "请在保留全部信息点的前提下压缩篇幅，不得超过 {hard_cap} 字。"
)

_SUMMARY_TRUNCATION_RETRY_SUFFIX = (
    "警告：你上一次的输出可能因 token 预算限制被截断（未完成）。"
    "请在保留全部信息点的前提下重新生成完整总结，不得超过 {hard_cap} 字。"
)


@dataclass(frozen=True)
class SummaryResult:
    """总结生成结果："诚实状态模型"的载体。

    取代过去裸 Optional[str] 返回值：过去"文本过短跳过"和"LLM 异常/输出过短失败"
    都返回 None，下游完全无法区分，最终表现为"总结处理中..."永久占位。
    现在通过 status 显式区分三种终态，text 仅在 status == GENERATED 时非空。
    """

    text: Optional[str]
    status: SummaryStatus


class SummaryProcessor:
    """内容总结处理器

    职责：
    - 生成视频内容的文本总结
    - 根据说话人数量选择合适的 System Prompt
    - 处理长度检查和降级
    """

    def __init__(
        self,
        llm_client: LLMClient,
        config: LLMConfig,
    ):
        """初始化总结处理器

        Args:
            llm_client: LLM 客户端（含智能重试）
            config: LLM 配置对象
        """
        self.llm_client = llm_client
        self.config = config

        logger.info("SummaryProcessor initialized")

    def process(
        self,
        text: str,
        title: str,
        author: str = "",
        description: str = "",
        speaker_count: int = 0,
        transcription_data: Optional[Dict] = None,
        selected_models: Optional[Dict] = None,
    ) -> SummaryResult:
        """生成文本总结

        Args:
            text: 待总结的文本（通常是校对后的文本）
            title: 视频标题
            author: 作者/频道
            description: 视频描述
            speaker_count: 说话人数量（0 或 1 表示单说话人，>= 2 表示多说话人）
            transcription_data: 原始转录数据（可选，用于辅助分析）
            selected_models: 选定的模型配置（可选，来自风险检测）

        Returns:
            SummaryResult: text 与 status 的组合。
                - 原文过短: text=None, status=SKIPPED_SHORT（正常路径，非失败）
                - LLM 异常或输出过短/为空: text=None, status=FAILED
                - 成功: text=摘要文本, status=GENERATED

        Raises:
            不抛出异常，出错时返回 status=FAILED 的 SummaryResult
        """
        # 步骤 1: 长度检查
        min_summary_threshold = effective_min_summary_threshold(self.config)
        if len(text) < min_summary_threshold:
            logger.info(
                f"Text too short for summary: {len(text)} < {min_summary_threshold}"
            )
            return SummaryResult(text=None, status=SummaryStatus.SKIPPED_SHORT)

        logger.info(
            f"Generating summary for text (length: {len(text)}, speaker_count: {speaker_count})"
        )

        try:
            # 步骤 2: 选择模型
            if selected_models:
                model = selected_models.get("summary_model", self.config.summary_model)
                reasoning_effort = selected_models.get(
                    "summary_reasoning_effort",
                    self.config.summary_reasoning_effort,
                )
            else:
                model = self.config.summary_model
                reasoning_effort = self.config.summary_reasoning_effort

            # 步骤 3: 选择 System Prompt
            system_prompt = self._select_system_prompt(speaker_count)

            # 步骤 4: 篇幅预算（prompt / max_tokens / 后验校验共用）
            budget = compute_summary_budget(
                len(text),
                self.config.summary_budget,
                coefficient=length_budget_coefficient(),
            )
            sent_max_tokens = resolve_summary_max_tokens(budget, reasoning_effort)

            user_prompt = build_summary_user_prompt(
                transcript=text,
                video_title=title,
                author=author,
                description=description,
                budget_target_min=budget.target_min,
                budget_target_max=budget.target_max,
                budget_hard_cap=budget.hard_cap,
            )

            min_len = max(50, budget.floor)
            first_truncated = False
            first_response: Optional[LLMResponse] = None
            try:
                first_response = self._call_summary_llm(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    reasoning_effort=reasoning_effort,
                    max_tokens=sent_max_tokens,
                )
            except LLMTruncatedError as trunc_exc:
                logger.warning(f"LLM-TRUNCATED: first summary call: {trunc_exc}")
                first_truncated = True

            if first_response is not None:
                first_truncated = first_truncated or self._is_truncated(
                    sent_max_tokens, first_response.usage
                )
                working_text = self._candidate_text(
                    first_response, sent_max_tokens=sent_max_tokens, min_len=min_len
                )
            else:
                working_text = None

            if first_truncated:
                retry_text = self._retry_after_truncation(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    reasoning_effort=reasoning_effort,
                    sent_max_tokens=sent_max_tokens,
                    budget=budget,
                    min_len=min_len,
                )
                if retry_text is None:
                    logger.warning(
                        "summary_truncated_failed: first truncated and retry did not recover"
                    )
                    return SummaryResult(text=None, status=SummaryStatus.FAILED)
                working_text = retry_text
            elif working_text is None:
                # The protocol cannot identify every incomplete answer; the same
                # character floor is the model-independent post-hoc quality gate.
                logger.warning(
                    "summary_below_floor: "
                    f"actual={len(first_response.text) if first_response.text else 0} "
                    f"floor={min_len} target_min={budget.target_min} attempt=1"
                )
                retry_text = self._retry_after_truncation(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    reasoning_effort=reasoning_effort,
                    sent_max_tokens=sent_max_tokens,
                    budget=budget,
                    min_len=min_len,
                )
                if retry_text is None:
                    return SummaryResult(text=None, status=SummaryStatus.FAILED)
                working_text = retry_text

            if len(working_text) <= budget.hard_cap:
                logger.info(f"Summary generated successfully (length: {len(working_text)})")
                return self._result_for_text(working_text, min_len=min_len)

            retry_suffix = (
                en_prompts.SUMMARY_BUDGET_RETRY_SUFFIX
                if is_english()
                else _SUMMARY_BUDGET_RETRY_SUFFIX
            ).format(
                actual_len=len(working_text),
                hard_cap=budget.hard_cap,
            )
            retry_prompt = f"{user_prompt}\n\n{retry_suffix}"
            retry_text: Optional[str] = None
            retry_length = 0
            try:
                retry_response = self._call_summary_llm(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=retry_prompt,
                    reasoning_effort=reasoning_effort,
                    max_tokens=sent_max_tokens,
                )
                if self._is_truncated(sent_max_tokens, retry_response.usage):
                    logger.warning(
                        "Summary compression retry truncated, keeping first answer"
                    )
                else:
                    retry_length = len(retry_response.text or "")
                    retry_text = self._candidate_text(
                        retry_response,
                        sent_max_tokens=sent_max_tokens,
                        min_len=min_len,
                    )
            except Exception as retry_exc:
                logger.warning(
                    f"Summary compression retry failed, keeping first answer: {retry_exc}"
                )

            if retry_text and len(retry_text) <= budget.hard_cap:
                logger.info(
                    f"Summary generated after compression retry (length: {len(retry_text)})"
                )
                return self._result_for_text(retry_text, min_len=min_len)

            candidates = [working_text]
            if retry_text:
                candidates.append(retry_text)
            final_text = min(candidates, key=len)

            logger.warning(
                f"summary_over_budget_accepted: first={len(working_text)} "
                f"retry={retry_length} "
                f"hard_cap={budget.hard_cap} accepted={len(final_text)}"
            )
            return self._result_for_text(final_text, min_len=min_len)

        except Exception as e:
            logger.error(f"Summary generation failed: {e}", exc_info=True)
            return SummaryResult(text=None, status=SummaryStatus.FAILED)

    @staticmethod
    def _is_acceptable_length(text: Optional[str], min_len: int) -> bool:
        """Return whether candidate text meets the shared character floor."""
        return bool(text) and len(text) >= min_len

    @classmethod
    def _candidate_text(
        cls,
        response: LLMResponse,
        *,
        sent_max_tokens: Optional[int],
        min_len: int,
    ) -> Optional[str]:
        """Return a complete candidate only when it clears the shared length floor."""
        if cls._is_truncated(sent_max_tokens, response.usage):
            return None
        if not cls._is_acceptable_length(response.text, min_len):
            return None
        return response.text

    @staticmethod
    def _result_for_text(text: str, *, min_len: int) -> SummaryResult:
        """Return GENERATED only when length and output-language gates both pass."""
        if not SummaryProcessor._is_acceptable_length(text, min_len):
            logger.warning(
                f"Summary too short or empty: {len(text) if text else 0} chars; "
                f"minimum={min_len}"
            )
            return SummaryResult(text=None, status=SummaryStatus.FAILED)
        expected_language = "en" if get_language() == "en" else "zh"
        detected_language = detect_language(text) or "zh"
        if detected_language != expected_language:
            logger.error(
                "SUMMARY-LANGUAGE-MISMATCH: "
                f"expected={expected_language} detected={detected_language}"
            )
            return SummaryResult(text=None, status=SummaryStatus.FAILED)
        return SummaryResult(text=text, status=SummaryStatus.GENERATED)

    @staticmethod
    def _is_truncated(
        sent_max_tokens: Optional[int],
        usage: Optional[LLMUsage],
    ) -> bool:
        """Detect token-budget truncation before llm-compat exposes finish_reason."""
        if sent_max_tokens is None:
            return False
        if usage is None or usage.usage_missing:
            return False
        if usage.completion_tokens is None:
            return False
        return usage.completion_tokens >= sent_max_tokens

    def _retry_after_truncation(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        reasoning_effort: Optional[str],
        sent_max_tokens: Optional[int],
        budget: SummaryBudget,
        min_len: int,
    ) -> Optional[str]:
        """Retry once after truncation; truncated text is never returned."""
        retry_suffix = (
            en_prompts.SUMMARY_TRUNCATION_RETRY_SUFFIX
            if is_english()
            else _SUMMARY_TRUNCATION_RETRY_SUFFIX
        ).format(hard_cap=budget.hard_cap)
        retry_prompt = f"{user_prompt}\n\n{retry_suffix}"
        try:
            retry_response = self._call_summary_llm(
                model=model,
                system_prompt=system_prompt,
                user_prompt=retry_prompt,
                reasoning_effort=reasoning_effort,
                max_tokens=sent_max_tokens,
            )
        except LLMTruncatedError as retry_exc:
            logger.warning(f"LLM-TRUNCATED: summary retry still truncated: {retry_exc}")
            return None
        except Exception as retry_exc:
            logger.warning(f"Summary truncation retry failed: {retry_exc}")
            return None

        retry_text = self._candidate_text(
            retry_response, sent_max_tokens=sent_max_tokens, min_len=min_len
        )
        if retry_text is None and not self._is_truncated(
            sent_max_tokens, retry_response.usage
        ):
            logger.warning(
                "summary_below_floor: "
                f"actual={len(retry_response.text) if retry_response.text else 0} "
                f"floor={min_len} target_min={budget.target_min} attempt=2"
            )
        return retry_text

    def _call_summary_llm(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        reasoning_effort: Optional[str],
        max_tokens: Optional[int],
    ) -> LLMResponse:
        return self.llm_client.call(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            reasoning_effort=reasoning_effort,
            task_type="summary",
            max_tokens=max_tokens,
        )

    def _select_system_prompt(self, speaker_count: int) -> str:
        """根据说话人数量与输出语言选择 System Prompt

        Args:
            speaker_count: 说话人数量

        Returns:
            System Prompt 字符串
        """
        if speaker_count >= 2:
            logger.debug("Using multi-speaker summary prompt")
        else:
            logger.debug("Using single-speaker summary prompt")
        return summary_system_prompt(speaker_count)
