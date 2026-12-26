"""Unit, property, and coordinator-level tests for timeline_align and
speaker-less prose calibration.

Covers:
1. chunk_cues_for_prose: sentence-end priority, gap >= 0.3s fallback,
   closest-to-target fallback, oversized single cue, CJK-aware joining.
2. align_paragraphs_to_cues: zero-punct cue alignment, filler deletion,
   homophone/proper noun replacement, number normalization, English
   contractions, missing timestamps stay None, multi-chunk zero drift,
   low match coverage (< 0.55) logs PLAIN-TIMELINE-ALIGN-LOW-MATCH and
   marks time_estimated=True, heavy deletion caught by coverage ratio,
   output text untouched.
3. has_unpunctuated_wall: zh/en walls, decimal protection, short input.
4. split_overlong_paragraph: zh/en splitting without breaking 0.9.
5. End-to-end LLMCoordinator / PlainTextProcessor behavior:
   - 120 zero-punct Bilibili ai-zh cues -> punctuated monotonic dialogs.
   - Lazy model returning 1,200-char zero-punct Chinese wall -> retried,
     falls back to paragraphize_segments, calibration_status != FULL.
   - Punctuation padding cannot mask content deletion (stripped ratio).
   - Partial chunk failure degrades honestly to PARTIAL with zero drift.
   - English auto-caption cues use EN prompt and unpunctuated gate.
   - skip_calibration=True runs zero LLM calls and marks DISABLED.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock as _UsageRecorderMock

from loguru import logger as loguru_logger
import pytest

from src.video_transcript_api.llm.coordinator import LLMCoordinator
from src.video_transcript_api.llm.core.config import LLMConfig
from src.video_transcript_api.llm.core.key_info_extractor import KeyInfo
from src.video_transcript_api.llm.processors.plain_text_processor import (
    PlainTextProcessor,
)
from src.video_transcript_api.llm.prompts import (
    CALIBRATE_SYSTEM_PROMPT,
    CALIBRATE_SYSTEM_PROMPT_EN,
)
from src.video_transcript_api.llm.utils.timeline_align import (
    align_paragraphs_to_cues,
    align_paragraphs_to_cues_with_meta,
    chunk_cues_for_prose,
    has_unpunctuated_wall,
    join_cues_text,
    normalize_for_align,
    split_overlong_paragraph,
)
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    derive_calibration_status_from_stats,
)


class _LogSink:
    def __init__(self):
        self.lines = []

    def write(self, message):
        self.lines.append(str(message))

    def flush(self):
        pass


def _make_processor(**config_overrides):
    cfg = LLMConfig(
        api_key="k",
        base_url="http://test.invalid",
        calibrate_model="test-model",
        summary_model="test-model",
        paragraphization_target_chars=80,
        paragraphization_hard_max_chars=200,
        paragraphization_pause_threshold_seconds=2.0,
        **config_overrides,
    )
    llm_client = MagicMock()
    key_info_extractor = MagicMock()
    key_info_extractor.extract = MagicMock(
        return_value=KeyInfo([], [], [], [], [], [], [])
    )
    quality_validator = MagicMock()
    processor = PlainTextProcessor(
        config=cfg,
        llm_client=llm_client,
        key_info_extractor=key_info_extractor,
        quality_validator=quality_validator,
    )
    return processor, llm_client


class TestChunkCuesForProse:
    def test_prefers_sentence_end_in_window(self):
        # target=100, window=[80, 120], hard_max=150
        cues = [
            {"text": "a" * 50, "start": 0.0, "end": 1.0},
            {"text": "b" * 34 + "。", "start": 1.1, "end": 2.0},  # cum=85, sent end
            {"text": "c" * 20, "start": 5.0, "end": 6.0},  # cum=105, bigger gap
            {"text": "d" * 60, "start": 6.1, "end": 7.0},  # total=165 > 150
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=100, hard_max_chars=150)
        assert len(chunks) == 2
        assert len(chunks[0]) == 2
        assert chunks[0][-1]["text"].endswith("。")
        assert len(chunks[1]) == 2

    def test_prefers_largest_gap_when_no_sentence_end(self):
        cues = [
            {"text": "a" * 80, "start": 0.0, "end": 1.0},  # cum=80, gap=0.2
            {"text": "b" * 15, "start": 1.2, "end": 2.0},  # cum=95, gap=0.8
            {"text": "c" * 15, "start": 2.8, "end": 3.0},  # cum=110, gap=0.4
            {"text": "d" * 60, "start": 3.4, "end": 5.0},  # total=170 > 150
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=100, hard_max_chars=150)
        assert len(chunks) == 2
        assert len(chunks[0]) == 2  # boundary after b has gap=0.8s (largest)

    def test_falls_back_to_closest_target_without_sent_or_gap(self):
        cues = [
            {"text": "a" * 82, "start": 0.0, "end": 1.0},
            {"text": "b" * 19, "start": 1.0, "end": 2.0},  # cum=101 (closest to 100)
            {"text": "c" * 18, "start": 2.0, "end": 3.0},  # cum=119
            {"text": "d" * 60, "start": 3.0, "end": 4.0},
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=100, hard_max_chars=150)
        assert len(chunks) == 2
        assert len(chunks[0]) == 2

    def test_oversized_single_cue_is_split_within_hard_max(self):
        cues = [
            {"text": "x" * 100, "start": 0.0, "end": 1.0},
            {"text": "y" * 500, "start": 1.0, "end": 5.0},
            {"text": "z" * 100, "start": 5.0, "end": 6.0},
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=200, hard_max_chars=300)
        assert len(chunks) >= 2
        for chunk in chunks:
            assert sum(len(c["text"]) for c in chunk) <= 300
        # Split sub-cues from the 500-char cue carry time_estimated=True and
        # preserve full original text.
        rejoined = "".join(c["text"] for chunk in chunks for c in chunk)
        assert rejoined == "x" * 100 + "y" * 500 + "z" * 100
        y_cues = [c for chunk in chunks for c in chunk if "y" in c["text"]]
        assert len(y_cues) == 2
        assert all(c.get("time_estimated") is True for c in y_cues)
        assert y_cues[0]["start_time"] == pytest.approx(1.0)
        assert y_cues[-1]["end_time"] == pytest.approx(5.0)

    def test_oversized_cue_missing_endpoint_stays_none(self):
        cues = [{"text": "w" * 400, "start_time": 10.0, "end_time": None}]
        chunks = chunk_cues_for_prose(cues, target_chars=150, hard_max_chars=200)
        flat = [c for chunk in chunks for c in chunk]
        assert len(flat) == 2
        assert flat[0]["start_time"] == 10.0
        assert flat[0]["end_time"] is None
        assert flat[1]["start_time"] is None
        assert flat[1]["end_time"] is None
        assert all(c.get("time_estimated") is True for c in flat)

    def test_remaining_under_hard_max_kept_together(self):
        cues = [
            {"text": "a" * 100, "start": 0.0, "end": 1.0},
            {"text": "b" * 100, "start": 1.0, "end": 2.0},
            {"text": "c" * 80, "start": 2.0, "end": 3.0},
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=200, hard_max_chars=300)
        assert len(chunks) == 1

    def test_join_cues_text_uses_cjk_aware_spacing(self):
        assert join_cues_text([{"text": "你好"}, {"text": "世界"}]) == "你好世界"
        assert join_cues_text([{"text": "hello"}, {"text": "world"}]) == "hello world"
        assert join_cues_text([{"text": "使用"}, {"text": "Cursor"}]) == "使用Cursor"


class TestAlignParagraphsToCues:
    def test_filler_deletion_homophone_and_number_normalization(self):
        cues = [
            {"text": "嗯那个大家好欢迎来到今天节目", "start": 0.0, "end": 3.0},
            {"text": "今天我们聊聊哥斯r哦编辑器", "start": 3.2, "end": 6.0},
            {"text": "这个新版本有三千个核心用户", "start": 6.5, "end": 9.5},
            {"text": "非常感谢大家的长期支持收看", "start": 10.0, "end": 13.0},
        ]
        paragraphs = [
            "大家好，欢迎来到今天节目。今天我们聊聊 Cursor 编辑器。",
            "这个新版本有 3000 个核心用户，非常感谢大家的长期支持收看。",
        ]
        aligned = align_paragraphs_to_cues(paragraphs, cues)
        assert len(aligned) == 2
        # Output text is never mutated by alignment normalization.
        assert aligned[0]["text"] == paragraphs[0]
        assert aligned[1]["text"] == paragraphs[1]
        assert aligned[0]["start_time"] == pytest.approx(0.0, abs=0.5)
        assert aligned[0]["end_time"] == pytest.approx(6.0, abs=0.5)
        assert aligned[1]["start_time"] >= aligned[0]["end_time"]
        assert aligned[1]["end_time"] == pytest.approx(13.0, abs=0.2)
        assert aligned[0]["duration"] > 0
        assert aligned[1]["duration"] > 0
        assert not aligned[0].get("time_estimated")
        assert not aligned[1].get("time_estimated")

    def test_english_contractions_align_monotonically(self):
        cues = [
            {"text": "it is really great to see everyone here today", "start": 0.0, "end": 4.0},
            {"text": "we are going to build something useful together", "start": 4.2, "end": 8.0},
            {"text": "do not forget to test every single edge case", "start": 8.5, "end": 12.0},
        ]
        paragraphs = [
            "It's really great to see everyone here today. We're going to build something useful together.",
            "Don't forget to test every single edge case!",
        ]
        aligned = align_paragraphs_to_cues(paragraphs, cues)
        assert len(aligned) == 2
        assert aligned[0]["text"] == paragraphs[0]
        assert aligned[0]["start_time"] == pytest.approx(0.0, abs=0.2)
        assert aligned[0]["end_time"] == pytest.approx(8.0, abs=0.3)
        assert aligned[1]["start_time"] == pytest.approx(8.5, abs=0.3)
        assert aligned[1]["end_time"] == pytest.approx(12.0, abs=0.2)
        assert not aligned[0].get("time_estimated")
        assert not aligned[1].get("time_estimated")

    def test_missing_timestamps_stay_none(self):
        cues = [
            {"text": "第一段没有时间戳的内容"},
            {"text": "第二段同样没有时间戳"},
        ]
        aligned = align_paragraphs_to_cues(
            ["第一段没有时间戳的内容。", "第二段同样没有时间戳。"],
            cues,
        )
        assert len(aligned) == 2
        for item in aligned:
            assert item["start_time"] is None
            assert item["end_time"] is None
            assert "duration" not in item

    def test_missing_single_endpoint_never_fabricated(self):
        # High match: start present, end missing -> end_time stays None.
        cues_no_end = [
            {"text": "第一段仅有开始时间没有结束时间", "start": 10.0, "end": None},
            {"text": "第二段同样仅有开始时间没有结束", "start": 20.0, "end": None},
        ]
        aligned, meta = align_paragraphs_to_cues_with_meta(
            ["第一段仅有开始时间没有结束时间。", "第二段同样仅有开始时间没有结束。"],
            cues_no_end,
        )
        assert meta["low_match"] is False
        assert aligned[0]["start_time"] == 10.0
        assert aligned[0]["end_time"] is None
        assert "duration" not in aligned[0]
        assert aligned[1]["start_time"] == 20.0
        assert aligned[1]["end_time"] is None

        # High match: end present, start missing -> start_time stays None.
        cues_no_start = [
            {"text": "第一段仅有结束时间没有开始时间", "start": None, "end": 15.0},
        ]
        aligned2, _ = align_paragraphs_to_cues_with_meta(
            ["第一段仅有结束时间没有开始时间。"],
            cues_no_start,
        )
        assert aligned2[0]["start_time"] is None
        assert aligned2[0]["end_time"] == 15.0
        assert "duration" not in aligned2[0]

        # Low match fallback: missing chunk_end must NOT be fabricated from start_time.
        aligned_fb, fb_meta = align_paragraphs_to_cues_with_meta(
            ["Completely unrelated rewritten text one."],
            cues_no_end,
        )
        assert fb_meta["low_match"] is True
        assert aligned_fb[0]["start_time"] == 10.0
        assert aligned_fb[0]["end_time"] is None
        assert "duration" not in aligned_fb[0]

    def test_short_cue_interpolation_is_not_estimated(self):
        cues = [{"text": "前半段讲解核心原理后半段总结实践经验", "start": 0.0, "end": 2.58}]
        aligned, meta = align_paragraphs_to_cues_with_meta(
            ["前半段讲解核心原理。", "后半段总结实践经验。"], cues
        )
        assert meta["low_match"] is False
        assert len(aligned) == 2
        assert aligned[0]["start_time"] == 0.0
        assert aligned[0]["end_time"] == pytest.approx(1.29, abs=0.2)
        assert aligned[1]["start_time"] == pytest.approx(1.29, abs=0.2)
        assert aligned[1]["end_time"] == 2.58
        assert all("time_estimated" not in item for item in aligned)

    @pytest.mark.parametrize("span, estimated", [(9.999, False), (10.0, False), (10.001, True), (30.0, True)])
    def test_coarse_span_threshold_is_ten_seconds(self, span, estimated):
        cues = [{"text": "前半段讲解核心原理后半段总结实践经验", "start": 0.0, "end": span}]
        aligned, meta = align_paragraphs_to_cues_with_meta(
            ["前半段讲解核心原理。", "后半段总结实践经验。"], cues
        )
        assert meta["low_match"] is False
        assert len(aligned) == 2
        assert aligned[0]["start_time"] == 0.0
        assert aligned[0]["end_time"] == pytest.approx(span / 2, abs=0.2)
        assert aligned[1]["start_time"] == pytest.approx(span / 2, abs=0.2)
        assert aligned[1]["end_time"] == span
        if estimated:
            assert all(item["time_estimated"] is True for item in aligned)
        else:
            assert all("time_estimated" not in item for item in aligned)

    def test_cue_estimated_flag_inherited_on_exact_boundaries(self):
        # Exact cue boundaries without estimated source cue stay unmarked.
        exact_cues = [
            {"text": "第一条完整字幕内容没有内插", "start": 0.0, "end": 4.0},
            {"text": "第二条完整字幕内容同样精确", "start": 4.5, "end": 9.0},
        ]
        exact_aligned, _ = align_paragraphs_to_cues_with_meta(
            ["第一条完整字幕内容没有内插。", "第二条完整字幕内容同样精确。"],
            exact_cues,
        )
        assert not exact_aligned[0].get("time_estimated")
        assert not exact_aligned[1].get("time_estimated")

        # Source cue with time_estimated=True propagates even on exact boundaries.
        est_cues = [
            {"text": "来自超长切分的子字幕内容", "start": 0.0, "end": 5.0, "time_estimated": True},
        ]
        est_aligned, _ = align_paragraphs_to_cues_with_meta(
            ["来自超长切分的子字幕内容。"],
            est_cues,
        )
        assert est_aligned[0].get("time_estimated") is True

    def test_low_match_coverage_logs_marker_and_marks_time_estimated(self):
        cues = [
            {"text": "今天我们讨论分布式系统的一致性算法", "start": 10.0, "end": 20.0},
            {"text": "包括共识协议日志复制和领导者选举", "start": 20.0, "end": 30.0},
        ]
        paragraphs = [
            "Completely unrelated rewritten paragraph about cooking pasta.",
            "Another unrelated sentence describing mountain hiking trails.",
        ]
        sink = _LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            aligned = align_paragraphs_to_cues(paragraphs, cues)
        finally:
            loguru_logger.remove(sink_id)

        assert any("PLAIN-TIMELINE-ALIGN-LOW-MATCH" in line for line in sink.lines)
        assert len(aligned) == 2
        assert all(item.get("time_estimated") is True for item in aligned)
        assert aligned[0]["start_time"] == 10.0
        assert aligned[1]["end_time"] == 30.0
        assert aligned[0]["end_time"] <= aligned[1]["start_time"]

    def test_heavy_deletion_triggers_low_match_fallback(self):
        cues = [
            {"text": "这是一个非常长非常详细的视频开头讲解内容" * 2, "start": 0.0, "end": 10.0},
            {"text": "这是后半段同样非常重要的技术细节与案例" * 2, "start": 10.0, "end": 20.0},
        ]
        # Keep only the first half verbatim (coverage = 0.50 < 0.55).
        paragraphs = ["这是一个非常长非常详细的视频开头讲解内容" * 2 + "。"]
        sink = _LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            aligned = align_paragraphs_to_cues(paragraphs, cues)
        finally:
            loguru_logger.remove(sink_id)

        assert any("PLAIN-TIMELINE-ALIGN-LOW-MATCH" in line for line in sink.lines)
        assert aligned[0].get("time_estimated") is True

    def test_multi_chunk_long_video_has_zero_cross_chunk_drift(self):
        cues = [
            {"text": f"第{i:03d}句内容讲解关于系统设计的核心原则", "start": float(i * 3), "end": float(i * 3 + 2.8)}
            for i in range(160)
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=2200, hard_max_chars=3000)
        assert len(chunks) >= 2

        all_aligned = []
        for ch_idx, chunk in enumerate(chunks):
            if ch_idx == 0:
                # Simulate complete rewrite/hallucination only inside chunk 0.
                paras = ["完全无关的幻觉重写内容一。", "完全无关的幻觉重写内容二。"]
            else:
                # Normal punctuated alignment in subsequent chunks.
                paras = [
                    join_cues_text(chunk[j : j + 4]) + "。"
                    for j in range(0, len(chunk), 4)
                ]
            aligned = align_paragraphs_to_cues(paras, chunk)
            all_aligned.extend(aligned)
            if ch_idx > 0:
                assert not any(item.get("time_estimated") for item in aligned)
                assert aligned[0]["start_time"] == pytest.approx(chunk[0]["start"], abs=0.2)
                assert aligned[-1]["end_time"] == pytest.approx(chunk[-1]["end"], abs=0.2)

        prev_start = -1.0
        prev_end = -1.0
        for item in all_aligned:
            assert item["start_time"] >= prev_start
            assert item["end_time"] >= item["start_time"]
            assert item["end_time"] >= prev_end
            prev_start = item["start_time"]
            prev_end = item["end_time"]

    def test_normalize_for_align_nfkc_case_and_punct(self):
        assert normalize_for_align("ＡＢＣ，１２３！ It's 0.9") == "abc123its09"


class TestProseQualityHelpers:
    def test_has_unpunctuated_wall_zh(self):
        wall_1200 = "今天我们继续聊视频字幕校对和段落优化的问题" * 60
        assert len(wall_1200) >= 1200
        assert has_unpunctuated_wall(wall_1200, "zh") is True
        assert has_unpunctuated_wall(wall_1200 + "。", "zh") is True

        punctuated = "今天我们继续聊视频字幕校对，也讨论段落优化的问题。" * 12
        assert has_unpunctuated_wall(punctuated, "zh") is False

        commas_only = "这是一个带有正常逗号停顿的短句，" * 16
        assert has_unpunctuated_wall(commas_only, "zh") is False

        short_unpunct = "这是一段很短的无标点测试文本"
        assert has_unpunctuated_wall(short_unpunct, "zh") is False

    def test_has_unpunctuated_wall_en_protects_decimals(self):
        wall_en = "this is an unpunctuated english caption line with version 0.9 and value 3.14 " * 4
        assert len(wall_en) >= 200
        assert has_unpunctuated_wall(wall_en, "en") is True

        punctuated_en = "This is a properly punctuated sentence with version 0.9. " * 5
        assert has_unpunctuated_wall(punctuated_en, "en") is False

    def test_split_overlong_paragraph_zh_and_en(self):
        short_text = "这是一段正常长度的文本。" * 10
        assert split_overlong_paragraph(short_text) == [short_text]

        long_zh = "".join(f"第{i}句讨论核心架构设计与可维护性要点。" for i in range(40))
        assert len(long_zh) > 500
        parts_zh = split_overlong_paragraph(long_zh, max_chars=500, target_chars=300)
        assert len(parts_zh) >= 2
        assert "".join(parts_zh) == long_zh
        assert all(len(p) <= 500 for p in parts_zh)

        long_en = " ".join(
            f"Sentence {i} explains release version 0.9 and checks ratio 3.14 for accuracy."
            for i in range(12)
        )
        assert len(long_en) > 500
        parts_en = split_overlong_paragraph(long_en, max_chars=500, target_chars=300)
        assert len(parts_en) >= 2
        for p in parts_en:
            assert not p.endswith("0.")
            assert not p.endswith("3.")
        assert "0.9" in " ".join(parts_en)
        assert "3.14" in " ".join(parts_en)

        unpunct_long = "无标点长文本" * 120
        assert split_overlong_paragraph(unpunct_long) == [unpunct_long]


class TestProseCalibrationBehavior:
    def test_120_zero_punct_bilibili_cues_end_to_end_with_chapters(self, tmp_path):
        cues = [
            {
                "text": f"欢迎收看第{i:03d}段关于自动化转录与字幕可读性优化的讲解",
                "start": float(i * 2.5),
                "end": float(i * 2.5 + 2.3),
            }
            for i in range(120)
        ]
        coordinator = LLMCoordinator(
            config_dict={
                "llm": {
                    "api_key": "k",
                    "base_url": "https://example.invalid",
                    "calibrate_model": "test-model",
                    "summary_model": "test-model",
                    "min_chapters_threshold": 10,
                }
            },
            cache_dir=str(tmp_path / "llm"),
            media_cache_manager=object(),
            usage_recorder=_UsageRecorderMock(),
        )
        seen = []

        def _fake_call(**kwargs):
            tt = kwargs.get("task_type")
            seen.append(tt)
            if tt == "key_info":
                return SimpleNamespace(text="", structured_output={})
            if tt == "calibrate_segment":
                assert kwargs["system_prompt"] == CALIBRATE_SYSTEM_PROMPT
                # Extract transcript inside <transcript>...</transcript> and add
                # sentence punctuation plus paragraph breaks every 6 cues.
                prompt = kwargs["user_prompt"]
                body = prompt.split("<transcript>\n", 1)[1].rsplit("\n</transcript>", 1)[0]
                units = body.split("欢迎收看第")
                items = [f"欢迎收看第{u}。" for u in units if u]
                paras = [
                    "".join(items[k : k + 6]) for k in range(0, len(items), 6)
                ]
                return SimpleNamespace(text="\n\n".join(paras), structured_output=None)
            if tt == "chapters":
                import re

                idxs = [
                    int(m.group(1))
                    for line in kwargs["user_prompt"].splitlines()
                    if (m := re.match(r"^\[(\d+)\]", line.strip()))
                ]
                assert len(idxs) >= 4
                return SimpleNamespace(
                    text="",
                    structured_output={
                        "chapters": [
                            {"title": "Part 1", "gist": "Opening", "start_seg": idxs[0]},
                            {"title": "Part 2", "gist": "Middle", "start_seg": idxs[len(idxs) // 2]},
                            {"title": "Part 3", "gist": "Closing", "start_seg": idxs[-1]},
                        ]
                    },
                )
            raise AssertionError(f"unexpected task_type: {tt}")

        coordinator.llm_client.call = MagicMock(side_effect=_fake_call)

        result = coordinator.process(
            content=cues,
            title="Bilibili AI-ZH Demo",
            skip_summary=True,
            skip_chapters=False,
            expected_files_loc=None,
            use_speaker_recognition=False,
        )

        assert "calibrate_chunk" not in seen
        assert "calibrate_segment" in seen
        dialogs = result["structured_data"]["dialogs"]
        assert len(dialogs) >= 10
        assert result["calibrated_text"] == "\n\n".join(d["text"] for d in dialogs)
        assert "unknown" not in str(dialogs)
        assert all("speaker" not in d and "speaker_id" not in d for d in dialogs)
        assert all("。" in d["text"] for d in dialogs)
        assert result["stats"]["calibration_status"] == CalibrationStatus.FULL
        assert (
            derive_calibration_status_from_stats(result["stats"]["calibration_stats"])
            == CalibrationStatus.FULL
        )
        assert result["stats"]["chapters_source_kind"] == "dialogs"
        assert len(result["stats"]["chapters"]) == 3
        starts = [d["start_time"] for d in dialogs]
        assert starts == sorted(starts)

    def test_lazy_model_returning_1200_char_unpunctuated_wall_retries_and_degrades(self):
        cues = []
        t = 0.0
        for i in range(60):
            gap = 2.5 if i in (19, 39) else 0.1
            if i > 0:
                t += gap
            cues.append(
                {
                    "text": "这是一段没有标点符号的连续字幕演示内容片段",
                    "start": t,
                    "end": t + 2.0,
                }
            )
            t += 2.0
        raw_wall = join_cues_text(cues)
        assert len(raw_wall) >= 1200

        processor, llm_client = _make_processor()
        task_types = []

        def _lazy_llm(**kwargs):
            task_types.append(kwargs["task_type"])
            return SimpleNamespace(text=raw_wall, structured_output=None)

        llm_client.call = MagicMock(side_effect=_lazy_llm)

        result = processor.process_with_segments(segments=cues, title="Lazy Wall")

        assert task_types == ["calibrate_segment", "calibrate_segment_retry"]
        cal_stats = result["stats"]["calibration_stats"]
        assert cal_stats["calibration_status"] != CalibrationStatus.FULL
        assert cal_stats["calibration_status"] == CalibrationStatus.NONE
        assert derive_calibration_status_from_stats(cal_stats) == CalibrationStatus.NONE
        assert cal_stats["fallback_count"] == 1
        assert cal_stats["dialog_counts"]["applied"] == 0
        # Fallback used paragraphize_segments with pause breaks at i=19 and i=39.
        dialogs = result["structured_data"]["dialogs"]
        assert len(dialogs) >= 3

    def test_punctuation_padding_cannot_mask_content_deletion(self):
        cues = [
            {"text": "这是用来验证去标点内容保留率的长段原始文本内容" * 4, "start": 0.0, "end": 10.0}
        ]
        processor, llm_client = _make_processor(
            segmentation_pass_ratio=0.7,
            segmentation_force_retry_ratio=0.5,
            segmentation_fallback_strategy="formatted_original",
        )
        # Raw length is ~110% of original due to heavy punctuation padding,
        # but stripped content ratio is < 0.30!
        padded_deleted = "这是用来验证去标点" + "。，；！" * 30
        assert len(padded_deleted) > len(cues[0]["text"])
        task_types = []

        def _padded_llm(**kwargs):
            task_types.append(kwargs["task_type"])
            return SimpleNamespace(text=padded_deleted, structured_output=None)

        llm_client.call = MagicMock(side_effect=_padded_llm)

        result = processor.process_with_segments(segments=cues, title="Padding Check")

        assert task_types == ["calibrate_segment", "calibrate_segment_retry"]
        assert result["stats"]["calibration_stats"]["calibration_status"] == CalibrationStatus.NONE

    def test_english_unpunctuated_wall_uses_en_prompt_and_retries(self):
        cues = [
            {
                "text": "hello everyone today we are looking at subtitle readability fixes",
                "start": float(i * 3),
                "end": float(i * 3 + 2.8),
            }
            for i in range(6)
        ]
        raw_en = join_cues_text(cues)
        assert len(raw_en) >= 200
        processor, llm_client = _make_processor()
        calls = []

        def _en_llm(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return SimpleNamespace(text=raw_en, structured_output=None)
            paras = [
                ". ".join(c["text"] for c in cues[:3]) + ".",
                ". ".join(c["text"] for c in cues[3:]) + ".",
            ]
            return SimpleNamespace(text="\n\n".join(paras), structured_output=None)

        llm_client.call = MagicMock(side_effect=_en_llm)

        result = processor.process_with_segments(segments=cues, title="EN Demo")

        assert [c["task_type"] for c in calls] == [
            "calibrate_segment",
            "calibrate_segment_retry",
        ]
        assert calls[0]["system_prompt"] == CALIBRATE_SYSTEM_PROMPT_EN
        assert result["stats"]["calibration_stats"]["calibration_status"] == CalibrationStatus.FULL
        assert len(result["structured_data"]["dialogs"]) == 2

    def test_skip_calibration_runs_zero_llm_calls(self):
        cues = [
            {"text": "第一段没有标点", "start": 0.0, "end": 5.0},
            {"text": "第二段停顿后出现", "start": 10.0, "end": 15.0},
        ]
        processor, llm_client = _make_processor()
        result = processor.process_with_segments(
            segments=cues, title="Skip Demo", skip_calibration=True
        )
        llm_client.call.assert_not_called()
        processor.key_info_extractor.extract.assert_not_called()
        assert (
            result["stats"]["calibration_stats"]["calibration_status"]
            == CalibrationStatus.DISABLED
        )
        assert len(result["structured_data"]["dialogs"]) >= 1

    def test_process_with_segments_rejects_low_match_hallucination_and_degrades(self):
        cues = [
            {"text": "今天我们讨论分布式系统的一致性算法", "start": 0.0, "end": 5.0},
            {"text": "包括日志复制领导者选举与成员变更", "start": 5.5, "end": 10.0},
        ]
        processor, llm_client = _make_processor()
        hallucinated = (
            "Today we cook fresh pasta with garlic olive oil.\n\n"
            "Then we hike steep alpine trails at sunrise."
        )
        llm_client.call = MagicMock(
            return_value=SimpleNamespace(text=hallucinated, structured_output=None)
        )

        result = processor.process_with_segments(segments=cues, title="Hallucination")
        dialogs = result["structured_data"]["dialogs"]
        assert "pasta" not in result["calibrated_text"]
        assert any("分布式系统" in d["text"] for d in dialogs)
        cal_stats = result["stats"]["calibration_stats"]
        assert cal_stats["fallback_count"] == 1
        assert cal_stats["dialog_counts"]["applied"] == 0
        assert cal_stats["dialog_counts"]["kept_original"] == len(dialogs)
        assert cal_stats["calibration_status"] == CalibrationStatus.NONE
        assert derive_calibration_status_from_stats(cal_stats) == CalibrationStatus.NONE

    def test_unpunctuated_first_attempt_not_restored_on_short_retry(self):
        cues = [
            {
                "text": "这是一段没有标点符号的连续字幕演示内容片段",
                "start": float(i * 2),
                "end": float(i * 2 + 1.8),
            }
            for i in range(15)
        ]
        raw_wall = join_cues_text(cues)
        assert len(raw_wall) >= 200
        processor, llm_client = _make_processor(
            segmentation_fallback_strategy="best_quality",
            segmentation_force_retry_ratio=0.5,
        )
        responses = [
            SimpleNamespace(text=raw_wall, structured_output=None),
            SimpleNamespace(text="太短了。", structured_output=None),
        ]
        llm_client.call = MagicMock(side_effect=responses)

        result = processor.process_with_segments(segments=cues, title="Retry Short")
        assert llm_client.call.call_count == 2
        cal_stats = result["stats"]["calibration_stats"]
        assert cal_stats["fallback_count"] == 1
        assert cal_stats["calibration_status"] == CalibrationStatus.NONE
        assert cal_stats["dialog_counts"]["applied"] == 0

    def test_unpunctuated_first_attempt_not_restored_on_validation_failure(self):
        cues = [
            {
                "text": "这是一段用来验证标点门禁与校验失败不回退长墙的内容",
                "start": float(i * 2),
                "end": float(i * 2 + 1.8),
            }
            for i in range(12)
        ]
        raw_wall = join_cues_text(cues)
        # Yellow-zone retry (~60% length, punctuated) so validation runs and fails.
        punct_short = ("这是一段用来验证标点门禁，与校验失败的内容。" * 8)[: int(len(raw_wall) * 0.62)]
        processor, llm_client = _make_processor(
            segmentation_fallback_strategy="best_quality",
            segmentation_pass_ratio=0.8,
            segmentation_force_retry_ratio=0.5,
            segmentation_validation_enabled=True,
        )
        processor.quality_validator.validate = MagicMock(
            return_value={"passed": False, "overall_score": 4.0}
        )
        llm_client.call = MagicMock(
            side_effect=[
                SimpleNamespace(text=raw_wall, structured_output=None),
                SimpleNamespace(text=punct_short, structured_output=None),
            ]
        )

        text_out, status = processor._calibrate_single_text(
            0,
            raw_wall,
            key_info_text="",
            system_prompt=CALIBRATE_SYSTEM_PROMPT,
            model="test-model",
            reasoning_effort=None,
            title="Val Fail",
            description="",
            selected_models=None,
            language="zh",
            check_unpunctuated=True,
        )
        assert text_out != raw_wall
        assert text_out == punct_short
        assert status == "low_quality"

    def test_process_with_segments_uses_calibration_concurrent_limit(self):
        import threading
        import time

        cues = [
            {"text": f"句{i:03d}。", "start": float(i * 2), "end": float(i * 2 + 1.8)}
            for i in range(120)
        ]
        processor, llm_client = _make_processor(
            concurrent_workers=10,
            calibration_concurrent_limit=1,
            plain_structured_preferred_chunk_length=150,
            plain_structured_max_chunk_length=200,
        )
        lock = threading.Lock()
        active = 0
        peak = 0

        def _slow_echo(**kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            prompt = kwargs["user_prompt"]
            body = prompt.split("<transcript>\n", 1)[1].rsplit("\n</transcript>", 1)[0]
            with lock:
                active -= 1
            return SimpleNamespace(text=body, structured_output=None)

        llm_client.call = MagicMock(side_effect=_slow_echo)
        processor.process_with_segments(segments=cues, title="Concurrency")
        assert llm_client.call.call_count >= 2
        assert peak == 1

    def test_partial_hallucination_rejected_by_per_paragraph_and_chunk_threshold(self):
        # 3 cues totaling ~72 normalized chars: first two match verbatim (~48 chars),
        # third paragraph (~24 chars) is 100% hallucinated.
        # Overall coverage = 48/72 = 0.667 (< 0.70 new default AND para 3 = 0.0 < 0.50).
        cues = [
            {"text": "今天我们详细讨论分布式系统一致性算法的核心原理。", "start": 0.0, "end": 5.0},
            {"text": "包括日志复制机制与领导者选举流程的具体实现。", "start": 5.5, "end": 10.0},
            {"text": "最后总结生产环境中常见的网络分区故障排查方法。", "start": 10.5, "end": 15.0},
        ]
        paras = [
            "今天我们详细讨论分布式系统一致性算法的核心原理。",
            "包括日志复制机制与领导者选举流程的具体实现。",
            "完全无关的意大利面食谱大蒜橄榄油番茄酱与烘焙技巧。",
        ]
        _, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is True

        # Even if caller lowers overall min_match_ratio to 0.50, the single
        # 100%-hallucinated paragraph (>= 20 norm chars) MUST still trigger
        # low_paragraph_match!
        _, meta2 = align_paragraphs_to_cues_with_meta(paras, cues, min_match_ratio=0.50)
        assert meta2["low_match"] is True
        assert meta2["reason"] == "low_paragraph_match"

        # End-to-end via process_with_segments: hallucinated chunk rejected and raw cues kept.
        processor, llm_client = _make_processor()
        llm_client.call = MagicMock(
            return_value=SimpleNamespace(text="\n\n".join(paras), structured_output=None)
        )
        result = processor.process_with_segments(segments=cues, title="Partial Hallucination")
        assert "意大利面" not in result["calibrated_text"]
        assert "网络分区" in result["calibrated_text"]
        assert result["stats"]["calibration_stats"]["fallback_count"] == 1
        assert result["stats"]["calibration_stats"]["calibration_status"] == CalibrationStatus.NONE

    def test_missing_endpoint_inside_cue_returns_none_not_opposite_endpoint(self):
        # Single cue with start=10.0, end=None split into 2 paragraphs:
        # - para 0 start lands at frac=0.0 (exact start) -> 10.0
        # - para 0 end lands at frac=0.5 (missing end, inside cue) -> None
        # - para 1 start lands at frac=0.5 (inside cue, end missing so cannot interpolate) -> None
        # - para 1 end lands at frac=1.0 (end missing) -> None
        cues_no_end = [{"text": "前半段讨论系统架构设计后半段介绍运维实践", "start": 10.0, "end": None}]
        aligned_no_end, meta = align_paragraphs_to_cues_with_meta(
            ["前半段讨论系统架构设计。", "后半段介绍运维实践。"],
            cues_no_end,
        )
        assert meta["low_match"] is False
        assert aligned_no_end[0]["start_time"] == 10.0
        assert aligned_no_end[0]["end_time"] is None
        assert aligned_no_end[1]["start_time"] is None
        assert aligned_no_end[1]["end_time"] is None

        # Symmetric case: start=None, end=20.0 split into 2 paragraphs:
        # - para 0 end lands at frac=0.5 (inside cue, start missing so cannot interpolate) -> None
        # - para 1 end lands at frac=1.0 (exact end) -> 20.0
        cues_no_start = [{"text": "前半段讨论系统架构设计后半段介绍运维实践", "start": None, "end": 20.0}]
        aligned_no_start, meta2 = align_paragraphs_to_cues_with_meta(
            ["前半段讨论系统架构设计。", "后半段介绍运维实践。"],
            cues_no_start,
        )
        assert meta2["low_match"] is False
        assert aligned_no_start[0]["start_time"] is None
        assert aligned_no_start[0]["end_time"] is None
        assert aligned_no_start[1]["start_time"] is None
        assert aligned_no_start[1]["end_time"] == 20.0

    def test_oversized_cue_preserves_custom_original_text_metadata(self):
        orig_text = "CUSTOM_RAW_PREFIX:" + "raw_token_" * 40 + ":CUSTOM_RAW_SUFFIX"
        cur_text = "word " * 80  # 400 chars > hard_max_chars=200
        cues = [
            {
                "text": cur_text,
                "original_text": orig_text,
                "start_time": 0.0,
                "end_time": 40.0,
            }
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=150, hard_max_chars=200)
        flat = [c for ch in chunks for c in ch]
        assert len(flat) >= 2
        assert "".join(c["original_text"] for c in flat) == orig_text
        assert flat[0]["original_text"].startswith("CUSTOM_RAW_PREFIX:")
        assert flat[-1]["original_text"].endswith(":CUSTOM_RAW_SUFFIX")

    def test_english_short_cues_joined_length_respects_hard_max_chars(self):
        cues = [
            {"text": f"word{i:03d}", "start": float(i), "end": float(i + 0.9)}
            for i in range(60)
        ]
        chunks = chunk_cues_for_prose(cues, target_chars=80, hard_max_chars=100)
        assert len(chunks) >= 3
        for chunk in chunks:
            joined = join_cues_text(chunk)
            assert len(joined) <= 100, f"joined length {len(joined)} exceeded 100: {joined!r}"

    @pytest.mark.parametrize("bad_value", [0, -1, -100])
    def test_non_positive_chunk_limits_raise_value_error(self, bad_value):
        cues = [{"text": "hello world", "start": 0.0, "end": 1.0}]
        with pytest.raises(ValueError, match="must be positive"):
            chunk_cues_for_prose(cues, target_chars=100, hard_max_chars=bad_value)
        with pytest.raises(ValueError, match="must be positive"):
            chunk_cues_for_prose(cues, target_chars=bad_value, hard_max_chars=100)

        processor, _ = _make_processor(plain_structured_max_chunk_length=bad_value)
        with pytest.raises(ValueError, match="plain_structured_max_chunk_length"):
            processor.process_with_segments(segments=cues, title="Bad Limit")

        processor2, _ = _make_processor(plain_structured_preferred_chunk_length=bad_value)
        with pytest.raises(ValueError, match="plain_structured_preferred_chunk_length"):
            processor2.process_with_segments(segments=cues, title="Bad Pref")

    def test_plain_structured_renderer_preserves_paragraph_boundaries_and_decimals(self, tmp_path):
        import json
        from src.video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer

        cues = [
            {
                "text": (
                    "First paragraph explains version 0.9 and ratio 3.14 in great detail. "
                    "We verified every metric across multiple real workloads. "
                    "Everything stayed accurate and stable."
                ),
                "start": 0.0,
                "end": 10.0,
            },
            {
                "text": (
                    "Second paragraph concludes with release metrics and final notes. "
                    "All benchmarks cleared the latency budget."
                ),
                "start": 10.5,
                "end": 18.0,
            },
        ]
        calibrated_prose = f"{cues[0]['text']}\n\n{cues[1]['text']}"
        processor, llm_client = _make_processor()
        llm_client.call = MagicMock(
            return_value=SimpleNamespace(text=calibrated_prose, structured_output=None)
        )
        result = processor.process_with_segments(segments=cues, title="Render Check")
        dialogs = result["structured_data"]["dialogs"]
        assert len(dialogs) == 2

        processed_path = tmp_path / "llm_processed.json"
        processed_path.write_text(
            json.dumps({"mode": "plain_structured", "dialogs": dialogs}, ensure_ascii=False),
            encoding="utf-8",
        )
        renderer = DialogRenderer()
        html_out = renderer.render_with_cache_analysis(
            str(tmp_path),
            fallback_text=result["calibrated_text"],
            plain_structured_enabled=True,
        )
        assert 'id="dlg-0"' in html_out
        assert 'id="dlg-1"' in html_out
        assert 'id="dlg-2"' not in html_out
        assert "version 0.9 and ratio 3.14 in great detail." in html_out
        assert "Everything stayed accurate and stable." in html_out
        assert "All benchmarks cleared the latency budget." in html_out
        assert html_out.count('id="dlg-') == 2

    def test_short_legitimate_replacements_pass_alignment_gate(self):
        # Fewer than 8 units per replaced paragraph and a < 12 unit unmatched
        # hole: brand name normalization and numeral normalization must pass.
        cues = [
            {"text": "这个工具叫哥斯r哦", "start": 0.0, "end": 3.0},
            {"text": "一共有三千个节点在运行", "start": 3.5, "end": 7.0},
            {
                "text": "接下来我们详细讲解系统架构设计以及部署流程的具体细节。",
                "start": 7.5,
                "end": 12.0,
            },
        ]
        paras = ["这个工具叫Cursor。", "一共有3000个节点在运行。", cues[2]["text"]]
        _, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is False
        assert meta["reason"] is None

    def test_nine_unit_hallucinated_paragraph_rejected_as_low_paragraph_match(self):
        cues = [
            {
                "text": "今天我们首先介绍分布式存储系统的整体架构和核心组件划分思路。",
                "start": 0.0,
                "end": 5.0,
            },
            {
                "text": "接着讲解数据分片策略以及副本一致性协议在生产环境的落地。",
                "start": 5.5,
                "end": 10.0,
            },
            {
                "text": "然后分析监控告警体系与容量规划在集群扩容中的关键作用。",
                "start": 10.5,
                "end": 15.0,
            },
            {
                "text": "进一步探讨跨区域容灾演练流程以及常见故障的恢复步骤。",
                "start": 15.5,
                "end": 20.0,
            },
            {
                "text": "最后分享性能调优经验包括缓存策略与查询链路优化手段。",
                "start": 20.5,
                "end": 25.0,
            },
        ]
        paras = [c["text"] for c in cues[:4]] + ["完全无关的意大利食谱"]
        items, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is True
        assert meta["reason"] == "low_paragraph_match"
        assert all(item["time_estimated"] is True for item in items)

    def test_eighteen_unit_hallucination_merged_into_paragraph_rejected_as_unmatched_span(self):
        cues = [
            {
                "text": "今天我们首先介绍分布式存储系统的整体架构和核心组件划分思路。",
                "start": 0.0,
                "end": 5.0,
            },
            {
                "text": "接着讲解数据分片策略以及副本一致性协议在生产环境的落地。",
                "start": 5.5,
                "end": 10.0,
            },
            {
                "text": "然后分析监控告警体系与容量规划在集群扩容中的关键作用。",
                "start": 10.5,
                "end": 15.0,
            },
            {
                "text": "进一步探讨跨区域容灾演练流程以及常见故障的恢复步骤。",
                "start": 15.5,
                "end": 20.0,
            },
        ]
        hallucinated = "大蒜橄榄油番茄酱与烘焙技巧以及食材挑"
        assert len(hallucinated) == 18
        paras = [cues[0]["text"], cues[1]["text"], cues[2]["text"], cues[3]["text"] + hallucinated]
        items, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is True
        assert meta["reason"] == "unmatched_span"
        assert all(item["time_estimated"] is True for item in items)

    def test_short_english_hallucinated_paragraph_rejected_as_low_paragraph_match(self):
        # 5 English words = 5 units (< 8) but >= 16 normalized chars: the
        # char floor must still route it through the paragraph coverage gate.
        cues = [
            {"text": "今天我们首先介绍分布式存储系统的整体架构和核心组件划分思路。", "start": 0.0, "end": 5.0},
            {"text": "接着讲解数据分片策略以及副本一致性协议在生产环境的落地。", "start": 5.5, "end": 10.0},
            {"text": "然后分析监控告警体系与容量规划在集群扩容中的关键作用。", "start": 10.5, "end": 15.0},
            {"text": "进一步探讨跨区域容灾演练流程以及常见故障的恢复步骤。", "start": 15.5, "end": 20.0},
            {"text": "最后分享性能调优经验包括缓存策略与查询链路优化手段。", "start": 20.5, "end": 25.0},
            {"text": "同时补充安全加固方案涵盖身份认证与权限审计的具体实施要点。", "start": 25.5, "end": 30.0},
            {"text": "并且梳理成本优化路径包括资源弹性伸缩与闲置实例回收机制。", "start": 30.5, "end": 35.0},
            {"text": "末尾总结本次分享要点并回答听众提出的若干典型线上问题。", "start": 35.5, "end": 40.0},
        ]
        hallucinated = "Completely unrelated hallucinated sentence about cooking"
        paras = [c["text"] for c in cues[:-1]] + [hallucinated]
        _, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is True
        assert meta["reason"] == "low_paragraph_match"

    def test_english_hallucination_appended_to_paragraph_rejected_as_unmatched_span(self):
        cues = [
            {"text": "今天我们首先介绍分布式存储系统的整体架构和核心组件划分思路。", "start": 0.0, "end": 5.0},
            {"text": "接着讲解数据分片策略以及副本一致性协议在生产环境的落地。", "start": 5.5, "end": 10.0},
            {"text": "然后分析监控告警体系与容量规划在集群扩容中的关键作用。", "start": 10.5, "end": 15.0},
            {"text": "进一步探讨跨区域容灾演练流程以及常见故障的恢复步骤。", "start": 15.5, "end": 20.0},
            {"text": "最后分享性能调优经验包括缓存策略与查询链路优化手段。", "start": 20.5, "end": 25.0},
            {"text": "同时补充安全加固方案涵盖身份认证与权限审计的具体实施要点。", "start": 25.5, "end": 30.0},
            {"text": "并且梳理成本优化路径包括资源弹性伸缩与闲置实例回收机制。", "start": 30.5, "end": 35.0},
        ]
        # 25 normalized chars but only 3 units: appended to a long paragraph it
        # keeps paragraph coverage >= 0.50, so only the char floor on the
        # unmatched span can catch it.
        hallucinated = "invented unrelated sentence"
        paras = [c["text"] for c in cues]
        paras[-1] = paras[-1] + " " + hallucinated
        _, meta = align_paragraphs_to_cues_with_meta(paras, cues)
        assert meta["low_match"] is True
        assert meta["reason"] == "unmatched_span"

    def test_single_cue_split_original_text_is_partitioned_without_duplication(self):
        custom_orig = "RAW_PREFIX 原始字幕前半部分内容 原始字幕后半部分内容 RAW_SUFFIX"
        cues = [
            {
                "text": "前半段讲解核心原理后半段总结实践经验",
                "original_text": custom_orig,
                "start": 0.0,
                "end": 10.0,
            }
        ]
        aligned, meta = align_paragraphs_to_cues_with_meta(
            ["前半段讲解核心原理。", "后半段总结实践经验。"], cues
        )
        assert meta["low_match"] is False
        assert len(aligned) == 2
        assert aligned[0]["original_text"] + aligned[1]["original_text"] == custom_orig
        assert aligned[0]["original_text"].startswith("RAW_PREFIX")
        assert aligned[1]["original_text"].endswith("RAW_SUFFIX")
        # Multi-cue paragraphs keep caller-supplied original_text as well.
        two = [
            {"text": "第一句原始", "original_text": "RAW_A", "start": 0.0, "end": 1.0},
            {"text": "第二句原始", "original_text": "RAW_B", "start": 1.0, "end": 2.0},
        ]
        aligned_two, _ = align_paragraphs_to_cues_with_meta(["第一句原始。第二句原始。"], two)
        assert aligned_two[0]["original_text"] == "RAW_A RAW_B"
        # Proportional fallback also reports caller-supplied original_text.
        fb_items, fb_meta = align_paragraphs_to_cues_with_meta(["完全无关的内容。"], two)
        assert fb_meta["low_match"] is True
        assert fb_items[0]["original_text"] == "RAW_A RAW_B"

    def test_fallback_keeps_time_estimated_only_for_split_cue_paragraphs(self):
        # Precise cue + an oversized cue (3500 chars > 3000 chunk limit) that
        # chunking splits into estimated sub-cues.
        cues = [
            {"text": "Hello world this is a precise line.", "start_time": 0.0, "end_time": 2.0},
            {"text": "word " * 700, "start_time": 3.0, "end_time": 100.0},
        ]
        def check(dialogs, label):
            assert len(dialogs) > 1, label
            assert "precise line" in dialogs[0]["text"], label
            marks = [bool(d.get("time_estimated")) for d in dialogs]
            assert marks[0] is False, (label, marks)
            assert all(marks[1:]), (label, marks)

        # Hallucinated calibration is rejected -> _fallback_dialogs on the
        # chunk's cues, which mixes one precise cue with estimated sub-cues.
        processor, llm_client = _make_processor()
        llm_client.call = MagicMock(
            return_value=SimpleNamespace(text="毫不相关的意大利面食谱内容。\n\n再次完全无关。", structured_output=None)
        )
        rejected = processor.process_with_segments(segments=cues, title="Rejected")
        check(rejected["structured_data"]["dialogs"], "low_match_fallback")
        assert "word" in rejected["calibrated_text"]
        assert "意大利面" not in rejected["calibrated_text"]
