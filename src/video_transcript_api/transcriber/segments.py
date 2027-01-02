"""统一的"带时间片段"读取适配器。

背景（均来自生产环境实测，而非猜测）：
    - `transcript_funasr.json`（生产 FunASR 转写产物）顶层含 `segments` 数组，
      每条字段为 `start_time`/`end_time`（float 秒）、`text`、`speaker`、`words`。
    - 仓库内部分历史测试样例（test_cache_dir/ 下）使用 `start`/`end` 命名
      （无 `_time` 后缀），需要同时兼容两种命名。
    - `llm_processed.json` 的 dialogs 时间是 `"00:00:41"` 这种 HH:MM:SS 字符串，
      需要能解析为秒数。
    - `transcript_capswriter.txt` 是纯文本、无时间信息；未来会出现 FunASR 兼容
      格式的 `transcript_capswriter.json`（结构同 funasr，但没有 speaker 字段）。

本模块把这些落盘格式统一读取/规范化为一份 `list[dict]`，供上层（如字幕分片、
摘要定位等）消费。核心不变式——**文本永不丢失**：只要一条记录有非空 `text`，
即便时间字段缺失或损坏，也必须保留该条目（把时间置为 `None`），绝不能因为
时间脏就整条丢弃。
"""

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ..utils.logging import setup_logger
from ..utils.time_parsing import (
    _CLOCK_INTEGER_COMPONENT_PATTERN,
    _CLOCK_SECONDS_COMPONENT_PATTERN,
    parse_time_to_seconds,
)

logger = setup_logger("segments_adapter")

# 允许作为"时间片段来源文件"的候选文件名，按优先级从高到低排列。
# funasr 原生输出优先；capswriter 的 FunASR 兼容 JSON（无 speaker 字段）次之。
_SEGMENT_SOURCE_FILENAMES = ("transcript_funasr.json", "transcript_capswriter.json")

def sanitize_time_pair(
    start: Optional[float], end: Optional[float]
) -> Tuple[Optional[float], Optional[float]]:
    """校验一对时间戳的合理性，摘掉不合逻辑的值，但绝不影响调用方对文本的保留。

    权威实现归位于此（时间解析工具的统一家，`parse_time_to_seconds` 也在这里）。
    三条 YouTube 字幕解析路径（youtube-transcript-api 分段 / TikHub XML / SRT，
    见 `downloaders/subtitle_types.py` 的历史文档）以及本模块自身的
    `normalize_segments` 都要经过这同一道校验，统一"诚实降级"口径：宁可时间
    字段是 None，也不能是一个误导下游的负数或倒挂区间。`downloaders/
    subtitle_types.py` 从本模块导入并 re-export，保持既有 import 路径可用。

    校验只做数值合理性判断，不做有限性 (isfinite) 检查——那一层容错由各调用方
    在算出 start / end 之前（如经 `parse_time_to_seconds`）就已经做过。

    规则（按顺序应用）：
        1. start 为负数 -> start 置 None（负的起始时间没有物理意义，常见
           于上游 start 字段本身就是脏数据）
        2. end 为负数 -> end 置 None（常见于 end = start + duration 中
           duration 为负、且求和结果本身也变成负数的情况）
        3. start、end 均非 None 且 end < start（区间倒挂：duration 为负但
           求和结果仍非负、或时间轴书写顺序颠倒）-> end 置 None

    参数:
        start: 起始时间（秒），None 表示不可用
        end: 结束时间（秒），None 表示不可用

    返回:
        (start, end): 按上述规则校验后的元组；text 字段的保留完全不受
        此函数影响，调用方应始终保留原文本
    """
    if start is not None and start < 0:
        start = None
    if end is not None and end < 0:
        end = None
    if start is not None and end is not None and end < start:
        end = None
    return start, end


def interpolate_segment_times(
    start: Optional[float],
    end: Optional[float],
    text_parts: Sequence[str],
) -> List[Tuple[Optional[float], Optional[float]]]:
    """按文本字符占比插值连续片段时间，保持首尾对齐且无时间空洞。

    ``start`` 和 ``end`` 必须是有限秒数，且 ``end`` 严格大于 ``start``；
    否则为每个文本片段返回 ``(None, None)``，由调用方保留文本并诚实降级。
    当非空片段的总字符数为零时，使用片段数量做稳定的等长切分。

    Args:
        start: 原始区间起点（秒）。
        end: 原始区间终点（秒）。
        text_parts: 已按业务规则切好的文本片段，顺序必须与输出一致。

    Returns:
        与 ``text_parts`` 一一对应的 ``(start, end)`` 时间对。
    """
    if not text_parts:
        return []

    if (
        start is None
        or end is None
        or not math.isfinite(start)
        or not math.isfinite(end)
        or end <= start
    ):
        return [(None, None) for _ in text_parts]

    span = end - start
    if not math.isfinite(span):
        return [(None, None) for _ in text_parts]

    text_lengths = [len(text) for text in text_parts]
    total_characters = sum(text_lengths)
    if total_characters == 0:
        denominator = len(text_parts)
        boundaries = [
            start + span * index / denominator
            for index in range(denominator)
        ] + [end]
    else:
        cumulative_characters = 0
        boundaries = [start]
        for index, text_length in enumerate(text_lengths[:-1], start=1):
            cumulative_characters += text_length
            boundaries.append(
                start + span * cumulative_characters / total_characters
            )
        boundaries.append(end)

    return list(zip(boundaries, boundaries[1:]))


def normalize_segments(
    raw: Union[Dict[str, Any], List[Any], None]
) -> Optional[List[Dict[str, Any]]]:
    """把裸 list 或 `{"segments": [...]}` 两种形态的原始数据规范化。

    产出的每条记录形如：
        `{"start_time": float|None, "end_time": float|None, "text": str}`
        若原始数据里有 `speaker` 字段，则额外携带 `"speaker": str`；
        若原始数据没有 speaker，绝不编造 "unknown" 之类占位值。

    字段名兼容 `start_time|start`、`end_time|end`（优先取 `_time` 后缀版本）。

    解析出的 (start_time, end_time) 对会再经 `sanitize_time_pair` 清洗一遍——
    与三条 YouTube 字幕解析路径同一口径：end < start 的倒挂区间会把 end_time
    置 None，不放行给下游。

    核心不变式——文本永不丢失：只要 `text` 非空，即便时间解析失败，也保留该
    条目（时间置 None）；只有 `text` 缺失/为空（含纯空白）的条目才会被跳过。

    Args:
        raw: 顶层 dict（含 `segments` 键）或裸 list；其他类型视为非法。

    Returns:
        规范化后的 list[dict]；若没有任何有效条目（含结构非法、全部无效），
        返回 None。
    """
    if isinstance(raw, dict):
        items = raw.get("segments")
    elif isinstance(raw, list):
        items = raw
    else:
        return None

    if not isinstance(items, list):
        return None

    normalized: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            # 非 dict 的脏条目直接跳过，不影响其余合法条目
            continue

        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            # 文本缺失/为空（含纯空白）的条目没有留存价值，跳过
            continue

        start_raw = item.get("start_time", item.get("start"))
        end_raw = item.get("end_time", item.get("end"))

        start_time, end_time = sanitize_time_pair(
            parse_time_to_seconds(start_raw), parse_time_to_seconds(end_raw)
        )
        entry: Dict[str, Any] = {
            "start_time": start_time,
            "end_time": end_time,
            "text": text,
        }

        speaker = item.get("speaker")
        if speaker is not None:
            entry["speaker"] = str(speaker)

        normalized.append(entry)

    return normalized if normalized else None


def load_segments(cache_dir: Path) -> Optional[List[Dict[str, Any]]]:
    """从缓存目录读取带时间片段的转写数据。

    读取优先级：`transcript_funasr.json` > `transcript_capswriter.json`。
    若较高优先级的来源不存在、JSON 损坏，或规范化后没有任何有效条目
    （视为"该来源无可用数据"），则依次尝试下一优先级来源；全部尝试失败时
    记一条 warning 日志并返回 None——本函数不抛异常，调用方无需
    try/except 包裹。

    注：`transcript_capswriter.txt` 是纯文本、没有时间信息，不作为片段来源。

    Args:
        cache_dir: 单个媒体的缓存目录（即包含 transcript_*.json 的目录）。

    Returns:
        规范化后的 list[dict]；找不到可用数据时返回 None。
    """
    cache_dir = Path(cache_dir)

    for filename in _SEGMENT_SOURCE_FILENAMES:
        file_path = cache_dir / filename

        try:
            # `exists()` 也纳入这同一个 try：pathlib 只静默 ENOENT/ENOTDIR 之类
            # "路径本就不存在"的错误，但当缓存目录的父目录缺少执行位（EACCES，
            # 如生产环境权限配置错误）时会重抛 PermissionError（OSError 子类）。
            # 若 `exists()` 留在 try 之外，这种权限问题会让本函数破坏"从不抛
            # 异常"的契约，直接崩溃给调用方，而非按现有语义降级到下一来源。
            if not file_path.exists():
                continue
            with file_path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError, RecursionError) as exc:
            # 用 ValueError（而非只列 json.JSONDecodeError）兜底，覆盖三类子类
            # 场景，缺一都会破坏本模块"从不抛异常"的契约：
            #   - json.JSONDecodeError 本身就是 ValueError 子类，JSON 语法损坏
            #     （如截断的 "{not valid json"）走这条路径。
            #   - UnicodeDecodeError 也是 ValueError 子类（经 UnicodeError），
            #     非法 UTF-8 字节（如生产环境偶发的编码损坏文件）会触发它。
            #   - gate-r26 P2：Python 3.11+ 对 int<->str 转换设了 4300 位数字
            #     上限（sys.set_int_max_str_digits），json.load() 解析含超长
            #     整数（如损坏导出文件里被污染成天文数字的时间字段）的 JSON
            #     时，会在 int() 解析内部抛出一个**裸** ValueError——它不是
            #     json.JSONDecodeError 的实例，之前只列 json.JSONDecodeError
            #     的 except 元组会漏接它，导致 load_segments() 直接崩溃而不是
            #     按现有语义降级到下一优先级来源。三者统一用 ValueError 兜底，
            #     不必再逐个子类列出。
            # RecursionError 是 RuntimeError 的子类而非 OSError/ValueError——
            # 病态深度嵌套的 JSON（如构造攻击或损坏导出文件里的 "[[[[...]]]]"）
            # 会让 json.load() 的递归下降解析器超出 Python 默认递归深度抛出
            # RecursionError，同样必须单独列出。四者同等对待：记 warning，尝试
            # 下一优先级来源。PermissionError 是 OSError 子类，同样被覆盖。
            logger.warning(f"读取时间片段文件失败，尝试下一优先级来源: {file_path} ({exc})")
            continue

        segments = normalize_segments(raw)
        if segments:
            return segments

        logger.warning(f"时间片段文件无有效条目，尝试下一优先级来源: {file_path}")

    logger.warning(f"未找到可用的时间片段来源: {cache_dir}")
    return None
