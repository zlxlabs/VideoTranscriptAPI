"""DialogSegmenter max_chunk_length fallback tests (issue #142).

Covers the case where the sentence-level split cannot enforce the cap: text
without CJK sentence punctuation (English monologue) or with a single sentence
longer than the cap must still come back as chunks within max_chunk_length,
with the body text preserved and the timeline monotonic.

All console output must be English only (no emoji, no Chinese).
"""

from __future__ import annotations

import re
from random import Random
from unittest.mock import Mock

import pytest

from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.segmenters.dialog_segmenter import DialogSegmenter
from video_transcript_api.transcriber.segments import parse_time_to_seconds


def _make_segmenter(max_chunk_length: int = 1500) -> DialogSegmenter:
    config = Mock(
        spec=LLMConfig,
        min_chunk_length=50,
        max_chunk_length=max_chunk_length,
        preferred_chunk_length=800,
    )
    return DialogSegmenter(config)


def _chunks_for(segmenter: DialogSegmenter, text: str) -> list[list[dict]]:
    return segmenter.segment(
        [
            {
                "id": "1",
                "speaker_id": "A",
                "text": text,
                "start_time": "00:00:00",
                "end_time": "00:10:00",
                "duration": "00:10:00",
            }
        ]
    )


class TestDialogSegmenterChunkCap:
    """max_chunk_length is an input-size bound for a single LLM call, so the
    producer must not silently give up when sentences cannot be found."""

    def test_english_without_punctuation_is_split_within_cap(self):
        text = " ".join(["this is a spoken monologue sentence without any comma"] * 40)
        assert len(text) > 1500
        segmenter = _make_segmenter()

        chunks = _chunks_for(segmenter, text)

        assert len(chunks) > 1
        for chunk in chunks:
            total = sum(len(dialog.get("text", "")) for dialog in chunk)
            assert total <= segmenter.max_chunk_length
        fragments = [dialog for chunk in chunks for dialog in chunk]
        assert "".join(dialog["text"] for dialog in fragments) == text

    def test_single_sentence_longer_than_cap_is_hard_split(self):
        text = "字" * 3200
        segmenter = _make_segmenter()

        chunks = _chunks_for(segmenter, text)

        assert [len(chunk[0]["text"]) for chunk in chunks] == [1500, 1500, 200]
        fragments = [dialog for chunk in chunks for dialog in chunk]
        assert "".join(dialog["text"] for dialog in fragments) == text

    def test_fallback_fragments_keep_dialog_identity_and_timeline(self):
        text = "字" * 3200
        segmenter = _make_segmenter()

        chunks = _chunks_for(segmenter, text)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) > 1

        # No id rewriting: calibration anchors on the id set, so hard-cut
        # fragments must reuse the source dialog id unchanged.
        assert {fragment["id"] for fragment in fragments} == {"1"}
        assert all(fragment["time_estimated"] is True for fragment in fragments)

        starts = [parse_time_to_seconds(f["start_time"]) for f in fragments]
        ends = [parse_time_to_seconds(f["end_time"]) for f in fragments]
        assert all(value is not None for value in starts + ends)
        assert starts[0] == parse_time_to_seconds("00:00:00")
        assert ends[-1] == parse_time_to_seconds("00:10:00")
        assert starts == sorted(starts)
        for index in range(1, len(fragments)):
            assert starts[index] == ends[index - 1]
        for start, end in zip(starts, ends):
            assert start <= end
        assert all(
            re.fullmatch(r"\d{2}:\d{2}:\d{2}", fragment["start_time"])
            for fragment in fragments
        )

    def test_punctuation_split_behaviour_is_unchanged(self):
        sentence = "中性测试句子。"
        segmenter = _make_segmenter(max_chunk_length=200)

        chunks = _chunks_for(segmenter, sentence * 200)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert [fragment["text"] for fragment in fragments] == [sentence * 28] * 7 + [
            sentence * 4
        ]

    @pytest.mark.parametrize(
        ("text", "end", "boundaries"),
        [
            pytest.param(
                "Short responses! " + "word " * 296 + "talking!", "00:01:34",
                ["00:00:01"], id="first-tick",
            ),
            pytest.param(
                "word " * 300 + "!   ", "00:02:00",
                ["00:01:58", "00:01:59"], id="reserve-tail-ticks",
            ),
            pytest.param(
                "word " * 300 + "!   ", "00:00:00.3",
                ["00:00:00.1", "00:00:00.2"], id="fractional-ticks",
            ),
            pytest.param("word " * 300 + "!   ", "00:00:02", None, id="insufficient-ticks"),
        ],
    )
    def test_split_timeline_allocates_clock_ticks(self, text, end, boundaries):
        start = "00:00:00.0" if "." in end else "00:00:00"
        chunks = _make_segmenter().segment([{"text": text, "start_time": start, "end_time": end}])
        fragments = [dialog for chunk in chunks for dialog in chunk]
        assert "".join(dialog["text"] for dialog in fragments) == text
        assert all(sum(len(dialog["text"]) for dialog in chunk) <= 1500 for chunk in chunks)
        if boundaries is None:
            assert len(fragments) == 3
            assert all(
                d["start_time"] is d["end_time"] is d["duration"] is None for d in fragments
            )
        else:
            ticks = [start, *boundaries, end]
            assert [(d["start_time"], d["end_time"]) for d in fragments] == list(
                zip(ticks, ticks[1:])
            )
            assert all(d["duration"] > 0 for d in fragments)

    @pytest.mark.parametrize(
        ("start", "end", "expected"),
        [
            (68.04, "00:01:08.08", ["00:01:08.04", "00:01:08.06", "00:01:08.08"]),
            (0.5, "00:00:02", ["00:00:00", "00:00:01", "00:00:02"]),
            (1.5, "00:00:03", ["00:00:01", "00:00:02", "00:00:03"]),
            (0.15, "00:00:00.5", ["00:00:00.2", "00:00:00.3", "00:00:00.5"]),
        ],
        ids=["mixed-format", "half-second", "odd-half-second", "half-decimal"],
    )
    def test_split_timeline_uses_legacy_endpoint_rounding(self, start, end, expected):
        text = "hi!yo?"
        chunks = _make_segmenter(3).segment([{"text": text, "start_time": start, "end_time": end}])
        parts = [d for chunk in chunks for d in chunk]
        assert [d["text"] for d in parts] == ["hi!", "yo?"]
        assert [(d["start_time"], d["end_time"]) for d in parts] == list(
            zip(expected, expected[1:])
        )
        assert all(d["duration"] > 0 for d in parts)

    @pytest.mark.parametrize("start", ["00:00:00", "00:00:00.0"], ids=["integer", "decimal"])
    def test_split_timeline_retains_text_when_legacy_timestamp_overflows(self, start):
        text = "ab!cd?"
        chunks = _make_segmenter(3).segment([
            {"text": text, "start_time": start, "end_time": 1e308},
        ])
        parts = [d for chunk in chunks for d in chunk]
        assert [d["text"] for d in parts] == ["ab!", "cd?"]
        assert all(d["start_time"] is d["end_time"] is d["duration"] is None for d in parts)

    @pytest.mark.parametrize("places", range(4))
    def test_split_timeline_tick_capacity_property(self, places):
        rng = Random(366375 + places)
        segmenter = _make_segmenter(10)
        scale = 10**places

        def clock(units):
            seconds, fraction = divmod(units, scale)
            suffix = f".{fraction:0{places}d}" if places else ""
            return f"00:00:{seconds:02d}{suffix}"

        for span_offset in (-1, 0, 1):
            for sample in range(32):
                n = rng.randint(2, 8)
                text = "".join(
                    "".join(rng.choices("abc \t", k=rng.randint(5, 9))) + "!"
                    for _ in range(n)
                )
                # Alternate aligned starts and starts between two clock ticks.
                start = (rng.randrange(1, 30) + (0.75 if sample % 2 else 0)) / scale
                start_units = round(start * scale) if places else int(start)
                end = clock(start_units + n + span_offset)
                chunks = segmenter.segment([
                    {"text": text, "start_time": start, "end_time": end},
                ])
                parts = [d for chunk in chunks for d in chunk]
                assert len(parts) == n
                assert "".join(d["text"] for d in parts) == text
                assert all(sum(len(d["text"]) for d in chunk) <= 10 for chunk in chunks)
                if span_offset < 0:
                    assert all(
                        d["start_time"] is d["end_time"] is d["duration"] is None
                        for d in parts
                    )
                else:
                    assert parts[0]["start_time"] == clock(start_units)
                    assert parts[-1]["end_time"] == end
                    assert all(
                        d["duration"] > 0 and d["start_time"] < d["end_time"] for d in parts
                    )
                    assert all(a["end_time"] == b["start_time"] for a, b in zip(parts, parts[1:]))

    def test_invalid_times_still_degrade_to_none(self):
        text = "字" * 3200
        segmenter = _make_segmenter()

        chunks = segmenter.segment(
            [
                {
                    "id": "1",
                    "speaker_id": "A",
                    "text": text,
                    "start_time": "not-a-time",
                    "end_time": "00:10:00",
                }
            ]
        )
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) > 1
        assert all(len(fragment["text"]) <= 1500 for fragment in fragments)
        assert "".join(fragment["text"] for fragment in fragments) == text
        assert all(fragment["start_time"] is None for fragment in fragments)
        assert all(fragment["end_time"] is None for fragment in fragments)
        assert all(fragment["duration"] is None for fragment in fragments)


# ---------------------------------------------------------------------------
# issue #156: ASCII "!" / "?" are sentence ends for oversized dialogs.
#
# Scope lock (see design note #156): only the oversized-dialog path splits, and
# ASCII "." stays out of the sentence set on purpose. Tests below pin the split
# shape and verbatim conservation of the split, including whitespace-only fragments.
# ---------------------------------------------------------------------------

_ASCII_SENTENCES = (
    "Is the recording still running?",
    "Please confirm the microphone level!",
    "Did the calibration finish in time?",
    "Great, we can start the export!",
)

_BARE_MARKS = {"!", "?", "!?", "?!", "。", "！", "？"}


def _long_ascii_dialog_text(repeats: int = 12) -> str:
    """English-only text whose sentence ends are ASCII ! and ?."""
    return " ".join(_ASCII_SENTENCES * repeats)


def _plain_style_segmenter(max_chunk_length: int = 200) -> DialogSegmenter:
    """Mirror the no-speaker construction in speaker_aware_processor.py:247."""
    config = Mock(
        spec=LLMConfig,
        min_chunk_length=50,
        max_chunk_length=1500,
        preferred_chunk_length=800,
    )
    return DialogSegmenter(
        config,
        preferred_chunk_length=1000,
        max_chunk_length=max_chunk_length,
    )


class TestDialogSegmenterAsciiSentenceEnd:
    """ASCII !? must end a sentence when a single dialog is oversized."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "Is it ready? Yes, it is! Not yet? Maybe later.",
                ["Is it ready?", " Yes, it is!", " Not yet?", " Maybe later."],
            ),
            (
                "我们试试这个功能! Is it working? 当然可以。",
                ["我们试试这个功能!", " Is it working?", " 当然可以。"],
            ),
            (
                "Really?! I think so! Fine.",
                ["Really?", "!", " I think so!", " Fine."],
            ),
        ],
    )
    def test_direct_split_cuts_at_ascii_marks(self, text, expected):
        segmenter = _make_segmenter()

        assert segmenter._split_by_sentences(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "第一句话。第二句话！第三句话？结束",
                ["第一句话。", "第二句话！", "第三句话？", "结束"],
            ),
            (
                "他说：真的吗？好的。",
                ["他说：真的吗？", "好的。"],
            ),
            (
                "中文句子一；中文句子二。",
                ["中文句子一；中文句子二。"],
            ),
        ],
    )
    def test_cjk_sentence_split_is_item_for_item_unchanged(self, text, expected):
        segmenter = _make_segmenter()

        assert segmenter._split_by_sentences(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "Is it ready? Yes, it is! Not yet? Maybe later.",
            "我们试试这个功能! Is it working? 当然可以。",
            _long_ascii_dialog_text(),
        ],
    )
    def test_direct_split_joins_back_to_the_source_text(self, text):
        """No whitespace-only fragment in these samples, so join must be exact."""
        segmenter = _make_segmenter()

        assert "".join(segmenter._split_by_sentences(text)) == text

    @pytest.mark.parametrize(
        ("text", "cap"),
        [
            pytest.param("  Hi! \tGo?\n", 8, id="boundary-whitespace"),
            pytest.param("a" * 1000 + "! " + "b" * 700 + "!", 1500, id="sentence-space"),
            pytest.param("a" * 1500 + "!   ", 1500, id="oversized-sentence-tail"),
            pytest.param("Ready to roll!   \n", 14, id="whitespace-only-tail"),
            pytest.param(" \t\n" * 7, 8, id="all-whitespace"),
        ],
    )
    def test_long_dialog_split_preserves_every_character(self, text, cap):
        chunks = _chunks_for(_make_segmenter(cap), text)
        pieces = ["".join(dialog["text"] for dialog in chunk) for chunk in chunks]

        assert "".join(pieces) == text
        assert all(0 < len(piece) <= cap for piece in pieces)

    def test_ascii_period_only_text_is_not_sentence_split(self):
        """Non-goal: "." is not a sentence end in this segmenter (#146 stays open)."""
        text = "This is a plain english sentence without any special mark. " * 12
        segmenter = _make_segmenter(max_chunk_length=200)

        assert len(text) > segmenter.max_chunk_length
        assert segmenter._split_by_sentences(text) == [text]

    @pytest.mark.parametrize("factory", [_make_segmenter, _plain_style_segmenter])
    def test_split_long_dialog_breaks_ascii_text_at_sentence_ends(self, factory):
        segmenter = factory(200)
        text = _long_ascii_dialog_text()

        chunks = _chunks_for(segmenter, text)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) == 10
        assert all(len(fragment["text"]) <= segmenter.max_chunk_length for fragment in fragments)
        # Every fragment ends on a sentence mark: the mark rides along with the
        # sentence before it and never flies on its own.
        assert all(fragment["text"].endswith(("!", "?")) for fragment in fragments)
        assert all(fragment["text"] not in _BARE_MARKS for fragment in fragments)
        assert fragments[0]["text"] == (
            "Is the recording still running? Please confirm the microphone level! "
            "Did the calibration finish in time? Great, we can start the export! "
            "Is the recording still running?"
        )
        assert fragments[-1]["text"] == (
            " Please confirm the microphone level! "
            "Did the calibration finish in time? "
            "Great, we can start the export!"
        )
        assert "".join(fragment["text"] for fragment in fragments) == text

    @pytest.mark.parametrize("factory", [_make_segmenter, _plain_style_segmenter])
    def test_full_ascii_dialog_chunking_stays_within_cap(self, factory):
        segmenter = factory(200)
        text = _long_ascii_dialog_text()

        chunks = _chunks_for(segmenter, text)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        # Each fragment of an oversized dialog becomes its own single-dialog chunk.
        assert len(chunks) == len(fragments) > 1
        assert all(len(chunk) == 1 for chunk in chunks)
        assert all(
            len(dialog["text"]) <= segmenter.max_chunk_length for dialog in fragments
        )
        assert all(dialog["text"].endswith(("!", "?")) for dialog in fragments)
        assert all(dialog["text"] not in _BARE_MARKS for dialog in fragments)
        assert "".join(dialog["text"] for dialog in fragments) == text

    @pytest.mark.parametrize("factory", [_make_segmenter, _plain_style_segmenter])
    def test_full_ascii_dialog_keeps_identity_and_timeline(self, factory):
        segmenter = factory(200)
        text = _long_ascii_dialog_text()

        chunks = _chunks_for(segmenter, text)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert {fragment["id"] for fragment in fragments} == {"1"}
        assert all(fragment["time_estimated"] is True for fragment in fragments)

        starts = [parse_time_to_seconds(fragment["start_time"]) for fragment in fragments]
        ends = [parse_time_to_seconds(fragment["end_time"]) for fragment in fragments]
        assert all(value is not None for value in starts + ends)
        assert starts[0] == parse_time_to_seconds("00:00:00")
        assert ends[-1] == parse_time_to_seconds("00:10:00")
        assert starts == sorted(starts)
        for index in range(1, len(fragments)):
            assert starts[index] == ends[index - 1]
        for start, end in zip(starts, ends):
            assert start < end

    def test_mixed_cjk_ascii_dialog_keeps_both_mark_families(self):
        segmenter = _make_segmenter(max_chunk_length=200)
        unit = "我们试试这个功能! Is it working? 当然可以。"
        text = unit * 30

        chunks = _chunks_for(segmenter, text)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) > 1
        assert all(len(dialog["text"]) <= segmenter.max_chunk_length for dialog in fragments)
        assert all(dialog["text"].endswith(("!", "?", "。")) for dialog in fragments)
        assert all(dialog["text"] not in _BARE_MARKS for dialog in fragments)
        assert "".join(dialog["text"] for dialog in fragments) == text


@pytest.mark.parametrize("max_chunk_length", [1500])
def test_short_dialog_is_not_reshaped(max_chunk_length: int):
    segmenter = _make_segmenter(max_chunk_length)
    chunks = _chunks_for(segmenter, "短对话")
    assert len(chunks) == 1
    assert chunks[0][0]["text"] == "短对话"


def _make_speaker_processor(max_chunk_length: int = 150):
    from video_transcript_api.llm.core.key_info_extractor import KeyInfo
    from video_transcript_api.llm.processors.speaker_aware_processor import (
        SpeakerAwareProcessor,
    )

    config = LLMConfig(
        api_key="k",
        base_url="http://localhost",
        calibrate_model="test-model",
        summary_model="test-model",
        min_chunk_length=20,
        preferred_chunk_length=80,
        max_chunk_length=max_chunk_length,
    )
    key_info = Mock()
    key_info.extract.return_value = KeyInfo([], [], [], [], [], [], [])
    speaker_inferencer = Mock()
    speaker_inferencer.confidence_threshold = 0.6
    speaker_inferencer.infer.return_value = {
        "mapping": {"S1": "Alice"},
        "meta": {"S1": {"name": "Alice", "confidence": 0.9, "applied": True}},
        "source": "llm",
    }
    return SpeakerAwareProcessor(
        config=config,
        llm_client=Mock(),
        key_info_extractor=key_info,
        speaker_inferencer=speaker_inferencer,
        quality_validator=Mock(),
    )


class TestMergedSourceBoundariesPreserved:
    """#446: merging same-speaker segments must keep original segment boundaries
    as the primary time source when an oversized merged turn is split."""

    def test_merged_non_uniform_pause_segments_keep_original_boundaries_on_split(self):
        processor = _make_speaker_processor(max_chunk_length=150)
        raw_dialogs = [
            {
                "speaker": "S1",
                "text": "First segment sentence " + "a" * 70 + ".",
                "start_time": 0.0,
                "end_time": 1.0,
            },
            {
                "speaker": "S1",
                "text": "Second segment after long pause " + "b" * 70 + ".",
                "start_time": 80.0,
                "end_time": 81.0,
            },
        ]

        normalized = processor._normalize_and_merge_dialogs(raw_dialogs, {"S1": "Alice"})
        assert len(normalized) == 1

        chunks = processor.segmenter.segment(normalized)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) == 2
        assert "".join(frag["text"] for frag in fragments) == normalized[0]["text"]
        assert fragments[0]["start_time"] == "00:00:00"
        assert fragments[0]["end_time"] == "00:00:01"
        assert not fragments[0].get("time_estimated")
        assert fragments[1]["start_time"] == "00:01:20"
        assert fragments[1]["end_time"] == "00:01:21"
        assert not fragments[1].get("time_estimated")

    def test_merged_source_split_preserves_joining_whitespace_and_segment_ids(self):
        segmenter = _make_segmenter(max_chunk_length=25)
        source_segments = [
            {
                "speaker_id": "S1",
                "segment_id": "orig_seg_1",
                "text": "Alpha beta gamma.",
                "start_time": "00:00:00",
                "end_time": "00:00:05",
            },
            {
                "speaker_id": "S1",
                "segment_id": "orig_seg_2",
                "text": "1234567890123456789012345",
                "start_time": "00:00:10",
                "end_time": "00:00:20",
            },
            {
                "speaker_id": "S1",
                "segment_id": "orig_seg_3",
                "text": "Delta epsilon zeta.",
                "start_time": "00:00:30",
                "end_time": "00:00:40",
            },
            {
                "speaker_id": "S1",
                "segment_id": "orig_seg_3",
                "text": "Theta iota kappa lambda.",
                "start_time": "00:00:50",
                "end_time": "00:01:00",
            },
        ]
        merged = {
            "speaker_id": "S1",
            "segment_id": "orig_seg_1",
            "start_time": "00:00:00",
            "end_time": "00:01:00",
            "text": segmenter._join_segment_texts(source_segments),
            "_source_segments": source_segments,
        }

        chunks = segmenter.segment([merged])
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) == 4
        assert "".join(frag["text"] for frag in fragments) == merged["text"]
        assert all(len(frag["text"]) <= 25 for frag in fragments)
        # Reassembling words loses zero spaces around exact-cap or split boundaries.
        assert " ".join(
            " ".join(frag["text"].split()) for frag in fragments if frag["text"].strip()
        ) == merged["text"]
        assert fragments[0]["segment_id"] == "orig_seg_1"
        assert fragments[1]["segment_id"] == "orig_seg_2"
        assert fragments[2]["segment_id"] == "orig_seg_3"
        assert fragments[3]["segment_id"] == "orig_seg_3-2"

    def test_merged_segments_oversized_single_member_interpolates_only_that_member(self):
        processor = _make_speaker_processor(max_chunk_length=150)
        raw_dialogs = [
            {
                "speaker": "S1",
                "text": "Short opening remark.",
                "start_time": 0.0,
                "end_time": 1.0,
            },
            {
                "speaker": "S1",
                "text": "word " * 60,
                "start_time": 80.0,
                "end_time": 100.0,
            },
        ]

        normalized = processor._normalize_and_merge_dialogs(raw_dialogs, {"S1": "Alice"})
        chunks = processor.segmenter.segment(normalized)
        fragments = [dialog for chunk in chunks for dialog in chunk]

        assert len(fragments) >= 3
        assert fragments[0]["start_time"] == "00:00:00"
        assert fragments[0]["end_time"] == "00:00:01"
        assert not fragments[0].get("time_estimated")
        for frag in fragments[1:]:
            assert frag["time_estimated"] is True
            start_sec = parse_time_to_seconds(frag["start_time"])
            end_sec = parse_time_to_seconds(frag["end_time"])
            assert start_sec is not None and end_sec is not None
            assert 80.0 <= start_sec <= end_sec <= 100.0


def test_decompose_joined_segments_preserves_whitespace_exactly():
    from itertools import product
    from video_transcript_api.llm.segmenters.dialog_segmenter import DialogSegmenter

    samples = ("", " ", "  a ", "b  c", "\t", "\n x\t")
    for values in product(samples, repeat=4):
        segments = [{"text": value} for value in values]
        pieces = DialogSegmenter._decompose_joined_segments(segments)
        assert "".join(sep + core for sep, core in pieces) == DialogSegmenter._join_segment_texts(segments)
