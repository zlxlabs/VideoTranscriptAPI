"""Publication and terminal-state contract for the standard LLM task."""

import json
import queue
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.llm.coordinator import LLMCoordinator
from video_transcript_api.llm.processors.notes_processor import (
    compute_notes_anchor_fingerprint,
    load_notes_source_segments,
)
from video_transcript_api.utils.llm_status import CalibrationStatus, ChaptersStatus, SummaryStatus
from video_transcript_api.utils.logging import load_config
from video_transcript_api.utils.task_status import TaskStatus


@pytest.fixture
def cache_manager(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


@pytest.mark.parametrize(
    ("legacy_setting", "calibrate", "expected_status", "historical_pending"),
    [
        (False, True, CalibrationStatus.FULL, False),
        (True, True, CalibrationStatus.FULL, False),
        (True, False, CalibrationStatus.DISABLED, False),
        (False, True, CalibrationStatus.FULL, True),
    ],
)
def test_llm_task_publishes_before_success_without_followup(
    tmp_path, monkeypatch, cache_manager, legacy_setting, calibrate, expected_status,
    historical_pending,
):
    monkeypatch.setitem(load_config(), "language", "en")
    platform, media_id = "youtube", "llm-publication"
    url = f"https://example.com/{media_id}"
    title = "LLM publication test"
    segments = [
        {"speaker": "Speaker1", "start": 0.0, "end": 5.0, "text": "Today we discuss recent AI progress."},
        {"speaker": "Speaker2", "start": 5.5, "end": 10.0, "text": "Training costs have changed over the last year."},
        {"speaker": "Speaker1", "start": 10.5, "end": 15.0, "text": "What do the changes mean for new projects?"},
        {"speaker": "Speaker2", "start": 15.5, "end": 20.0, "text": "Compute remains the main constraint."},
    ]
    data = {"segments": segments}
    cache_manager.save_cache(
        platform=platform, media_id=media_id, url=url, title=title,
        use_speaker_recognition=True, transcript_data=data, transcript_type="funasr",
    )
    snapshot = cache_manager.get_cache(
        platform, media_id, use_speaker_recognition=True, exact_variant=True,
    )
    source_dir = Path(snapshot["file_path"])
    if historical_pending:
        old_dialogs = [{**seg, "text": f"Old draft part {i}"} for i, seg in enumerate(segments)]
        old_fingerprint = compute_notes_anchor_fingerprint(old_dialogs)
        variant = {
            "platform": platform, "media_id": media_id, "use_speaker_recognition": True,
            "expected_files_loc": snapshot["files_loc"],
        }
        for layer, content in (
            ("calibrated", "Old formatted draft"),
            ("structured", {"dialogs": old_dialogs}),
            ("chapters", {
                "source": {"kind": "dialogs", "fingerprint": old_fingerprint},
                "chapters": [{"title": "Old chapter", "start_seg": 0}],
            }),
        ):
            assert cache_manager.save_llm_result(**variant, llm_type=layer, content=content)
        cache_manager.save_llm_status(
            **variant, calibration_status=CalibrationStatus.PENDING,
            chapters_status=ChaptersStatus.GENERATED,
        )
    task_id = cache_manager.create_task(url=url, platform=platform, media_id=media_id)["task_id"]
    cache_manager.update_task_status(task_id, TaskStatus.CALIBRATING)
    config = {"llm": {
        "api_key": "test-key",
        "base_url": "https://example.invalid",
        "calibrate_model": "test-model",
        "summary_model": "test-model",
        "min_summary_threshold": 10,
        "min_chapters_threshold": 10,
        "summary_budget": {"s_target_min": 100, "s_target_max": 200, "s_hard_cap_max": 400},
    }}
    if legacy_setting:
        config["llm"]["async_calibration_backfill"] = True
    coordinator = LLMCoordinator(
        config_dict=config, cache_dir=str(tmp_path / "llm-cache"),
        media_cache_manager=cache_manager, usage_recorder=Mock(),
    )
    calls = []

    def respond(**kwargs):
        task_type = kwargs["task_type"]
        calls.append(task_type)
        structured_output, text = None, ""
        if task_type == "key_info":
            structured_output = {}
        elif task_type == "speaker_inference":
            structured_output = {
                "speaker_mapping": {"Speaker1": "Alice", "Speaker2": "Bob"},
                "confidence": {"Speaker1": 0.95, "Speaker2": 0.95},
            }
        elif task_type == "calibrate_chunk":
            structured_output = {"corrections": [
                {"id": int(match[1]), "text": match[2]}
                for match in re.finditer(r"^\[(\d+)\](?:\[[^\]\n]*\])*:\s*(.+)$", kwargs["user_prompt"], re.M)
            ]}
        elif task_type == "speaker_contradiction_scan":
            structured_output = {"contradictions": []}
        elif task_type == "summary":
            text = (
                "The discussion covered how training costs and compute constraints affect new AI projects. "
                "The speakers compared recent changes in the cost of running experiments and discussed why "
                "access to compute still shapes which teams can take a project from prototype to production."
            )
        elif task_type == "share_card":
            structured_output = {"version": 1, "headline": "Training costs", "points": ["Compute constraints"]}
        elif task_type == "chapters":
            indices = re.findall(r"^\[(\d+)\]", kwargs["user_prompt"], re.M)
            assert len(indices) >= 2
            structured_output = {"chapters": [
                {"title": "Training costs", "gist": "Industry trends", "start_seg": int(indices[0])},
                {"title": "Compute", "gist": "Constraints for projects", "start_seg": int(indices[-1])},
            ]}
        else:
            raise AssertionError(f"Unexpected LLM task type: {task_type}")
        return SimpleNamespace(text=text, structured_output=structured_output, usage=None)

    files = (
        "llm_status.json", "llm_calibrated.txt", "llm_processed.json",
        "llm_summary.txt", "llm_chapters.json", "speaker_mapping.json",
    )

    def read_published_bytes():
        current = cache_manager.get_cache(platform, media_id, use_speaker_recognition=True, exact_variant=True)
        artifact_dir = Path(current["file_path"])
        assert current["lineage"] == snapshot["lineage"] and artifact_dir != source_dir
        assert not (source_dir / "llm_status.json").exists()
        return {name: (artifact_dir / name).read_bytes() for name in files}

    before_success = []
    update_task_status = cache_manager.update_task_status

    def record_success(task_id, status, **kwargs):
        if status == TaskStatus.SUCCESS:
            before_success.append(read_published_bytes())
        return update_task_status(task_id, status, **kwargs)

    llm_queue = queue.Queue(maxsize=16)
    router = Mock()
    router.notify_task_status.return_value = {"wechat": True}
    monkeypatch.setattr(cache_manager, "update_task_status", record_success)
    monkeypatch.setattr(coordinator.llm_client, "call", respond)
    process = Mock(wraps=coordinator.process)
    monkeypatch.setattr(coordinator, "process", process)
    monkeypatch.setattr(llm_ops, "llm_coordinator", coordinator)
    monkeypatch.setattr(llm_ops, "llm_task_queue", llm_queue)
    monkeypatch.setattr(llm_ops, "cache_manager", cache_manager)
    monkeypatch.setattr(llm_ops, "config", config)
    monkeypatch.setattr(llm_ops, "get_notification_router", lambda: router)
    llm_queue.put_nowait({
        "task_id": task_id, "platform": platform, "media_id": media_id,
        "url": url, "video_title": title, "expected_files_loc": snapshot["files_loc"],
        "transcript": "\n".join(segment["text"] for segment in segments),
        "transcription_data": data, "use_speaker_recognition": True,
        "processing_options": {"calibrate": calibrate, "summarize": True, "chapters": True},
    })

    llm_ops._handle_llm_task(llm_queue.get_nowait())

    assert ("calibrate_chunk" in calls) is calibrate
    assert calls.count("summary") == calls.count("chapters") == 1
    assert llm_queue.empty()
    assert llm_queue.unfinished_tasks == 0
    router.notify_task_status.assert_called_once()
    [published] = before_success
    row = cache_manager.get_task_by_id(task_id)
    assert row["status"] == TaskStatus.SUCCESS
    assert row["calibration_status"] == expected_status
    status = json.loads(published["llm_status.json"])
    assert status["calibration_status"] == expected_status
    assert status["summary_status"] == SummaryStatus.GENERATED
    assert status["chapters_status"] == ChaptersStatus.GENERATED
    assert "calibration_pending_task_id" not in status
    if historical_pending:
        assert process.call_args.kwargs["timeline_segments_kind"] == "segments"
        chapters = json.loads(published["llm_chapters.json"])
        source = chapters["source"]
        active = cache_manager.get_cache(platform, media_id, use_speaker_recognition=True, exact_variant=True)
        current_anchors, _ = load_notes_source_segments(Path(active["file_path"]), source["kind"])
        assert source["kind"] == "dialogs"
        assert source["fingerprint"] == compute_notes_anchor_fingerprint(current_anchors)
        assert source["fingerprint"] != old_fingerprint
    assert read_published_bytes() == published
