"""
风控模块 - 敏感词检测和消敏处理

该模块负责：
1. 从云端URL列表加载敏感词库
2. 对企业微信发送内容进行敏感词检测
3. 对检测到的敏感词进行消敏处理（移除或替换为风控提示）

注意：只对即将发送到企业微信的文本进行消敏，不修改数据源
"""

import os

from ..utils.logging import setup_logger
from .sensitive_words_manager import _DEFAULT_CACHE_FILE, SensitiveWordsManager
from .text_sanitizer import TextSanitizer

logger = setup_logger("risk_control")

# 兼容路径全局实例（仅在未绑定 RuntimeContext 的独立/测试路径使用）
_words_manager = None
_text_sanitizer = None


def _init_words_manager(existing_manager, config: dict):
    """按 config 装配并加载一次词库快照；同路径同来源时复用既有管理器以保留旧快照。"""
    risk_config = (config or {}).get("risk_control", {})
    if not risk_config.get("enabled", False):
        return None

    urls = list(risk_config.get("sensitive_word_urls", []))
    target_cache = os.path.abspath(
        risk_config.get("cache_file") or _DEFAULT_CACHE_FILE
    )
    if existing_manager is not None:
        existing_cache = os.path.abspath(
            getattr(existing_manager, "cache_file", "") or _DEFAULT_CACHE_FILE
        )
        existing_urls = getattr(existing_manager, "urls", None)
        if existing_cache == target_cache and existing_urls == urls:
            manager = existing_manager
        else:
            manager = SensitiveWordsManager(risk_config)
    else:
        manager = SensitiveWordsManager(risk_config)

    sensitive_words = manager.load_words()
    if not sensitive_words:
        # 零词不报告已启用：不完整刷新且没有旧快照，或合法空词表。
        logger.warning(
            "risk-control-word-snapshot-empty: risk control is not active "
            "because the word snapshot has zero words"
        )
    return manager


def _resolve_sanitizer(words_manager, current_sanitizer):
    """按词库管理器当前生效的词集给出消敏器。"""
    words = words_manager.get_words() if words_manager is not None else set()
    if not words:
        return None
    if current_sanitizer is None or current_sanitizer.sensitive_words is not words:
        return TextSanitizer(words)
    return current_sanitizer


class RiskControl:
    """运行时作用域的风控实例：持有一份词库管理器与消敏器快照。"""

    def __init__(self, config: dict | None = None):
        self._words_manager = None
        self._text_sanitizer = None
        if config is not None:
            self.init(config)

    def init(self, config: dict) -> None:
        previous_manager = self._words_manager
        self._words_manager = _init_words_manager(previous_manager, config)
        if self._words_manager is not previous_manager:
            self._text_sanitizer = None

    def get_words(self) -> set[str]:
        if self._words_manager is None:
            return set()
        return self._words_manager.get_words()

    def is_enabled(self) -> bool:
        self._text_sanitizer = _resolve_sanitizer(
            self._words_manager, self._text_sanitizer
        )
        return self._text_sanitizer is not None

    def sanitize_text(self, text: str, text_type: str = "general") -> dict:
        self._text_sanitizer = _resolve_sanitizer(
            self._words_manager, self._text_sanitizer
        )
        if self._text_sanitizer is None:
            return {
                "has_sensitive": False,
                "sensitive_words": [],
                "sanitized_text": text,
            }
        return self._text_sanitizer.sanitize(text, text_type)


def _runtime_risk_control():
    from ..api.context import get_active_runtime

    runtime = get_active_runtime()
    if runtime is not None:
        return getattr(runtime, "risk_control", None)
    return None


def init_risk_control(config):
    """
    初始化风控模块

    Args:
        config: 配置字典
    """
    global _words_manager, _text_sanitizer

    previous_manager = _words_manager
    _words_manager = _init_words_manager(previous_manager, config)
    if _words_manager is not previous_manager:
        _text_sanitizer = None


def _live_sanitizer():
    """按词库管理器当前生效的词集给出消敏器。

    管理器每次发布都换成新的词集对象，所以用对象身份判断是否需要重建：
    发布后第一次取用时重建一次，之后复用。这样后续刷新成功会自动恢复消敏，
    不需要重启进程。
    """
    global _text_sanitizer

    _text_sanitizer = _resolve_sanitizer(_words_manager, _text_sanitizer)
    return _text_sanitizer


def is_enabled():
    """风控是否正在执行一份非空的完整词表快照。

    未初始化、配置未开启、合法空词表，以及没有旧快照的不完整刷新，
    都返回 False。保留下来的非空快照仍返回 True。
    """
    runtime_rc = _runtime_risk_control()
    if runtime_rc is not None:
        return runtime_rc.is_enabled()
    return _live_sanitizer() is not None


def sanitize_text(text: str, text_type: str = "general") -> dict:
    """
    对文本进行敏感词检测和消敏处理

    Args:
        text: 待处理的文本
        text_type: 文本类型
            - "summary": 总结文本（如有敏感词则整体替换为风控提示）
            - "title": 标题（移除敏感词后取前6字符）
            - "author": 作者（移除敏感词后取前6字符）
            - "general": 普通文本（移除所有敏感词）

    Returns:
        {
            "has_sensitive": bool,      # 是否包含敏感词
            "sensitive_words": list,    # 检测到的敏感词列表
            "sanitized_text": str       # 消敏后的文本
        }
    """
    runtime_rc = _runtime_risk_control()
    if runtime_rc is not None:
        return runtime_rc.sanitize_text(text, text_type=text_type)

    sanitizer = _live_sanitizer()
    if sanitizer is None:
        return {
            "has_sensitive": False,
            "sensitive_words": [],
            "sanitized_text": text
        }

    return sanitizer.sanitize(text, text_type)


__all__ = [
    "RiskControl",
    "init_risk_control",
    "is_enabled",
    "sanitize_text",
    "SensitiveWordsManager",
    "TextSanitizer"
]
