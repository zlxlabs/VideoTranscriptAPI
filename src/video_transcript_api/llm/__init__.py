"""
LLM 处理工具模块

包含 LLM API 调用、结构化校对、分段处理、说话人映射等功能。
"""

from .core.config import normalize_reasoning_effort
from .llm import (
    call_llm_api,
    set_default_config,
    get_default_config,
    LLMCallError,
    StructuredResult,
    LLMStats,
    get_llm_stats,
    reset_llm_stats,
    log_llm_stats,
)
from .schemas import (
    CALIBRATION_RESULT_SCHEMA,
    VALIDATION_RESULT_SCHEMA,
    UNIFIED_VALIDATION_SCHEMA,
)
# SPEAKER_MAPPING_SCHEMA 唯一定义在 prompts.schemas；llm.schemas 里的同名
# 导出是对它的 re-export（保留旧导入路径兼容），不是另一份定义
from .prompts.schemas import SPEAKER_MAPPING_SCHEMA
from .prompts import (
    # System prompts
    CALIBRATE_SYSTEM_PROMPT,
    CALIBRATE_SYSTEM_PROMPT_WITH_SPEAKER,
    NOTES_SYSTEM_PROMPT_BASE,
    NOTES_SYSTEM_PROMPT_SPEAKER,
    NOTES_SYSTEM_PROMPT_NO_SPEAKER,
    SUMMARY_SYSTEM_PROMPT_SINGLE_SPEAKER,
    SUMMARY_SYSTEM_PROMPT_MULTI_SPEAKER,
    STRUCTURED_CALIBRATE_SYSTEM_PROMPT,
    VALIDATION_SYSTEM_PROMPT,
    UNIFIED_VALIDATION_SYSTEM_PROMPT,
    SPEAKER_INFERENCE_SYSTEM_PROMPT,
    # User prompt builders
    build_calibrate_user_prompt,
    build_summary_user_prompt,
    build_structured_calibrate_user_prompt,
    build_validation_user_prompt,
    build_unified_validation_user_prompt,
    build_speaker_inference_user_prompt,
    build_notes_user_prompt,
)

# 新架构模块
from .coordinator import LLMCoordinator
from .core import (
    LLMConfig,
    LLMClient,
    LLMResponse,
    KeyInfo,
    KeyInfoExtractor,
    SpeakerInferencer,
    LLMError,
    RetryableError,
    FatalError,
    classify_error,
)
from .validators import UnifiedQualityValidator
from .segmenters import TextSegmenter, DialogSegmenter
from .processors import PlainTextProcessor, SpeakerAwareProcessor

__all__ = [
    # Utils
    "normalize_reasoning_effort",
    # LLM API
    "call_llm_api",
    "set_default_config",
    "get_default_config",
    "LLMCallError",
    "StructuredResult",
    "LLMStats",
    "get_llm_stats",
    "reset_llm_stats",
    "log_llm_stats",
    # New Architecture
    "LLMCoordinator",
    "LLMConfig",
    "LLMClient",
    "LLMResponse",
    "KeyInfo",
    "KeyInfoExtractor",
    "SpeakerInferencer",
    "UnifiedQualityValidator",
    "LLMError",
    "RetryableError",
    "FatalError",
    "classify_error",
    "TextSegmenter",
    "DialogSegmenter",
    "PlainTextProcessor",
    "SpeakerAwareProcessor",
    # Schemas
    "CALIBRATION_RESULT_SCHEMA",
    "VALIDATION_RESULT_SCHEMA",
    "UNIFIED_VALIDATION_SCHEMA",
    "SPEAKER_MAPPING_SCHEMA",
    # Prompts
    "CALIBRATE_SYSTEM_PROMPT",
    "CALIBRATE_SYSTEM_PROMPT_WITH_SPEAKER",
    "NOTES_SYSTEM_PROMPT_BASE",
    "NOTES_SYSTEM_PROMPT_SPEAKER",
    "NOTES_SYSTEM_PROMPT_NO_SPEAKER",
    "SUMMARY_SYSTEM_PROMPT_SINGLE_SPEAKER",
    "SUMMARY_SYSTEM_PROMPT_MULTI_SPEAKER",
    "STRUCTURED_CALIBRATE_SYSTEM_PROMPT",
    "VALIDATION_SYSTEM_PROMPT",
    "UNIFIED_VALIDATION_SYSTEM_PROMPT",
    "SPEAKER_INFERENCE_SYSTEM_PROMPT",
    "build_calibrate_user_prompt",
    "build_summary_user_prompt",
    "build_structured_calibrate_user_prompt",
    "build_validation_user_prompt",
    "build_unified_validation_user_prompt",
    "build_speaker_inference_user_prompt",
    "build_notes_user_prompt",
]
