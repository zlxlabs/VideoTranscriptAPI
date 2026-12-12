"""标题/作者在写入边界的归一化（issue #484）。

背景：视频号 / Twitter / TikTok 的解析结果会把**整段多行文案**当标题原样入库，
查看页大标题、通知标题、历史列表因此被撑满。本模块只守**格式底线**：单行、
限宽、不切开字形簇、幂等、原文无损。话题 / 提及 / URL 的语义清洗归上游
MediaResolverAPI#104，本模块**有意不做**（标题里保留行尾话题是接受的行为）。

不变式（测试按编号组织，类名对应编号）：

* **I1 单行** —— 输出标题/作者不含任何 Unicode 换行/段分隔
  （``\\n \\r \\v \\f \\x85 \\u2028 \\u2029``）与控制字符。
* **I2 限宽** —— 标题 ``display_width_units ≤ 80``、作者 ``≤ 40``，对任意输入
  （含超长 ZWJ 链、国旗、分解韩文音节）都成立。
* **I3 簇完整** —— 截断只在 ``regex`` ``\\X`` 字形簇边界下刀，不切开任何簇。
* **I4 不动点** —— ``normalize(normalize(x)) == normalize(x)``（标题与
  description 两个返回值）；生产组合 ``merge_metadata → finalize_presentation_metadata``
  再执行一次结果不变。
* **I5 原文保留** —— 标题被改动时，完整原标题（不 strip）是输出 description 的
  逐字子串；输入 description（含首尾空白、纯空白）也是输出 description 的逐字子串。
* **I6 合规输入不变** —— 已满足 I1/I2 的 ``(title, description)`` 逐字不变
  （含 description 首尾空白）。
* **I7 生产入口** —— 从 MRA fixture 走 ``merge_metadata → finalize_presentation_metadata``，
  在"仅提供 description override"的变体下，最终 description 同时含所选 description
  与原多行标题。
* **I8 编辑接口** —— ``EditMetadataRequest`` 对 Cc / Zl / Zp 字符返回 422
  （见 ``api/routes/metadata.py``，本模块不参与）。

调用点只有元数据写入边界（``api/services/media_metadata.py`` 的
``merge_metadata`` / ``finalize_presentation_metadata``），渲染层不再做二次
兜底。模块是纯函数集合：不读配置、不做 IO，离线存量修复脚本可以直接复用。
"""

import unicodedata

import regex

from .logging import setup_logger

logger = setup_logger("metadata_text")

#: 标题显示宽度上限（单位见 :func:`display_width_units`）。
TITLE_MAX_UNITS: float = 80.0
#: 作者显示宽度上限。
AUTHOR_MAX_UNITS: float = 40.0

_ELLIPSIS = "\u2026"
_ZWJ = "\u200d"

# 完整 Unicode 字形簇（Grapheme Cluster Boundary，UAX #29）：I3 的切分只认它，
# 手写的近似实现（ZWJ/组合记号/国旗/韩文音节子集）会持续漏规则。
_CLUSTER = regex.compile(r"\X")

# 句末标点：命中时优先在这里断开，且不补省略号。
_SENTENCE_END = frozenset("。！？!?；;.…")

# 断句/词边界回退的最小保留宽度：比这更短的断点丢内容太多，不如直接补省略号。
_MIN_KEEP_UNITS: float = TITLE_MAX_UNITS / 2

# 分隔符统一：换行族 -> "\n"（切行用），制表符 -> 空格（直接删掉会把两个词粘成
# 一个）。其余控制字符由 ``_strip_control_chars`` 删除。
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

    取第一条"截断后仍含字母或数字"的行（纯表情/标点行跳过，全不合格返回空串
    交上层兜底），超宽才截断（优先句末标点、否则补 ``…``）。标题被改动时，完整
    原标题（不 strip）写进 description（I5），description 已逐字包含原标题时
    不重复写入。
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

    flat = " ".join(_strip_control_chars(_unify_separators(author)).split())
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


def _has_alnum(text: str) -> bool:
    """含字母、数字或 CJK（``str.isalnum`` 对 CJK 为真）才算有内容。"""
    return any(char.isalnum() for char in text)


def _normalize_title_text(title: str) -> str:
    unified = _strip_control_chars(_unify_separators(title))
    for line in unified.split("\n"):
        truncated = _truncate(line, TITLE_MAX_UNITS)
        if _has_alnum(truncated):
            return truncated
    return ""


def _preserve_original(original: str, normalized: str, description: str) -> str:
    """I5：标题被改动时，完整原标题（不 strip）逐字保留在 description 里。"""
    text = _as_text(description)
    if normalized == original:
        return text
    if text == "":
        return original
    if original in text:
        return text
    return original + "\n\n" + text


def _grapheme_clusters(text: str) -> list[str]:
    return _CLUSTER.findall(text)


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
    """I2/I3：只在字形簇边界下刀，输出宽度对任意输入都 ≤ ``max_units``。"""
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

    # 单个字形簇本身就超预算（整簇的 ZWJ 链、国旗堆）：整簇不得入输出。
    if cut == 0:
        return ""

    if sentence_cut and sentence_total >= _MIN_KEEP_UNITS:
        return "".join(clusters[:sentence_cut]).rstrip()

    cut = _rewind_to_word_boundary(clusters, cut)
    head = "".join(clusters[:cut]).rstrip()
    if not head:
        return ""
    return head + _ELLIPSIS
