from unittest.mock import Mock as _UsageRecorderMock
import inspect
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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
    return dict(expected_files_loc=snapshot["lineage"],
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
    current = cache.get_cache("youtube", "video", use_speaker_recognition=snapshot["use_speaker_recognition"], exact_variant=True)
    assert current["lineage"] == snapshot["lineage"]
    return cache.cache_dir / current["files_loc"] / "speaker_mapping.json"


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
    result = coordinator.process(
        snapshot["transcript_data"]["segments"], snapshot["title"],
        platform="youtube", media_id="video", skip_calibration=True,
        skip_summary=True, skip_chapters=True, contradiction_scan=False,
        infer_speaker_names=name is not None, **_snapshot_args(coordinator.process, snapshot),
    )
    with patch.object(llm_ops, "cache_manager", cache):
        llm_ops._save_llm_results(
            task_id="speaker-generation-test", platform="youtube", media_id="video",
            use_speaker_recognition=snapshot["use_speaker_recognition"], calibrate_only=False,
            result_dict={**llm_ops._build_result_dict(result), "expected_files_loc": snapshot["lineage"]},
            processing_options={"calibrate": False, "summarize": False, "chapters": False},
        )
    return result["structured_data"]["speaker_mapping"]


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
               and "caller=_save_llm_results" in msg for msg in messages)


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


def test_speaker_mapping_staging_only_touches_its_variant_and_generation(media):
    sibling = _publish(media, False)
    assert _process(media, sibling, "Amber") == {"Speaker1": "Amber"}
    original = _publish(media, True)
    assert _process(media, original, "Alice") == {"Speaker1": "Alice"}
    sibling_path = _path(media, sibling)
    sibling_bytes = sibling_path.read_bytes()
    current = _publish(media, True)
    assert _process(media, current, "Amber") == {"Speaker1": "Amber"}
    current_path = _path(media, current)
    current_bytes = current_path.read_bytes()

    with pytest.raises(CacheGenerationMismatch), media.stage_llm_publication(
        "youtube", "video", True, expected_files_loc=original["lineage"],
    ):
        pytest.fail("stale lineage must not acquire a stage")
    assert current_path.read_bytes() == current_bytes
    assert sibling_path.read_bytes() == sibling_bytes
    with pytest.raises(CacheGenerationMismatch, match="caller=get_speaker_mapping"):
        _process(media, original, None)
    with pytest.raises(OSError, match="abort refresh"), media.stage_llm_publication(
        "youtube", "video", True, expected_files_loc=current["lineage"],
    ) as staged:
        (staged / "speaker_mapping.json").unlink()
        raise OSError("abort refresh")
    assert not staged.exists()
    assert _path(media, current) == current_path
    assert current_path.read_bytes() == current_bytes
    assert sibling_path.read_bytes() == sibling_bytes


@pytest.fixture
def failing_speaker_refresh(media, monkeypatch):
    snapshot = _publish(media, True)
    variant = dict(platform="youtube", media_id="video", use_speaker_recognition=True)
    old_mapping = {"S1": "Alice_old"}
    with media.stage_llm_publication(**variant, expected_files_loc=snapshot["lineage"]) as staged:
        media.write_llm_artifact(staged, "calibrated", "old calibrated text")
        media.write_llm_artifact(staged, "structured", {
            "dialogs": [{"speaker_id": "S1", "speaker": "Alice_old", "text": "line one"}],
            "speaker_mapping": old_mapping,
        })
        media.write_speaker_mapping(staged, {
            "mapping": old_mapping, "meta": {"S1": {"name": "Alice_old", "confidence": 0.9}},
        }, input_fingerprint="previous", speakers=["S1"])
    before = {path.name: path.read_bytes() for path in staged.iterdir()}
    new_mapping = {"S1": "Alice_new"}
    failure = OSError("structured refresh write failed")
    attempted = []
    write_artifact = media.write_llm_artifact

    def fail_refresh(directory, layer, content):
        if layer == "structured":
            attempted.append(directory)
            assert content["dialogs"][0]["speaker"] == "Alice_new"
            raise failure
        return write_artifact(directory, layer, content)

    monkeypatch.setattr(media, "write_llm_artifact", fail_refresh)
    monkeypatch.setattr(llm_ops, "cache_manager", media)

    def run(source=None, *, reject_cleanup=False):
        if reject_cleanup:
            def fail_cleanup(path):
                assert Path(path) == attempted[-1]
                raise PermissionError("stage cleanup denied")
            monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
        result = {
            "expected_files_loc": snapshot["lineage"],
            "校对文本": "unused placeholder text from this skip-calibration round",
            "summary_status": None,
            "stats": {"speaker_inference_source": source},
            "structured_data": {"speaker_mapping": new_mapping},
        }
        if source != "cache_hit":
            result["speaker_mapping_write"] = {
                "speaker_mapping": {
                    "mapping": new_mapping, "meta": {"S1": {"name": "Alice_new", "confidence": 0.95}},
                },
                "input_fingerprint": "new", "speakers": ["S1"],
            }
        with pytest.raises(OSError, match="structured refresh write failed") as exc:
            llm_ops._save_llm_results(
                **variant, task_id="t-speaker-refresh-fail", result_dict=result, calibrate_only=False,
                processing_options={"calibrate": False, "summarize": False, "infer_speaker_names": True},
            )
        assert exc.value is failure
        failed_stage, = attempted
        assert failed_stage.exists() is reject_cleanup
        active = media.get_cache(**variant, exact_variant=True)
        assert Path(active["file_path"]) == staged
        assert {path.name: path.read_bytes() for path in staged.iterdir()} == before
        if reject_cleanup:
            assert json.loads((failed_stage / "speaker_mapping.json").read_bytes())["result"]["mapping"] == new_mapping

    return run


def test_refresh_save_failure_discards_unpublished_mapping(failing_speaker_refresh):
    failing_speaker_refresh()


def test_llm_source_refresh_failure_discards_unpublished_mapping(failing_speaker_refresh):
    failing_speaker_refresh("llm")


def test_speaker_mapping_refresh_failure_survives_cleanup_error(failing_speaker_refresh):
    messages = []
    sink = logger.add(lambda message: messages.append(str(message)))
    try:
        failing_speaker_refresh("llm", reject_cleanup=True)
    finally:
        logger.remove(sink)
    assert any("Failed to clean up unpublished LLM generation" in msg and "stage cleanup denied" in msg
               for msg in messages)


def test_cache_hit_source_refresh_failure_preserves_mapping_and_raises(failing_speaker_refresh):
    failing_speaker_refresh("cache_hit")
