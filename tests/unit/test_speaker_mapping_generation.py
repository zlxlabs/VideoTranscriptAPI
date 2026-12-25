from unittest.mock import Mock as _UsageRecorderMock
import inspect
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from loguru import logger

from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.cache.variant_isolation import CacheGenerationMismatch
from video_transcript_api.llm.coordinator import LLMCoordinator
from tests.unit.test_speaker_self_intro_verifier import speaker_llm_side_effect


def _snapshot_args(operation, snapshot):
    # Let the red check exercise the old behavior, not fail on a new keyword.
    if "expected_files_loc" not in inspect.signature(operation).parameters:
        return {}
    return dict(expected_files_loc=snapshot["files_loc"],
                use_speaker_recognition=snapshot["use_speaker_recognition"])


@pytest.fixture
def media(tmp_path):
    cache = CacheManager(str(tmp_path / "cache"))
    yield cache
    cache.close()


def _publish(cache, variant):
    cache.save_cache("youtube", "https://example.invalid/video", "video", variant,
                     {"segments": [{"speaker": "Speaker1", "text": "Ask Alice or Amber.",
                                     "start": 0, "end": 1}]}, "funasr", title="Demo")
    return cache.get_cache("youtube", "video", use_speaker_recognition=variant, exact_variant=True)


def _path(cache, snapshot):
    return cache.cache_dir / snapshot["files_loc"] / "speaker_mapping.json"


def _coordinator(cache):
    return LLMCoordinator({"llm": {"api_key": "test-key", "base_url": "http://test.invalid",
                                  "calibrate_model": "test-model", "summary_model": "test-model"}},
                          str(cache.cache_dir), media_cache_manager=cache, usage_recorder=_UsageRecorderMock())


def _process(cache, snapshot, name, before_model_return=None):
    coordinator = _coordinator(cache)

    speaker_model = speaker_llm_side_effect(SimpleNamespace(structured_output={
        "speaker_mapping": {"Speaker1": name}, "confidence": {"Speaker1": 0.95},
        "candidates": {"Speaker1": [{"name": name, "evidence_type": "dialog_address",
                                    "evidence_quote": "Ask Alice or Amber."}]},
    }))

    def model_call(*, task_type, **kwargs):
        if task_type == "key_info":
            return SimpleNamespace(structured_output={})
        if task_type == "speaker_inference" and before_model_return:
            before_model_return()
        return speaker_model(task_type=task_type, **kwargs)

    coordinator.llm_client.call = model_call
    return coordinator.process(
        snapshot["transcript_data"]["segments"], snapshot["title"],
        platform="youtube", media_id="video", skip_calibration=True,
        skip_summary=True, skip_chapters=True, contradiction_scan=False,
        infer_speaker_names=name is not None, **_snapshot_args(coordinator.process, snapshot),
    )["structured_data"]["speaker_mapping"]


def test_speaker_mapping_missing_generation_fails_before_model(media):
    snapshot = _publish(media, True)
    coordinator = _coordinator(media)
    coordinator.llm_client.call = MagicMock(return_value=SimpleNamespace(structured_output={}))

    with pytest.raises(CacheGenerationMismatch, match=r"CACHE-GENERATION-REQUIRED: youtube/video caller=SpeakerAwareProcessor\.process"):
        coordinator.process(
            snapshot["transcript_data"]["segments"], snapshot["title"],
            platform="youtube", media_id="video", skip_calibration=True,
            skip_summary=True, skip_chapters=True,
            expected_files_loc=None, use_speaker_recognition=True,
        )
    coordinator.llm_client.call.assert_not_called()


@pytest.mark.parametrize("omitted", ["expected_files_loc", "use_speaker_recognition"])
def test_speaker_mapping_snapshot_keywords_are_required(media, omitted):
    coordinator = _coordinator(media)
    kwargs = {"expected_files_loc": "generation", "use_speaker_recognition": False}
    del kwargs[omitted]

    with pytest.raises(TypeError, match=rf"required keyword-only argument: '{omitted}'"):
        coordinator.process("Text", "Title", skip_calibration=True, skip_summary=True,
                            skip_chapters=True, **kwargs)


def test_speaker_mapping_rejects_late_publication(media):
    old = _publish(media, True)
    published = []

    def publish_while_old_model_is_running():
        new = _publish(media, True)
        assert new["files_loc"] != old["files_loc"]
        assert new["transcript_data"] == old["transcript_data"]
        assert _process(media, new, "Amber") == {"Speaker1": "Amber"}
        path = _path(media, new)
        published.append((path, path.read_bytes()))

    messages = []
    sink = logger.add(lambda message: messages.append(str(message)))
    try:
        with pytest.raises(CacheGenerationMismatch, match=r"CACHE-GENERATION-MISMATCH.*youtube/video"):
            _process(media, old, "Alice", publish_while_old_model_is_running)
    finally:
        logger.remove(sink)
    [(path, before)] = published
    assert path.read_bytes() == before
    assert any("CACHE-GENERATION-MISMATCH" in msg and "youtube/video" in msg
               and "caller=save_speaker_mapping" in msg for msg in messages)


def test_speaker_mapping_keeps_sibling_variants_isolated(media):
    sibling = _publish(media, True)
    plain = _publish(media, False)
    assert _process(media, sibling, "Amber") == {"Speaker1": "Amber"}
    sibling_path = _path(media, sibling)
    before = sibling_path.read_bytes()
    assert _process(media, plain, None) != {"Speaker1": "Amber"}
    assert _process(media, plain, "Alice") == {"Speaker1": "Alice"}
    plain_payload = json.loads(_path(media, plain).read_bytes())
    assert plain_payload["result"]["mapping"] == {"Speaker1": "Alice"}
    assert plain_payload["input_fingerprint"] == json.loads(before)["input_fingerprint"]
    assert sibling_path.read_bytes() == before


def test_speaker_mapping_rollback_only_deletes_its_variant_and_generation(media):
    sibling = _publish(media, False)
    assert _process(media, sibling, "Amber") == {"Speaker1": "Amber"}
    original = _publish(media, True)
    assert _process(media, original, "Alice") == {"Speaker1": "Alice"}
    sibling_path = _path(media, sibling)
    sibling_bytes = sibling_path.read_bytes()
    current = _publish(media, True)
    current_path = _path(media, current)
    current_bytes = current_path.read_bytes()

    with pytest.raises(CacheGenerationMismatch):
        media.invalidate_speaker_mapping("youtube", "video", **_snapshot_args(media.invalidate_speaker_mapping, original))
    assert current_path.read_bytes() == current_bytes
    assert sibling_path.read_bytes() == sibling_bytes
    with pytest.raises(CacheGenerationMismatch, match="caller=get_speaker_mapping"):
        _process(media, original, None)
    media.invalidate_speaker_mapping("youtube", "video", **_snapshot_args(media.invalidate_speaker_mapping, current))
    assert not current_path.exists()
    assert sibling_path.read_bytes() == sibling_bytes


@pytest.fixture
def failing_speaker_refresh(monkeypatch):
    cache = MagicMock()
    cache.get_cache_strict.return_value = {
        "llm_calibrated": "old calibrated text",
        "llm_processed": {
            "dialogs": [{"speaker_id": "S1", "speaker": "Alice_old", "text": "line one"}],
            "speaker_mapping": {"S1": "Alice_old"},
        },
    }
    cache.save_llm_result.return_value = False
    monkeypatch.setattr(llm_ops, "cache_manager", cache)
    result = {
        "expected_files_loc": "speaker-refresh-generation",
        "校对文本": "unused placeholder text from this skip-calibration round",
        "内容总结": None,
        "skip_summary": True,
        "stats": {},
        "models_used": {},
        "calibrate_success": True,
        "summary_success": False,
        "structured_data": {
            "dialogs": [{"speaker_id": "S1", "speaker": "Alice_new", "text": "raw"}],
            "speaker_mapping": {"S1": "Alice_new"},
        },
    }
    return cache, result


def test_refresh_save_failure_rolls_back_mapping_and_raises(failing_speaker_refresh):
    """A failed display refresh must raise and roll back the mapping (implicit source)."""
    cache, result = failing_speaker_refresh
    with pytest.raises(OSError):
        llm_ops._save_llm_results(
            task_id="t-speaker-refresh-fail",
            platform="youtube",
            media_id="media-refresh-fail",
            use_speaker_recognition=True,
            result_dict=result,
            calibrate_only=False,
            processing_options={
                "calibrate": False, "summarize": False, "infer_speaker_names": True,
            },
        )

    cache.invalidate_speaker_mapping.assert_called_once_with(
        "youtube", "media-refresh-fail", expected_files_loc="speaker-refresh-generation",
        use_speaker_recognition=True,
    )


def test_llm_source_refresh_failure_still_rolls_back_mapping_and_raises(failing_speaker_refresh):
    """An explicitly inferred mapping must also be rolled back on refresh failure."""
    cache, result = failing_speaker_refresh
    result["stats"] = {"speaker_inference_source": "llm"}
    with pytest.raises(OSError):
        llm_ops._save_llm_results(
            task_id="t-llm-refresh-fail-explicit",
            platform="youtube",
            media_id="media-llm-refresh-fail-explicit",
            use_speaker_recognition=True,
            result_dict=result,
            calibrate_only=False,
            processing_options={
                "calibrate": False, "summarize": False, "infer_speaker_names": True,
            },
        )

    cache.invalidate_speaker_mapping.assert_called_once_with(
        "youtube", "media-llm-refresh-fail-explicit", expected_files_loc="speaker-refresh-generation",
        use_speaker_recognition=True,
    )


def test_speaker_mapping_refresh_diagnostic_precedes_rollback_error(failing_speaker_refresh):
    cache, result = failing_speaker_refresh
    error = PermissionError("mapping cannot be removed")
    messages = []

    def fail_rollback(*args, **kwargs):
        assert any("SPEAKER-REFRESH-FAILED task_id=t-double-failure youtube/video" in msg
                   for msg in messages)
        raise error

    cache.invalidate_speaker_mapping.side_effect = fail_rollback
    sink = logger.add(lambda message: messages.append(str(message)))
    try:
        with pytest.raises(PermissionError) as failure:
            llm_ops._save_llm_results(
                task_id="t-double-failure", platform="youtube", media_id="video",
                use_speaker_recognition=True, result_dict=result, calibrate_only=False,
                processing_options={"calibrate": False, "summarize": False, "infer_speaker_names": True},
            )
    finally:
        logger.remove(sink)
    assert failure.value is error


def test_cache_hit_source_refresh_failure_preserves_mapping_and_raises(failing_speaker_refresh):
    """A failed display refresh must raise, but leave the previously cached mapping intact."""
    cache, result = failing_speaker_refresh
    result["stats"] = {"speaker_inference_source": "cache_hit"}
    with pytest.raises(OSError):
        llm_ops._save_llm_results(
            task_id="t-cache-hit-refresh-fail",
            platform="youtube",
            media_id="media-cache-hit-refresh-fail",
            use_speaker_recognition=True,
            result_dict=result,
            calibrate_only=False,
            processing_options={
                "calibrate": False, "summarize": False, "infer_speaker_names": True,
            },
        )

    cache.invalidate_speaker_mapping.assert_not_called()
