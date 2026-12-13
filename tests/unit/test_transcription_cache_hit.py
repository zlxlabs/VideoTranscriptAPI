"""Unit tests for the single layer-validity judge and PENDING inflight matching.

Covers issues #417 and #442:
- PENDING calibration is only INFLIGHT when an active registration in
  inflight_task_ids matches the same pending round (task_id + generation);
  otherwise it is REDO (triggers calibration and logs
  artifact-validity-not-satisfied).
- Stale task_id, old generation (files_loc), or legacy PENDING records without
  calibration_pending_task_id do NOT match.
- Summary layer validity reads honest terminal statuses only (DISABLED stays
  DISABLED; missing status or empty artifact is REDO even when a file exists).

All console output is ASCII English.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from video_transcript_api.api.inflight_registry import _InflightTaskRegistry
from video_transcript_api.api.services import transcription
from video_transcript_api.api.services.transcription_cache_hit import (
    _try_handle_cache_hit,
)
from video_transcript_api.utils.llm_status import (
    ARTIFACT_VALIDITY_NOT_SATISFIED,
    CALIBRATION_PENDING_TASK_ID_KEY,
    CalibrationStatus,
    ChaptersStatus,
    LayerValidity,
    SummaryStatus,
    artifact_layer_validity,
    calibration_backfill_inflight_id,
)
from video_transcript_api.utils.perf_tracker import PerfTracker


class _DummyQueue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


def _base_pending_cache(*, pending_task_id="task-orig", files_loc="2026/youtube/vid1"):
    llm_status = {
        "calibration_status": CalibrationStatus.PENDING,
        "summary_status": SummaryStatus.GENERATED,
        "chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE,
    }
    if pending_task_id is not None:
        llm_status[CALIBRATION_PENDING_TASK_ID_KEY] = pending_task_id
    return {
        "cache_id": 1,
        "platform": "youtube",
        "media_id": "vid1",
        "files_loc": files_loc,
        "title": "Demo Video",
        "author": "Alice",
        "description": "Demo description",
        "transcript_type": "capswriter",
        "transcript_data": "RAW uncalibrated transcript",
        "use_speaker_recognition": False,
        "llm_calibrated": "pending formatted placeholder",
        "llm_summary": "existing real summary",
        "llm_status": llm_status,
    }


def _invoke_cache_hit(monkeypatch, cache_data, *, registry, processing_options=None):
    work_queue = _DummyQueue()
    mock_cm = MagicMock()
    mock_cm.update_task_status.return_value = True
    mock_cm.get_task_by_id.return_value = {"status": "processing"}
    mock_logger = MagicMock()
    finalize_calls = []

    def fake_finalize(*args, **kwargs):
        finalize_calls.append((args, kwargs))
        return True

    monkeypatch.setattr(transcription, "llm_task_queue", work_queue)
    monkeypatch.setattr(transcription, "cache_manager", mock_cm)
    monkeypatch.setattr(transcription, "logger", mock_logger)
    monkeypatch.setattr(transcription, "get_inflight_registry", lambda: registry)
    monkeypatch.setattr(
        transcription, "finalize_terminal_status_and_notify", fake_finalize
    )

    options = processing_options or {
        "calibrate": True,
        "summarize": True,
        "chapters": False,
        "infer_speaker_names": False,
    }
    result = _try_handle_cache_hit(
        task_id="task-next",
        url="https://example.com/v/vid1",
        display_url="https://example.com/v/vid1",
        parse_url="https://example.com/v/vid1",
        cache_data=cache_data,
        processing_options=options,
        metadata_override=None,
        download_url=None,
        wechat_webhook=None,
        notification_channel=None,
        notification_webhooks={},
        tracker=PerfTracker(task_id="task-next"),
        task_notifier=SimpleNamespace(notify_task_status=MagicMock()),
        is_generic_downloader=False,
    )
    return result, work_queue.items, mock_logger, finalize_calls


def test_pending_without_inflight_registration_is_redo(monkeypatch):
    cache_data = _base_pending_cache(
        pending_task_id="task-orig", files_loc="2026/youtube/vid1"
    )
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})

    assert (
        artifact_layer_validity(
            cache_data,
            layer="calibration",
            inflight_task_ids=registry.all_task_ids(),
        )
        is LayerValidity.REDO
    )

    result, queued, mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, cache_data, registry=registry
    )
    assert result["status"] == "success"
    assert finalize_calls == []
    assert len(queued) == 1
    assert queued[0]["processing_options"]["calibrate"] is True
    assert queued[0]["processing_options"]["summarize"] is False
    assert queued[0]["transcript"] == "RAW uncalibrated transcript"

    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any(
        ARTIFACT_VALIDITY_NOT_SATISFIED in msg and "layer=calibration" in msg
        for msg in warnings
    ), f"expected {ARTIFACT_VALIDITY_NOT_SATISFIED} warning, got: {warnings}"


def test_pending_without_generation_cannot_match_inflight():
    cache_data = _base_pending_cache(pending_task_id="task-orig", files_loc=None)
    assert calibration_backfill_inflight_id("task-orig", None) is None
    assert artifact_layer_validity(
        cache_data, layer="calibration", inflight_task_ids={"calibration-backfill:task-orig"}
    ) is LayerValidity.REDO


def test_pending_with_matching_inflight_registration_returns_pending_without_requeue(
    monkeypatch,
):
    cache_data = _base_pending_cache(
        pending_task_id="task-orig", files_loc="2026/youtube/vid1"
    )
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})
    inflight_id = calibration_backfill_inflight_id(
        "task-orig", "2026/youtube/vid1"
    )
    registry.register_internal("llm", inflight_id)

    assert (
        artifact_layer_validity(
            cache_data,
            layer="calibration",
            inflight_task_ids=registry.all_task_ids(),
        )
        is LayerValidity.INFLIGHT
    )

    result, queued, _mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, cache_data, registry=registry
    )
    assert queued == []
    assert result["status"] == "success"
    assert result["data"]["cached"] is True
    assert result["data"]["calibration_status"] == CalibrationStatus.PENDING
    assert len(finalize_calls) == 1
    assert finalize_calls[0][1]["calibration_status"] == CalibrationStatus.PENDING


@pytest.mark.parametrize(
    ("pending_task_id", "cache_files_loc", "registered_task_id", "registered_files_loc"),
    [
        pytest.param(
            "task-new", "2026/youtube/vid1", "task-old", "2026/youtube/vid1",
            id="stale_task_id_same_generation",
        ),
        pytest.param(
            "task-1", "2026/youtube/vid1_gen2", "task-1", "2026/youtube/vid1_gen1",
            id="old_generation_same_task_id",
        ),
        pytest.param(
            None, "2026/youtube/vid1", "task-old", "2026/youtube/vid1",
            id="legacy_pending_without_task_id",
        ),
    ],
)
def test_pending_with_stale_task_id_or_old_generation_registration_is_redo(
    monkeypatch,
    pending_task_id,
    cache_files_loc,
    registered_task_id,
    registered_files_loc,
):
    cache_data = _base_pending_cache(
        pending_task_id=pending_task_id, files_loc=cache_files_loc
    )
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})
    stale_id = calibration_backfill_inflight_id(
        registered_task_id, registered_files_loc
    )
    registry.register_internal("llm", stale_id)

    assert (
        artifact_layer_validity(
            cache_data,
            layer="calibration",
            inflight_task_ids=registry.all_task_ids(),
        )
        is LayerValidity.REDO
    )

    _result, queued, mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, cache_data, registry=registry
    )
    assert finalize_calls == []
    assert len(queued) == 1
    assert queued[0]["processing_options"]["calibrate"] is True
    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any(ARTIFACT_VALIDITY_NOT_SATISFIED in msg for msg in warnings)


def test_summary_layer_validity_matrix():
    assert (
        artifact_layer_validity(
            {
                "llm_summary": "real summary",
                "llm_status": {"summary_status": SummaryStatus.GENERATED},
            },
            layer="summary",
        )
        is LayerValidity.SATISFIED
    )
    assert (
        artifact_layer_validity(
            {
                "llm_summary": "short fallback text",
                "llm_status": {"summary_status": SummaryStatus.SKIPPED_SHORT},
            },
            layer="summary",
        )
        is LayerValidity.SATISFIED
    )
    assert (
        artifact_layer_validity(
            {"llm_status": {"summary_status": SummaryStatus.DISABLED}},
            layer="summary",
        )
        is LayerValidity.DISABLED
    )
    assert (
        artifact_layer_validity(
            {
                "llm_summary": "   ",
                "llm_status": {"summary_status": SummaryStatus.GENERATED},
            },
            layer="summary",
        )
        is LayerValidity.REDO
    )
    assert (
        artifact_layer_validity(
            {"llm_status": {"summary_status": SummaryStatus.GENERATED}},
            layer="summary",
        )
        is LayerValidity.REDO
    )
    assert (
        artifact_layer_validity(
            {
                "llm_summary": "stale file on disk",
                "llm_status": {"summary_status": SummaryStatus.FAILED},
            },
            layer="summary",
        )
        is LayerValidity.REDO
    )
    assert (
        artifact_layer_validity(
            {"llm_summary": "legacy file without status"},
            layer="summary",
        )
        is LayerValidity.REDO
    )
    assert (
        artifact_layer_validity(
            {
                "llm_summary": "zh summary",
                "llm_status": {"summary_status": SummaryStatus.GENERATED},
            },
            layer="summary",
            language_mismatch=True,
        )
        is LayerValidity.REDO
    )
    with pytest.raises(ValueError, match="unknown layer"):
        artifact_layer_validity({}, layer="chapters")


def test_transcript_fingerprint_mismatch_marks_calibration_and_summary_redo(
    monkeypatch,
):
    """#504: replacing the consumed transcript (plain text or FunASR segments)
    invalidates calibration & summary via artifact_layer_validity and logs
    artifact-validity-not-satisfied; legacy caches without a stored fingerprint
    stay compatible."""
    from video_transcript_api.utils.llm_status import (
        TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
        transcript_source_fingerprint,
    )

    plain_fp_v1 = transcript_source_fingerprint("original plain transcript v1")
    plain_fp_v2 = transcript_source_fingerprint("replaced plain transcript v2")
    assert plain_fp_v1 and plain_fp_v2 and plain_fp_v1 != plain_fp_v2

    funasr_v1 = {
        "task_id": "t1",
        "segments": [{"speaker": "S1", "text": "hello v1", "start": 0.0, "end": 1.0}],
    }
    funasr_v1_list = list(funasr_v1["segments"])
    funasr_v2 = {
        "task_id": "t2",
        "segments": [{"speaker": "S1", "text": "hello v2", "start": 0.0, "end": 1.0}],
    }
    assert transcript_source_fingerprint(funasr_v1) == transcript_source_fingerprint(
        funasr_v1_list
    )
    assert transcript_source_fingerprint(funasr_v1) != transcript_source_fingerprint(
        funasr_v2
    )
    assert transcript_source_fingerprint(None) is None

    # 1. Stored fingerprint matches -> SATISFIED; mismatched -> REDO.
    matched_cache = {
        "llm_calibrated": "calibrated v1",
        "llm_summary": "summary v1",
        "llm_status": {
            "calibration_status": CalibrationStatus.FULL,
            "summary_status": SummaryStatus.GENERATED,
            TRANSCRIPT_SOURCE_FINGERPRINT_KEY: plain_fp_v1,
        },
    }
    assert (
        artifact_layer_validity(
            matched_cache,
            layer="calibration",
            current_transcript_fingerprint=plain_fp_v1,
        )
        is LayerValidity.SATISFIED
    )
    assert (
        artifact_layer_validity(
            matched_cache,
            layer="summary",
            current_transcript_fingerprint=plain_fp_v1,
        )
        is LayerValidity.SATISFIED
    )
    assert (
        artifact_layer_validity(
            matched_cache,
            layer="calibration",
            current_transcript_fingerprint=plain_fp_v2,
        )
        is LayerValidity.REDO
    )
    assert (
        artifact_layer_validity(
            matched_cache,
            layer="summary",
            current_transcript_fingerprint=plain_fp_v2,
        )
        is LayerValidity.REDO
    )

    # 2. Legacy cache without stored transcript_source_fingerprint remains compatible.
    legacy_cache = {
        "llm_calibrated": "legacy calibrated",
        "llm_summary": "legacy summary",
        "llm_status": {
            "calibration_status": CalibrationStatus.FULL,
            "summary_status": SummaryStatus.GENERATED,
        },
    }
    assert (
        artifact_layer_validity(
            legacy_cache,
            layer="calibration",
            current_transcript_fingerprint=plain_fp_v2,
        )
        is LayerValidity.SATISFIED
    )
    assert (
        artifact_layer_validity(
            legacy_cache,
            layer="summary",
            current_transcript_fingerprint=plain_fp_v2,
        )
        is LayerValidity.SATISFIED
    )

    # 3. End-to-end cache-hit path: replaced transcript triggers REDO + warning
    #    for both calibration and summary, and forwards the new fingerprint.
    replaced_cache = {
        "cache_id": 2,
        "platform": "youtube",
        "media_id": "vid-replaced-504",
        "files_loc": "2026/youtube/vid-replaced-504",
        "title": "Demo Video",
        "author": "Alice",
        "description": "Demo description",
        "transcript_type": "capswriter",
        "transcript_data": "replaced plain transcript v2",
        "use_speaker_recognition": False,
        "llm_calibrated": "old calibrated from v1",
        "llm_summary": "old summary from v1",
        "llm_status": {
            "calibration_status": CalibrationStatus.FULL,
            "summary_status": SummaryStatus.GENERATED,
            "chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE,
            TRANSCRIPT_SOURCE_FINGERPRINT_KEY: plain_fp_v1,
        },
    }
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})
    _result, queued, mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, replaced_cache, registry=registry
    )
    assert finalize_calls == []
    assert len(queued) == 1
    assert queued[0]["processing_options"]["calibrate"] is True
    assert queued[0]["processing_options"]["summarize"] is True
    assert queued[0][TRANSCRIPT_SOURCE_FINGERPRINT_KEY] == plain_fp_v2

    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any(
        ARTIFACT_VALIDITY_NOT_SATISFIED in msg and "layer=calibration" in msg
        for msg in warnings
    ), f"expected calibration warning, got: {warnings}"
    assert any(
        ARTIFACT_VALIDITY_NOT_SATISFIED in msg and "layer=summary" in msg
        for msg in warnings
    ), f"expected summary warning, got: {warnings}"
