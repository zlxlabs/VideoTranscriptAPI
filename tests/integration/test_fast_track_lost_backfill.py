"""Lost fast-track backfill must not count as a satisfied calibration layer.

After async backfill is enabled, the main round persists a PENDING
placeholder (locally formatted text). If that backfill never lands -- enqueue
full, background failure, or the queue lost across a process restart -- a
later explicit calibrate request must run real calibration instead of
treating the placeholder as a cache hit.

A backfill that really finishes (FULL/PARTIAL, not pending) is a normal hit.
The original fast-track task stays SUCCESS and its notification stays unique.

Disk is the publish boundary. Console output is ASCII English only.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import video_transcript_api.api.services.llm_ops as hit_llm_ops
import video_transcript_api.api.services.transcription as transcription
from src.video_transcript_api.api.processing_options import normalize_processing_options
from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.api.services.fast_track import PrioritizedLLMQueue
from src.video_transcript_api.api.services.transcription_cache_hit import (
    calibration_input_fingerprints,
    published_calibration_matches_current_input,
)
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.llm.coordinator import LLMCoordinator
from src.video_transcript_api.utils.llm_status import CalibrationStatus
from src.video_transcript_api.utils.task_status import TaskStatus

PLATFORM = "youtube"
MEDIA_ID = "lost_backfill_vid"
URL = f"https://example.com/{MEDIA_ID}"
SEGMENTS = [
    {"text": "Hello everyone, today we talk about recent AI progress.", "start": 0.0, "end": 5.0, "speaker": "Speaker1"},
    {"text": "Sure, let me share some industry observations first.", "start": 5.5, "end": 10.0, "speaker": "Speaker2"},
    {"text": "Interesting. How about the training cost of large models?", "start": 10.5, "end": 15.0, "speaker": "Speaker1"},
    {"text": "Cost is still the main challenge, especially compute.", "start": 15.5, "end": 20.0, "speaker": "Speaker2"},
]
TRANSCRIPT = "\n".join(seg["text"] for seg in SEGMENTS)


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


class NotificationSpy:
    def __init__(self):
        self.calls = []

    def notify_task_status(self, **kwargs):
        self.calls.append(kwargs)
        return {"wechat": True}


class RecordingQueue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


def _make_coordinator(tmp_path, media_cache_manager):
    return LLMCoordinator(
        config_dict={
            "llm": {
                "api_key": "test-key",
                "base_url": "https://example.invalid",
                "calibrate_model": "test-model",
                "summary_model": "test-model",
                "min_chapters_threshold": 10,
                "min_summary_threshold": 10,
                "summary_budget": {
                    "s_target_min": 100, "s_target_max": 200, "s_hard_cap_max": 400,
                },
                "paragraphization": {
                    "target_chars": 60,
                    "hard_max_chars": 200,
                    "pause_threshold_seconds": 2.0,
                },
                "contradiction_scan_enabled": False,
            }
        },
        cache_dir=str(tmp_path / "llm_core_cache"),
        media_cache_manager=media_cache_manager,
    )


def _install_llm_double(coordinator, seen):
    def _fake_call(**kwargs):
        task_type = kwargs.get("task_type")
        seen.append(task_type)
        if task_type == "key_info":
            return SimpleNamespace(text="", structured_output={}, usage=None)
        if task_type == "speaker_inference":
            return SimpleNamespace(
                text="",
                structured_output={
                    "speaker_mapping": {"Speaker1": "Alice", "Speaker2": "Bob"},
                    "confidence": {"Speaker1": 0.95, "Speaker2": 0.95},
                },
                usage=None,
            )
        if task_type in ("calibrate_chunk", "calibrate_segment", "calibrate_segment_retry"):
            corrections = []
            for line in kwargs["user_prompt"].splitlines():
                match = re.match(r"^\[(\d+)\](?:\[[^\]]*\])*:\s*(.*)$", line.strip())
                if match:
                    corrections.append({"id": int(match.group(1)), "text": match.group(2)})
            return SimpleNamespace(
                text="", structured_output={"corrections": corrections}, usage=None,
            )
        if task_type == "summary":
            return SimpleNamespace(
                text=(
                    "Deterministic summary long enough for the fast-track lost-backfill "
                    "integration test, covering AI progress and training cost."
                ),
                structured_output=None,
                usage=None,
            )
        if task_type == "share_card":
            return SimpleNamespace(
                text="",
                structured_output={
                    "version": 1,
                    "headline": "Lost backfill",
                    "points": ["point one", "point two"],
                },
                usage=None,
            )
        if task_type == "chapters":
            indices = [
                int(match.group(1))
                for line in kwargs["user_prompt"].splitlines()
                if (match := re.match(r"^\[(\d+)\]", line.strip()))
            ]
            return SimpleNamespace(
                text="",
                structured_output={
                    "chapters": [
                        {"title": "Opening", "gist": "first part", "start_seg": indices[0]},
                        {"title": "Deep dive", "gist": "second part", "start_seg": indices[-1]},
                    ]
                },
                usage=None,
            )
        raise AssertionError(f"unexpected LLM call: task_type={task_type!r}")

    coordinator.llm_client.call = MagicMock(side_effect=_fake_call)


def _seed(cm):
    return cm.save_cache(
        platform=PLATFORM,
        url=URL,
        media_id=MEDIA_ID,
        use_speaker_recognition=True,
        transcript_data={"segments": SEGMENTS},
        transcript_type="funasr",
        title="Lost Backfill Demo",
        author="Alice",
    )["files_loc"]


def _task(task_id, files_loc):
    return {
        "task_id": task_id,
        "expected_files_loc": files_loc,
        "url": URL,
        "display_url": URL,
        "platform": PLATFORM,
        "media_id": MEDIA_ID,
        "video_title": "Lost Backfill Demo",
        "author": "Alice",
        "description": "",
        "transcript": TRANSCRIPT,
        "use_speaker_recognition": True,
        "transcription_data": {"segments": SEGMENTS},
        "is_generic": False,
        "notification_channel": None,
        "notification_webhooks": {},
        "processing_options": {"calibrate": True, "summarize": True, "chapters": True},
    }


def _create_task(cm, status):
    task_id = cm.create_task(url=URL, platform=PLATFORM, media_id=MEDIA_ID)["task_id"]
    cm.update_task_status(task_id, status)
    return task_id


def _drive(cm, coordinator, llm_queue, task, router, config_llm):
    patches = [
        patch.object(llm_ops, "cache_manager", cm),
        patch.object(llm_ops, "llm_coordinator", coordinator),
        patch.object(llm_ops, "llm_task_queue", llm_queue),
        patch.object(llm_ops, "get_notification_router", lambda: router),
        patch.object(llm_ops, "_generate_title_if_needed", lambda t, title, tr: title),
        patch.object(llm_ops, "config", {"llm": config_llm}),
    ]
    for item in patches:
        item.start()
    try:
        llm_ops._handle_llm_task(task)
    finally:
        for item in patches:
            item.stop()


def _read_status(cm):
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
    )
    return json.loads((Path(snapshot["file_path"]) / "llm_status.json").read_text(encoding="utf-8"))


def _run_fast_track(cm, tmp_path, *, queue, prefilled=False):
    files_loc = _seed(cm)
    task_id = _create_task(cm, TaskStatus.CALIBRATING)
    coordinator = _make_coordinator(tmp_path, cm)
    seen = []
    _install_llm_double(coordinator, seen)
    _ACTIVE_COORDINATOR["value"] = coordinator
    router = NotificationSpy()
    task = _task(task_id, files_loc)
    # The caller already holds the dequeued item. A full queue cannot accept
    # the put that would normally pair with task_done.
    if not prefilled:
        queue.put_nowait(task)
        task = queue.get_nowait()
    _drive(
        cm, coordinator, queue, task, router,
        {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
    )
    return {
        "task_id": task_id,
        "files_loc": files_loc,
        "coordinator": coordinator,
        "seen": seen,
        "router": router,
        "queue": queue,
    }


_ACTIVE_COORDINATOR = {"value": None}


def _request_calibration_again(cm, monkeypatch):
    """A later explicit calibrate request through the real cache-hit decision."""
    cache_data = cm.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
    )
    queue = RecordingQueue()
    notifier = NotificationSpy()
    new_task = _create_task(cm, TaskStatus.QUEUED)
    monkeypatch.setattr(llm_ops, "llm_coordinator", _ACTIVE_COORDINATOR["value"])
    monkeypatch.setattr(hit_llm_ops, "llm_coordinator", _ACTIVE_COORDINATOR["value"])
    monkeypatch.setattr(transcription, "cache_manager", cm)
    monkeypatch.setattr(transcription, "llm_task_queue", queue)
    monkeypatch.setattr(transcription, "FunASRSpeakerClient", _FakeFunasr)
    monkeypatch.setattr(
        transcription, "finalize_terminal_status_and_notify", MagicMock(return_value=True),
    )
    response = transcription._try_handle_cache_hit(
        task_id=new_task,
        url=URL,
        display_url=URL,
        parse_url=URL,
        cache_data=cache_data,
        processing_options={"calibrate": True, "summarize": False, "chapters": False},
        metadata_override=None,
        download_url=None,
        wechat_webhook=None,
        notification_channel=None,
        notification_webhooks={},
        tracker=_FakeTracker(),
        task_notifier=notifier,
        is_generic_downloader=False,
    )
    return response, queue, notifier, new_task


class _FakeFunasr:
    def format_transcript_with_speakers(self, transcription_result):
        return TRANSCRIPT


class _FakeTracker:
    def count(self, name):
        return None

    def observation(self):
        return {}

    def log_summary(self):
        return None


def _assert_real_calibration_queued(response, queue):
    assert response["status"] == "success"
    assert queue.items, "explicit calibrate request must enqueue real work"
    queued = queue.items[0]
    assert queued["processing_options"]["calibrate"] is True
    # The placeholder text must not be handed to the LLM as already-calibrated input.
    assert queued["transcript"] == TRANSCRIPT
    assert queued.get("transcription_data") is not None


class TestLostBackfillDoesNotSatisfyCalibration:
    def test_enqueue_full_then_explicit_request_runs_calibration(self, cm, tmp_path, monkeypatch):
        blocked = PrioritizedLLMQueue(maxsize=1)
        blocked.put_nowait({"task_id": "blocker"})
        first = _run_fast_track(cm, tmp_path, queue=blocked, prefilled=True)
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS
        assert len(first["router"].calls) == 1
        assert _read_status(cm)["calibration_status"] == CalibrationStatus.PENDING
        assert "calibrate_chunk" not in first["seen"]

        response, queue, notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        _assert_real_calibration_queued(response, queue)
        # The original fast-track notification is not repeated by the miss path.
        assert notifier.calls == []
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS

    def test_backfill_failure_then_explicit_request_runs_calibration(self, cm, tmp_path, monkeypatch):
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS
        assert len(first["router"].calls) == 1
        backfill = queue.get_nowait()
        assert backfill["calibration_backfill"] is True

        failing = MagicMock()
        failing.process.side_effect = RuntimeError("simulated backfill outage")
        _drive(
            cm, failing, queue, backfill, first["router"],
            {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
        )
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS
        assert len(first["router"].calls) == 1
        assert _read_status(cm)["calibration_status"] == CalibrationStatus.PENDING

        response, later, _notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        _assert_real_calibration_queued(response, later)

    def test_queue_lost_across_process_then_explicit_request_runs_calibration(
        self, cm, tmp_path, monkeypatch,
    ):
        """The in-memory queue dies with the process; only the PENDING disk state remains."""
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        assert queue.qsize() == 1
        # Process restart: the queued backfill object is gone. Disk still says pending.
        del queue
        assert _read_status(cm)["calibration_status"] == CalibrationStatus.PENDING
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
        )
        assert "llm_calibrated" in snapshot

        response, later, _notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        _assert_real_calibration_queued(response, later)
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS
        assert len(first["router"].calls) == 1

    def test_completed_backfill_is_a_normal_cache_hit(self, cm, tmp_path, monkeypatch):
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        backfill = queue.get_nowait()
        _drive(
            cm, first["coordinator"], queue, backfill, first["router"],
            {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
        )
        assert _read_status(cm)["calibration_status"] == CalibrationStatus.FULL
        assert "calibrate_chunk" in first["seen"]

        response, later, notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        for queued in later.items:
            assert queued["processing_options"]["calibrate"] is False, (
                "a finished FULL calibration must not be queued again"
            )
        assert response["data"]["cached"] is True
        assert notifier.calls == []
        assert cm.get_task_by_id(first["task_id"])["status"] == TaskStatus.SUCCESS
        assert len(first["router"].calls) == 1

    def test_changed_calibration_fingerprint_is_not_a_hit(self, cm, tmp_path, monkeypatch):
        """A published FULL draft for a different input does not satisfy this one."""
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        backfill = queue.get_nowait()
        _drive(
            cm, first["coordinator"], queue, backfill, first["router"],
            {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
        )
        status_path = Path(cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
        )["file_path"]) / "llm_status.json"
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        payload["artifact_provenance"]["layers"]["calibration"]["source_fingerprint"] = "d" * 64
        status_path.write_text(json.dumps(payload), encoding="utf-8")

        response, later, _notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        _assert_real_calibration_queued(response, later)

    def test_legacy_published_full_without_fingerprint_is_not_a_hit(
        self, cm, tmp_path, monkeypatch,
    ):
        """A published FULL draft without source provenance is not proof of
        calibration for this input: the request must recalibrate for real."""
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        backfill = queue.get_nowait()
        _drive(
            cm, first["coordinator"], queue, backfill, first["router"],
            {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
        )
        status_path = Path(cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
        )["file_path"]) / "llm_status.json"
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        assert payload["calibration_status"] == CalibrationStatus.FULL
        payload.pop("artifact_provenance", None)
        status_path.write_text(json.dumps(payload), encoding="utf-8")

        response, later, _notifier, _new_task = _request_calibration_again(cm, monkeypatch)
        _assert_real_calibration_queued(response, later)

    def test_finished_backfill_fingerprint_is_recomputable(self, cm, tmp_path):
        """The stored fingerprint is what the hit judgment recomputes.

        Publish and hit sides must hash one envelope with the same inputs;
        otherwise a finished backfill could never be recognized as a hit and
        every request would silently recalibrate.
        """
        queue = PrioritizedLLMQueue(maxsize=8)
        first = _run_fast_track(cm, tmp_path, queue=queue)
        backfill = queue.get_nowait()
        _drive(
            cm, first["coordinator"], queue, backfill, first["router"],
            {"async_calibration_backfill": True, "contradiction_scan_enabled": False},
        )
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
        )
        options = normalize_processing_options(
            {"calibrate": True, "summarize": False, "chapters": False}
        )
        stored = snapshot["llm_status"]["artifact_provenance"]["layers"]["calibration"][
            "source_fingerprint"
        ]
        with patch.object(llm_ops, "llm_coordinator", first["coordinator"]), patch.object(
            hit_llm_ops, "llm_coordinator", first["coordinator"]
        ):
            assert stored in calibration_input_fingerprints(snapshot, options)
            assert published_calibration_matches_current_input(snapshot, options) is True

    def test_pending_round_cannot_satisfy_the_hit_judgment(self, cm, tmp_path, monkeypatch):
        """A PENDING round's stored fingerprint never matches the hit judgment.

        The placeholder round is produced with calibration skipped, so the
        calibration-input fingerprint the hit judgment recomputes for this
        cache can never equal what the pending round recorded: pending stays
        unsatisfied even through the fingerprint path, not only by status name.
        """
        queue = PrioritizedLLMQueue(maxsize=8)
        _run_fast_track(cm, tmp_path, queue=queue)
        assert _read_status(cm)["calibration_status"] == CalibrationStatus.PENDING
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True,
        )
        options = normalize_processing_options(
            {"calibrate": True, "summarize": False, "chapters": False}
        )
        stored = snapshot["llm_status"]["artifact_provenance"]["layers"]["calibration"][
            "source_fingerprint"
        ]
        assert stored not in calibration_input_fingerprints(snapshot, options)
        assert published_calibration_matches_current_input(snapshot, options) is False
