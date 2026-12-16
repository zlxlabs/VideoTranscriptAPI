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


def test_per_layer_fingerprint_isolation_and_speaker_parity(monkeypatch, tmp_path):
    """Per-layer fingerprints stay isolated across single-layer updates, and
    cache-hit + llm_ops hash the exact same consumed transcript representation."""
    from unittest.mock import patch

    from video_transcript_api.api.services import llm_ops
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.utils.llm_status import (
        CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY,
        SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
        TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
        compute_transcript_source_fingerprint,
        resolve_task_transcript_fingerprint,
    )

    segments = {
        "segments": [
            {"speaker": "Speaker1", "text": "Hello world", "start": 0.0, "end": 2.0}
        ]
    }
    formatted_text = "formatted-text-speaker1: Hello world"

    # 1. Parity between cache-hit and llm_ops for both use_speaker_recognition=False and True.
    for speaker_flag in (False, True):
        expected_fp = compute_transcript_source_fingerprint(
            use_speaker_recognition=speaker_flag,
            transcription_data=segments,
            transcript=formatted_text,
        )
        task_fp = resolve_task_transcript_fingerprint(
            {
                "use_speaker_recognition": speaker_flag,
                "transcription_data": segments,
                "transcript": formatted_text,
            }
        )
        assert task_fp == expected_fp

        monkeypatch.setattr(
            transcription,
            "FunASRSpeakerClient",
            lambda: SimpleNamespace(
                format_transcript_with_speakers=lambda _data: formatted_text
            ),
        )
        funasr_cache = {
            "cache_id": 10 + int(speaker_flag),
            "platform": "youtube",
            "media_id": f"vid-funasr-{int(speaker_flag)}",
            "files_loc": f"2026/youtube/vid-funasr-{int(speaker_flag)}",
            "title": "Speaker Video",
            "author": "Alice",
            "description": "Demo",
            "transcript_type": "funasr",
            "transcript_data": segments,
            "use_speaker_recognition": speaker_flag,
            "llm_calibrated": "old calibrated",
            "llm_summary": "old summary",
            "llm_status": {
                "calibration_status": CalibrationStatus.FULL,
                "summary_status": SummaryStatus.GENERATED,
                CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY: "0" * 64,
                SUMMARY_TRANSCRIPT_FINGERPRINT_KEY: "0" * 64,
            },
        }
        registry = _InflightTaskRegistry({"transcription": 4, "llm": 4})
        _result, queued, _logger, _fin = _invoke_cache_hit(
            monkeypatch,
            funasr_cache,
            registry=registry,
            processing_options={
                "calibrate": True,
                "summarize": False,
                "chapters": False,
                "use_speaker_recognition": speaker_flag,
            },
        )
        assert queued[0][TRANSCRIPT_SOURCE_FINGERPRINT_KEY] == expected_fp

    # 2. Per-layer isolation: re-saving calibration with fp_v2 must NOT mark stale summary current.
    fp_v1 = compute_transcript_source_fingerprint(
        use_speaker_recognition=False, transcription_data=None, transcript="transcript v1"
    )
    fp_v2 = compute_transcript_source_fingerprint(
        use_speaker_recognition=False, transcription_data=None, transcript="transcript v2"
    )
    assert fp_v1 != fp_v2

    cm = CacheManager(str(tmp_path / "cache"))
    try:
        platform, media_id = "youtube", "vid-layer-iso"
        published = cm.save_cache(
            url=f"https://www.youtube.com/watch?v={media_id}",
            platform=platform,
            media_id=media_id,
            transcript_type="capswriter",
            transcript_data="transcript v1",
            use_speaker_recognition=False,
            title="Layer Iso Test",
            author="Host",
        )
        gen = published["files_loc"]
        with patch.object(llm_ops, "cache_manager", cm):
            llm_ops._save_llm_results(
                task_id="t-v1",
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": gen,
                    "校对文本": "cal v1",
                    "内容总结": "sum v1",
                    "skip_summary": False,
                    "summary_status": SummaryStatus.GENERATED,
                    "stats": {"calibration_status": CalibrationStatus.FULL},
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: fp_v1,
                },
                calibrate_only=False,
                processing_options={"calibrate": True, "summarize": True, "chapters": False},
            )
            llm_ops._save_llm_results(
                task_id="t-cal-v2",
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": gen,
                    "校对文本": "cal v2",
                    "内容总结": None,
                    "skip_summary": True,
                    "summary_status": None,
                    "stats": {"calibration_status": CalibrationStatus.FULL},
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: fp_v2,
                },
                calibrate_only=True,
                processing_options={"calibrate": True, "summarize": False, "chapters": False},
            )

        updated_cache = cm.get_cache(platform, media_id, exact_variant=True)
        updated_status = updated_cache["llm_status"]
        assert updated_status[CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY] == fp_v2
        assert updated_status[SUMMARY_TRANSCRIPT_FINGERPRINT_KEY] == fp_v1
        assert (
            artifact_layer_validity(
                updated_cache,
                layer="calibration",
                current_transcript_fingerprint=fp_v2,
            )
            is LayerValidity.SATISFIED
        )
        assert (
            artifact_layer_validity(
                updated_cache,
                layer="summary",
                current_transcript_fingerprint=fp_v2,
            )
            is LayerValidity.REDO
        )

        # Reverse direction: summary-only update with fp_v3 leaves calibration at fp_v2 -> REDO.
        fp_v3 = compute_transcript_source_fingerprint(
            use_speaker_recognition=False, transcription_data=None, transcript="transcript v3"
        )
        with patch.object(llm_ops, "cache_manager", cm):
            llm_ops._save_llm_results(
                task_id="t-sum-v3",
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": gen,
                    "校对文本": None,
                    "内容总结": "sum v3",
                    "skip_summary": False,
                    "summary_status": SummaryStatus.GENERATED,
                    "stats": {},
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: fp_v3,
                },
                calibrate_only=False,
                processing_options={"calibrate": False, "summarize": True, "chapters": False},
            )

        updated_cache_sum = cm.get_cache(platform, media_id, exact_variant=True)
        updated_status_sum = updated_cache_sum["llm_status"]
        assert updated_status_sum[CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY] == fp_v2
        assert updated_status_sum[SUMMARY_TRANSCRIPT_FINGERPRINT_KEY] == fp_v3
        assert (
            artifact_layer_validity(
                updated_cache_sum,
                layer="calibration",
                current_transcript_fingerprint=fp_v3,
            )
            is LayerValidity.REDO
        )
        assert (
            artifact_layer_validity(
                updated_cache_sum,
                layer="summary",
                current_transcript_fingerprint=fp_v3,
            )
            is LayerValidity.SATISFIED
        )
    finally:
        cm.close()


def test_cache_full_hit_carries_share_card_overview_into_snapshot(monkeypatch, tmp_path):
    """A full cache hit must put the on-disk share card (with overview)
    into the completion snapshot so its notification matches a fresh run."""
    import json as _json

    from video_transcript_api.utils.notifications.completion_share import (
        build_completion_share_receipt,
    )

    overview = "Cache-hit structured overview paragraph."
    (tmp_path / "llm_share_card.json").write_text(
        _json.dumps(
            {
                "version": 1,
                "headline": "Cached headline",
                "points": ["Cached point"],
                "overview": overview,
                "generated_at": "2026-10-15T12:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    cache_data = {
        "cache_id": 1,
        "platform": "youtube",
        "media_id": "vid1",
        "files_loc": "2026/youtube/vid1",
        "file_path": str(tmp_path),
        "title": "Demo Video",
        "author": "Alice",
        "description": "",
        "transcript_type": "capswriter",
        "transcript_data": "RAW transcript",
        "use_speaker_recognition": False,
        "llm_calibrated": "calibrated body",
        "llm_summary": "# Title\n\n**Subtitle opening.**\n\n## Overview\n\nHeading overview.",
        "llm_status": {
            "calibration_status": CalibrationStatus.FULL,
            "summary_status": SummaryStatus.GENERATED,
            "chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE,
        },
    }
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})

    result, queued, _mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, cache_data, registry=registry
    )

    assert result["status"] == "success"
    assert queued == []
    assert len(finalize_calls) == 1
    snapshot = finalize_calls[0][1]["terminal_snapshot"]
    assert snapshot["result"]["share_card"]["overview"] == overview
    receipt = build_completion_share_receipt(
        {
            "task_id": "task-next",
            "title": "Demo Video",
            "url": cache_data["platform"],
            "terminal_snapshot": snapshot,
        },
        "https://view.test/view/token",
    )
    assert receipt.endswith(overview)
    assert "Subtitle opening" not in receipt
