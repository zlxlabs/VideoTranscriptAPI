from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.core.key_info_extractor import KeyInfo
from video_transcript_api.llm.processors.speaker_aware_processor import SpeakerAwareProcessor
from video_transcript_api.utils.llm_status import CalibrationStatus


@pytest.mark.parametrize("has_body", [True, False], ids=["blank-tail", "all-blank"])
def test_process_skips_whitespace_only_calibration_chunks(has_body):
    body = "word " * 299 + "word!" if has_body else " " * 1500
    response = SimpleNamespace(structured_output={
        "corrections": [{"id": 0, "text": body}] if has_body else [],
    })
    client = SimpleNamespace(call=Mock(return_value=response))
    processor = SpeakerAwareProcessor(
        config=LLMConfig(
            api_key="test", base_url="http://test", calibrate_model="test",
            summary_model="test", max_chunk_length=1500,
        ),
        llm_client=client,
        key_info_extractor=Mock(extract=Mock(return_value=KeyInfo([], [], [], [], [], [], []))),
        speaker_inferencer=Mock(infer=Mock(return_value={"mapping": {}, "meta": {}})),
        quality_validator=None,
    )
    result = processor.process(
        [{"speaker": "A", "text": body + "   ", "start_time": 0, "end_time": 120}],
        expected_files_loc=None, use_speaker_recognition=False,
        title="Test Video", infer_speaker_names=False, contradiction_scan=False,
    )

    assert client.call.call_count == int(has_body)
    if has_body:
        request = client.call.call_args.kwargs
        assert request["task_type"] == "calibrate_chunk"
        assert f"<dialogs>\n[0][00:00:00][A]: {body}\n</dialogs>" in request["user_prompt"]
    dialogs = result["structured_data"]["dialogs"]
    assert [d["text"] for d in dialogs] == [body, "   "]
    last = dialogs[-1]
    assert (last["start_time"], last["end_time"], last["duration"]) == ("00:01:59", "00:02:00", 1)
    stats = result["stats"]["calibration_stats"]
    assert stats["total_chunks"] == stats["success_count"] == int(has_body)
    assert stats["partial_count"] == stats["fallback_count"] == stats["failed_count"] == 0
    assert stats["dialog_counts"]["kept_original"] == 0
    assert stats["calibration_status"] == (CalibrationStatus.FULL if has_body else CalibrationStatus.NONE)
