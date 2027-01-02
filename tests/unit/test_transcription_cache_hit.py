"""Cached layer validity, including historical pending calibration.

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
    CHAPTERS_TIMELINE_FINGERPRINT_KEY,
    TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
    CalibrationStatus,
    ChaptersStatus,
    LayerValidity,
    SummaryStatus,
    artifact_layer_validity,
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
        llm_status["calibration_pending_task_id"] = pending_task_id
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
        _facade=transcription,
    )
    return result, work_queue.items, mock_logger, finalize_calls


@pytest.mark.parametrize("pending_task_id", [None, "task-orig"])
def test_historical_pending_is_redo_even_with_legacy_inflight_id(monkeypatch, pending_task_id):
    files_loc = "2026/youtube/vid1"
    cache_data = _base_pending_cache(pending_task_id=pending_task_id, files_loc=files_loc)
    cache_data["lineage"] = "2026/youtube/vid1-transcript-source"
    registry = _InflightTaskRegistry({"transcription": 8, "llm": 8})
    registry.register_internal("llm", f"calibration-backfill:{files_loc}:task-orig")

    assert artifact_layer_validity(cache_data, layer="calibration") is LayerValidity.REDO

    result, queued, mock_logger, finalize_calls = _invoke_cache_hit(
        monkeypatch, cache_data, registry=registry
    )
    assert result["status"] == "success"
    assert finalize_calls == []
    assert len(queued) == 1
    assert queued[0]["processing_options"]["calibrate"] is True
    assert queued[0]["processing_options"]["summarize"] is False
    assert queued[0]["transcript"] == "RAW uncalibrated transcript"
    assert queued[0]["expected_files_loc"] == cache_data["lineage"] != files_loc

    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any(
        ARTIFACT_VALIDITY_NOT_SATISFIED in msg and "layer=calibration" in msg
        for msg in warnings
    ), f"expected {ARTIFACT_VALIDITY_NOT_SATISFIED} warning, got: {warnings}"


@pytest.mark.parametrize(
    ("calibrate", "chapters", "recompute"),
    [(True, True, True), (True, False, True), (False, True, False)],
)
def test_pending_recalibration_requeues_published_chapters(
    monkeypatch, calibrate, chapters, recompute,
):
    cache_data = _base_pending_cache()
    cache_data["llm_status"]["chapters_status"] = ChaptersStatus.GENERATED
    cache_data["llm_chapters"] = {"chapters": [{"start_seg": 0, "title": "Old chapter"}]}
    cache_data["llm_processed"] = {"dialogs": [{"text": "Old draft dialog"}]}

    _, queued, _, finalized = _invoke_cache_hit(
        monkeypatch, cache_data,
        registry=_InflightTaskRegistry({"transcription": 8, "llm": 8}),
        processing_options={
            "calibrate": calibrate, "chapters": chapters,
            "summarize": False, "infer_speaker_names": False,
        },
    )

    if recompute:
        [task] = queued
        assert task["processing_options"]["chapters"] is True
        assert "timeline_segments" not in task
        assert finalized == []
    else:
        assert queued == []
        assert len(finalized) == 1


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
        artifact_layer_validity({}, layer="unknown")


@pytest.mark.parametrize("provenance", [{}, {"schema_version": "artifact-provenance-v1", "layers": {
    "summary": {"language": ""}, "chapters": {}, "notes": {},
}}])
def test_legacy_generation_language_must_match_service_language(monkeypatch, provenance):
    from video_transcript_api.utils.logging.logger import load_config

    cache = {
        "llm_status": {
            "summary_status": "generated", "chapters_status": "generated",
            "notes_status": "generated", "calibration_status": "full",
            "artifact_provenance": provenance,
        },
        "llm_summary": "Summary",
        "llm_chapters": {"chapters": [{"title": "Chapter"}]},
        "llm_notes": "Notes",
        "llm_calibrated": "Calibration",
    }
    layers = ("summary", "chapters", "notes")
    monkeypatch.setitem(load_config(), "language", "zh-CN")
    for layer in layers:
        assert artifact_layer_validity(cache, layer=layer) is LayerValidity.SATISFIED

    monkeypatch.setitem(load_config(), "language", "en")
    for layer in layers:
        assert artifact_layer_validity(cache, layer=layer) is LayerValidity.REDO
        assert artifact_layer_validity(
            cache, layer=layer, require_generation_language=False,
        ) is LayerValidity.SATISFIED
    assert artifact_layer_validity(cache, layer="calibration") is LayerValidity.SATISFIED


@pytest.mark.parametrize(("skip", "structured"), [
    (ChaptersStatus.SKIPPED_NO_TIMELINE, False),
    (ChaptersStatus.SKIPPED_NO_TIMELINE, True),
    (ChaptersStatus.SKIPPED_SHORT, False),
    (ChaptersStatus.SKIPPED_SHORT, True),
], ids=["raw-single", "structured-estimated", "raw-short", "same-round-structured-short"])
def test_published_chapter_skip_is_only_valid_for_its_transcript_and_timeline(
    tmp_path, monkeypatch, skip, structured,
):
    import json
    from pathlib import Path

    from video_transcript_api.api.services import llm_ops
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
    from video_transcript_api.utils.llm_status import transcript_source_fingerprint

    manager = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    variant = {"platform": "youtube", "media_id": "chapter-skip", "use_speaker_recognition": False}

    def publish(text, timeline):
        return manager.save_cache(
            **variant, url="https://www.youtube.com/watch?v=chapter-skip",
            transcript_type="capswriter", transcript_data=text, extra_json_data=timeline,
        )

    try:
        original = "Short transcript"
        short_timeline = {"segments": [
            {"text": "Short", "start": 0, "end": 1},
            {"text": "transcript", "start": 1, "end": 2},
        ]}
        initial_timeline = short_timeline if skip == ChaptersStatus.SKIPPED_SHORT else {
            "segments": short_timeline["segments"][:1],
        }
        generation = publish(original, initial_timeline)["files_loc"]
        result = {"expected_files_loc": generation, "chapters_status": skip}
        dialogs = [
            {"text": "Short", "start_time": 0, "end_time": 2},
            {"text": "transcript", "start_time": 2, "end_time": 3},
        ]
        exact_dialogs = dialogs
        if skip == ChaptersStatus.SKIPPED_NO_TIMELINE:
            dialogs = [{**seg, "time_estimated": True} for seg in exact_dialogs]
        if structured:
            result.update({
                "校对文本": original,
                "structured_data": {"dialogs": dialogs},
                TRANSCRIPT_SOURCE_FINGERPRINT_KEY: transcript_source_fingerprint(original),
            })
        llm_ops._save_llm_results(
            **variant, task_id="chapter-skip", calibrate_only=False,
            result_dict=result, plain_structured_active=structured,
            processing_options={"calibrate": structured, "summarize": False, "chapters": True},
        )
        snapshot = manager.get_cache_strict(**variant, exact_variant=True)
        status_file = Path(snapshot["file_path"]) / "llm_status.json"
        persisted = json.loads(status_file.read_bytes())
        assert persisted["chapters_status"] == skip
        assert persisted["chapters_transcript_fingerprint"] == transcript_source_fingerprint(original)
        assert "llm_chapters" not in snapshot
        stamp = persisted[CHAPTERS_TIMELINE_FINGERPRINT_KEY]
        expected_anchors = dialogs if structured else snapshot.get("segments")
        expected_stamp = "none" if skip == ChaptersStatus.SKIPPED_NO_TIMELINE else compute_notes_anchor_fingerprint(expected_anchors)
        assert stamp == expected_stamp
        if structured:
            assert snapshot["llm_calibrated"] == original
            assert snapshot["llm_processed"]["dialogs"] == dialogs
        assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.SATISFIED

        if structured:
            retimed_dialogs = [exact_dialogs[0], {**exact_dialogs[1], "end_time": 30}]
            assert manager.save_llm_result(
                **variant, expected_files_loc=generation, llm_type="structured",
                content={**snapshot["llm_processed"], "dialogs": retimed_dialogs},
            )
        else:
            changed_timeline = {"segments": [
                short_timeline["segments"][0], {"text": "transcript", "start": 1, "end": 30},
            ]}
            replacement = publish(original, changed_timeline)["files_loc"]
            assert replacement != generation
            with manager.stage_llm_publication(**variant, expected_files_loc=replacement) as staged:
                (staged / "llm_status.json").write_bytes(status_file.read_bytes())
        retimed = manager.get_cache_strict(**variant, exact_variant=True)
        assert retimed["transcript_data"] == original
        if structured:
            assert retimed["segments"] == snapshot["segments"]
            assert retimed["llm_processed"]["dialogs"] == retimed_dialogs
        else:
            assert retimed["segments"][-1]["end_time"] == 30
        assert retimed["llm_status"] == persisted
        assert artifact_layer_validity(retimed, layer="chapters") is LayerValidity.REDO

        replacement = publish("Replacement transcript", initial_timeline)["files_loc"]
        assert replacement != generation
        with manager.stage_llm_publication(**variant, expected_files_loc=replacement) as staged:
            (staged / "llm_status.json").write_bytes(status_file.read_bytes())
        replaced = manager.get_cache_strict(**variant, exact_variant=True)
        assert (
            replaced["llm_status"]["chapters_transcript_fingerprint"]
            == persisted["chapters_transcript_fingerprint"]
        )
        assert artifact_layer_validity(replaced, layer="chapters") is LayerValidity.REDO

        llm_ops._save_llm_results(
            **variant, task_id="chapter-skip-disabled", calibrate_only=False,
            result_dict={"expected_files_loc": replaced["files_loc"], "chapters_status": ChaptersStatus.DISABLED},
            processing_options={"calibrate": False, "summarize": False, "chapters": False},
        )
        disabled_snapshot = manager.get_cache_strict(**variant, exact_variant=True)
        assert disabled_snapshot["files_loc"] != replaced["files_loc"]
        disabled_file = Path(disabled_snapshot["file_path"]) / "llm_status.json"
        disabled = json.loads(disabled_file.read_bytes())
        assert disabled["chapters_status"] == ChaptersStatus.DISABLED
        assert "chapters_timeline_fingerprint" not in disabled
    finally:
        manager.close()


@pytest.mark.parametrize("source", ["segments", "transcription_data", "transcript_data", "llm_processed"])
def test_unstamped_no_timeline_skip_is_invalidated_by_usable_anchors(source):
    snapshot = {
        "llm_status": {"chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE},
        "segments": [{"text": "Earlier candidate without a usable timeline"}],
    }
    timed = [
        {"text": "First", "start_time": 0, "end_time": 1},
        {"text": "Second", "start_time": 1, "end_time": 2},
    ]
    for segments in (
        [{"text": "First"}, {"text": "Second"}],
        timed[:1],
        [{**seg, "time_estimated": True} for seg in timed],
        timed,
    ):
        if source == "segments":
            snapshot[source] = segments
        else:
            snapshot[source] = {"dialogs" if source == "llm_processed" else "segments": segments}
        if segments is timed:
            assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.REDO
        else:
            assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.SATISFIED


def test_no_timeline_skip_is_redone_even_with_matching_timeline_stamp():
    from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint

    segments = [{"text": "First", "start_time": 0}, {"text": "Second", "start_time": 1}]
    snapshot = {
        "segments": segments,
        "llm_status": {
            "chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE,
            CHAPTERS_TIMELINE_FINGERPRINT_KEY: compute_notes_anchor_fingerprint(segments),
        },
    }
    assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.REDO
    del snapshot["segments"]
    assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.SATISFIED


def test_no_timeline_skip_persists_none_despite_cached_timeline(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from video_transcript_api.api.services import llm_ops
    from video_transcript_api.cache.cache_manager import CacheManager

    manager = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    variant = {"platform": "youtube", "media_id": "skip-other-timeline", "use_speaker_recognition": False}
    try:
        saved = manager.save_cache(
            **variant, url="https://www.youtube.com/watch?v=skip-other-timeline",
            transcript_type="capswriter", transcript_data="First Second",
            extra_json_data={"segments": [
                {"text": "First", "start": 0, "end": 500},
                {"text": "Second", "start": 500, "end": 1000},
            ]},
        )
        llm_ops._save_llm_results(
            **variant, task_id="skip-other-timeline", calibrate_only=False,
            result_dict={
                "expected_files_loc": saved["files_loc"],
                "chapters_status": ChaptersStatus.SKIPPED_NO_TIMELINE,
            },
            processing_options={"calibrate": False, "summarize": False, "chapters": True},
        )
        snapshot = manager.get_cache_strict(**variant, exact_variant=True)
        status_file = Path(snapshot["file_path"]) / "llm_status.json"
        persisted = json.loads(status_file.read_bytes())
        assert persisted["chapters_status"] == ChaptersStatus.SKIPPED_NO_TIMELINE
        assert persisted[CHAPTERS_TIMELINE_FINGERPRINT_KEY] == "none"
    finally:
        manager.close()


@pytest.mark.parametrize("seed", ["handoff", "cache-fallback"])
def test_chapter_seed_does_not_reuse_dialogs_after_transcript_replacement(tmp_path, monkeypatch, seed):
    from video_transcript_api.api.services import llm_ops
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.utils.llm_status import transcript_source_fingerprint

    manager = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    variant = {"platform": "youtube", "media_id": "stale-dialogs", "use_speaker_recognition": False}
    url = "https://www.youtube.com/watch?v=stale-dialogs"
    original = "First transcript generation"
    replacement = "Second transcript generation without timings"
    dialogs = [{"text": "First", "start_time": 0}, {"text": "Second", "start_time": 1}]
    try:
        saved = manager.save_cache(**variant, url=url, transcript_type="capswriter", transcript_data=original)
        assert manager.save_llm_result(
            **variant, expected_files_loc=saved["files_loc"], llm_type="structured",
            content={"dialogs": dialogs, TRANSCRIPT_SOURCE_FINGERPRINT_KEY: transcript_source_fingerprint(original)},
        )
        replaced = manager.save_cache(**variant, url=url, transcript_type="capswriter", transcript_data=replacement)
        assert replaced["files_loc"] != saved["files_loc"]
        # Historical caches could carry stale dialogs; exercise rejection even
        # though save_cache no longer copies them.
        assert manager.save_llm_result(
            **variant, expected_files_loc=replaced["files_loc"], llm_type="structured",
            content={"dialogs": dialogs, TRANSCRIPT_SOURCE_FINGERPRINT_KEY: transcript_source_fingerprint(original)},
        )
        snapshot = manager.get_cache_strict(**variant, exact_variant=True)
        assert snapshot["transcript_data"] == replacement
        assert not snapshot.get("segments")
        assert snapshot["llm_processed"]["dialogs"] == dialogs

        if seed == "handoff":
            _, queued, _, _ = _invoke_cache_hit(
                monkeypatch, snapshot,
                registry=_InflightTaskRegistry({"transcription": 8, "llm": 8}),
                processing_options={
                    "calibrate": False, "summarize": False, "chapters": True, "infer_speaker_names": False,
                },
            )
            [task] = queued
        else:
            task = {}
        assert llm_ops._resolve_chapters_timeline_segments(llm_task=task, **variant) == (None, "none")
        if seed == "handoff":
            assert task["timeline_segments_kind"] == "none"
            assert "timeline_segments" not in task
    finally:
        manager.close()


def test_explicit_no_timeline_with_empty_segments_does_not_read_cache(monkeypatch):
    from video_transcript_api.api.services import llm_ops

    manager = MagicMock()
    manager.get_cache_strict.return_value = {"segments": [
        {"text": "First", "start_time": 0}, {"text": "Second", "start_time": 1},
    ]}
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    assert llm_ops._resolve_chapters_timeline_segments(
        llm_task={"timeline_segments": [], "timeline_segments_kind": "none"},
        platform="youtube", media_id="vid1", use_speaker_recognition=False,
    ) == (None, "none")
    manager.get_cache_strict.assert_not_called()


@pytest.mark.parametrize("stamped", [False, True])
def test_short_chapter_skip_rechecks_threshold_and_legacy_transcript(monkeypatch, stamped):
    from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
    from video_transcript_api.utils.llm_status import transcript_source_fingerprint
    from video_transcript_api.utils.logging.logger import load_config

    segments = [{"text": "First", "start_time": 0}, {"text": "Second", "start_time": 1}]
    snapshot = {
        "segments": segments,
        "transcript_data": "First Second",
        "llm_status": {"chapters_status": ChaptersStatus.SKIPPED_SHORT},
    }
    if stamped:
        snapshot["llm_status"][CHAPTERS_TIMELINE_FINGERPRINT_KEY] = compute_notes_anchor_fingerprint(segments)
    config = load_config()
    monkeypatch.setitem(config, "llm", {"min_chapters_threshold": 11})
    assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.REDO
    monkeypatch.setitem(config["llm"], "min_chapters_threshold", 12)
    assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.SATISFIED
    snapshot["llm_status"][TRANSCRIPT_SOURCE_FINGERPRINT_KEY] = transcript_source_fingerprint("Old transcript")
    assert artifact_layer_validity(snapshot, layer="chapters") is LayerValidity.REDO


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


@pytest.mark.parametrize("case", ["current", "stale", "legacy", "language-switch", "language-switch-estimated"])
def test_published_generation_has_consistent_consumers(case, monkeypatch, tmp_path):
    import json
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from video_transcript_api.api.routes import task_convergence, views
    from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
    from video_transcript_api.transcriber.segments import normalize_segments
    from video_transcript_api.utils.llm_status import (
        CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY, SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
        transcript_source_fingerprint,
    )
    from video_transcript_api.utils.logging.logger import load_config

    manager = CacheManager(str(tmp_path / "cache"))
    variant = {"platform": "youtube", "media_id": "validity-matrix", "use_speaker_recognition": False}
    url = "https://www.youtube.com/watch?v=validity-matrix"
    current = case != "stale"
    language_switch = case.startswith("language-switch")
    estimated = case == "language-switch-estimated"
    monkeypatch.setitem(load_config(), "language", "zh-CN")

    def publish(text):
        timeline = {"segments": [
            {"text": text, "start": 0, "end": 500},
            {"text": "Transcript continuation", "start": 500, "end": 1000},
        ]}
        saved = manager.save_cache(
            **variant, url=url, transcript_type="capswriter",
            transcript_data=text, extra_json_data=timeline,
        )
        return saved["files_loc"], normalize_segments(timeline)

    try:
        original = "Original version one"
        generation, segments = publish(original)
        artifacts = {
            "calibrated": "Calibrated version one",
            "summary": "Summary version one",
            "notes": "Detailed notes version one",
        }
        chapter_source = {"kind": "segments"}
        source_stamps = {}
        if case != "legacy":
            chapter_source["fingerprint"] = compute_notes_anchor_fingerprint(segments)
            assert chapter_source["fingerprint"]
            source_stamps = dict.fromkeys(
                (CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY, SUMMARY_TRANSCRIPT_FINGERPRINT_KEY),
                transcript_source_fingerprint(original),
            )
        dialogs = [
            {"text": "Structured version one", "start_time": 0, "time_estimated": estimated},
            {"text": "Structured continuation", "start_time": 1, "time_estimated": estimated},
        ]
        for layer, payload in {
            **artifacts,
            "chapters": {"chapters": [{"title": "Chapter one"}], "source": chapter_source},
            "structured": {"dialogs": dialogs},
        }.items():
            assert manager.save_llm_result(
                **variant, expected_files_loc=generation, llm_type=layer, content=payload,
            )
        headline = "Version one share card"
        with manager.stage_llm_publication(**variant, expected_files_loc=generation) as staged:
            manager.write_llm_status(staged, {
                **source_stamps, "calibration_status": "full", "summary_status": "generated",
                "notes_status": "generated", "chapters_status": "generated",
                "artifact_provenance": {
                    "schema_version": "artifact-provenance-v1",
                    "layers": {layer: {"language": "zh-CN"} for layer in ("summary", "chapters", "notes")},
                } if language_switch else None,
            })
            (staged / "llm_share_card.json").write_text(
                json.dumps({"version": 1, "headline": headline, "points": ["Cached point"],
                            "generated_at": "2026-12-28T00:00:00+00:00"}),
                encoding="utf-8",
            )
        old = staged
        task = manager.create_task(**variant, url=url)
        manager.update_task_status(task["task_id"], "success")
        if case in ("stale", "legacy"):
            original = "Original version two"
            new_generation, _ = publish(original)
            assert new_generation != generation
            with manager.stage_llm_publication(**variant, expected_files_loc=new_generation) as staged:
                for artifact in old.glob("llm_*"):
                    (staged / artifact.name).write_bytes(artifact.read_bytes())
        snapshot = manager.get_cache_strict(**variant, exact_variant=True)
        assert snapshot["transcript_data"] == original
        assert snapshot["llm_calibrated"] == artifacts["calibrated"]
        if language_switch:
            for layer in ("summary", "chapters", "notes"):
                assert artifact_layer_validity(snapshot, layer=layer) is LayerValidity.SATISFIED
            monkeypatch.setitem(load_config(), "language", "en")
            for layer in ("summary", "chapters", "notes"):
                assert artifact_layer_validity(snapshot, layer=layer) is LayerValidity.REDO
        result, queued, _, finalized = _invoke_cache_hit(
            monkeypatch, snapshot,
            registry=_InflightTaskRegistry({"transcription": 4, "llm": 4}),
            processing_options={"calibrate": True, "summarize": True, "chapters": True},
        )
        if current and not language_switch:
            assert result["data"]["cached"] is True and not queued and finalized
        else:
            options = queued[0]["processing_options"]
            assert options["calibrate"] is not current
            assert options["summarize"] is True and options["chapters"] is True
            assert queued[0]["transcript"] == (artifacts["calibrated"] if language_switch else original)
            if language_switch and not estimated:
                assert queued[0]["timeline_segments_kind"] == "cached_dialogs"
                assert queued[0]["timeline_segments"] == dialogs
            else:
                assert queued[0]["timeline_segments_kind"] == "segments"
                assert queued[0]["timeline_segments"] == snapshot["segments"]
                assert queued[0]["timeline_segments"][0]["text"] == original
        with manager._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            for layer in ("summary", "notes"):
                assert task_convergence._is_fresh_layer_generated(
                    layer, cursor, manager, snapshot,
                ) is (current and not language_switch)

        token = task["view_token"]
        view = ViewTokenResolver(manager).get_view_data_by_token(token)
        assert view["transcript"] == (artifacts["calibrated"] if current else original)
        views._prepare_success_view(view)
        assert bool(view["chapters_data"]) is current
        assert view["summary"] == (artifacts["summary"] if current else None)
        assert view["notes"] == (artifacts["notes"] if current else None)

        monkeypatch.setattr(views, "cache_manager", manager)
        app = FastAPI()
        app.include_router(views.router)
        with TestClient(app) as client:
            page = client.get(f"/view/{token}")
            assert page.status_code == 200
            assert (headline in page.text) is current
            assert ("Chapter one" in page.text) is current
            assert view["transcript"] in page.text
            for layer, text in artifacts.items():
                for path in (f"/view/{token}?raw={layer}", f"/view/{token}?page={layer}", f"/export/{token}/{layer}"):
                    response = client.get(path)
                    assert response.status_code == (200 if current else 404), path
                    assert (text in response.text) is current, path
    finally:
        manager.close()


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
