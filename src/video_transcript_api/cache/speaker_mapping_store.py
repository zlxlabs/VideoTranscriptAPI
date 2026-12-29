"""Speaker-mapping artifact persistence for :class:`CacheManager`."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..llm.prompts.schemas.speaker_mapping import SPEAKER_MAPPING_SCHEMA_VERSION
from ..utils.logging import setup_logger
from .variant_isolation import resolve_variant_artifact_dir

logger = setup_logger("cache_manager")


class _SpeakerMappingStoreMixin:

    @staticmethod
    def _speaker_mapping_result_is_valid(
        result: Dict[str, Any], speakers: List[str]
    ) -> bool:
        """校验说话人映射产物 result 的深层形状——读写两侧共用的唯一权威
        实现（R5，PR3 review hardening）。

        result 形状：{"mapping": {label: 展示名}, "meta": {label: {"name",
        "confidence", ...}}, "low_confidence": [label, ...]}（后者可选）。

        背景（本地 codex review 第 5 轮 F5，原本只内联在 get_speaker_
        mapping 读侧）：合法 JSON 但深层坏数据（meta[speaker] 不是 dict、
        缺 name/confidence、low_confidence 不可迭代）在消费点会抛异常：
        SpeakerInferencer.infer() 的缓存命中路径直接做
        meta[speaker]["name"]/["confidence"] 取值——TypeError/KeyError；
        _normalize_cached_result 对 low_confidence 做 list(...) 转换——
        TypeError。两处都没有各自的 try/except，会把"这份历史产物碰巧坏
        了"变成整个任务失败。

        R5 新增动机：save_speaker_mapping（写侧）此前完全不做这层校验，
        只验 source 字段，能把这里会拒绝的畸形内容（非 str 姓名/bool
        confidence，例如 LLM 返回的 JSON 里某个说话人的姓名字段是数字）
        写进 speaker_mapping.json——下一次请求的 get_speaker_mapping()
        读到后按缓存未命中处理，被迫重新烧一次 LLM；非字符串的展示名还会
        一路传导到 dialog_renderer，html.escape() 在非 str 输入上直接
        抛异常。现在读写两侧共用这同一个函数，写入前就拒绝，不再有"写得
        进、读不出"的产物，也不允许出现第二套校验逻辑。

        Returns:
            bool: True 表示形状合法，可以安全持久化/消费。
        """
        mapping = result.get("mapping")
        meta = result.get("meta")
        if not isinstance(mapping, dict) or not isinstance(meta, dict):
            return False
        expected_speakers = set(speakers)
        if not expected_speakers.issubset(mapping) or not expected_speakers.issubset(meta):
            return False

        for speaker in expected_speakers:
            # Y3 修复（PR3 review hardening 加固轮）：校验 mapping[speaker]
            # （展示名）本身是非空字符串。此前这个函数只查了 mapping 的 key
            # 集合覆盖 expected_speakers（上面的 issubset 检查），从未看过
            # mapping[speaker] 的值本身是什么类型——meta[speaker]["name"]
            # 是 str 不代表 mapping[speaker] 也是 str，两者是互相独立落盘的
            # 字段，畸形产物完全可能只坏了其中一个（比如 LLM 返回的展示名
            # 字段恰好是数字/None/list，但 meta.name 恰好是合法字符串）。
            # mapping[speaker] 最终会被 dialog_renderer 直接拼进 HTML
            # （html.escape() 要求 str 输入）、以及 llm_ops.py 的
            # _replace_speaker_labels_in_text 当作替换串使用——非 str 值不
            # 会在写入时被发现，而是一路存活到某次渲染/替换才炸 TypeError，
            # 把"这份历史产物碰巧坏了"变成整个任务失败，与本函数其它校验项
            # 要堵住的问题同一类。空字符串同样拒绝：空展示名不是有意义的
            # 说话人称呼，写入侧应当直接拒绝而不是留给渲染层静默显示空白。
            display_name = mapping.get(speaker)
            if not isinstance(display_name, str) or not display_name:
                return False

            entry = meta.get(speaker)
            if not isinstance(entry, dict):
                return False
            if not isinstance(entry.get("name"), str):
                return False
            confidence = entry.get("confidence")
            # bool 是 int 子类，isinstance(True, int) 为 True，但
            # True/False 不是有意义的置信度取值，显式排除。
            if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
                return False

        low_confidence = result.get("low_confidence")
        if low_confidence is not None:
            # 只接受 list/tuple/set：字符串本身也是可迭代对象（逐字符），
            # 若不排除，形如 "Speaker1" 这种被错误写成裸字符串的畸形值会
            # 被 all(isinstance(c, str) for c in "Speaker1") 误判为"合法
            # 的字符串可迭代对象"而放过。
            if not isinstance(low_confidence, (list, tuple, set)) or not all(
                isinstance(item, str) for item in low_confidence
            ):
                return False

        return True

    def get_speaker_mapping(
        self,
        platform: str,
        media_id: str,
        *,
        input_fingerprint: str,
        speakers: List[str],
        expected_files_loc: str,
        use_speaker_recognition: bool,
    ) -> Optional[Dict[str, Any]]:
        """Load the speaker artifact for the transcript snapshot's exact variant.

        A missing variant or a missing, malformed, or nonmatching artifact is
        a cache miss. Missing or stale generation is a caller contract error:
        CacheGenerationMismatch propagates unchanged.
        """
        with self.media_lock(platform, media_id):
            artifact_dir = resolve_variant_artifact_dir(
                self, platform, media_id, use_speaker_recognition,
                expected_files_loc=expected_files_loc, caller="get_speaker_mapping",
            )
            if artifact_dir is None:
                return None
            try:
                payload = json.loads((artifact_dir / "speaker_mapping.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(f"Speaker mapping unreadable: {platform}/{media_id}: {exc}")
                return None
        if not isinstance(payload, dict):
            return None
        # v1 confidence-gated artifacts remain readable; v2 is the only write format.
        stored_speakers = payload.get("speakers")
        if (
            payload.get("schema_version") not in (1, SPEAKER_MAPPING_SCHEMA_VERSION)
            or payload.get("input_fingerprint") != input_fingerprint
            or not isinstance(stored_speakers, list)
            or not all(isinstance(speaker, str) for speaker in stored_speakers)
            or set(stored_speakers) != set(speakers)
            or payload.get("source") != "llm"
        ):
            return None
        result = payload.get("result")
        if isinstance(result, dict) and self._speaker_mapping_result_is_valid(result, speakers):
            return result
        return None

    def save_speaker_mapping(
        self,
        platform: str,
        media_id: str,
        speaker_mapping: Dict[str, Any],
        *,
        input_fingerprint: str,
        speakers: List[str],
        expected_files_loc: str,
        use_speaker_recognition: bool,
        source: str = "llm",
    ) -> None:
        """Publish a mapping-only update for an exact variant."""
        with self.stage_llm_publication(
            platform, media_id, use_speaker_recognition, expected_files_loc=expected_files_loc,
        ) as artifact_dir:
            self.write_speaker_mapping(
                artifact_dir, speaker_mapping, input_fingerprint=input_fingerprint,
                speakers=speakers, source=source,
            )

    def write_speaker_mapping(
        self, artifact_dir: Path, speaker_mapping: Dict[str, Any], *,
        input_fingerprint: str, speakers: List[str], source: str = "llm",
    ) -> None:
        """Serialize a validated mapping into an unpublished generation."""
        if source != "llm":
            raise ValueError("completed speaker mappings must have source='llm'")
        if not self._speaker_mapping_result_is_valid(speaker_mapping, speakers):
            raise ValueError("speaker mapping result failed shape validation")
        payload = {
            "schema_version": SPEAKER_MAPPING_SCHEMA_VERSION,
            "input_fingerprint": input_fingerprint,
            "speakers": list(speakers),
            "source": source,
            "result": speaker_mapping,
        }
        self._atomic_write(
            artifact_dir / "speaker_mapping.json",
            lambda f: json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True),
        )
