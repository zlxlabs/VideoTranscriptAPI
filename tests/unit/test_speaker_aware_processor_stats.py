"""Test that SpeakerAwareProcessor.process() surfaces speaker-inference metadata
in its stats output, alongside calibration_stats.

This covers the "confidence downgrade" consumption side: SpeakerInferencer.infer()
now returns {mapping, meta, low_confidence} instead of a flat mapping dict, and
SpeakerAwareProcessor must (a) still apply the flat "mapping" for text normalization
(backward-compatible structured_data.speaker_mapping), and (b) fold the "meta" into
stats.speaker_inference for downstream observability (e.g. llm_processed.json).
"""

import unittest
from unittest.mock import MagicMock

from video_transcript_api.llm.processors.speaker_aware_processor import (
    SpeakerAwareProcessor,
)
from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.core.key_info_extractor import KeyInfo


def _make_config():
    """Real LLMConfig instance (not a MagicMock) so DialogSegmenter's arithmetic
    on min/max/preferred chunk length works without special-casing every attr."""
    return LLMConfig(
        api_key="k",
        base_url="http://test",
        calibrate_model="test-model",
        summary_model="test-model",
    )


def _make_calibration_response(corrections):
    response = MagicMock()
    response.structured_output = {"corrections": corrections}
    return response


class TestSpeakerAwareProcessorStats(unittest.TestCase):
    def test_stats_include_speaker_inference_metadata(self):
        config = _make_config()
        llm_client = MagicMock()
        llm_client.call = MagicMock(
            return_value=_make_calibration_response(
                [{"id": 0, "text": "Hello there"}, {"id": 1, "text": "Hi back"}]
            )
        )

        key_info_extractor = MagicMock()
        key_info_extractor.extract = MagicMock(
            return_value=KeyInfo(
                names=[], places=[], technical_terms=[], brands=[],
                abbreviations=[], foreign_terms=[], other_entities=[],
            )
        )

        speaker_inferencer = MagicMock()
        speaker_inferencer.infer = MagicMock(
            return_value={
                "mapping": {"Speaker1": "Alice", "Speaker2": "说话人2"},
                "meta": {
                    "Speaker1": {"name": "Alice", "confidence": 0.9, "applied": True},
                    "Speaker2": {"name": "Bob", "confidence": 0.3, "applied": False},
                },
                "low_confidence": ["Speaker2"],
                "source": "llm",
            }
        )

        quality_validator = MagicMock()

        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=llm_client,
            key_info_extractor=key_info_extractor,
            speaker_inferencer=speaker_inferencer,
            quality_validator=quality_validator,
        )

        dialogs = [
            {"speaker": "Speaker1", "text": "hello there", "start_time": 0.0, "end_time": 1.0},
            {"speaker": "Speaker2", "text": "hi back", "start_time": 1.0, "end_time": 2.0},
        ]

        result = processor.process(dialogs=dialogs, title="Test Video",
                                   expected_files_loc=None, use_speaker_recognition=False)

        # speaker_inference metadata surfaces next to calibration_stats.
        self.assertIn("calibration_stats", result["stats"])
        self.assertIn("speaker_inference", result["stats"])
        self.assertEqual(
            result["stats"]["speaker_inference"],
            {
                "Speaker1": {"name": "Alice", "confidence": 0.9, "applied": True},
                "Speaker2": {"name": "Bob", "confidence": 0.3, "applied": False},
            },
        )

        # structured_data.speaker_mapping stays a flat, backward-compatible dict
        # (downgraded labels show the placeholder, not the raw low-confidence guess).
        self.assertEqual(
            result["structured_data"]["speaker_mapping"],
            {"Speaker1": "Alice", "Speaker2": "说话人2"},
        )

        # And the flat mapping is what actually got applied to the dialog text.
        speakers_in_output = {d["speaker"] for d in result["structured_data"]["dialogs"]}
        self.assertEqual(speakers_in_output, {"Alice", "说话人2"})

        # G4 (local codex review round 6): infer()'s "source" tag must be
        # threaded through to stats too -- llm_ops._save_llm_results reads
        # stats.speaker_inference_source to decide whether the "refresh
        # existing display names" path is allowed to run at all.
        self.assertEqual(result["stats"]["speaker_inference_source"], "llm")

    def test_oversized_single_segment_preserves_time_estimated_and_strips_internal_keys(self):
        import re

        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
            min_chunk_length=20,
            preferred_chunk_length=80,
            max_chunk_length=150,
            contradiction_scan_enabled=False,
        )

        def _echo_calibrate(**kwargs):
            corrections = []
            for line in kwargs["user_prompt"].splitlines():
                m = re.match(r"^\[(\d+)\](?:\[[^\]]*\])*:\s*(.*)$", line.strip())
                if m:
                    corrections.append({"id": int(m.group(1)), "text": m.group(2)})
            return _make_calibration_response(corrections)

        llm_client = MagicMock()
        llm_client.call = MagicMock(side_effect=_echo_calibrate)
        key_info_extractor = MagicMock()
        key_info_extractor.extract = MagicMock(
            return_value=KeyInfo([], [], [], [], [], [], [])
        )
        speaker_inferencer = MagicMock()
        speaker_inferencer.confidence_threshold = 0.6
        speaker_inferencer.infer = MagicMock(
            return_value={
                "mapping": {"Speaker1": "Alice"},
                "meta": {"Speaker1": {"name": "Alice", "confidence": 0.9, "applied": True}},
                "source": "llm",
            }
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=llm_client,
            key_info_extractor=key_info_extractor,
            speaker_inferencer=speaker_inferencer,
            quality_validator=MagicMock(),
        )

        dialogs = [
            {
                "speaker": "Speaker1",
                "text": "word " * 60,
                "start_time": 0.0,
                "end_time": 100.0,
            }
        ]
        result = processor.process(
            dialogs=dialogs,
            title="Oversized",
            expected_files_loc=None,
            use_speaker_recognition=False,
        )
        out_dialogs = result["structured_data"]["dialogs"]
        self.assertGreater(len(out_dialogs), 1)
        for d in out_dialogs:
            self.assertTrue(d.get("time_estimated"))
            self.assertFalse(any(k.startswith("_") for k in d))

    def test_non_uniform_pause_same_speaker_calibrated_keeps_exact_boundary(self):
        import re

        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
            min_chunk_length=20,
            preferred_chunk_length=80,
            max_chunk_length=150,
            contradiction_scan_enabled=False,
        )

        def _echo_calibrate(**kwargs):
            corrections = []
            for line in kwargs["user_prompt"].splitlines():
                m = re.match(r"^\[(\d+)\](?:\[[^\]]*\])*:\s*(.*)$", line.strip())
                if m:
                    corrections.append({"id": int(m.group(1)), "text": m.group(2)})
            return _make_calibration_response(corrections)

        llm_client = MagicMock()
        llm_client.call = MagicMock(side_effect=_echo_calibrate)
        key_info_extractor = MagicMock()
        key_info_extractor.extract = MagicMock(
            return_value=KeyInfo([], [], [], [], [], [], [])
        )
        speaker_inferencer = MagicMock()
        speaker_inferencer.confidence_threshold = 0.6
        speaker_inferencer.infer = MagicMock(
            return_value={
                "mapping": {"Speaker1": "Alice"},
                "meta": {"Speaker1": {"name": "Alice", "confidence": 0.9, "applied": True}},
                "source": "llm",
            }
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=llm_client,
            key_info_extractor=key_info_extractor,
            speaker_inferencer=speaker_inferencer,
            quality_validator=MagicMock(),
        )

        dialogs = [
            {
                "speaker": "Speaker1",
                "text": "First turn " + "a" * 80 + ".",
                "start_time": 0.0,
                "end_time": 1.0,
            },
            {
                "speaker": "Speaker1",
                "text": "Second turn " + "b" * 80 + ".",
                "start_time": 80.0,
                "end_time": 81.0,
            },
        ]
        result = processor.process(
            dialogs=dialogs,
            title="Pause Test",
            expected_files_loc=None,
            use_speaker_recognition=False,
        )
        out_dialogs = result["structured_data"]["dialogs"]
        self.assertEqual(len(out_dialogs), 2)
        self.assertEqual(out_dialogs[0]["start_time"], "00:00:00")
        self.assertEqual(out_dialogs[1]["start_time"], "00:01:20")
        self.assertFalse(out_dialogs[0].get("time_estimated"))
        self.assertFalse(out_dialogs[1].get("time_estimated"))
        for d in out_dialogs:
            self.assertFalse(any(k.startswith("_") for k in d))

    def test_no_speaker_oversized_segment_preserves_time_estimated_after_paragraphize(self):
        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
            plain_structured_preferred_chunk_length=80,
            plain_structured_max_chunk_length=150,
            paragraphization_target_chars=60,
            paragraphization_hard_max_chars=120,
        )

        def _punctuate_echo(**kwargs):
            prompt = kwargs["user_prompt"]
            body = prompt.split("<transcript>\n", 1)[1].rsplit("\n</transcript>", 1)[0]
            resp = MagicMock()
            resp.text = body.strip() + "."
            resp.structured_output = None
            return resp

        llm_client = MagicMock()
        llm_client.call = MagicMock(side_effect=_punctuate_echo)
        key_info_extractor = MagicMock()
        key_info_extractor.extract = MagicMock(
            return_value=KeyInfo([], [], [], [], [], [], [])
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=llm_client,
            key_info_extractor=key_info_extractor,
            speaker_inferencer=MagicMock(),
            quality_validator=MagicMock(),
        )

        dialogs = [
            {
                "text": "word " * 60,
                "start_time": 0.0,
                "end_time": 100.0,
            }
        ]
        result = processor.process(
            dialogs=dialogs,
            title="Plain Oversized",
            has_speaker=False,
            expected_files_loc=None,
            use_speaker_recognition=False,
        )
        out_dialogs = result["structured_data"]["dialogs"]
        self.assertGreater(len(out_dialogs), 1)
        self.assertTrue(all(d.get("time_estimated") is True for d in out_dialogs))

    def test_no_speaker_low_match_rejects_unrelated_calibration(self):
        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
        )

        response = MagicMock()
        response.text = "Completely rewritten paragraph one.\n\nCompletely rewritten paragraph two."
        response.structured_output = None

        llm_client = MagicMock()
        llm_client.call = MagicMock(return_value=response)
        key_info_extractor = MagicMock()
        key_info_extractor.extract = MagicMock(
            return_value=KeyInfo([], [], [], [], [], [], [])
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=llm_client,
            key_info_extractor=key_info_extractor,
            speaker_inferencer=MagicMock(),
            quality_validator=MagicMock(),
        )

        dialogs = [
            {
                "text": "Original unrelated transcript content about distributed systems.",
                "start_time": 0.0,
                "end_time": 100.0,
            }
        ]
        result = processor.process(
            dialogs=dialogs,
            title="Plain Low Match",
            has_speaker=False,
            expected_files_loc=None,
            use_speaker_recognition=False,
        )
        out_dialogs = result["structured_data"]["dialogs"]
        self.assertEqual(len(out_dialogs), 1)
        self.assertEqual(out_dialogs[0]["text"], dialogs[0]["text"])
        cal_stats = result["stats"]["calibration_stats"]
        self.assertEqual(cal_stats["fallback_count"], 1)
        self.assertEqual(cal_stats["dialog_counts"]["applied"], 0)
        self.assertEqual(cal_stats["dialog_counts"]["kept_original"], 1)
        self.assertNotEqual(cal_stats["calibration_status"], "full")

    def test_no_speaker_oversized_cue_keeps_custom_original_text(self):
        from video_transcript_api.llm.utils.timeline_align import chunk_cues_for_prose

        orig = "ORIG-" + "meta-" * 50 + "END"
        cues = [{"text": "body " * 60, "original_text": orig, "start_time": 0.0, "end_time": 60.0}]
        chunks = chunk_cues_for_prose(cues, target_chars=100, hard_max_chars=150)
        flat = [c for ch in chunks for c in ch]
        self.assertGreater(len(flat), 1)
        self.assertEqual("".join(c["original_text"] for c in flat), orig)

    def test_no_speaker_paragraphize_handles_long_list_without_recursion_error(self):
        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
            paragraphization_target_chars=50000,
            paragraphization_hard_max_chars=50000,
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=MagicMock(),
            key_info_extractor=MagicMock(),
            speaker_inferencer=MagicMock(),
            quality_validator=MagicMock(),
        )

        calibrated = [
            {
                "text": f"s{i} ",
                "start_time": f"00:00:{i % 60:02d}",
                "end_time": f"00:00:{i % 60:02d}",
                **({"time_estimated": True} if i == 2499 else {}),
            }
            for i in range(2500)
        ]
        result = processor._paragraphize_no_speaker_dialogs(calibrated, time_snapshot=None)
        self.assertGreaterEqual(len(result), 1)
        self.assertTrue(result[-1].get("time_estimated"))

    def test_no_speaker_paragraphize_handles_split_and_spanning_estimated_dialogs(self):
        from unittest.mock import patch

        config = LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="test-model",
            summary_model="test-model",
        )
        processor = SpeakerAwareProcessor(
            config=config,
            llm_client=MagicMock(),
            key_info_extractor=MagicMock(),
            speaker_inferencer=MagicMock(),
            quality_validator=MagicMock(),
        )

        calibrated = [
            {"text": "Alpha one.", "start_time": "00:00:00", "end_time": "00:00:05"},
            {
                "text": "Estimated split head. Estimated split tail.",
                "start_time": "00:00:05",
                "end_time": "00:00:25",
                "time_estimated": True,
            },
            {"text": "Omega end.", "start_time": "00:00:25", "end_time": "00:00:30"},
        ]
        mock_paragraphs = [
            {"text": "Alpha one. Estimated split head.", "start_time": 0.0, "end_time": 15.0},
            {"text": "Estimated split tail.", "start_time": 15.0, "end_time": 25.0},
            {"text": "Omega end.", "start_time": 25.0, "end_time": 30.0},
        ]
        with patch(
            "video_transcript_api.llm.processors.speaker_aware_processor.paragraphize_segments",
            return_value=mock_paragraphs,
        ):
            out = processor._paragraphize_no_speaker_dialogs(calibrated, time_snapshot=None)

        self.assertEqual(len(out), 3)
        self.assertTrue(out[0].get("time_estimated"))
        self.assertTrue(out[1].get("time_estimated"))
        self.assertFalse(out[2].get("time_estimated"))


def test_no_speaker_fallback_marks_time_estimated_only_for_split_cue_paragraphs():
    # A rejected calibration falls back to the chunk cues: the precise cue's
    # paragraph stays exact, paragraphs built from oversized-cue sub-cues (from
    # chunk_cues_for_prose) keep time_estimated=True.
    processor = SpeakerAwareProcessor(
        config=LLMConfig(
            api_key="k",
            base_url="http://localhost",
            calibrate_model="m",
            summary_model="m",
            plain_structured_preferred_chunk_length=80,
            plain_structured_max_chunk_length=150,
            paragraphization_target_chars=60,
            paragraphization_hard_max_chars=120,
        ),
        llm_client=MagicMock(),
        key_info_extractor=MagicMock(),
        speaker_inferencer=MagicMock(),
        quality_validator=MagicMock(),
    )
    processor.key_info_extractor.extract = MagicMock(
        return_value=KeyInfo([], [], [], [], [], [], [])
    )
    processor.llm_client.call = MagicMock(
        return_value=MagicMock(text="毫不相关的意大利面食谱内容。\n\n再次完全无关。", structured_output=None)
    )
    dialogs = [
        {"text": "Hello world this is a precise line.", "start_time": 0.0, "end_time": 2.0},
        {"text": "word " * 60, "start_time": 3.0, "end_time": 100.0},
    ]
    result = processor.process(
        dialogs=dialogs,
        title="Plain Fallback Estimated",
        has_speaker=False,
        expected_files_loc=None,
        use_speaker_recognition=False,
    )
    out = result["structured_data"]["dialogs"]
    assert len(out) > 2
    assert "precise line" in out[0]["text"]
    assert not out[0].get("time_estimated")
    assert "意大利面" not in result["calibrated_text"]
    assert all(d.get("time_estimated") is True for d in out[1:])


def test_no_speaker_routing_preserves_original_text_and_source_time_estimated():
    # Calibration is rejected, so the fallback paragraphs are built from the
    # caller's cues: custom original_text and an input time_estimated flag
    # must survive the SpeakerAwareProcessor -> process_with_segments routing.
    processor = SpeakerAwareProcessor(
        config=_make_config(),
        llm_client=MagicMock(),
        key_info_extractor=MagicMock(),
        speaker_inferencer=MagicMock(),
        quality_validator=MagicMock(),
    )
    processor.key_info_extractor.extract = MagicMock(
        return_value=KeyInfo([], [], [], [], [], [], [])
    )
    processor.llm_client.call = MagicMock(
        return_value=MagicMock(text="毫不相关的意大利面食谱内容。", structured_output=None)
    )
    custom_orig = "RAW 原始转写文本 RAW"
    dialogs = [
        {"text": "Hello world this is a precise line.", "start_time": 0.0, "end_time": 2.0},
        {"text": "Second precise line here.", "start_time": 3.0, "end_time": 5.0, "original_text": custom_orig},
        {"text": "Third precise line goes here.", "start_time": 6.0, "end_time": 8.0, "time_estimated": True},
    ]
    result = processor.process(
        dialogs=dialogs,
        title="No Speaker Metadata",
        has_speaker=False,
        expected_files_loc=None,
        use_speaker_recognition=False,
    )
    out = result["structured_data"]["dialogs"]
    # Short cues merge into one paragraph, so the metadata is carried on it.
    assert len(out) == 1
    assert custom_orig in out[0]["original_text"]
    assert out[0]["time_estimated"] is True

if __name__ == "__main__":
    unittest.main()


def test_paragraph_interpolation_and_explicit_estimates_are_marked():
    from unittest.mock import patch

    processor = SpeakerAwareProcessor(
        config=LLMConfig(api_key="k", base_url="http://localhost", calibrate_model="m", summary_model="m"),
        llm_client=MagicMock(), key_info_extractor=MagicMock(),
        speaker_inferencer=MagicMock(), quality_validator=MagicMock(),
    )
    source = [{"text": "One two.", "start_time": "00:00:00", "end_time": "00:00:10"}]
    paragraphs = [
        {"text": "One", "start_time": 0.0, "end_time": 4.0},
        {"text": "two.", "start_time": 4.0, "end_time": 10.0},
        {"text": "One two.", "start_time": 0.0, "end_time": 10.0, "time_estimated": True},
        {"text": "One two.", "start_time": 0.0, "end_time": 10.0},
    ]
    with patch("video_transcript_api.llm.processors.speaker_aware_processor.paragraphize_segments", return_value=paragraphs):
        result = processor._paragraphize_no_speaker_dialogs(source, time_snapshot=None)
    assert [d.get("time_estimated", False) for d in result] == [True, True, True, False]
