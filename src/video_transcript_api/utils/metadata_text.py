"""标题/作者在写入边界的归一化（issue #484）。

背景：视频号 / Twitter / TikTok 的解析结果会把**整段多行文案**当标题原样入库，
查看页大标题、通知标题、历史列表因此被撑满。本模块只做文本变换：

* :func:`normalize_media_title` —— 把标题归一化成单行短标题，被归一化改掉的
  原文无损写进 ``description``；
* :func:`normalize_media_author` —— 把作者归一化成单行、限宽；
* :func:`display_width_units` —— 显示宽度度量（东亚全角算 1，其余算 0.5，
  组合字符与零宽连接符算 0）。

调用点只有元数据写入边界（``api/services/media_metadata.py`` 的
``merge_metadata`` / ``finalize_presentation_metadata``），渲染层不再做二次
兜底。模块是纯函数集合：不读配置、不做 IO，离线存量修复脚本可以直接复用。
"""

import re
import unicodedata

from .logging import setup_logger

logger = setup_logger("metadata_text")

#: 标题显示宽度上限（单位见 :func:`display_width_units`）。
TITLE_MAX_UNITS: float = 80.0
#: 作者显示宽度上限。
AUTHOR_MAX_UNITS: float = 40.0

_ELLIPSIS = "\u2026"
_ZWJ = "\u200d"

# 行尾可剥的 token：URL / #话题[#] / @某人。只剥行尾连续的，句中的保留。
_TRAILING_URL = re.compile(r"(?:https?://|www\.)\S+$")
_TRAILING_HASHTAG = re.compile(r"#[^\s#]+#?$")
_TRAILING_MENTION = re.compile(r"@[^\s#@]+$")

# 句末标点：命中时优先在这里断开，且不补省略号。
_SENTENCE_END = frozenset("。！？!?；;.…")

# 断句/词边界回退的最小保留宽度：比这更短的断点丢内容太多，不如直接补省略号。
_MIN_KEEP_UNITS: float = TITLE_MAX_UNITS / 2

# 分隔符统一：换行族 -> "\n"，制表符 -> 空格（直接删掉会把两个词粘成一个）。
_SEPARATOR_UNIFICATION = {
    ord("\r"): "\n",
    ord("\v"): "\n",
    ord("\f"): "\n",
    ord("\u0085"): "\n",
    ord("\u2028"): "\n",
    ord("\u2029"): "\n",
    ord("\t"): " ",
}


def display_width_units(text: str) -> float:
    """按终端显示宽度计价：东亚 W/F 记 1，组合字符/零宽连接符记 0，其余 0.5。

    半角 0.5 的刻度让「80 单位」在纯 ASCII 下等于 160 字符、在纯 CJK 下等于
    80 字符，与设计稿的两种典型用例一致。
    """
    if not isinstance(text, str) or not text:
        return 0.0

    total = 0.0
    for char in text:
        code = ord(char)
        if char in ("\u200b", "\u200c", _ZWJ, "\ufeff"):
            continue
        if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
            continue
        if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me"):
            continue
        if unicodedata.east_asian_width(char) in ("W", "F"):
            total += 1.0
        else:
            total += 0.5
    return total


def normalize_media_title(title: str, description: str) -> tuple[str, str]:
    """Return (normalized_title, description_with_original_preserved).

    规则见 design.md「方案要点」2：统一换行 → 去控制字符 → 切行 → 剥行尾
    ``#话题`` / ``@某人`` / URL → 取第一条含字母数字或 CJK 的行 → 压空白 →
    超宽才截断（优先句末标点、否则补 ``…``）。

    标题一旦被改动，原始标题（保留换行）会被写进 description：description 为空
    时直接落原文，已有内容且不包含原文时以 ``原文 + "\\n\\n" + 原 description``
    合并；已包含原文时不重复写入。整段只剩话题/表情/URL 时标题返回空字符串，
    交给上层的 ``extract_filename_from_url`` / ``"Untitled"`` 兜底。
    """
    if not isinstance(title, str):
        return "", _as_text(description)

    normalized = _normalize_title_text(title)
    preserved = _preserve_original(title, normalized, description)
    if normalized != title or preserved != _as_text(description):
        logger.info(
            "METADATA-TITLE-NORMALIZED title_units={} normalized_units={} "
            "description_chars={}",
            display_width_units(title),
            display_width_units(normalized),
            len(preserved),
        )
    return normalized, preserved


def normalize_media_author(author: str) -> str:
    """把作者压成单行、连续空白合一，显示宽度超过 40 单位则截断补 ``…``。"""
    if not isinstance(author, str):
        return ""

    flat = _squash(_strip_control_chars(_unify_separators(author)))
    if not flat:
        return ""
    truncated = _truncate(flat, AUTHOR_MAX_UNITS)
    if truncated != author:
        logger.info(
            "METADATA-AUTHOR-NORMALIZED author_units={} normalized_units={}",
            display_width_units(author),
            display_width_units(truncated),
        )
    return truncated


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _unify_separators(text: str) -> str:
    return text.translate(_SEPARATOR_UNIFICATION)


def _strip_control_chars(text: str) -> str:
    """去掉 Cc/Cs 控制字符，保留换行与 Cf（零宽连接符、变体选择符在 Cf/Mn）。"""
    return "".join(
        char
        for char in text
        if char == "\n" or unicodedata.category(char) not in ("Cc", "Cs")
    )


def _squash(text: str) -> str:
    """连续空白压成一个半角空格并去掉两端空白。"""
    return " ".join(text.split())


def _has_meaningful_char(text: str) -> bool:
    """含字母、数字或 CJK（``str.isalnum`` 对 CJK 为真）才算有内容。"""
    return any(char.isalnum() for char in text)


def _strip_trailing_tokens(line: str) -> str:
    """反复剥掉行尾的 URL / ``#话题`` / ``@某人``，句中的保留。"""
    candidate = line.rstrip()
    while candidate:
        for pattern in (_TRAILING_URL, _TRAILING_HASHTAG, _TRAILING_MENTION):
            match = pattern.search(candidate)
            if match is not None:
                candidate = candidate[: match.start()].rstrip()
                break
        else:
            break
    return candidate


def _normalize_title_text(title: str) -> str:
    unified = _strip_control_chars(_unify_separators(title))
    for line in unified.split("\n"):
        candidate = _squash(_strip_trailing_tokens(line))
        if not _has_meaningful_char(candidate):
            continue
        return _truncate(candidate, TITLE_MAX_UNITS)
    return ""


def _preserve_original(original: str, normalized: str, description: str) -> str:
    text = _as_text(description)
    if normalized == original:
        return text

    preserved = original.strip()
    if not preserved:
        return text
    if not text.strip():
        return preserved
    if _contains_text(text, preserved):
        return text
    return preserved + "\n\n" + text.strip()


def _contains_text(container: str, needle: str) -> bool:
    squashed_needle = _squash(needle)
    return bool(squashed_needle) and squashed_needle in _squash(container)


def _is_extender(char: str) -> bool:
    """字形簇内的「附加」字符：ZWJ、变体选择符、肤色修饰符、组合记号。"""
    if char == _ZWJ:
        return True
    code = ord(char)
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
        return True
    if 0x1F3FB <= code <= 0x1F3FF:
        return True
    return unicodedata.combining(char) != 0 or unicodedata.category(char) in ("Mn", "Me")


def _grapheme_clusters(text: str) -> list[str]:
    """粗粒度字形簇切分：不在 ZWJ 序列、组合记号、肤色修饰符中间下刀。

    标准库没有 ``\\X``（``regex`` 未在依赖里），这里按 emoji/组合字符的实际形状
    实现，足以保证「不切开 emoji」这一条。
    """
    clusters: list[str] = []
    for char in text:
        if clusters and (_is_extender(char) or clusters[-1].endswith(_ZWJ)):
            clusters[-1] += char
        else:
            clusters.append(char)
    return clusters


def _rewind_to_word_boundary(clusters: list[str], cut: int) -> int:
    """切口落在拉丁单词中间时回退到最近的空白；回退太狠（<半个预算）就不回退。"""
    if cut <= 0 or cut >= len(clusters):
        return cut
    if not (clusters[cut - 1][-1].isalnum() and clusters[cut][0].isalnum()):
        return cut

    for index in range(cut, 0, -1):
        if clusters[index - 1][-1].isspace():
            kept = display_width_units("".join(clusters[:index]))
            return index if kept >= _MIN_KEEP_UNITS else cut
    return cut


def _truncate(text: str, max_units: float) -> str:
    if display_width_units(text) <= max_units:
        return text

    clusters = _grapheme_clusters(text)
    budget = max_units - display_width_units(_ELLIPSIS)

    total = 0.0
    cut = 0
    sentence_cut = 0
    sentence_total = 0.0
    for index, cluster in enumerate(clusters, start=1):
        width = display_width_units(cluster)
        if total + width > budget:
            break
        total += width
        cut = index
        if cluster[-1] in _SENTENCE_END:
            sentence_cut = index
            sentence_total = total

    if sentence_cut and sentence_total >= _MIN_KEEP_UNITS:
        return "".join(clusters[:sentence_cut]).rstrip()

    cut = _rewind_to_word_boundary(clusters, cut)
    if cut <= 0:
        cut = 1
    return "".join(clusters[:cut]).rstrip() + _ELLIPSIS
