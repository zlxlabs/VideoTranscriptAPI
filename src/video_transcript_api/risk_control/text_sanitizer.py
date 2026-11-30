"""
文本消敏处理器

负责：
1. 提取文本中的所有URL并标记位置
2. 在非URL部分检测敏感词（不区分大小写）
3. 移除敏感词或替换为风控提示
"""

import re
from typing import Set, List, Tuple, Dict
from ..utils.logging import setup_logger

logger = setup_logger("text_sanitizer")

# URL匹配正则表达式
URL_PATTERN = re.compile(
    r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
)

# 风控提示文本
RISK_WARNING = "内容风险，请通过url查看"


class TextSanitizer:
    """文本消敏处理器"""

    def __init__(self, sensitive_words: Set[str]):
        """
        初始化文本消敏处理器

        Args:
            sensitive_words: 敏感词集合（已转为小写）
        """
        self.sensitive_words = sensitive_words
        logger.info(f"TextSanitizer initialized with {len(self.sensitive_words)} sensitive words")

    def sanitize(self, text: str, text_type: str = "general") -> Dict[str, any]:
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
        if not text:
            return {
                "has_sensitive": False,
                "sensitive_words": [],
                "sanitized_text": text
            }

        # 1. 提取所有URL及其位置
        url_ranges = self._extract_url_ranges(text)

        # 2. 在非URL部分查找敏感词的原文区间
        found_words, remove_ranges = self._find_sensitive_matches(text, url_ranges)

        if not found_words:
            # 没有敏感词，直接返回原文
            return {
                "has_sensitive": False,
                "sensitive_words": [],
                "sanitized_text": text
            }

        # 3. 根据文本类型进行不同的消敏处理
        if text_type == "summary":
            sanitized_text = RISK_WARNING
        else:
            sanitized_text = self._remove_ranges(text, remove_ranges)
            if text_type in ["title", "author"]:
                sanitized_text = sanitized_text[:6]

        logger.warning(f"Detected {len(found_words)} sensitive words in {text_type} text: {found_words[:5]}")

        return {
            "has_sensitive": True,
            "sensitive_words": found_words,
            "sanitized_text": sanitized_text
        }

    def _extract_url_ranges(self, text: str) -> List[Tuple[int, int]]:
        """
        提取文本中所有URL的位置范围

        Args:
            text: 文本内容

        Returns:
            [(start_pos, end_pos), ...] URL位置范围列表
        """
        ranges = []
        for match in URL_PATTERN.finditer(text):
            ranges.append((match.start(), match.end()))

        if ranges:
            logger.debug(f"Found {len(ranges)} URLs in text")

        return ranges

    def _is_in_url_range(self, start: int, end: int, url_ranges: List[Tuple[int, int]]) -> bool:
        """
        检查指定位置是否在URL范围内

        Args:
            start: 起始位置
            end: 结束位置
            url_ranges: URL范围列表

        Returns:
            是否在URL范围内
        """
        for url_start, url_end in url_ranges:
            # 检查是否有重叠
            if not (end <= url_start or start >= url_end):
                return True
        return False

    def _find_sensitive_matches(
        self, text: str, url_ranges: List[Tuple[int, int]]
    ) -> Tuple[List[str], List[Tuple[int, int]]]:
        """返回首个非 URL 命中的原始词形，以及所有待删的原文区间。"""
        found_words = set()
        remove_ranges = []
        text_lower = text.lower()
        # 保留整串 lower() 的上下文规则；逐字符只计算坐标归属。
        source_indices = None
        if len(text_lower) != len(text):
            source_indices = [index for index, char in enumerate(text) for _ in char.lower()]

        for word in self.sensitive_words:
            if not word:
                continue
            first_match = True
            offset = 0
            while (pos := text_lower.find(word, offset)) != -1:
                offset = pos + 1
                start, end = pos, pos + len(word)
                if source_indices is not None:
                    start, end = source_indices[start], source_indices[end - 1] + 1
                if self._is_in_url_range(start, end, url_ranges):
                    continue

                remove_ranges.append((start, end))
                if first_match:
                    found_words.add(text[start:end])
                    first_match = False

        return list(found_words), remove_ranges

    def _remove_ranges(self, text: str, remove_ranges: List[Tuple[int, int]]) -> str:
        # 在原文坐标上合并重叠或相邻的区间
        merged_ranges: List[Tuple[int, int]] = []
        for start, end in sorted(remove_ranges):
            if merged_ranges and start <= merged_ranges[-1][1]:
                previous_start, previous_end = merged_ranges[-1]
                merged_ranges[-1] = (previous_start, max(previous_end, end))
            else:
                merged_ranges.append((start, end))

        parts = []
        cursor = 0
        for start, end in merged_ranges:
            parts.append(text[cursor:start])
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)
