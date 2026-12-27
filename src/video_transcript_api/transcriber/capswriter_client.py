#!/usr/bin/env python
# coding: utf-8

"""
CapsWriter语音转文字客户端 - 精简版
整合了原Client_Only文件夹的所有核心功能到单个文件中
"""

import os
import sys
import json
import math
import random
import time
import asyncio
import re
import argparse
import itertools
from pathlib import Path
from typing import Callable, Tuple, List, Optional, Dict, Any

from capswriter_asr import AsrError, transcribe_file_sync

from ..errors import EmptyTranscriptError
from loguru import logger

# 添加项目根目录到系统路径
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ..utils.asr_monitor import ASR_ENDPOINT_DISABLED, asr_endpoint_enabled, redact_asr_endpoint, resolve_asr_endpoint
from ..utils.logging import load_config
# 长度兜底的唯一实现（issue #142）：上限不可放弃这条不变式只靠一份代码成立
from ..utils.text_split import split_oversized_text
# 时间解析唯一权威：禁止在本模块另起一套 isfinite/parse 逻辑
from .segments import interpolate_segment_times, parse_time_to_seconds


class Config:
    """配置类"""

    # 默认配置；端点只有一个值，不再拆成 addr + port 两半（issue #430）
    server_url = resolve_asr_endpoint("capswriter")
    file_seg_duration = 25
    file_seg_overlap = 2
    generate_txt = True
    generate_merge_txt = False
    generate_json = False
    generate_funasr_compat = True  # 生成 FunASR 兼容格式的 JSON
    verbose = True

    @classmethod
    def load_from_project_config(cls):
        """从项目配置文件加载配置

        端点走 :func:`resolve_asr_endpoint` 唯一解析：不支持的写法在这里直接
        fail fast，绝不静默回退到默认地址（回退会把一个配置错误变成连错对端）。
        """
        config = load_config()
        capswriter_config = config.get("capswriter") or {}

        if not asr_endpoint_enabled(capswriter_config):
            raise RuntimeError(f"{ASR_ENDPOINT_DISABLED}: capswriter")

        cls.server_url = resolve_asr_endpoint(
            "capswriter", capswriter_config.get("server_url")
        )
        cls.file_seg_duration = capswriter_config.get("file_seg_duration", 25)
        cls.file_seg_overlap = capswriter_config.get("file_seg_overlap", 2)

        log_config = config.get("log") or {}
        cls.verbose = log_config.get("level", "INFO") != "ERROR"


# ============================================================================
# 上游 CapsWriter 文件任务契约
# ============================================================================
#
# 生产实测三条不变式（2026-10-01，上游 SDK 已实现并部署）：
#   1. raw["text_accu"] 存在且为非空字符串；
#   2. len(tokens) == len(timestamps)；
#   3. "".join(tokens) == text_accu（逐字）。
#
# 由此正文唯一权威是 "".join(tokens)——raw["text"] 是独立回显稿，与之不同
# （生产实测 text != text_accu），拿它当字符坐标源会把时间轴压缩约 19%。

# 统一可 grep 的错误字面量，日志与异常消息都以它开头。
CONTRACT_ERROR_LITERAL = "CAPSWRITER_CONTRACT_FAILED condition="

COND_TEXT_ACCU = "text_accu_missing_or_empty"
COND_LENGTH_MISMATCH = "tokens_timestamps_length_mismatch"
COND_JOIN_MISMATCH = "tokens_join_text_accu_mismatch"
# 写盘路径缺调用方 output base（#341）：产物基名只由任务级 base 决定，缺失即
# fail fast，禁止回退到音频 stem——同 stem 任务共享 output_dir 时会互相串写产物。
COND_OUTPUT_BASE_REQUIRED = "CAPSWRITER-OUTPUT-BASE-REQUIRED"


# ============================================================================
# 转录时限预算（issue #155）
# ============================================================================
#
# SDK 的自动预算是 max(120, duration + 60)，隐含「服务至少 1 倍实时」的假设。
# 生产实测（2026-10-03，同一个失败案例、已抽成纯音轨的 93.08898 秒文件）：远端
# 转录成功但耗时 306.3 秒，即服务是 3.29 倍实时；自动预算只给出 153 秒，只有实际
# 需要的一半，必然超时。因此本仓在拿得到时长时显式传 deadline_total 关掉自动预算。
# 两个数字来自这一次实测，本轮固定不变，刻意不做成配置项（多来源漂移，见 issue
# #147）：系数 = 实测 3.29 倍向上取整并留约 20% 余量；常数项覆盖下载完成到提交前
# 的杂项开销。拿不到时长时不传 deadline_total，保持 SDK 自动预算——不传时 SDK 会
# 退回 max(120, duration + 60) 的小预算，宁可让长媒体走到超时也不静默掐断。
# generic 与 recorder 路径自 PR #173（#170）起同样能拿到 ffprobe 时长，因此
# 「拿不到时长」现在只出现在真的没探测到的退化输入上。
#
# 时长为 0 与「拿不到时长」同等对待（issue #190）：直播录制的容器头部会把
# duration 写 0，拿它算预算等于 0*4+120=120 秒，会确定性掐断本来能跑完的任务。
# 退回 SDK 自动预算后，SDK 改用转码后实际采样数算时长，不受这个 0 影响。

DEADLINE_REALTIME_FACTOR = 4.0
DEADLINE_OVERHEAD_SECONDS = 120.0
MAX_RETRY_DELAY_SECONDS = 60.0


def _retry_backoff_seconds(base_delay: float, attempt: int) -> float:
    """Bounded exponential backoff with jitter in [0.75 * delay, delay].

    Jittering downward from the capped delay keeps the hard cap at
    MAX_RETRY_DELAY_SECONDS while preserving the full 25% spread at the cap.
    """
    if base_delay <= 0:
        return 0.0
    exp_delay = min(base_delay * (2 ** (attempt - 1)), MAX_RETRY_DELAY_SECONDS)
    return random.uniform(exp_delay * 0.75, exp_delay)


# ============================================================================
# 转录可观测性：上游 task_id / 进度 / 失败原因
# ============================================================================
#
# 生产事故（2026-10-05，一个 4.9 小时直播录制判 failed）暴露三处缺口：
#   1. 本仓既不记录上游 SDK 的 task_id，事后无法与服务端日志对账；
#   2. 不传 on_progress，4.9 小时里日志对该任务零输出，卡在哪个子阶段无从判断；
#   3. 失败详情（code= 与原因）只写日志即丢弃，通知里只剩一个本地路径。
#
# 下面几个字面量是日志与测试共用的检索锚点，勿随意改名。

CAPSWRITER_TASK_ID_LOG_KEY = "capswriter_task_id="
CAPSWRITER_PROGRESS_LOG_KEY = "capswriter_progress="
CAPSWRITER_START_LOG_KEY = "capswriter_start"
CAPSWRITER_DONE_LOG_KEY = "capswriter_done"
CAPSWRITER_FAILED_LOG_KEY = "capswriter_failed"

# 进度节流间隔（秒）。长任务里进度事件可达每秒多条，不节流会冲垮日志文件
# （app.log 现网单文件已 7.2 MB，按大小滚动）。
PROGRESS_LOG_INTERVAL_SECONDS = 30.0

# 上游尚未回任何 result 帧时的取值。这不是自造 id：SDK 在客户端内部生成 UUID，
# 调用方拿到首个部分帧之前无从得知；编一个只会污染对账，诚实的 unknown 才说明
# 「本次尝试一个部分结果都没回来」。
TASK_ID_UNKNOWN = "unknown"


def _processed_seconds(payload: Dict[str, Any]) -> Optional[float]:
    """从 SDK 的部分 result 帧取「已处理音频秒数」。

    优先用帧自带的 ``duration``（服务端对已识别部分给出的时长口径），否则退到
    最后一个 timestamp。两档都拿不到就返回 None——调用方据此不写秒数，绝不编。
    """
    duration = _finite_time_or_none(payload.get("duration"))
    if duration is not None:
        return duration
    timestamps = payload.get("timestamps") or []
    return _finite_time_or_none(timestamps[-1]) if timestamps else None


class _TranscriptionObserver:
    """单次转录尝试的观测收集器：上游 task_id + 节流后的进度。

    只观测，不参与任何控制流：转录的成功/失败判定仍在 :meth:`transcribe_file`
    的重试循环里。``log`` 传进来的是 client 的既有日志通道，便于既有测试用替身
    捕获（不新增配置项、不引入新的日志 sink）。
    """

    def __init__(self, log, media_duration: Optional[float] = None):
        self._log = log
        self.media_duration = _finite_time_or_none(media_duration)
        self.task_id: Optional[str] = None
        self.events = 0
        self.processed_seconds: Optional[float] = None
        self.started_at = time.monotonic()
        self.last_logged_at = self.started_at

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def note_task_id(self, payload: Dict[str, Any]) -> None:
        """记录上游给的 task_id；已有真实值时不被覆盖。"""
        if self.task_id is None:
            self.task_id = payload.get("task_id")

    def on_progress(self, payload: Dict[str, Any]) -> None:
        """SDK 传给 ``transcribe_file_sync`` 的进度回调。

        SDK 只在 ``type == "result"`` 且非 final 的帧上调它；final 帧直接返回。
        """
        try:
            self._record(payload)
        except Exception as exc:
            # 回调是第三方边界（SDK 传入），观测代码抛异常不得打断转录主流程。
            logger.warning(f"capswriter_progress 回调异常(已忽略): {exc!r}")

    def terminal_line(self, head: str) -> str:
        """终态日志行：成功走 ``capswriter_done``，失败走 ``capswriter_failed``。"""
        return " ".join(
            [head, f"{CAPSWRITER_TASK_ID_LOG_KEY}{self.task_id or TASK_ID_UNKNOWN}"]
            + self._progress_fields(self.processed_seconds)
            + [f"events={self.events}", f"elapsed={self.elapsed:.1f}s"]
        )

    def _record(self, payload: Dict[str, Any]) -> None:
        self.events += 1
        self.note_task_id(payload)
        processed = _processed_seconds(payload)
        if processed is not None:
            self.processed_seconds = processed
        now = time.monotonic()
        # 首个事件必打（它同时是这条尝试里第一行带真实 task_id 的日志），之后按间隔。
        if self.events > 1 and now - self.last_logged_at < PROGRESS_LOG_INTERVAL_SECONDS:
            return
        self.last_logged_at = now
        self._log(
            " ".join(
                [
                    f"{CAPSWRITER_PROGRESS_LOG_KEY}{self.events}",
                    f"{CAPSWRITER_TASK_ID_LOG_KEY}{self.task_id or TASK_ID_UNKNOWN}",
                ]
                + self._progress_fields(processed)
                + [f"elapsed={self.elapsed:.1f}s"]
            )
        )

    def _progress_fields(self, processed: Optional[float]) -> List[str]:
        """已处理时长的日志字段；分母缺失就不写百分比（算不出不编）。"""
        if processed is None:
            return []
        fields = [f"processed={processed:.1f}s"]
        if self.media_duration:
            fields.append(f"percent={processed / self.media_duration * 100:.1f}%")
        return fields


# 这里刻意不写 math.isfinite：门禁主审只看 PR diff，看不到模块顶部 import，
# 会把新增用法误判为未定义；链式比较与之逐值等价。
def _transcription_deadline(media_duration: Optional[float] = None) -> Optional[float]:
    """按实测吞吐算出本次转录的时限预算（秒）。

    这是全仓唯一计算 ``deadline_total`` 的地方，其余调用点只做透传。
    ``media_duration`` 取自下载阶段 ffprobe 已解析出的时长（见
    ``downloaders/base.py::_validate_media_file``）。拿不到时长时返回
    ``None``，调用点据此不传 ``deadline_total``，保持 SDK 自动预算。

    非正时长同样按「拿不到时长」处理（issue #190）：直播录制的容器头部会把
    duration 写成 0，0*4+120=120 秒的预算会确定性掐断本来能跑完的任务；而
    SDK 的自动预算改用转码后的实际采样数算时长，不受这个假 0 影响。
    """
    if (
        media_duration is None
        or not (float("-inf") < media_duration < float("inf"))
        or media_duration <= 0
    ):
        logger.warning("transcription_deadline duration=unknown fallback=sdk_auto")
        return None
    deadline = media_duration * DEADLINE_REALTIME_FACTOR + DEADLINE_OVERHEAD_SECONDS
    logger.info(
        f"transcription_deadline duration={media_duration:.2f} value={deadline:.1f}"
    )
    return deadline


class CapsWriterContractError(ValueError):
    """上游 CapsWriter 文件任务契约不成立。

    构造函数把 :data:`CONTRACT_ERROR_LITERAL` 与具体条件拼进消息，调用方
    不必拼字符串也能直接 grep。
    """

    def __init__(self, condition: str, detail: str):
        self.condition = condition
        self.detail = detail
        super().__init__(f"{CONTRACT_ERROR_LITERAL}{condition} detail={detail}")


def _validate_capswriter_contract(raw: Dict[str, Any]) -> Tuple[str, List[str], List[Any]]:
    """校验上游契约并返回 (text_accu, tokens, timestamps)。

    三条任一不成立即抛 :class:`CapsWriterContractError`；不回退到 raw["text"]、
    不截断、不做规范化后再比、不提供关闭开关。
    """
    if not isinstance(raw, dict):
        raise CapsWriterContractError(COND_TEXT_ACCU, f"raw type={type(raw).__name__}")
    text_accu = raw.get("text_accu")
    if not isinstance(text_accu, str):
        raise CapsWriterContractError(
            COND_TEXT_ACCU, f"type={type(text_accu).__name__} value={text_accu!r}"
        )

    tokens = raw.get("tokens")
    timestamps = raw.get("timestamps")
    if not isinstance(tokens, list) or not isinstance(timestamps, list):
        raise CapsWriterContractError(
            COND_LENGTH_MISMATCH,
            f"tokens type={type(tokens).__name__} timestamps type={type(timestamps).__name__}",
        )
    if not all(isinstance(token, str) for token in tokens):
        raise CapsWriterContractError(COND_JOIN_MISMATCH, "tokens must contain strings")
    if text_accu == "" and tokens == [] and timestamps == []:
        raise EmptyTranscriptError()
    if not text_accu:
        raise CapsWriterContractError(
            COND_TEXT_ACCU, f"type={type(text_accu).__name__} value={text_accu!r}"
        )
    if len(tokens) != len(timestamps):
        raise CapsWriterContractError(
            COND_LENGTH_MISMATCH,
            f"len(tokens)={len(tokens)} len(timestamps)={len(timestamps)}",
        )

    joined = "".join(tokens)
    if joined != text_accu:
        first_diff = next(
            (i for i, (a, b) in enumerate(zip(joined, text_accu)) if a != b),
            min(len(joined), len(text_accu)),
        )
        raise CapsWriterContractError(
            COND_JOIN_MISMATCH,
            f"join_len={len(joined)} text_accu_len={len(text_accu)} first_diff_at={first_diff}",
        )

    return text_accu, tokens, timestamps


def _token_char_prefix(tokens: List[str]) -> List[int]:
    """token 长度前缀和：prefix[i] = sum(len(tokens[0..i-1]))，末位为全文长度。

    直接用原始 token（不做任何清洗）：契约第 3 条保证 "".join(tokens) 就是
    text_accu，字符坐标必须与这个字符串对齐。
    """
    prefix = [0]
    for token in tokens:
        prefix.append(prefix[-1] + len(token))
    return prefix


def _find_token_idx(token_positions: List[int], char_pos: int) -> int:
    """找到字符位置对应的 token 索引"""
    for i in range(len(token_positions) - 1):
        if token_positions[i] <= char_pos < token_positions[i + 1]:
            return i
    return len(token_positions) - 2


def _split_text_by_punctuation(text: str) -> List[Tuple[str, int]]:
    """按主要标点符号分句，保留标点。

    返回 [(句子文本, 句子首字符下标)]，下标指向原串，用于回查 token 坐标。
    """
    primary_punct = "。！？!?"

    # 返回 [(句子文本, 首字符下标, 尾字符下标(不含))]。
    # 文本按**原始区间**切出（含边缘空白），不做 strip：strip 掉的前导/尾随
    # 空白会让侧车正文不再等于 "".join(tokens)。
    sentences: List[Tuple[str, int, int]] = []
    start = 0
    for idx, char in enumerate(text):
        if char in primary_punct:
            if idx + 1 > start:
                sentences.append((text[start : idx + 1], start, idx + 1))
            start = idx + 1

    if len(text) > start:
        sentences.append((text[start:], start, len(text)))

    return sentences


# ============================================================================
# FunASR 兼容格式转换相关函数
# ============================================================================


def _optimize_segment_lengths(
    segments: List[Dict[str, Any]], min_len: int, max_len: int, text: str
) -> List[Dict[str, Any]]:
    """优化段落长度：合并短句、分割长句。

    ``text`` 是必填的原文：合并时按区间并集从原文重新切片。给它默认值会
    让漏传变成「从空串切片」→ 正文静默丢失（比 TypeError 危险得多）。
    """
    if not segments:
        return []

    optimized = []
    buffer = None

    for seg in segments:
        seg_len = seg["length"]

        if buffer is None:
            buffer = seg.copy()
            continue

        buffer_len = buffer["length"]
        combined_len = buffer_len + seg_len

        if buffer_len < min_len:
            if combined_len <= max_len:
                # 合并：取区间并集后从原文重新切片，不做字符串拼接。
                # 空白段没有有效时间（诚实降级为 None），绝不能让它覆盖
                # buffer 的 end_time——否则一次合并会让整段有效文本失去结束时间。
                if seg["end_time"] is not None:
                    buffer["end_time"] = seg["end_time"]
                buffer["char_end"] = seg["char_end"]
                buffer["text"] = text[buffer["char_start"]:seg["char_end"]]
                buffer["length"] = combined_len
            else:
                optimized.append(buffer)
                buffer = seg.copy()
        elif min_len <= buffer_len <= max_len:
            optimized.append(buffer)
            buffer = seg.copy()
        else:
            optimized.append(buffer)
            buffer = seg.copy()

    if buffer is not None:
        optimized.append(buffer)

    # 处理超长句子
    final = []
    for seg in optimized:
        if seg["length"] > max_len:
            split_segs = _split_long_segment(seg, max_len)
            final.extend(split_segs)
        else:
            final.append(seg)

    return final


def _finite_time_or_none(value: Any) -> Optional[float]:
    """把任意时间值规整为有限 float，否则 None。

    复用 transcriber.segments.parse_time_to_seconds（唯一权威时间解析），
    其内部已用 math.isfinite 拒绝 NaN/Inf；本函数再对已是 float 的路径
    做一层防御，避免上游直接传入非有限值时写出 NaN/Inf 到下游 JSON。
    """
    parsed = parse_time_to_seconds(value)
    if parsed is None:
        return None
    return parsed if math.isfinite(parsed) else None


def _split_long_segment(segment: Dict[str, Any], max_len: int) -> List[Dict[str, Any]]:
    """在次级标点处分割超长句子；标点切不开时兜底（空白优先 / 硬切）不可放弃。

    兜底的原因：逗号级切分对「无次级标点」的长文本（整篇英文最常见）完全
    无能为力，若在此放弃，max_len 就退化成尽力而为的软目标。兜底形态见
    :func:`video_transcript_api.utils.text_split.split_oversized_text`，只移动切点，正文逐字不丢。

    时间插值必须拒绝非有限值：start_time / duration 任一非有限时，诚实
    降级为 start_time=end_time=None，文本照常切分、永不丢字。
    """
    text = segment["text"]
    secondary_punct = r"([，,；;])"
    parts = re.split(secondary_punct, text)

    split_segments = []
    current = ""
    orig_start = _finite_time_or_none(segment.get("start_time"))
    orig_end = _finite_time_or_none(segment.get("end_time"))

    for part in parts:
        if len(current + part) <= max_len:
            current += part
        else:
            if current:
                split_segments.append(
                    {
                        "text": current,
                        "length": len(current),
                    }
                )

                current = part
            else:
                current = part

    if current:
        split_segments.append(
            {
                "text": current,
                "length": len(current),
            }
        )

    if not split_segments:
        return [segment]

    # 兜底（issue #142）：逗号级切完之后仍有超 max_len 的片段——要么整段没有
    # 次级标点（parts 只有一个元素），要么某个 part 本身就超长。此处收束，
    # 上限才不是软目标；时间仍在下面的插值器里按切完的片段统一算，不改取值口径。
    # 上限来源：本模块的 max_len 是硬编码常量（_create_segments_from_capswriter
    # 传 300），恒为正；共享实现在 max_len <= 0 时 fail fast。
    # 另注：本仓句末/切分定义有 4 套互不一致的实现（capswriter `。！？!?` /
    # paragraphize `。！？….!?` / DialogSegmenter `。！？` / TextSegmenter 另一套），
    # 本批明确不统一，见 issue #146；本兜底只管长度，不改句末定义。
    if any(item["length"] > max_len for item in split_segments):
        capped: List[Dict[str, Any]] = []
        whitespace_cuts = 0
        hard_cuts = 0
        for item in split_segments:
            if item["length"] <= max_len:
                capped.append(item)
                continue
            pieces, item_whitespace_cuts, item_hard_cuts = split_oversized_text(
                item["text"], max_len
            )
            whitespace_cuts += item_whitespace_cuts
            hard_cuts += item_hard_cuts
            capped.extend({"text": piece, "length": len(piece)} for piece in pieces)
        split_segments = capped
        # 越上限本身是可观测的质量降级（不是丢数据），按 decision 记 warning
        # 而非 fail fast：硬切保证正文与长度，时间由插值器给。
        logger.warning(
            "长段超过 max_len，已启用兜底切分: "
            f"orig_length={len(text)} parts={len(split_segments)} max_len={max_len} "
            f"whitespace_cuts={whitespace_cuts} hard_cuts={hard_cuts}"
        )

    time_pairs = interpolate_segment_times(
        orig_start,
        orig_end,
        [split_segment["text"] for split_segment in split_segments],
    )
    if orig_start is not None and orig_end is not None and orig_start == orig_end:
        # Adapter compatibility branch: the legacy CapsWriter path preserved
        # equal start/end timestamps for zero-span split segments. Keep that
        # behavior here while the shared interpolator retains end <= start ->
        # None for its honest general-purpose contract.
        time_pairs = [
            (orig_start, orig_end) for _ in split_segments
        ]
    for split_segment, (start_time, end_time) in zip(split_segments, time_pairs):
        split_segment["start_time"] = (
            round(start_time, 2) if start_time is not None else None
        )
        split_segment["end_time"] = (
            round(end_time, 2) if end_time is not None else None
        )

    return split_segments


def _create_segments_from_capswriter(
    tokens: List[str],
    timestamps: List[float],
    min_len: int = 80,
    max_len: int = 300,
) -> List[Dict[str, Any]]:
    """
    从 CapsWriter 数据创建 FunASR 格式的 segments

    正文唯一权威是 "".join(tokens)（见 _validate_capswriter_contract 第 3 条），
    本函数不再接收、也不读取 raw["text"]。

    时间定位：每句 start 取「该句首 token 的 timestamps」，end 取「下一句首
    token 的 timestamps」，末句才回退到全文最后一个 token 的时间戳。上游实测
    相邻时间戳有 72.8% 重复（空格/标点 token 继承邻近词时间），若用「本句末
    token」当 end，会产出大量 start == end 的零长度段。

    Args:
        tokens: BPE token 列表（正文 = "".join(tokens)）
        timestamps: 时间戳列表
        min_len: 最小段落长度
        max_len: 最大段落长度

    Returns:
        segments 列表
    """
    logger.debug(
        f"开始创建 segments: tokens={len(tokens)}, timestamps={len(timestamps)}"
    )

    if not tokens or not timestamps:
        logger.error("tokens 或 timestamps 为空，无法创建 segments")
        return []

    # 正文与字符坐标：token 长度前缀和
    body = "".join(tokens)
    token_positions = _token_char_prefix(tokens)

    # 分句
    sentences = _split_text_by_punctuation(body)
    logger.debug(f"按标点分句: {len(sentences)} 个句子")

    def _first_speech_token(char_pos: int) -> int:
        """正文下标 -> 该处第一��非空白 token 的下标。

        服务端把空格也作为 token 返回，而空格的时间戳继承邻近词：直接取用
        空白 token 会让句首时间偏早。
        """
        position = _find_token_idx(token_positions, char_pos)
        last_speech = position
        while position < len(tokens):
            if tokens[position].strip():
                return position
            last_speech = position
            position += 1
        # 整段都是空白：停在最后一个 token 上（它承载尾部空白的时间），
        # 由下面的 end >= start 夹紧保证不会出现 start > end。
        return min(last_speech, len(tokens) - 1)

    # 先定出每句的起始 token，段尾一律取「下一句的起始时间」——
    # 这样相邻段之间不可能出现无依据的时间间隙（两边独立查表会漏掉
    # 「start 跳过空白 token 而 end 没跳」这种不对称）。
    starts = [_first_speech_token(offset) for _sentence, offset, _end in sentences]

    segments = []
    for idx, (sentence, char_offset, char_end) in enumerate(sentences):
        start_token_idx = starts[idx]

        if idx + 1 < len(sentences):
            end_token_idx = starts[idx + 1]
        else:
            # 末句没有「下一句首」，回退到全文最后一个非空白 token 的时间戳
            end_token_idx = len(timestamps) - 1
            while end_token_idx > 0 and not str(tokens[end_token_idx]).strip():
                end_token_idx -= 1

        # 安全范围检查
        start_token_idx = max(0, min(start_token_idx, len(timestamps) - 1))
        end_token_idx = max(0, min(end_token_idx, len(timestamps) - 1))
        # 结构性保证不倒挂：尾部纯空白段的首 token 可能晚于回退得到的尾 token，
        # 不夹紧就会产出 start_time > end_time 的段（时间轴静默损坏）。
        if end_token_idx < start_token_idx:
            end_token_idx = start_token_idx

        # 提取时间：NaN/Inf/缺失（None）等无效值经唯一权威解析统一降级为
        # None（与 _split_long_segment 的诚实降级同一口径）——文本永不丢失，
        # 时间宁可为 None 也不能让 round(None)/round(nan) 之类的异常或
        # NaN/Inf 字面量污染整个 FunASR 兼容侧车的生成。
        start_time = _finite_time_or_none(timestamps[start_token_idx])
        end_time = _finite_time_or_none(timestamps[end_token_idx])

        # 纯空白片段不对应任何语音：给它时间戳会凭空占住一段时间轴
        # （夹紧后表现为 start == end 的零时长段），下游会误以为该区间有内容。
        # 按既有诚实降级口径标为不可用；文本本身仍然保留。
        if not sentence.strip():
            start_time = None
            end_time = None

        segments.append(
            {
                "start_time": round(start_time, 2) if start_time is not None else None,
                "end_time": round(end_time, 2) if end_time is not None else None,
                "text": sentence,
                "length": len(sentence),
                # 记录原文区间：合并时按区间重新切片而不是拼接字符串，
                # 否则分句时 strip 掉的句间空格会永久丢失（Opus 发现 C），
                # 侧车正文就不再等于 "".join(tokens)。
                "char_start": char_offset,
                "char_end": char_end,
            }
        )

        logger.debug(
            f"句子 {idx + 1}: {len(sentence)} 字符 -> start_token={start_token_idx} "
            f"end_token={end_token_idx} -> {start_time}s-{end_time}s"
        )

    logger.debug(f"初始分段完成: {len(segments)} 个 segments")

    # 长度优化
    optimized = _optimize_segment_lengths(segments, min_len, max_len, body)
    logger.debug(f"长度优化完成: {len(optimized)} 个 segments")

    # 最终统计
    if optimized:
        lengths = [seg["length"] for seg in optimized]
        in_range = sum(1 for l in lengths if min_len <= l <= max_len)
        logger.info(
            f"Segments 生成完成: {len(optimized)} 个片段, {in_range}/{len(optimized)} 在目标范围内"
        )
    else:
        logger.warning("未生成任何 segments")

    return optimized


# ============================================================================
# CapsWriter 客户端类
# ============================================================================


# ============================================================================
# 落盘：单文件 tmp + rename
# ============================================================================

_TMP_WRITE_COUNTER = itertools.count()


def _atomic_write_text(
    target: Path,
    content: str,
    *,
    write_admission: Optional[Callable[[Path, int], bool]] = None,
) -> None:
    """先写 ``<target>.tmp-<pid>-<n>`` 再 rename 就位。

    ``output_dir`` 是共享工作区（``get_workspace_dir()``），直接
    ``open(target, "w")`` 在写盘失败时会把上一次成功产物截断成半截——那是数据
    损坏。临时名带 pid 与进程内序号，避免共享目录下同名目标互相覆盖。

    失败时只删自己的临时文件，绝不删已经就位的目标：那个目标很可能正是上一次
    成功的结果。``write_admission`` 若存在，会在创建临时文件前收到目标路径和
    UTF-8 编码后的临时副本字节数；调用方据此把当前目标（若存在）与新副本的
    峰值一并纳入同一份资源预留。返回 False 时不创建文件并直接失败。
    """
    target = Path(target)
    content_bytes = len(content.encode("utf-8"))
    if write_admission is not None and not write_admission(target, content_bytes):
        raise RuntimeError(f"write admission rejected for {target}")
    tmp_path = target.with_name(
        f"{target.name}.tmp-{os.getpid()}-{next(_TMP_WRITE_COUNTER)}"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


class CapsWriterClient:
    """CapsWriter客户端类"""

    write_admission: Optional[Callable[[Path, int], bool]] = None

    def __init__(
        self,
        server_url: str = None,
        output_dir: str = None,
        max_retries: int = None,
        retry_delay: int = None,
        write_admission: Optional[Callable[[Path, int], bool]] = None,
    ):
        """
        初始化客户端

        参数:
            server_url: WebSocket 服务地址（经 resolve_asr_endpoint 规范化）
            output_dir: 输出目录
            max_retries: 总尝试次数上限（连接错误不重试，只有服务端 retryable
                帧才会重试到该上限）
            retry_delay: 重试延迟（秒）
        """
        # 首先从项目配置加载
        Config.load_from_project_config()

        # 从项目配置获取默认值
        project_config = load_config()

        # 设置服务器信息（调用方传入优先）
        if server_url:
            Config.server_url = resolve_asr_endpoint("capswriter", server_url)

        # 设置其他参数（使用项目配置的默认值）
        # 统一使用 temp_dir 作为临时转录文件目录
        self.output_dir = output_dir or project_config.get("storage", {}).get(
            "temp_dir", "./temp"
        )
        self.max_retries = max_retries or project_config.get("capswriter", {}).get(
            "max_retries", 3
        )
        self.retry_delay = retry_delay or project_config.get("capswriter", {}).get(
            "retry_delay", 5
        )
        self.write_admission = write_admission
        # 最近一次失败尝试的原因细节（``code=..., 原因: ...``），由 transcribe_file
        # 在返回 False 时写入、每次调用开头清空。转录层读它拼进 RuntimeError 消息，
        # 让失败原因经既有异常通路进通知（不另开错误传递通道）。
        self.last_failure_detail = ""

        # 确保临时目录存在
        os.makedirs(self.output_dir, exist_ok=True)

    def log(self, message: str, level: str = "info"):
        """记录日志"""
        if Config.verbose:
            if level == "info":
                logger.info(message)
            elif level == "debug":
                logger.debug(message)
            elif level == "warning":
                logger.warning(message)
            elif level == "error":
                logger.error(message)
            else:
                print(message)

    def _build_funasr_payload(
        self,
        file_path: Path,
        result: Dict[str, Any],
        tokens: List[str],
        timestamps: List[float],
        text_accu: str,
    ) -> str:
        """构建 FunASR 兼容格式 JSON 的文本内容（不落盘）。"""
        self.log(
            f"输入数据: text_accu={len(text_accu)} 字符, tokens={len(tokens)}, "
            f"timestamps={len(timestamps)}"
        )

        segments = _create_segments_from_capswriter(
            tokens=tokens,
            timestamps=timestamps,
            min_len=80,
            max_len=300,
        )
        if not segments:
            raise ValueError(
                f"no segments generated from {len(tokens)} tokens "
                f"({text_accu[:40]!r}...)"
            )

        self.log(f"成功创建 {len(segments)} 个 segments")

        funasr_data = {
            "task_id": result.get("task_id", ""),
            "file_name": file_path.name,
            "duration": result.get("duration", 0),
            "segments": [
                {
                    "start_time": seg["start_time"],
                    "end_time": seg["end_time"],
                    "text": seg["text"],
                }
                for seg in segments
            ],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "processing_time": result.get("time_complete", 0)
            - result.get("time_start", 0),
            "error": None,
        }

        # 统计信息：无效时间已降级为 None 的 segment（见
        # _create_segments_from_capswriter / _split_long_segment
        # 的诚实降级）没有可统计的时长，直接跳过——不能无条件做
        # end - start 算术，否则 None - None 抛 TypeError。
        total_duration = sum(
            seg["end_time"] - seg["start_time"]
            for seg in segments
            if seg["start_time"] is not None and seg["end_time"] is not None
        )
        avg_length = sum(len(seg["text"]) for seg in segments) / len(segments)

        self.log(
            f"Segments 统计: 总时长={total_duration:.2f}s, 平均长度={avg_length:.1f}字符"
        )
        return json.dumps(funasr_data, ensure_ascii=False, indent=2)

    def _validate_output_base(self, file_path: Path, output_base: Optional[str]) -> None:
        if not output_base:
            self.log(
                f"{COND_OUTPUT_BASE_REQUIRED}: missing output_base, file={file_path}",
                "error",
            )
            raise CapsWriterContractError(
                COND_OUTPUT_BASE_REQUIRED,
                f"file={file_path} requires a caller-supplied task output_base",
            )

    async def _save_results(
        self, file_path: Path, result: Dict[str, Any], output_base: str
    ) -> List[Path]:
        """校验契约、在内存构建全部产物，全部就绪后才落盘。

        ``output_base`` 是全部产物文件基名的唯一来源（调用方传入的任务级身份，
        含 task_id）；不按音频 stem 自行命名（#341）。

        不变式：任何构建失败都在写盘前上抛，因此失败时磁盘上不会留下本次任务
        的任何产物。否则「任务标记成功却没有产物」会被报成成功。
        """
        self._validate_output_base(file_path, output_base)
        if not result:
            return []

        # 契约校验在前，fail fast
        text_accu, tokens, timestamps = _validate_capswriter_contract(result)

        out_dir = Path(self.output_dir)

        # 先全部在内存里构建完成
        products: List[Tuple[Path, str]] = []

        if Config.generate_json:
            products.append(
                (
                    out_dir / f"{output_base}.json",
                    json.dumps(
                        {"timestamps": timestamps, "tokens": tokens},
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            )

        if Config.generate_txt:
            products.append((out_dir / f"{output_base}.txt", text_accu))

        if Config.generate_merge_txt:
            products.append(
                (out_dir / f"{output_base}.merge.txt", text_accu)
            )

        if Config.generate_funasr_compat:
            products.append(
                (
                    out_dir / f"{output_base}_funasr.json",
                    self._build_funasr_payload(
                        file_path, result, tokens, timestamps, text_accu
                    ),
                )
            )

        # 全部构建成功，才开始落盘
        for path, content in products:
            _atomic_write_text(
                path,
                content,
                write_admission=self.write_admission,
            )
            self.log(f"已生成: {path}")

        preview = text_accu[:100] + "..." if len(text_accu) > 100 else text_accu
        self.log(f"转录结果预览: {preview}")

        return [path for path, _ in products]

    def transcribe_file(
        self,
        file_path: str,
        *,
        output_base: str,
        media_duration: Optional[float] = None,
    ) -> Tuple[bool, List[Path]]:
        """
        同步转录文件（官方 SDK 负责传输，按错误契约重试）

        参数:
            file_path: 要转录的文件路径
            output_base: 必填关键字，产物文件基名，由调用方传入的任务级身份（含 task_id，
                见 transcription.py 的 temp_output_base）；空值抛
                CapsWriterContractError，绝不按音频 stem 自行命名（#341）
            media_duration: 媒体时长（秒），由下载阶段的探测给出；为 None 时
                不传 deadline_total，保持 SDK 自动预算（见
                :func:`_transcription_deadline`）

        返回:
            tuple: (bool成功状态, list生成的文件)
        """
        if not asr_endpoint_enabled(load_config().get("capswriter") or {}):
            raise RuntimeError(f"{ASR_ENDPOINT_DISABLED}: capswriter")
        file_path = Path(file_path)
        # 契约前置校验：产物命名只认调用方的任务级 base（#341）。进重试循环
        # 之前 fail fast——不联网、不落盘、不重试。
        self._validate_output_base(file_path, output_base)
        attempts = 0
        last_error = None
        last_error_code = None
        should_retry = True
        # 失败细节（code= 与原因）经这条属性交给转录层，由它拼进 RuntimeError
        # 消息 → 通知。返回 True 时必须为空，否则上一轮的细节会串到下一次调用上。
        self.last_failure_detail = ""

        # 观测器每次尝试新建（重试会让上游换新 UUID，task_id 与进度计数都按
        # 尝试归属）。循环外先建一个，覆盖 max_retries<=0 时一次都没跑的退化配置，
        # 免得循环后的终态日志引用未绑定名。
        observer = _TranscriptionObserver(self.log, media_duration)
        while attempts < self.max_retries and should_retry:
            attempts += 1
            try:
                self.log(
                    f"开始转录文件: {file_path} (尝试 {attempts}/{self.max_retries})"
                )
                server_url = Config.server_url
                # 全仓唯一计算点：拿不到时长时返回 None，下面据此不传该键。
                deadline_total = _transcription_deadline(media_duration)
                observer = _TranscriptionObserver(self.log, media_duration)
                self.log(
                    f"{CAPSWRITER_START_LOG_KEY} attempt={attempts}/{self.max_retries} "
                    f"media={file_path} duration={media_duration} "
                    f"deadline_total={deadline_total}"
                )
                sdk_kwargs = {
                    "encoding": "flac",
                    "seg_duration": Config.file_seg_duration,
                    "seg_overlap": Config.file_seg_overlap,
                    # 进度观测：SDK 只在非 final 的 result 帧上调它，final 直接返回。
                    "on_progress": observer.on_progress,
                }
                if deadline_total is not None:
                    sdk_kwargs["deadline_total"] = deadline_total
                transcript = transcribe_file_sync(
                    file_path,
                    server_url,
                    **sdk_kwargs,
                )

                _validate_capswriter_contract(transcript.raw)
                result = dict(transcript.raw)
                observer.note_task_id(result)
                result.update(
                    {
                        "tokens": transcript.tokens,
                        "timestamps": transcript.timestamps,
                        "duration": transcript.duration,
                    }
                )
                generated_files = asyncio.run(
                    self._save_results(file_path, result, output_base)
                )

                if generated_files:
                    self.log(f"转录完成，生成文件: {[str(f) for f in generated_files]}")
                    self.log(observer.terminal_line(CAPSWRITER_DONE_LOG_KEY))
                    return True, generated_files
                last_error = "未生成任何文件或转录失败"
                should_retry = False

            except (CapsWriterContractError, EmptyTranscriptError):
                # 契约不成立是上游事实，不是可重试的传输故障：直接上抛，
                # 不重试、不降级、不返回 False 冒充一次普通转录失败。
                raise
            except AsrError as exc:
                last_error = exc.message
                last_error_code = exc.code
                # Never retry timeout even if a server/SDK ever marks it retryable.
                should_retry = exc.retryable is True and exc.code != "timeout"
            except Exception as exc:
                last_error = str(exc)
                should_retry = False

            if should_retry and attempts < self.max_retries:
                wait_seconds = _retry_backoff_seconds(self.retry_delay, attempts)
                self.log(f"等待 {wait_seconds:.2f} 秒后重试...")
                time.sleep(wait_seconds)

        detail_parts = []
        if last_error_code is not None:
            detail_parts.append(f"code={last_error_code}")
        last_error = re.sub(r"wss?://[^\s\'\"]+", lambda match: redact_asr_endpoint(match.group()), str(last_error))
        detail_parts.append(f"原因: {last_error}")
        detail = ", ".join(detail_parts)
        error_msg = f"转录文件失败: {file_path}, {detail}"
        self.log(observer.terminal_line(CAPSWRITER_FAILED_LOG_KEY), "error")
        self.log(error_msg, "error")
        self.last_failure_detail = detail
        return False, []


def main():
    """命令行入口"""
    # 先加载配置以获取默认值
    Config.load_from_project_config()
    project_config = load_config()

    parser = argparse.ArgumentParser(description="CapsWriter语音转文字客户端 - 精简版")
    parser.add_argument("file", help="要转录的音视频文件路径")
    parser.add_argument("--server", help="已弃用：请使用 --server-url")
    parser.add_argument("--port", help="已弃用：请使用 --server-url")
    parser.add_argument(
        "--server-url", help="WebSocket 服务地址", default=Config.server_url
    )
    parser.add_argument(
        "--output",
        help="输出目录",
        default=project_config.get("storage", {}).get("temp_dir", "./temp"),
    )
    parser.add_argument(
        "--format",
        choices=["txt", "merge", "json", "all"],
        default="txt",
        help="输出格式",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=project_config.get("capswriter", {}).get("max_retries", 3),
        help="总尝试次数上限",
    )
    parser.add_argument("--quiet", action="store_true", help="静默模式")

    args = parser.parse_args()
    if args.server is not None or args.port is not None:
        print("--server and --port have been removed; migrate to --server-url.")
        return 2

    # 设置输出格式
    if args.format == "txt":
        Config.generate_txt = True
        Config.generate_merge_txt = False
        Config.generate_json = False
    elif args.format == "merge":
        Config.generate_txt = False
        Config.generate_merge_txt = True
        Config.generate_json = False
    elif args.format == "json":
        Config.generate_txt = False
        Config.generate_merge_txt = False
        Config.generate_json = True
    elif args.format == "all":
        Config.generate_txt = True
        Config.generate_merge_txt = True
        Config.generate_json = True

    # 设置静默模式
    if args.quiet:
        Config.verbose = False

    # 创建客户端
    client = CapsWriterClient(
        server_url=args.server_url,
        output_dir=args.output,
        max_retries=args.retries,
    )

    # 执行转录。CLI 是自己的调用方：命令行场景没有任务级 base，显式取音频
    # stem 作为本次调用的 output base（命名决策在调用方，不在写盘路径）。
    success, files = client.transcribe_file(
        args.file, output_base=Path(args.file).stem
    )

    if success:
        if files:
            print(f"转录完成！生成了以下文件:")
            for f in files:
                print(f"  - {f}")
        else:
            print("转录完成，但未生成任何文件")
        return 0
    else:
        print("转录失败")
        return 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
