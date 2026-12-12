"""
风控模块 - 敏感词检测和消敏处理

该模块负责：
1. 从云端URL列表加载敏感词库
2. 对企业微信发送内容进行敏感词检测
3. 对检测到的敏感词进行消敏处理（移除或替换为风控提示）

注意：只对即将发送到企业微信的文本进行消敏，不修改数据源
"""

from ..utils.logging import setup_logger
from .sensitive_words_manager import SensitiveWordsManager
from .text_sanitizer import TextSanitizer

logger = setup_logger("risk_control")

# 全局实例
_words_manager = None
_text_sanitizer = None


def init_risk_control(config):
    """
    初始化风控模块

    Args:
        config: 配置字典
    """
    global _words_manager

    risk_config = config.get("risk_control", {})

    if not risk_config.get("enabled", False):
        return

    # 词库管理器按缓存路径进程内单实例：重新初始化拿到的是同一个对象，
    # 它自己留着正在生效的快照，刷新失败不会用空集覆盖消敏器。
    _words_manager = SensitiveWordsManager(risk_config)
    sensitive_words = _words_manager.load_words()
    if not sensitive_words:
        # 零词不报告已启用：不完整刷新且没有旧快照，或合法空词表。
        logger.warning(
            "risk-control-word-snapshot-empty: risk control is not active "
            "because the word snapshot has zero words"
        )


def _live_sanitizer():
    """按词库管理器当前生效的词集给出消敏器。

    管理器每次发布都换成新的词集对象，所以用对象身份判断是否需要重建：
    发布后第一次取用时重建一次，之后复用。这样后续刷新成功会自动恢复消敏，
    不需要重启进程。
    """
    global _text_sanitizer

    words = _words_manager.get_words() if _words_manager is not None else set()
    if not words:
        return None
    if _text_sanitizer is None or _text_sanitizer.sensitive_words is not words:
        _text_sanitizer = TextSanitizer(words)
    return _text_sanitizer


def is_enabled():
    """风控是否正在执行一份非空的完整词表快照。

    未初始化、配置未开启、合法空词表，以及没有旧快照的不完整刷新，
    都返回 False。保留下来的非空快照仍返回 True。
    """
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
    sanitizer = _live_sanitizer()
    if sanitizer is None:
        return {
            "has_sensitive": False,
            "sensitive_words": [],
            "sanitized_text": text
        }

    return sanitizer.sanitize(text, text_type)


__all__ = [
    "init_risk_control",
    "is_enabled",
    "sanitize_text",
    "SensitiveWordsManager",
    "TextSanitizer"
]
