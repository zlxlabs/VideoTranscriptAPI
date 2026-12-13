"""
LLM 调用模块

支持纯文本输出和 JSON Schema 结构化输出。
根据模型支持情况自动选择 json_schema（严格模式）或 json_object（兼容模式）。

底层 HTTP 调用、重试、provider 翻译、内容审查降级均由 llm-compat 处理。
"""
import json
import fnmatch
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Union, overload
from dataclasses import dataclass
from loguru import logger

from llm_compat import SyncLLMClient, set_custom_patterns
from llm_compat import normalize_reasoning_effort as _lc_normalize
from llm_compat.providers import (
    build_request_payload,
    describe_from_payload,
)

# 注意：不能在模块顶层 `from .core.usage_context import ...`——
# `llm/__init__.py` 先加载 `.llm`（本模块）再加载 `.core`，而
# `llm/core/__init__.py` 会连带加载 `llm_client.py`，其内部又
# `from ..llm import call_llm_api, ...`，若本模块顶层提前触发
# `.core` 包初始化会形成循环导入（此时 call_llm_api 还未定义）。
# 因此 usage 记录钩子改为在函数体内按需延迟导入，详见 `_record_chat_usage`。


def _record_chat_usage(model: str, result: Any) -> None:
    """记录一次 llm-compat ChatResult 的 usage 快照，供 llm_client.call() 读取。

    延迟导入 `usage_context` 是为了避免与 `llm/core` 包之间的模块级循环导入
    （见上方注释）；调用发生在运行时（远早于任何循环导入窗口），此时
    `video_transcript_api.llm.llm` 已完全初始化，延迟导入是安全的。

    Args:
        model: 本次请求使用的模型名（未 fallback 时的原始值）
        result: llm-compat 返回的 ChatResult（用 getattr 兜底读取，兼容测试用的
            轻量 fake ChatResult / 未来 llm-compat 版本可能缺失某些字段的情况）
    """
    from .core.usage_context import record_chat_result_usage

    record_chat_result_usage(
        model=getattr(result, "model", None) or model,
        usage=getattr(result, "usage", None),
    )


# ============================================================
# 全局默认配置 + SyncLLMClient 生命周期
# ============================================================

_default_config: Optional[Dict[str, Any]] = None
_default_config_owner: Any = None
_default_config_lock = threading.Lock()
_sync_client: Optional[SyncLLMClient] = None

# 默认 API 请求超时（秒）
DEFAULT_LLM_TIMEOUT = 180

# 模型 -> JSON 输出模式的默认映射（唯一定义处，不得在别处再写一份）。
# DeepSeek / Qwen / GLM 不支持 json_schema，硬发 strict 会直接失败；
# 其余模型走 strict，能保证 100% 符合 schema。调用方配置里的
# llm.json_output.mode_by_model 可整体覆盖本默认值。
DEFAULT_JSON_MODE_BY_MODEL: Dict[str, str] = {
    "deepseek*": "json_object",
    "qwen*": "json_object",
    "glm*": "json_object",
    "*": "json_schema",
}

# Guard helpers sit above LLMTruncatedError; the class exists before any call.
_LLM_TRUNCATED_MESSAGE = "LLM-TRUNCATED: finish_reason=length"


def _finish_reason_from_response(data: Any) -> Optional[str]:
    """Read choices[0].finish_reason from an OpenAI-shaped HTTP JSON body."""
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, dict):
        return None
    reason = choice.get("finish_reason")
    return reason if isinstance(reason, str) else None


def _raise_if_finish_reason_length(data: Any) -> None:
    """Fail fast when the provider stopped because the token budget ran out."""
    if _finish_reason_from_response(data) != "length":
        return
    logger.error(_LLM_TRUNCATED_MESSAGE)
    raise LLMTruncatedError(_LLM_TRUNCATED_MESSAGE)


def _install_length_truncation_guard(client: SyncLLMClient) -> None:
    """Reject finish_reason=length after HTTP retries, before refusal routing."""
    original = client._single_chat

    def _guarded_single_chat(*args: Any, **kwargs: Any):
        data, latency_ms = original(*args, **kwargs)
        _raise_if_finish_reason_length(data)
        return data, latency_ms

    client._single_chat = _guarded_single_chat  # type: ignore[method-assign]


class _LiveSensitiveDetector:
    """Dynamic proxy over RiskControl / SensitiveWordsManager word snapshots."""

    def __init__(
        self,
        word_source: Any,
        detector_cls: Any,
        fallback_words: Optional[Set[str]] = None,
    ) -> None:
        self._word_source = word_source
        self._detector_cls = detector_cls
        self._fallback_words = set(fallback_words) if fallback_words else None
        self._cached_words_ref: Optional[Set[str]] = None
        self._detector: Any = None
        self._lock = threading.Lock()

    def _read_words(self) -> Optional[Set[str]]:
        try:
            words = self._word_source.get_words()
        except AttributeError:
            return self._fallback_words
        if (
            not words
            and self._fallback_words
            and not hasattr(self._word_source, "sensitive_words")
        ):
            return self._fallback_words
        return words

    def _current_detector(self):
        words = self._read_words()
        if not words:
            with self._lock:
                self._cached_words_ref = words
                self._detector = None
            return None
        with self._lock:
            if self._detector is None or words is not self._cached_words_ref:
                self._detector = self._detector_cls(words=list(words))
                self._cached_words_ref = words
            return self._detector

    @property
    def is_available(self) -> bool:
        return self._current_detector() is not None

    @property
    def _words(self) -> List[str]:
        detector = self._current_detector()
        return detector._words if detector is not None else []

    @property
    def words(self) -> List[str]:
        detector = self._current_detector()
        return detector.words if detector is not None else []

    def contains(self, text: str) -> bool:
        detector = self._current_detector()
        return detector.contains(text) if detector is not None else False

    def contains_any(self, texts: List[str]) -> bool:
        detector = self._current_detector()
        return detector.contains_any(texts) if detector is not None else False

    def detect(self, text: str) -> List[str]:
        detector = self._current_detector()
        return detector.detect(text) if detector is not None else []


def _build_sensitive_detector(config: Dict[str, Any], risk_control=None):
    """从已装配的风控实例或配置构建实时 SensitiveDetector（如果启用）"""
    risk_cfg = config.get("risk_control", {})
    if not risk_cfg.get("enabled", False):
        return None

    try:
        from llm_compat.sensitive import SensitiveDetector

        if risk_control is None:
            from ..api.context import get_active_runtime

            runtime = get_active_runtime()
            if runtime is not None:
                risk_control = getattr(runtime, "risk_control", None)

        if risk_control is not None:
            detector = _LiveSensitiveDetector(risk_control, SensitiveDetector)
            logger.info(
                f"[LLM] SensitiveDetector bound to live RiskControl ({len(detector._words)} words)"
            )
            return detector

        urls = risk_cfg.get("sensitive_word_urls", [])
        if not urls:
            return None
        from ..risk_control.sensitive_words_manager import SensitiveWordsManager

        mgr = SensitiveWordsManager(risk_cfg)
        words = mgr.load_words()
        detector = _LiveSensitiveDetector(
            mgr, SensitiveDetector, fallback_words=words if words else None
        )
        if not detector.is_available:
            logger.warning("[LLM] No sensitive words loaded, skipping SensitiveDetector")
            return None

        logger.info(f"[LLM] SensitiveDetector created with {len(detector._words)} words")
        return detector
    except Exception as e:
        logger.error(f"[LLM] Failed to build SensitiveDetector: {e}")
        return None


def _normalize_provider_patterns(llm_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """校验并规整 `llm.provider_patterns` 配置段。

    该字段若存在必须是对象（provider 名 -> 检测规则），否则原地
    `.items()` 会因非 dict 类型抛出裸 AttributeError。抽成独立的纯函数
    （无 IO/网络/全局状态写入）是为了让 `--check-config` 的预检"解析器
    演练"（见 api/context.py 的 `_rehearse_llm_config`）可以复用同一段
    校验逻辑，而不必调用 `set_default_config` 本身——后者还会创建全局
    `SyncLLMClient` 并写入 llm-compat 的全局 custom patterns 注册表，这些
    是真实启动才应该发生的副作用。

    Args:
        llm_cfg: 配置字典中的 `llm` 段。

    Returns:
        规整后的 dict；provider_patterns 缺失/为 None/为其他 falsy 值时
        返回 None（与调用方原有的 `if provider_patterns:` 判断语义一致）。

    Raises:
        ValueError: provider_patterns 存在且为 truthy 但不是对象。
    """
    provider_patterns = llm_cfg.get("provider_patterns")
    if not provider_patterns:
        return None
    if not isinstance(provider_patterns, dict):
        raise ValueError("llm.provider_patterns must be an object")
    return {k: v for k, v in provider_patterns.items()}


def set_default_config(
    config: Optional[Dict[str, Any]], *, risk_control=None, owner: Any = None
) -> None:
    """设置模块级默认配置并初始化 SyncLLMClient"""
    global _default_config, _default_config_owner, _sync_client
    with _default_config_lock:
        if config is None:
            if owner is not None and _default_config_owner is not owner:
                return
            _default_config = None
            _default_config_owner = None
            _sync_client = None
            logger.debug("[LLM] Default config cleared")
            return

        _default_config = config
        _default_config_owner = owner
        logger.debug("[LLM] Default config set")

        llm_cfg = config.get("llm", {})
        api_key = llm_cfg.get("api_key", "")
        base_url = llm_cfg.get("base_url", "")

        if not api_key or not base_url:
            logger.warning("[LLM] api_key or base_url missing, SyncLLMClient not initialized")
            return

        # 注入自定义 provider patterns
        provider_patterns = _normalize_provider_patterns(llm_cfg)
        if provider_patterns:
            set_custom_patterns(provider_patterns)
            logger.info(f"[LLM] Custom provider patterns set: {list(provider_patterns.keys())}")

        # 从已装配的风控快照（或独立配置）获取敏感词库，传给 llm-compat SensitiveDetector 做 pre-scan
        sensitive_detector = _build_sensitive_detector(config, risk_control=risk_control)

        _sync_client = SyncLLMClient(
            base_url=base_url,
            api_key=api_key,
            max_retries=llm_cfg.get("max_retries", 3),
            total_timeout=float(llm_cfg.get("total_timeout", llm_cfg.get("timeout", DEFAULT_LLM_TIMEOUT))),
            content_fallbacks=llm_cfg.get("content_fallbacks"),
            collector_url=llm_cfg.get("collector_url"),
            collector_project=llm_cfg.get("collector_project", ""),
            collector_api_key=llm_cfg.get("collector_api_key", ""),
            refusal_keywords_url=llm_cfg.get("refusal_keywords_url"),
            sensitive_detector=sensitive_detector,
            on_all_refused="raise",
        )
        if sensitive_detector:
            logger.info(f"[LLM] SyncLLMClient initialized with SensitiveDetector ({len(sensitive_detector._words)} words)")
        else:
            logger.info("[LLM] SyncLLMClient initialized (no sensitive detector)")
        _install_length_truncation_guard(_sync_client)


def get_default_config() -> Optional[Dict[str, Any]]:
    """获取当前默认配置"""
    return _default_config


def get_sync_client() -> SyncLLMClient:
    """获取全局 SyncLLMClient 实例"""
    if _sync_client is None:
        raise RuntimeError("SyncLLMClient not initialized. Call set_default_config() first.")
    return _sync_client


# ============================================================
# 异常类定义
# ============================================================

class LLMCallError(Exception):
    """
    LLM 调用失败异常

    当 LLM API 调用在所有重试后仍然失败时抛出此异常。
    上层调用者应捕获此异常并决定如何处理（如不写入结果文件）。

    Attributes:
        message: 错误描述
        last_error: 最后一次尝试的原始异常
    """

    def __init__(self, message: str, last_error: Optional[Exception] = None):
        super().__init__(message)
        self.message = message
        self.last_error = last_error

    def __str__(self) -> str:
        return self.message


class LLMTruncatedError(LLMCallError):
    """Provider reported finish_reason=length. Grep token: LLM-TRUNCATED."""

    def __init__(
        self,
        message: str = "LLM-TRUNCATED: finish_reason=length",
        last_error: Optional[Exception] = None,
    ):
        super().__init__(message, last_error=last_error)


# ============================================================
# 结构化输出结果类型（解决错误处理问题）
# ============================================================

@dataclass
class StructuredResult:
    """
    结构化输出结果，包含成功/失败信息

    Attributes:
        success: 是否成功
        data: 成功时的解析结果字典
        error: 失败时的错误描述
    """
    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


# ============================================================
# 统计模块
# ============================================================

@dataclass
class LLMStats:
    """LLM 调用统计"""
    text_calls: int = 0
    json_schema_calls: int = 0
    json_object_calls: int = 0
    json_object_parse_failures: int = 0
    json_object_retry_success: int = 0
    json_object_final_failures: int = 0


_stats = LLMStats()


def log_llm_stats() -> None:
    """输出 LLM 调用统计"""
    total = _stats.text_calls + _stats.json_schema_calls + _stats.json_object_calls
    if total == 0:
        return

    logger.info("=" * 60)
    logger.info("LLM Call Statistics")
    logger.info("-" * 60)
    logger.info(f"  Text output calls: {_stats.text_calls}")
    logger.info(f"  json_schema calls: {_stats.json_schema_calls}")
    logger.info(f"  json_object calls: {_stats.json_object_calls}")

    if _stats.json_object_calls > 0:
        success = _stats.json_object_calls - _stats.json_object_final_failures
        rate = success / _stats.json_object_calls * 100
        logger.info(f"  json_object parse failures: {_stats.json_object_parse_failures}")
        logger.info(f"  json_object retry successes: {_stats.json_object_retry_success}")
        logger.info(f"  json_object final failures: {_stats.json_object_final_failures}")
        logger.info(f"  json_object success rate: {rate:.1f}%")

    logger.info("=" * 60)


def get_llm_stats() -> LLMStats:
    """获取当前统计数据（用于测试或监控）"""
    return _stats


def reset_llm_stats() -> None:
    """重置统计（用于测试）"""
    global _stats
    _stats = LLMStats()


# ============================================================
# 内部工具函数
# ============================================================


def _is_truncation_error(error_msg: str) -> bool:
    """判断是否为输出截断错误（模型 token 耗尽导致 JSON 不完整）

    Args:
        error_msg: 错误消息（小写）

    Returns:
        True 表示是截断错误
    """
    truncation_patterns = ['unterminated string', 'unexpected end']
    return any(p in error_msg for p in truncation_patterns)


def _get_json_mode_for_model(model_name: str, config: Dict[str, Any]) -> str:
    """
    根据模型名称获取对应的 JSON 输出模式

    Args:
        model_name: 模型名称
        config: 配置字典

    Returns:
        str: "json_schema" 或 "json_object"
    """
    json_output_config = config.get('llm', {}).get('json_output', {})

    if not json_output_config.get('enable_fallback', True):
        return "json_schema"

    mode_mapping = json_output_config.get('mode_by_model', DEFAULT_JSON_MODE_BY_MODEL)
    model_name_lower = model_name.lower()

    for pattern, mode in mode_mapping.items():
        if fnmatch.fnmatch(model_name_lower, pattern.lower()):
            return mode

    return "json_schema"


def _schema_to_prompt_instruction(schema: Dict[str, Any]) -> str:
    """
    将 JSON Schema 转换为 Prompt 中的格式说明

    Args:
        schema: JSON Schema 定义

    Returns:
        str: 格式说明文本
    """
    if not schema:
        return ""

    schema_json = json.dumps(schema, indent=2, ensure_ascii=False)

    return f"""
【输出格式要求】
请严格按照以下 JSON Schema 返回结果，确保输出是合法的 JSON 对象：

```json
{schema_json}
```

重要提示：
- 所有 required 字段必须存在
- enum 字段只能使用指定的值
- 数组字段即使为空也要返回 []
- 不要添加 Schema 中未定义的字段
- 直接返回 JSON，不要包裹在 markdown 代码块中
"""


def _validate_required_fields(
    parsed_json: Any,
    schema: Dict[str, Any]
) -> tuple[bool, str]:
    """
    验证 JSON 响应是否包含必填字段

    Args:
        parsed_json: 解析后的 JSON 对象
        schema: JSON Schema 定义

    Returns:
        tuple: (是否有效, 错误信息)
    """
    if not isinstance(parsed_json, dict):
        return False, f"Response is not a dict (type={type(parsed_json).__name__})"

    required_fields = schema.get("required", [])
    missing_fields = [f for f in required_fields if f not in parsed_json]

    if missing_fields:
        return False, f"Missing required fields: {', '.join(missing_fields)}"

    return True, ""


def _extract_json_from_response(response: str) -> str:
    """
    从响应中提取 JSON 内容（处理可能的 markdown 包裹）

    Args:
        response: LLM 原始响应

    Returns:
        str: 提取的 JSON 字符串
    """
    # 尝试匹配 ```json ... ```
    json_match = re.search(r'```json\s*(.*?)\s*```', response, re.DOTALL)
    if json_match:
        return json_match.group(1).strip()

    # 尝试匹配 ``` ... ```
    code_match = re.search(r'```\s*(.*?)\s*```', response, re.DOTALL)
    if code_match:
        return code_match.group(1).strip()

    return response.strip()


# ============================================================
# 内部调用函数
# ============================================================

def _call_with_text_output(
    model: str,
    prompt: str,
    system_prompt: str,
    reasoning_effort: Optional[str],
    task_type: str,
    config: Optional[Dict[str, Any]] = None,
    max_tokens: Optional[int] = None,
) -> str:
    """纯文本输出调用（通过 llm-compat SyncLLMClient）

    带"空响应重发"：思考模型偶发返回 HTTP 200 但 content 为空串（多因思考
    预算耗尽），按 `llm.text_output.max_retries`（默认 2）原样重发；
    第 2 次尝试起强制 reasoning_effort="disabled"（原样重发大概率复发）。
    重试耗尽仍为空则返回空串，由上层（如 summary_processor）判失败——
    行为与无重试时一致，只是多了重试机会。
    """
    global _stats
    _stats.text_calls += 1

    client = get_sync_client()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]

    text_output_config = (config or {}).get("llm", {}).get("text_output", {})
    text_retries = text_output_config.get("max_retries", 2)

    logger.info(f"[{task_type.upper()}] Model: {model} | text mode")

    content = ""
    for attempt in range(text_retries + 1):
        # 第 1 次尝试用原始 effort；重试时若非 "disabled" 强制降档为 "disabled"
        effort = reasoning_effort
        if attempt > 0 and effort != "disabled":
            effort = "disabled"
            logger.warning(
                f"[{task_type.upper()}] Empty-response retry {attempt}/{text_retries}: "
                f"forcing reasoning_effort=disabled (was {reasoning_effort!r})"
            )

        start_time = time.time()
        chat_kwargs: Dict[str, Any] = {}
        if max_tokens is not None:
            chat_kwargs["max_tokens"] = max_tokens
        result = client.chat(model, messages, reasoning_effort=effort, **chat_kwargs)
        # 记录 usage 快照供 llm_client.call() 落审计库（token 用量审计，参见 usage_context.py）
        _record_chat_usage(model, result)
        content = str(result)
        duration = time.time() - start_time

        if result.fallback_from:
            logger.warning(
                f"[{task_type.upper()}] Content fallback: {result.fallback_from} -> {result.model}"
            )

        if content.strip():
            logger.info(f"[{task_type.upper()}] Succeeded | {len(content)} chars | {duration:.2f}s")
            return content

        logger.warning(
            f"[{task_type.upper()}] Empty response | Model: {model} | "
            f"Attempt {attempt + 1}/{text_retries + 1} | reasoning_effort={effort!r}"
        )
        if attempt < text_retries:
            time.sleep(1)

    logger.error(
        f"[{task_type.upper()}] Empty response after {text_retries + 1} attempts, returning empty string"
    )
    return content


def _call_with_json_schema_mode(
    model: str,
    prompt: str,
    schema: Dict[str, Any],
    system_prompt: str,
    reasoning_effort: Optional[str],
    task_type: str
) -> StructuredResult:
    """使用 json_schema 模式调用（严格模式，通过 llm-compat）"""
    global _stats
    _stats.json_schema_calls += 1

    client = get_sync_client()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": f"{task_type}_response",
            "schema": schema,
            "strict": True,
        },
    }

    logger.info(f"[{task_type.upper()}] json_schema mode | Model: {model}")

    try:
        result = client.chat(
            model, messages,
            reasoning_effort=reasoning_effort,
            response_format=response_format,
        )
        # 记录 usage 快照供 llm_client.call() 落审计库（token 用量审计，参见 usage_context.py）
        _record_chat_usage(model, result)

        if result.fallback_from:
            logger.warning(
                f"[{task_type.upper()}] Content fallback: {result.fallback_from} -> {result.model}"
            )

        content = str(result).strip()
        parsed = json.loads(content)
        logger.info(f"[{task_type.upper()}] json_schema succeeded")
        return StructuredResult(success=True, data=parsed)

    except LLMTruncatedError:
        raise
    except Exception as e:
        logger.error(f"[{task_type.upper()}] json_schema failed: {e}")
        return StructuredResult(success=False, error=f"json_schema call failed: {e}")


def _call_with_json_object_mode(
    model: str,
    prompt: str,
    schema: Dict[str, Any],
    config: Dict[str, Any],
    system_prompt: str,
    reasoning_effort: Optional[str],
    task_type: str,
) -> StructuredResult:
    """使用 json_object 模式调用（兼容模式，带 Self-Correction，通过 llm-compat）"""
    global _stats
    _stats.json_object_calls += 1

    client = get_sync_client()

    json_output_config = config.get("llm", {}).get("json_output", {})
    json_object_retries = json_output_config.get("max_retries", 2)

    schema_instruction = _schema_to_prompt_instruction(schema)
    enhanced_prompt = f"{prompt}\n\n{schema_instruction}"

    last_response = None
    last_error = None

    for attempt in range(json_object_retries + 1):
        try:
            messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]

            if attempt > 0 and last_response and last_error:
                # 自校正轮次必须带上第一次的原始输入与结构说明：只发「上次回答
                # + 错误」会让模型失去要修正的对象，只能凭空重写一份 JSON。
                messages.append({"role": "user", "content": enhanced_prompt})
                messages.append({"role": "assistant", "content": last_response})
                messages.append({"role": "user", "content": f"Format error: {last_error}\nPlease output correct JSON directly."})
                logger.warning(f"[{task_type.upper()}] Self-Correction retry {attempt}/{json_object_retries}")
            else:
                messages.append({"role": "user", "content": enhanced_prompt})

            logger.info(
                f"[{task_type.upper()}] json_object mode | Model: {model} | "
                f"Attempt {attempt + 1}/{json_object_retries + 1}"
            )

            result = client.chat(
                model, messages,
                reasoning_effort=reasoning_effort,
                response_format={"type": "json_object"},
            )
            # 记录 usage 快照供 llm_client.call() 落审计库（token 用量审计，参见 usage_context.py）
            _record_chat_usage(model, result)

            if result.fallback_from:
                logger.warning(
                    f"[{task_type.upper()}] Content fallback: {result.fallback_from} -> {result.model}"
                )

            content = str(result).strip()
            last_response = content

            json_str = _extract_json_from_response(content)

            try:
                parsed = json.loads(json_str)
            except json.JSONDecodeError as e:
                error_msg = str(e).lower()
                if _is_truncation_error(error_msg):
                    raise LLMCallError(f"Output truncated: JSON parse failed: {e}", e)
                last_error = f"JSON parse failed: {str(e)}"
                _stats.json_object_parse_failures += 1
                continue

            is_valid, validation_error = _validate_required_fields(parsed, schema)
            if not is_valid:
                last_error = validation_error
                _stats.json_object_parse_failures += 1
                continue

            if attempt > 0:
                _stats.json_object_retry_success += 1
                logger.info(f"[{task_type.upper()}] Self-Correction succeeded")
            else:
                logger.info(f"[{task_type.upper()}] json_object succeeded")

            return StructuredResult(success=True, data=parsed)

        except LLMCallError:
            raise

        except Exception as e:
            last_error = f"API call error: {str(e)}"
            logger.warning(f"[{task_type.upper()}] json_object error: {e}")

        if attempt < json_object_retries:
            time.sleep(1)

    _stats.json_object_final_failures += 1
    logger.error(f"[{task_type.upper()}] json_object failed after {json_object_retries + 1} attempts")
    return StructuredResult(success=False, error=f"json_object call failed: {last_error}")


# ============================================================
# 公共 API
# ============================================================

@overload
def call_llm_api(
    model: str,
    prompt: str,
    reasoning_effort: Optional[str] = None,
    task_type: str = "unknown",
    *,
    response_schema: None = None,
    config: Optional[Dict[str, Any]] = None,
    system_prompt: str = "You are a helpful assistant.",
    force_json_mode: Optional[str] = None,
    max_tokens: Optional[int] = None,
) -> str: ...


@overload
def call_llm_api(
    model: str,
    prompt: str,
    reasoning_effort: Optional[str] = None,
    task_type: str = "unknown",
    *,
    response_schema: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    system_prompt: str = "You are a helpful assistant.",
    force_json_mode: Optional[str] = None,
    max_tokens: Optional[int] = None,
) -> StructuredResult: ...


def call_llm_api(
    model: str,
    prompt: str,
    reasoning_effort: Optional[str] = None,
    task_type: str = "unknown",
    *,
    response_schema: Optional[Dict[str, Any]] = None,
    config: Optional[Dict[str, Any]] = None,
    system_prompt: str = "You are a helpful assistant.",
    force_json_mode: Optional[str] = None,
    # Deprecated params kept for backward compat (ignored)
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    max_retries: Optional[int] = None,
    retry_delay: Optional[int] = None,
    max_tokens: Optional[int] = None,
) -> Union[str, StructuredResult]:
    """调用 LLM API（通过 llm-compat SyncLLMClient）

    api_key/base_url/max_retries/retry_delay 参数已废弃，
    由 set_default_config() 初始化的 SyncLLMClient 统一管理。

    Args:
        force_json_mode: 若指定（目前仅支持 "json_object"），跳过按模型名自动选择
            JSON 模式（_get_json_mode_for_model）的逻辑，强制使用该模式。
            json_schema 严格模式（_call_with_json_schema_mode）失败即返回、没有重试；
            只有 json_object 模式带 Self-Correction 重试。调用方若依赖重试语义
            （如章节生成的语义校验重试），必须强制走 json_object，不能让结果随
            model 名称匹配到的默认模式漂移。默认 None，保持原有按模型自动选择的行为，
            对已有调用方（key_info/speaker_inference 等）完全向后兼容。
    """
    if response_schema is None:
        return _call_with_text_output(
            model=model,
            prompt=prompt,
            system_prompt=system_prompt,
            reasoning_effort=reasoning_effort,
            task_type=task_type,
            config=config if config is not None else _default_config,
            max_tokens=max_tokens,
        )

    effective_config = config if config is not None else (_default_config or {})

    json_mode = force_json_mode or _get_json_mode_for_model(model, effective_config)
    mode_source = "forced" if force_json_mode else "auto"
    logger.info(f"[{task_type.upper()}] Model: {model} | JSON Mode: {json_mode} ({mode_source})")

    if json_mode == "json_schema":
        return _call_with_json_schema_mode(
            model=model,
            prompt=prompt,
            schema=response_schema,
            system_prompt=system_prompt,
            reasoning_effort=reasoning_effort,
            task_type=task_type,
        )
    else:
        return _call_with_json_object_mode(
            model=model,
            prompt=prompt,
            schema=response_schema,
            config=effective_config,
            system_prompt=system_prompt,
            reasoning_effort=reasoning_effort,
            task_type=task_type,
        )


# ============================================================
# 启动日志
# ============================================================


def log_llm_config_summary(config: Dict[str, Any]) -> None:
    """启动时打印每个 LLM 任务的 provider+model+thinking 摘要。

    只输出任务名、模型、provider、thinking 模式。
    绝不输出 api_key / base_url 等敏感信息。

    Uses stdlib logging so pytest caplog can capture output.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)

    llm = config.get("llm") if isinstance(config, dict) else None
    if not isinstance(llm, dict):
        _log.info("[LLM] No llm config present")
        return

    task_pairs: Dict[str, tuple] = {}
    for key, value in llm.items():
        if not isinstance(key, str) or not key.endswith("_model"):
            continue
        task = key[: -len("_model")]
        if not isinstance(value, str) or not value:
            continue
        effort_key = f"{task}_reasoning_effort"
        effort = llm.get(effort_key)
        if isinstance(effort, str) and not effort:
            effort = None
        task_pairs[task] = (value, effort)

    for section_key in ("structured_calibration", "segmentation"):
        section = llm.get(section_key)
        if not isinstance(section, dict):
            continue
        for key, value in section.items():
            if not isinstance(key, str) or not key.endswith("_model"):
                continue
            task = f"{section_key}.{key[: -len('_model')]}"
            if not isinstance(value, str) or not value:
                continue
            effort_key = f"{key[: -len('_model')]}_reasoning_effort"
            effort = section.get(effort_key)
            if isinstance(effort, str) and not effort:
                effort = None
            task_pairs[task] = (value, effort)

    if not task_pairs:
        _log.info("[LLM] No LLM tasks configured")
        return

    for task in sorted(task_pairs):
        model, effort = task_pairs[task]
        try:
            normalized = _lc_normalize(effort)
            synthetic: Dict[str, Any] = {"model": model}
            if normalized is not None:
                synthetic = build_request_payload(model, normalized, synthetic)
            desc = describe_from_payload(synthetic)
            _log.info(
                "[LLM] %s: %s (%s) | thinking=%s(%s)",
                task, desc["model"], desc["provider"],
                desc["thinking_mode"], desc["thinking_source"],
            )
        except Exception as exc:
            _log.warning("[LLM] Failed to describe task %r: %s", task, exc)
