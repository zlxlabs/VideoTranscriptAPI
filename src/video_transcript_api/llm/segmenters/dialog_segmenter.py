"""有说话人文本分段器

基于 structured_calibrator.py 的 _intelligent_chunking 逻辑重构
"""

import math
import re
from fractions import Fraction
from sys import float_info
from typing import Any, Dict, List, Optional

from ...transcriber.segments import parse_time_to_seconds
from ...utils.logging import setup_logger
# 长度兜底的唯一实现（issue #142）：上限不可放弃这条不变式只靠一份代码成立
from ...utils.text_split import split_oversized_text
from ..core.config import LLMConfig

logger = setup_logger(__name__)

class DialogSegmenter:
    """有说话人文本分段器"""

    def __init__(
        self,
        config: LLMConfig,
        preferred_chunk_length: Optional[int] = None,
        max_chunk_length: Optional[int] = None,
    ):
        """初始化对话分段器

        Args:
            config: LLM 配置
            preferred_chunk_length: 理想块长覆盖（None 时取
                config.preferred_chunk_length）。无说话人（plain 源）模式
                用独立分块参数覆盖，has_speaker=True 路径不传、行为不变。
            max_chunk_length: 最大块长覆盖（None 时取 config.max_chunk_length）
        """
        self.config = config
        self.min_chunk_length = config.min_chunk_length
        self.max_chunk_length = (
            max_chunk_length if max_chunk_length is not None else config.max_chunk_length
        )
        self.preferred_chunk_length = (
            preferred_chunk_length
            if preferred_chunk_length is not None
            else config.preferred_chunk_length
        )

    def segment(self, dialogs: List[Dict]) -> List[List[Dict]]:
        """对对话列表进行智能分块

        Args:
            dialogs: 对话列表（每项包含 speaker, text, start_time）

        Returns:
            分块后的对话列表
        """
        if not dialogs:
            return []

        chunks = []
        current_chunk = []
        current_length = 0

        for dialog in dialogs:
            dialog_length = len(dialog.get("text", ""))

            # 单个对话太长 → 拆分
            if dialog_length > self.max_chunk_length:
                if current_chunk:
                    chunks.append(current_chunk)
                    current_chunk = []
                    current_length = 0

                sub_dialogs = self._split_long_dialog(dialog)
                for sub_dialog in sub_dialogs:
                    chunks.append([sub_dialog])
                continue

            # 加入会超长 → 结束当前 chunk
            if current_length + dialog_length > self.max_chunk_length:
                if current_chunk:
                    chunks.append(current_chunk)
                current_chunk = [dialog]
                current_length = dialog_length
            else:
                current_chunk.append(dialog)
                current_length += dialog_length

                # 达到理想长度 → 结束 chunk
                if current_length >= self.preferred_chunk_length:
                    chunks.append(current_chunk)
                    current_chunk = []
                    current_length = 0

        # 处理剩余对话
        if current_chunk:
            # 末块太短时只在不超过上限的情况下合并
            if (
                chunks
                and current_length < self.min_chunk_length
                and sum(len(d.get("text", "")) for d in chunks[-1]) + current_length
                <= self.max_chunk_length
            ):
                chunks[-1].extend(current_chunk)
            else:
                chunks.append(current_chunk)

        # 过滤空 chunk
        chunks = [chunk for chunk in chunks if chunk]

        logger.debug(
            f"Dialog chunking completed: {len(chunks)} chunks, "
            f"length distribution: {[sum(len(d.get('text', '')) for d in chunk) for chunk in chunks]}"
        )
        return chunks

    _INTERNAL_KEYS = ("_source_segments", "_segment_start_seconds", "_segment_end_seconds")

    @classmethod
    def _dialog_copy_without_internal(cls, dialog: Dict[str, Any]) -> Dict[str, Any]:
        copied = dialog.copy()
        for key in cls._INTERNAL_KEYS:
            copied.pop(key, None)
        return copied

    @staticmethod
    def _join_segment_texts(segments: List[Dict[str, Any]]) -> str:
        text = ""
        for seg in segments:
            seg_text = seg.get("text", "")
            text = f"{text} {seg_text}".strip() if text else seg_text
        return text

    @staticmethod
    def _group_duration(group: List[Dict[str, Any]]) -> Any:
        start_sec = group[0].get("_segment_start_seconds")
        if start_sec is None:
            start_sec = parse_time_to_seconds(group[0].get("start_time"))
        end_sec = group[-1].get("_segment_end_seconds")
        if end_sec is None:
            end_sec = parse_time_to_seconds(group[-1].get("end_time"))
        if start_sec is not None and end_sec is not None:
            return end_sec - start_sec
        return sum(float(item.get("duration") or 0) for item in group)

    @staticmethod
    def _segment_id_for_source(source: Dict[str, Any]) -> str:
        raw_speaker = source.get("speaker_id")
        if raw_speaker is None:
            raw_speaker = source.get("speaker") or "unknown"
        start_sec = source.get("_segment_start_seconds")
        if start_sec is None:
            start_sec = parse_time_to_seconds(source.get("start_time"))
        start_ms = int(round((start_sec or 0.0) * 1000))
        return f"seg_{start_ms:08d}_{str(raw_speaker).lower()}"

    @staticmethod
    def _decompose_joined_segments(
        source_segments: List[Dict[str, Any]],
    ) -> List[tuple[str, str]]:
        """Decompose ``_join_segment_texts(source_segments)`` into exact (sep, core) slices."""
        pieces: List[tuple[str, str]] = []
        acc = ""
        for seg in source_segments:
            raw = seg.get("text", "")
            if not acc:
                next_acc = raw if not pieces else raw.strip()
                pieces.append(("", next_acc))
                acc = next_acc
                continue
            next_acc = f"{acc} {raw}".strip()
            if len(pieces) == 1:
                acc_stripped = acc.lstrip()
                if acc != acc_stripped:
                    pieces[0] = ("", acc_stripped)
                    acc = acc_stripped
            if next_acc == acc:
                pieces.append(("", ""))
                continue
            if len(next_acc) < len(acc):
                pieces[0] = ("", next_acc)
                pieces.append(("", ""))
                acc = next_acc
                continue
            delta = next_acc[len(acc) :]
            if delta.startswith(" "):
                pieces.append((" ", delta[1:]))
            else:
                pieces.append(("", delta))
            acc = next_acc
        return pieces

    def _build_group_dialog(
        self,
        template: Dict[str, Any],
        group: List[Dict[str, Any]],
        text: str,
        *,
        is_first_group: bool,
        used_ids: set[str],
    ) -> Dict[str, Any]:
        fragment = self._dialog_copy_without_internal(template)
        fragment["text"] = text
        fragment["start_time"] = group[0].get("start_time")
        fragment["end_time"] = group[-1].get("end_time")
        fragment["duration"] = self._group_duration(group)
        if group[0].get("time_estimated") or group[-1].get("time_estimated"):
            fragment["time_estimated"] = True
        else:
            fragment.pop("time_estimated", None)
        if "segment_id" in fragment:
            if is_first_group:
                used_ids.add(str(fragment["segment_id"]))
            else:
                base_id = str(
                    group[0].get("segment_id") or self._segment_id_for_source(group[0])
                )
                candidate_id = base_id
                suffix = 2
                while candidate_id in used_ids:
                    candidate_id = f"{base_id}-{suffix}"
                    suffix += 1
                fragment["segment_id"] = candidate_id
                used_ids.add(candidate_id)
        return fragment

    def _split_by_source_segments(
        self, dialog: Dict[str, Any], source_segments: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Split an oversized merged dialog along original segment boundaries first."""
        sub_dialogs: List[Dict[str, Any]] = []
        used_ids: set[str] = set()
        current_group: List[Dict[str, Any]] = []
        current_text = ""
        pending_sep = ""

        for src, (sep, core) in zip(
            source_segments, self._decompose_joined_segments(source_segments)
        ):
            if current_group:
                candidate_text = f"{current_text}{sep}{core}"
                if len(candidate_text) <= self.max_chunk_length:
                    current_group.append(src)
                    current_text = candidate_text
                    continue

                if sep and len(current_text) + len(sep) <= self.max_chunk_length:
                    flushed_text = current_text + sep
                    next_sep = ""
                else:
                    flushed_text = current_text
                    next_sep = sep
                sub_dialogs.append(
                    self._build_group_dialog(
                        dialog,
                        current_group,
                        flushed_text,
                        is_first_group=not sub_dialogs,
                        used_ids=used_ids,
                    )
                )
                current_group = []
                current_text = ""
                pending_sep = next_sep
            else:
                pending_sep = sep
                if (
                    pending_sep
                    and sub_dialogs
                    and len(sub_dialogs[-1]["text"]) + len(pending_sep)
                    <= self.max_chunk_length
                ):
                    sub_dialogs[-1]["text"] += pending_sep
                    pending_sep = ""

            unit_text = f"{pending_sep}{core}"
            pending_sep = ""
            if len(unit_text) > self.max_chunk_length:
                single_base = self._build_group_dialog(
                    dialog,
                    [src],
                    unit_text,
                    is_first_group=not sub_dialogs,
                    used_ids=used_ids,
                )
                sub_dialogs.extend(self._split_single_dialog(single_base))
            else:
                current_group = [src]
                current_text = unit_text

        if current_group:
            sub_dialogs.append(
                self._build_group_dialog(
                    dialog,
                    current_group,
                    current_text,
                    is_first_group=not sub_dialogs,
                    used_ids=used_ids,
                )
            )
        return sub_dialogs

    def _split_long_dialog(self, dialog: Dict[str, Any]) -> List[Dict[str, Any]]:
        """拆分过长的单个对话

        Args:
            dialog: 单个对话

        Returns:
            拆分后的对话片段列表
        """
        text = dialog.get("text", "")
        if len(text) <= self.max_chunk_length:
            return [dialog]

        source_segments = dialog.get("_source_segments")
        if (
            isinstance(source_segments, list)
            and len(source_segments) >= 2
            and all(isinstance(item, dict) for item in source_segments)
            and self._join_segment_texts(source_segments) == text
        ):
            return self._split_by_source_segments(dialog, source_segments)

        return self._split_single_dialog(dialog)

    def _split_single_dialog(self, dialog: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Split a single unmerged dialog (or single oversized source segment)."""
        text = dialog.get("text", "")
        if len(text) <= self.max_chunk_length:
            return [self._dialog_copy_without_internal(dialog)]

        # 按句子分割
        sentences = self._split_by_sentences(text)
        sub_dialogs = []
        current_text = ""

        for sentence in sentences:
            if len(current_text + sentence) > self.max_chunk_length and current_text:
                # 创建子对话
                sub_dialog = self._dialog_copy_without_internal(dialog)
                sub_dialog["text"] = current_text
                sub_dialogs.append(sub_dialog)
                current_text = sentence
            else:
                current_text += sentence

        # 保留所有字符，使子对话直接拼接等于原文。
        if current_text:
            sub_dialog = self._dialog_copy_without_internal(dialog)
            sub_dialog["text"] = current_text
            sub_dialogs.append(sub_dialog)

        # 兜底（issue #142）：句末切分对「无句末标点」的长文本（整篇英文独白最常见）
        # 完全无能为力，超长「句」会整条进一个子 dialog，max_chunk_length 就退化成
        # 软目标。形态固定为空白优先 / 无空白按上限硬切，只移动切点。
        # 碎片沿用 dialog.copy() 的既有做法：不改 id（校准阶段按 id 锚点回填，
        # 碎片靠 chunk 内位置区分），时间仍由 _interpolate_dialog_times 插值。
        # 上限来源：self.max_chunk_length 来自 LLMConfig.max_chunk_length，
        # plain 路径用 plain_structured_max_chunk_length 覆盖，两者在配置加载处
        # 都没有取值校验，因此共享实现在 max_len <= 0 时 fail fast（不 clamp）。
        # 另注：本仓句末/切分定义有 4 套互不一致的实现（capswriter `。！？!?` /
        # paragraphize `。！？….!?` / DialogSegmenter `。！？` / TextSegmenter 另一套），
        # 本批明确不统一，见 issue #146；本兜底只管长度，不改句末定义。
        whitespace_cuts = 0
        hard_cuts = 0
        capped_dialogs: List[Dict[str, Any]] = []
        for sub_dialog in sub_dialogs:
            sub_text = sub_dialog.get("text", "")
            if len(sub_text) <= self.max_chunk_length:
                capped_dialogs.append(sub_dialog)
                continue
            pieces, item_whitespace_cuts, item_hard_cuts = split_oversized_text(
                sub_text, self.max_chunk_length
            )
            whitespace_cuts += item_whitespace_cuts
            hard_cuts += item_hard_cuts
            for piece in pieces:
                fragment = self._dialog_copy_without_internal(dialog)
                fragment["text"] = piece
                capped_dialogs.append(fragment)
        sub_dialogs = capped_dialogs

        if whitespace_cuts or hard_cuts:
            # 越上限是可观测的质量降级（正文不丢、不崩），因此记 warning 而不是
            # fail fast：后者会把一次质量问题升级成整任务失败。
            logger.warning(
                "Long dialog exceeds max_chunk_length, fallback split applied: "
                f"text_length={len(text)} parts={len(sub_dialogs)} "
                f"max_chunk_length={self.max_chunk_length} "
                f"whitespace_cuts={whitespace_cuts} hard_cuts={hard_cuts}"
            )

        logger.debug(f"Long dialog split: length {len(text)} -> {len(sub_dialogs)} fragments")
        if len(sub_dialogs) > 1:
            self._interpolate_dialog_times(dialog, sub_dialogs)
        return sub_dialogs

    def _interpolate_dialog_times(
        self, dialog: Dict[str, Any], sub_dialogs: List[Dict[str, Any]]
    ) -> None:
        """为实际切出的子对话写回字符串时间，无法格式化时保留文本并置空时间。"""
        start_raw = dialog.get("start_time")
        end_raw = dialog.get("end_time")
        start_seconds = parse_time_to_seconds(start_raw)
        end_seconds = parse_time_to_seconds(end_raw)
        template = self._pick_dialog_timestamp_template(start_raw, end_raw)
        places = self._timestamp_template_decimal_places(template)
        scale = 10**places if places is not None else 1
        count = len(sub_dialogs)
        ticks: List[int] = []
        if (
            places is not None
            and start_seconds is not None
            and end_seconds is not None
            and start_seconds < end_seconds
            and scale <= float_info.max
        ):
            scaled_start = start_seconds * scale
            scaled_end = end_seconds * scale
            if math.isfinite(scaled_start) and math.isfinite(scaled_end):
                quantize = round if places else int
                first, last = quantize(scaled_start), quantize(scaled_end)
                span = last - first
                weights = [len(part.get("text", "")) for part in sub_dialogs]
                total_weight = sum(weights)
                if not total_weight:
                    weights, total_weight = [1] * count, count
                # Preserve the old unsupported range without multiplying floats.
                max_prefix = total_weight - weights[-1]
                if span >= count and span * max_prefix <= int(float_info.max) * scale:
                    ticks.append(first)
                    prefix = 0
                    for i, weight in enumerate(weights[:-1], start=1):
                        prefix += weight
                        target = first + span * prefix // total_weight
                        ticks.append(min(max(target, ticks[-1] + 1), last - (count - i)))
                    ticks.append(last)

        # Pass exact seconds to the existing clock formatter, never float ticks.
        boundaries = [
            self._format_dialog_timestamp(Fraction(tick, scale), template) for tick in ticks
        ]
        for index, sub_dialog in enumerate(sub_dialogs):
            sub_dialog["time_estimated"] = True
            if not ticks:
                sub_dialog["start_time"] = None
                sub_dialog["end_time"] = None
                sub_dialog["duration"] = None
                continue

            sub_dialog["start_time"] = boundaries[index]
            sub_dialog["end_time"] = boundaries[index + 1]
            sub_dialog["duration"] = (ticks[index + 1] - ticks[index]) / scale

        if ticks:
            logger.warning(
                "Estimated dialog timestamps after splitting segment: "
                f"span_seconds={end_seconds - start_seconds:.2f} "
                f"text_length={len(dialog.get('text', ''))} "
                f"parts={len(sub_dialogs)}"
            )

    @staticmethod
    def _timestamp_template_decimal_places(template: Any) -> Optional[int]:
        """Return second-field decimal places for a usable clock template, else None."""
        if not isinstance(template, str):
            return None

        parts = template.strip().split(":")
        if len(parts) not in (2, 3) or any(
            not re.fullmatch(r"\d+(?:\.\d+)?", part) for part in parts
        ):
            return None

        second_template = parts[-1]
        if "." not in second_template:
            return 0
        return len(second_template.split(".", 1)[1])

    @classmethod
    def _pick_dialog_timestamp_template(
        cls, start_raw: Any, end_raw: Any
    ) -> Optional[str]:
        """Pick a single format template: the usable end with more decimal places."""
        best_template: Optional[str] = None
        best_places = -1
        for raw in (start_raw, end_raw):
            places = cls._timestamp_template_decimal_places(raw)
            if places is None:
                continue
            # Prefer higher precision so both endpoints remain expressible.
            if places > best_places:
                best_places = places
                best_template = raw.strip()
        return best_template

    @staticmethod
    def _format_dialog_timestamp(
        seconds: Optional[float | Fraction], template: Any
    ) -> Optional[str]:
        """Format an interpolated timestamp without changing the source field type."""
        if seconds is None or not math.isfinite(seconds) or not isinstance(template, str):
            return None

        parts = template.strip().split(":")
        if len(parts) not in (2, 3) or any(
            not re.fullmatch(r"\d+(?:\.\d+)?", part) for part in parts
        ):
            return None

        second_template = parts[-1]
        has_fraction = "." in second_template
        decimal_places = (
            len(second_template.split(".", 1)[1]) if has_fraction else 0
        )
        scale = 10**decimal_places
        total_units = int(round(seconds * scale)) if has_fraction else int(seconds)
        whole_seconds, fractional_units = divmod(total_units, scale)
        hours, remainder = divmod(whole_seconds, 3600)
        minutes, second_value = divmod(remainder, 60)

        if len(parts) == 3:
            hour_width = max(2, len(parts[0]))
            minute_width = max(2, len(parts[1]))
            formatted = (
                f"{hours:0{hour_width}d}:{minutes:0{minute_width}d}:"
                f"{second_value:02d}"
            )
        else:
            minute_total = hours * 60 + minutes
            minute_width = max(2, len(parts[0]))
            formatted = f"{minute_total:0{minute_width}d}:{second_value:02d}"

        if has_fraction:
            formatted += f".{fractional_units:0{decimal_places}d}"
        return formatted

    def _split_by_sentences(self, text: str) -> List[str]:
        """按句子分割文本"""
        # 句末字符集（issue #156）：本仓另有 3 套互不一致的定义（capswriter
        # `。！？!?` / paragraphize `。！？….!?` / TextSegmenter 另一套），本批不统一，
        # 见 issue #146。这里补 ASCII `!?` 的理由是纯英文长对话只靠 `。！？` 完全
        # 切不开，会整条退化到 #142 的空白兜底；ASCII `.` 仍然不在集合内（英文句点
        # 密度高，纳入会把块切得过碎），中文结果逐项不变。
        # 重组时靠「偶数位是正文、奇数位是标点」配对，连续标点（如 `?!`）的第二
        # 个会自成一「句」，这与中文 `？！` 的既有行为一致（见测试锁定），不是新语义。
        sentences = re.split(r'([。！？?!])', text)

        # 重组句子（将标点符号合并回前一个句子）
        result = []
        for i in range(0, len(sentences), 2):
            sentence = sentences[i]
            if i + 1 < len(sentences):
                sentence += sentences[i + 1]
            if sentence:
                result.append(sentence)

        return result
