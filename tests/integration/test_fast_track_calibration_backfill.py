"""Card 2B integration tests: fast-track main path wired to silent
background calibration backfill (async_calibration_backfill).

Coverage (behavior acceptance 1-5):
  1. Multi-speaker fast track + silent backfill: main path skips chunk
     calibration, keeps speaker inference, persists summary/chapters,
     llm_status.json carries calibration_status == "pending", task lands
     SUCCESS with exactly one notification, and a queue_priority=10
     backfill task is auto-enqueued. After the backfill round the
     calibrated/processed artifacts and llm_status.json (== "full") are
     updated; totals across both phases: summary LLM calls == 1,
     chapters LLM calls == 1, notifications == 1.
  2. Plain-source (plain_structured) fast track: backfill recomputes
     chapters against the new paragraph anchors (chapters LLM calls == 2
     across both phases), calibration upgrades to "full".
  3. Backfill failure isolation: FAST_TRACK_BACKFILL_FAILED is logged
     (with task_id), terminal status stays SUCCESS, persisted summary /
     chapters survive, no failure notification is sent.
  4. Queue-full degradation: FAST_TRACK_BACKFILL_ENQUEUE_FULL is logged
     when enqueue hits queue.Full; the fast-track SUCCESS terminal state
     and notification are unaffected.
  5. Switch off (default) or explicit calibrate=False: behavior matches
     the trunk 100% -- no fast track, no backfill enqueue.

Real components under test: CacheManager, LLMCoordinator (+ real
processors), _prepare_llm_content, _save_llm_results, PrioritizedLLMQueue,
_handle_llm_task including the finally-task_done accounting. Mocked
boundaries: llm_client.call (deterministic double), notification router.
llm_status.json is read straight from disk (cross-publish-boundary check).

All console output is ASCII English.
"""

from unittest.mock import Mock as _UsageRecorderMock

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger as loguru_logger

from src.video_transcript_api.api.inflight_registry import _InflightTaskRegistry
from src.video_transcript_api.api.services import llm_ops, transcription
from src.video_transcript_api.api.services.fast_track import (
    PrioritizedLLMQueue,
    fast_track_enabled,
    handle_calibration_backfill,
    is_fast_track_eligible,
    mark_pending_calibration_status,
)
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.llm.coordinator import LLMCoordinator
from src.video_transcript_api.utils.llm_status import CalibrationStatus
from src.video_transcript_api.utils.task_status import TaskStatus

PLATFORM = "youtube"
MEDIA_ID = "fast_track_wiring_vid"
URL = f"https://example.com/{MEDIA_ID}"

MULTI_SPEAKER_SEGMENTS = [
    {"text": "Hello everyone, today we talk about recent AI progress.", "start": 0.0, "end": 5.0, "speaker": "Speaker1"},
    {"text": "Sure, let me share some industry observations first.", "start": 5.5, "end": 10.0, "speaker": "Speaker2"},
    {"text": "Interesting. How about the training cost of large models?", "start": 10.5, "end": 15.0, "speaker": "Speaker1"},
    {"text": "Cost is still the main challenge, especially compute.", "start": 15.5, "end": 20.0, "speaker": "Speaker2"},
]
MULTI_TRANSCRIPT = "\n".join(seg["text"] for seg in MULTI_SPEAKER_SEGMENTS)

PLAIN_SEGMENTS = [
    {"text": "Welcome back to the show. We start with tech news.", "start": 0.0, "end": 4.5},
    {"text": "AI development surprised many people this year.", "start": 4.8, "end": 9.2},
    {"text": "Next, open source community updates and releases.", "start": 12.5, "end": 17.0},
    {"text": "One project automates the whole transcript pipeline.", "start": 17.3, "end": 21.6},
    {"text": "Final question from a reader: which tool to pick?", "start": 25.0, "end": 29.4},
    {"text": "My advice: pick the one that saves you daily time.", "start": 29.7, "end": 34.0},
]
PLAIN_TRANSCRIPT = "\n".join(seg["text"] for seg in PLAIN_SEGMENTS)


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


class NotificationSpy:
    """Records every router.notify_task_status call (notification count)."""

    def __init__(self):
        self.calls = []

    def notify_task_status(self, **kwargs):
        self.calls.append(kwargs)
        return {"wechat": True}


class LogSink:
    """Collects formatted log lines so tests can grep FAST_TRACK_* markers."""

    def __init__(self):
        self.lines = []

    def write(self, message):
        self.lines.append(str(message))

    def flush(self):
        pass


def _make_coordinator(tmp_path, media_cache_manager):
    """Real coordinator with deterministic small thresholds; only the LLM
    client call site is replaced later (same recipe as t8 chain tests)."""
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
            }
        },
        cache_dir=str(tmp_path / "llm_core_cache"),
        media_cache_manager=media_cache_manager,
        usage_recorder=_UsageRecorderMock(),
    )


def _install_llm_double(coordinator, seen_task_types, *, fail_calibrate=False):
    """Deterministic LLM double dispatched on task_type.

    - key_info / speaker_inference: structured defaults (speaker mapping
      returns real-looking names with high confidence).
    - calibrate_chunk / calibrate_segment(_retry): identity echo of the
      "[id][time]: text" lines (same recipe as the t8 chain tests), so a
      real backfill calibration round grades FULL.
    - summary / chapters: fixed deterministic outputs.

    fail_calibrate=True makes calibration task types raise, simulating a
    backfill-stage LLM outage for the failure-isolation test.
    """

    def _fake_call(**kwargs):
        task_type = kwargs.get("task_type")
        seen_task_types.append(task_type)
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
            if fail_calibrate:
                raise RuntimeError("simulated calibration outage")
            if task_type in ("calibrate_segment", "calibrate_segment_retry"):
                prompt = kwargs.get("user_prompt", "")
                if "<transcript>\n" in prompt:
                    body = prompt.split("<transcript>\n", 1)[1].rsplit("\n</transcript>", 1)[0]
                    sentences = [s for s in re.split(r"(?<=[.!?。！？])\s*", body) if s]
                    paras = [" ".join(sentences[i : i + 2]) for i in range(0, len(sentences), 2)]
                    return SimpleNamespace(
                        text="\n\n".join(paras) or body,
                        structured_output=None,
                        usage=None,
                    )
                return SimpleNamespace(
                    text=prompt,
                    structured_output=None,
                    usage=None,
                )
            corrections = []
            for line in kwargs["user_prompt"].splitlines():
                # Chunk prompt lines look like "[id][time][speaker]: text"
                # (has_speaker) or "[id][time]: text" / "[id]: text"; the
                # echo strips every bracket tag and returns the bare text.
                m = re.match(r"^\[(\d+)\](?:\[[^\]]*\])*:\s*(.*)$", line.strip())
                if m:
                    corrections.append({"id": int(m.group(1)), "text": m.group(2)})
            return SimpleNamespace(
                text="", structured_output={"corrections": corrections}, usage=None,
            )
        if task_type == "summary":
            return SimpleNamespace(
                text=(
                    "这是一段用于快轨集成测试的确定性总结文本，内容覆盖人工智能行业的最新进展、"
                    "大模型训练成本的行业观察，以及开源社区在本周发布的一系列值得关注的新版本。"
                ),
                structured_output=None,
                usage=None,
            )
        if task_type == "share_card":
            return SimpleNamespace(
                text="",
                structured_output={
                    "version": 1,
                    "headline": "Fast track",
                    "points": ["point one", "point two"],
                },
                usage=None,
            )
        if task_type == "chapters":
            indices = [
                int(m.group(1))
                for line in kwargs["user_prompt"].splitlines()
                if (m := re.match(r"^\[(\d+)\]", line.strip()))
            ]
            assert len(indices) >= 2, (
                f"chapters prompt lacks indices: {kwargs['user_prompt']!r}"
            )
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


def _seed_multi_speaker_cache(cm):
    cm.save_cache(
        platform=PLATFORM,
        url=URL,
        media_id=MEDIA_ID,
        use_speaker_recognition=True,
        transcript_data={"segments": MULTI_SPEAKER_SEGMENTS},
        transcript_type="funasr",
        title="Fast Track Demo",
        author="Alice",
    )


def _seed_plain_cache(cm):
    cm.save_cache(
        platform=PLATFORM,
        url=URL,
        media_id=MEDIA_ID,
        use_speaker_recognition=False,
        transcript_data=PLAIN_TRANSCRIPT,
        transcript_type="capswriter",
        title="Fast Track Plain Demo",
        author="Alice",
        extra_json_data=PLAIN_SEGMENTS,
    )


def _make_multi_speaker_task(task_id, files_loc):
    return {
        "task_id": task_id,
        "expected_files_loc": files_loc,
        "url": URL,
        "display_url": URL,
        "platform": PLATFORM,
        "media_id": MEDIA_ID,
        "video_title": "Fast Track Demo",
        "author": "Alice",
        "description": "",
        "transcript": MULTI_TRANSCRIPT,
        "use_speaker_recognition": True,
        "transcription_data": {"segments": MULTI_SPEAKER_SEGMENTS},
        "is_generic": False,
        "wechat_webhook": None,
        "notification_channel": None,
        "notification_webhooks": {},
        "processing_options": {"calibrate": True, "summarize": True, "chapters": True},
    }


def _make_plain_task(task_id, files_loc):
    return {
        "task_id": task_id,
        "expected_files_loc": files_loc,
        "url": URL,
        "display_url": URL,
        "platform": PLATFORM,
        "media_id": MEDIA_ID,
        "video_title": "Fast Track Plain Demo",
        "author": "Alice",
        "description": "",
        "transcript": PLAIN_TRANSCRIPT,
        "use_speaker_recognition": False,
        "transcription_data": None,
        "is_generic": False,
        "wechat_webhook": None,
        "notification_channel": None,
        "notification_webhooks": {},
        "processing_options": {"calibrate": True, "summarize": True, "chapters": True},
    }


def _drive_task(cm, task, *, router, config_llm, inflight_registry=None):
    """Drive the REAL _handle_llm_task on a task the caller already dequeued
    (producer put / consumer get / finally task_done stay externally paired,
    matching the real pump semantics)."""
    patches = [
        patch.object(llm_ops, "cache_manager", cm),
        patch.object(llm_ops, "llm_coordinator", _CURRENT_COORDINATOR["value"]),
        patch.object(llm_ops, "llm_task_queue", llm_queue_ref["value"]),
        patch.object(llm_ops, "_render_completion_body", MagicMock()),
        patch.object(llm_ops, "get_notification_router", lambda: router),
        patch.object(llm_ops, "_generate_title_if_needed", lambda t, title, tr: title),
        patch.object(llm_ops, "config", {"llm": config_llm}),
    ]
    if inflight_registry is not None:
        patches.append(
            patch.object(
                llm_ops,
                "get_inflight_registry",
                lambda: inflight_registry,
                create=True,
            )
        )
    for p in patches:
        p.start()
    try:
        llm_ops._handle_llm_task(task)
    finally:
        for p in patches:
            p.stop()


llm_queue_ref = {"value": None}


def _run_phase(
    cm,
    llm_queue,
    task,
    *,
    router,
    config_llm,
    already_queued=False,
    inflight_registry=None,
):
    """Producer put + consumer get + drive, unless already_queued=True (the
    task was enqueued by the main path itself, or the queue is full)."""
    llm_queue_ref["value"] = llm_queue
    if not already_queued:
        llm_queue.put_nowait(task)
        task = llm_queue.get_nowait()
    _drive_task(
        cm,
        task,
        router=router,
        config_llm=config_llm,
        inflight_registry=inflight_registry,
    )


_CURRENT_COORDINATOR = {"value": None}


def _read_llm_status(cm, use_speaker_recognition=True):
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID,
        use_speaker_recognition=use_speaker_recognition, exact_variant=True,
    )
    status_file = Path(snapshot["file_path"]) / "llm_status.json"
    assert status_file.exists(), "llm_status.json must exist on disk"
    return json.loads(status_file.read_text(encoding="utf-8"))


def _cache_dir(cm, use_speaker_recognition=True):
    snapshot = cm.get_cache(
        PLATFORM, MEDIA_ID,
        use_speaker_recognition=use_speaker_recognition, exact_variant=True,
    )
    return Path(snapshot["file_path"])


def _create_running_task(cm):
    task_id = cm.create_task(url=URL, platform=PLATFORM, media_id=MEDIA_ID)["task_id"]
    cm.update_task_status(task_id, TaskStatus.CALIBRATING)
    return task_id


def _count(seen, task_type):
    return sum(1 for t in seen if t == task_type)


class TestWiringContract:
    """Interface contract (card 2B): the backfill executor helper lives in
    fast_track.py with explicit dependency injection, and _handle_llm_task
    is actually wired to the fast-track symbols."""

    def test_backfill_helper_contract_and_wiring(self):
        import inspect

        sig = inspect.signature(handle_calibration_backfill)
        for dep in (
            "expected_files_loc",
            "llm_coordinator",
            "cache_manager",
            "save_llm_results",
            "prepare_llm_content",
            "build_result_dict",
            "resolve_timeline_segments",
            "publish_inflight_result",
            "publication_guard",
        ):
            assert dep in sig.parameters, f"missing injected dependency: {dep}"

        source = inspect.getsource(llm_ops._handle_llm_task)
        assert "handle_calibration_backfill" in source
        assert "is_fast_track_eligible" in source
        assert "mark_pending_calibration_status" in source
        assert "enqueue_calibration_backfill" in source
        # Silent semantics locked at the wiring site: the fast-track round
        # skips calibration and contradiction scan at the coordinator call.
        assert "not calibrate_requested or fast_track" in source
        assert "False if fast_track else contradiction_scan_requested" in source


class TestMultiSpeakerFastTrackAndBackfill:
    """Acceptance 1: two-phase multi-speaker fast track with silent backfill."""

    def test_two_phase_fast_track_and_silent_backfill(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=True, exact_variant=True,
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        _run_phase(cm, llm_queue, main_task, router=router,
                  config_llm={"async_calibration_backfill": True})

        # ---- Phase 1: fast-track main path ----
        # Speaker inference ran, chunk calibration did NOT.
        assert "speaker_inference" in seen
        assert "calibrate_chunk" not in seen
        # Exactly one summary and one chapters LLM call in phase 1.
        assert _count(seen, "summary") == 1
        assert _count(seen, "chapters") == 1

        row = cm.get_task_by_id(task_id)
        assert row["status"] == "success"
        assert len(router.calls) == 1

        status = _read_llm_status(cm)
        assert status["calibration_status"] == "pending"
        assert status["summary_status"] == "generated"
        assert status["chapters_status"] == "generated"
        cache_dir = _cache_dir(cm)
        assert (cache_dir / "llm_summary.txt").exists()
        assert (cache_dir / "llm_chapters.json").exists()
        processed = json.loads((cache_dir / "llm_processed.json").read_text(encoding="utf-8"))
        dialogs = processed["dialogs"]
        assert dialogs and all(d.get("speaker") for d in dialogs)

        # Exactly one auto-enqueued backfill task with low priority.
        assert llm_queue.qsize() == 1
        backfill_task = llm_queue.get_nowait()
        assert backfill_task["task_id"] == task_id
        assert backfill_task["calibration_backfill"] is True
        assert backfill_task["queue_priority"] == 10
        assert backfill_task["calibrate_only"] is True
        assert backfill_task["recompute_chapters_on_backfill"] is True
        assert backfill_task["processing_options"]["summarize"] is False

        # ---- Phase 2: silent background backfill (real consumer path) ----
        _run_phase(cm, llm_queue, backfill_task, router=router,
                  config_llm={"async_calibration_backfill": True}, already_queued=True)

        # Real chunk-level calibration ran in the backfill phase.
        assert "calibrate_chunk" in seen
        # Chapters recomputed for multi-speaker because Phase 1 generated chapters (#431).
        assert _count(seen, "chapters") == 2
        assert _count(seen, "summary") == 1

        # Artifacts updated on disk; honest status upgraded atomically.
        # Echo calibration is identity, so calibrated text bytes may match;
        # the update evidence is the real chunk stats written by this round.
        calibrated_after = (cache_dir / "llm_calibrated.txt").read_text(encoding="utf-8")
        assert calibrated_after.strip()
        processed_after = json.loads((cache_dir / "llm_processed.json").read_text(encoding="utf-8"))
        backfill_stats = processed_after.get("calibration_stats") or {}
        assert backfill_stats.get("total_chunks", 0) > 0
        assert (backfill_stats.get("dialog_counts") or {}).get("applied", 0) > 0
        status_after = _read_llm_status(cm)
        assert status_after["calibration_status"] == "full"
        # summary_status preserved (never touched by the backfill round).
        assert status_after["summary_status"] == "generated"
        assert status_after["chapters_status"] == "generated"

        # Terminal state untouched by the backfill round; zero extra notifications.
        assert cm.get_task_by_id(task_id)["status"] == "success"
        assert len(router.calls) == 1
        # Queue bookkeeping fully closed out (every put paired with a task_done).
        assert llm_queue.unfinished_tasks == 0


class TestPlainStructuredFastTrackBackfill:
    """Acceptance 2: plain source recomputes chapters on backfill."""

    def test_plain_backfill_recomputes_chapters(self, cm, tmp_path):
        _seed_plain_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=False, exact_variant=True,
        )
        main_task = _make_plain_task(task_id, snapshot["files_loc"])
        _run_phase(cm, llm_queue, main_task, router=router,
                  config_llm={
                      "async_calibration_backfill": True,
                      "structured_calibration_for_plain": True,
                  })

        # Phase 1: plain-structured route without real chunk calibration.
        assert "calibrate_chunk" not in seen
        assert _count(seen, "chapters") == 1
        status = _read_llm_status(cm, use_speaker_recognition=False)
        assert status["calibration_status"] == "pending"
        assert cm.get_task_by_id(task_id)["status"] == "success"

        backfill_task = llm_queue.get_nowait()
        assert backfill_task["recompute_chapters_on_backfill"] is True
        assert backfill_task["processing_options"]["chapters"] is True

        # Phase 2: real prose calibration + chapters recomputed on the new
        # paragraph anchors (both produced by this backfill round).
        _run_phase(cm, llm_queue, backfill_task, router=router,
                  config_llm={
                      "async_calibration_backfill": True,
                      "structured_calibration_for_plain": True,
                  }, already_queued=True)

        assert "calibrate_segment" in seen
        assert "calibrate_chunk" not in seen
        assert _count(seen, "summary") == 1
        assert _count(seen, "chapters") == 2
        cache_dir = _cache_dir(cm, use_speaker_recognition=False)
        chapters = json.loads((cache_dir / "llm_chapters.json").read_text(encoding="utf-8"))
        assert chapters["source"]["kind"] == "dialogs"
        status_after = _read_llm_status(cm, use_speaker_recognition=False)
        assert status_after["calibration_status"] == "full"
        assert status_after["summary_status"] == "generated"
        assert cm.get_task_by_id(task_id)["status"] == "success"
        assert len(router.calls) == 1
        assert llm_queue.unfinished_tasks == 0


class TestBackfillFailureIsolation:
    """Acceptance 3: backfill exceptions are logged and isolated."""

    def test_backfill_failure_is_isolated(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=True, exact_variant=True,
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        _run_phase(cm, llm_queue, main_task, router=router,
                  config_llm={"async_calibration_backfill": True})
        assert cm.get_task_by_id(task_id)["status"] == "success"
        backfill_task = llm_queue.get_nowait()

        # Simulate a backfill-stage crash: coordinator.process itself raises
        # (a real outage shape the per-chunk fallback cannot absorb). A loguru
        # sink captures the FAST_TRACK_BACKFILL_FAILED line for the visibility
        # assertion.
        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            failing = MagicMock()
            failing.process.side_effect = RuntimeError("simulated backfill outage")
            _CURRENT_COORDINATOR["value"] = failing
            _run_phase(cm, llm_queue, backfill_task, router=router,
                       config_llm={"async_calibration_backfill": True},
                       already_queued=True)
        finally:
            loguru_logger.remove(sink_id)

        failure_lines = [
            line for line in sink.lines if "FAST_TRACK_BACKFILL_FAILED" in line
        ]
        assert failure_lines, "FAST_TRACK_BACKFILL_FAILED must be logged"
        assert task_id in failure_lines[0]

        # Terminal state stays SUCCESS; no failure notification; the
        # phase-1 artifacts (summary/chapters) survive untouched.
        assert cm.get_task_by_id(task_id)["status"] == "success"
        assert len(router.calls) == 1
        cache_dir = _cache_dir(cm)
        assert (cache_dir / "llm_summary.txt").exists()
        assert (cache_dir / "llm_chapters.json").exists()
        status = _read_llm_status(cm)
        assert status["calibration_status"] == "pending"
        assert status["summary_status"] == "generated"
        assert status["chapters_status"] == "generated"
        assert llm_queue.unfinished_tasks == 0


class TestEnqueueFullDegradation:
    """Acceptance 4: queue.Full degrades to a log line, SUCCESS unaffected."""

    def test_enqueue_full_degrades_to_warning(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=1)
        llm_queue.put_nowait({"task_id": "queue-blocker"})

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=True, exact_variant=True,
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])

        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            _run_phase(cm, llm_queue, main_task, router=router,
                      config_llm={"async_calibration_backfill": True},
                      already_queued=True)
        finally:
            loguru_logger.remove(sink_id)

        full_lines = [
            line for line in sink.lines if "FAST_TRACK_BACKFILL_ENQUEUE_FULL" in line
        ]
        assert full_lines, "FAST_TRACK_BACKFILL_ENQUEUE_FULL must be logged"
        assert task_id in full_lines[0]

        # SUCCESS terminal state and the completion notification are intact.
        assert cm.get_task_by_id(task_id)["status"] == "success"
        assert len(router.calls) == 1
        status = _read_llm_status(cm)
        assert status["calibration_status"] == "pending"
        # The blocked backfill task never entered the queue; only the blocker.
        assert llm_queue.qsize() == 1
        assert llm_queue.get_nowait()["task_id"] == "queue-blocker"


class TestSwitchOffMatchesTrunk:
    """Acceptance 5: switch off / explicit calibrate=False never fast-tracks."""

    def test_switch_off_uses_trunk_behavior(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=True, exact_variant=True,
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        _run_phase(cm, llm_queue, main_task, router=router, config_llm={})
        # Trunk behavior: real chunk calibration, no pending status, no
        # backfill enqueue, exactly one completion notification.
        assert "calibrate_chunk" in seen
        assert cm.get_task_by_id(task_id)["status"] == "success"
        status = _read_llm_status(cm)
        assert status["calibration_status"] == "full"
        assert status["summary_status"] == "generated"
        assert llm_queue.qsize() == 0
        assert llm_queue.unfinished_tasks == 0
        assert len(router.calls) == 1

    def test_explicit_calibrate_false_never_fast_tracks(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID,
            use_speaker_recognition=True, exact_variant=True,
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        main_task["processing_options"] = {
            "calibrate": False, "summarize": True, "chapters": True,
        }
        _run_phase(cm, llm_queue, main_task, router=router,
                  config_llm={"async_calibration_backfill": True})

        # Trunk calibrate=False semantics: DISABLED on disk, no fast track,
        # no backfill task.
        assert cm.get_task_by_id(task_id)["status"] == "success"
        status = _read_llm_status(cm)
        assert status["calibration_status"] == "disabled"
        assert llm_queue.qsize() == 0
        assert llm_queue.unfinished_tasks == 0
        assert len(router.calls) == 1


def _submit_cached_request(cm, llm_queue, *, router, inflight_registry):
    """Drive transcription.process_transcription against the seeded cache."""
    next_task_id = cm.create_task(
        url=URL,
        platform=PLATFORM,
        media_id=MEDIA_ID,
        use_speaker_recognition=True,
    )["task_id"]
    preparsed = SimpleNamespace(
        platform=PLATFORM,
        video_id=MEDIA_ID,
        normalized_url=URL,
        is_short_url=False,
    )
    patches = [
        patch.object(transcription, "cache_manager", cm),
        patch.object(transcription, "llm_task_queue", llm_queue),
        patch.object(transcription, "get_notification_router", lambda: router),
        patch.object(
            transcription, "get_inflight_registry", lambda: inflight_registry
        ),
        patch.object(
            transcription,
            "create_downloader",
            MagicMock(side_effect=AssertionError("cache hit must not download")),
        ),
    ]
    for p in patches:
        p.start()
    try:
        result = transcription.process_transcription(
            task_id=next_task_id,
            url=URL,
            use_speaker_recognition=True,
            processing_options={
                "calibrate": True,
                "summarize": True,
                "chapters": True,
            },
            preparsed_url=preparsed,
        )
    finally:
        for p in patches:
            p.stop()
    return next_task_id, result


class TestPendingIsNotDone:
    """Issue #417: PENDING calibration is never treated as completed cache.

    Only an active inflight registration belonging to the SAME pending round
    (task_id + generation) counts as in-flight. Enqueue failure, worker crash,
    cross-process restart, or a stale-generation registration must trigger a
    real calibration round on the next request.
    """

    def test_enqueue_full_pending_recalibrates_on_next_request(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})

        full_queue = PrioritizedLLMQueue(maxsize=1)
        full_queue.put_nowait({"task_id": "queue-blocker"})
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        _run_phase(
            cm,
            full_queue,
            _make_multi_speaker_task(task_id, snapshot["files_loc"]),
            router=router,
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert _read_llm_status(cm)["calibration_status"] == "pending"
        assert registry.size("llm") == 0

        next_queue = PrioritizedLLMQueue(maxsize=16)
        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            _next_id, _result = _submit_cached_request(
                cm, next_queue, router=NotificationSpy(), inflight_registry=registry
            )
        finally:
            loguru_logger.remove(sink_id)

        assert next_queue.qsize() == 1, "enqueue-failed PENDING must re-queue calibration"
        assert any("artifact-validity-not-satisfied" in line for line in sink.lines)
        queued = next_queue.get_nowait()
        assert queued["processing_options"]["calibrate"] is True
        assert queued["processing_options"]["summarize"] is False

        _run_phase(
            cm,
            next_queue,
            queued,
            router=NotificationSpy(),
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert "calibrate_chunk" in seen
        status_after = _read_llm_status(cm)
        assert status_after["calibration_status"] == "full"
        assert "calibration_pending_task_id" not in status_after
        assert len(router.calls) == 1

    def test_backfill_failure_releases_inflight_and_next_request_recalibrates(
        self, cm, tmp_path
    ):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        _run_phase(
            cm,
            llm_queue,
            _make_multi_speaker_task(task_id, snapshot["files_loc"]),
            router=router,
            config_llm={"async_calibration_backfill": True},
            inflight_registry=registry,
        )
        backfill_task = llm_queue.get_nowait()

        failing = MagicMock()
        failing.process.side_effect = RuntimeError("simulated backfill outage")
        _CURRENT_COORDINATOR["value"] = failing
        _run_phase(
            cm,
            llm_queue,
            backfill_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert registry.size("llm") == 0
        assert _read_llm_status(cm)["calibration_status"] == "pending"

        _CURRENT_COORDINATOR["value"] = coordinator
        _next_id, _result = _submit_cached_request(
            cm, llm_queue, router=NotificationSpy(), inflight_registry=registry
        )
        assert llm_queue.qsize() == 1, "failed backfill PENDING must re-queue calibration"
        queued = llm_queue.get_nowait()
        assert queued["processing_options"]["calibrate"] is True

        _run_phase(
            cm,
            llm_queue,
            queued,
            router=NotificationSpy(),
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert "calibrate_chunk" in seen
        assert _read_llm_status(cm)["calibration_status"] == "full"
        assert len(router.calls) == 1

    def test_cross_process_lost_queue_next_request_recalibrates(self, cm, tmp_path):
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        process1_registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})
        process1_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        _run_phase(
            cm,
            process1_queue,
            _make_multi_speaker_task(task_id, snapshot["files_loc"]),
            router=router,
            config_llm={"async_calibration_backfill": True},
            inflight_registry=process1_registry,
        )
        assert _read_llm_status(cm)["calibration_status"] == "pending"

        # Simulate process restart: new empty registry and new empty queue.
        process2_registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})
        process2_queue = PrioritizedLLMQueue(maxsize=16)
        _next_id, _result = _submit_cached_request(
            cm,
            process2_queue,
            router=NotificationSpy(),
            inflight_registry=process2_registry,
        )
        assert process2_queue.qsize() == 1, "lost-queue PENDING must re-queue calibration"
        queued = process2_queue.get_nowait()
        assert queued["processing_options"]["calibrate"] is True

        _run_phase(
            cm,
            process2_queue,
            queued,
            router=NotificationSpy(),
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=process2_registry,
        )
        assert "calibrate_chunk" in seen
        assert _read_llm_status(cm)["calibration_status"] == "full"
        assert len(router.calls) == 1

    def test_stale_generation_inflight_does_not_mask_current_pending(
        self, cm, tmp_path
    ):
        _seed_multi_speaker_cache(cm)
        task_1 = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})
        gen1_queue = PrioritizedLLMQueue(maxsize=16)

        gen1_snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        _run_phase(
            cm,
            gen1_queue,
            _make_multi_speaker_task(task_1, gen1_snapshot["files_loc"]),
            router=NotificationSpy(),
            config_llm={"async_calibration_backfill": True},
            inflight_registry=registry,
        )
        # Generation 1 backfill stays registered in-flight while generation 2
        # supersedes the cache and fails to enqueue its own backfill.
        _seed_multi_speaker_cache(cm)
        gen2_snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        assert gen2_snapshot["files_loc"] != gen1_snapshot["files_loc"]
        task_2 = _create_running_task(cm)
        full_queue = PrioritizedLLMQueue(maxsize=1)
        full_queue.put_nowait({"task_id": "queue-blocker"})
        _run_phase(
            cm,
            full_queue,
            _make_multi_speaker_task(task_2, gen2_snapshot["files_loc"]),
            router=NotificationSpy(),
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert _read_llm_status(cm)["calibration_status"] == "pending"

        next_queue = PrioritizedLLMQueue(maxsize=16)
        _next_id, _result = _submit_cached_request(
            cm, next_queue, router=NotificationSpy(), inflight_registry=registry
        )
        assert next_queue.qsize() == 1, (
            "inflight backfill from old generation must not satisfy current PENDING"
        )
        assert next_queue.get_nowait()["processing_options"]["calibrate"] is True

    def test_live_inflight_returns_pending_then_full_without_duplicate_original_notify(
        self, cm, tmp_path
    ):
        _seed_multi_speaker_cache(cm)
        task_1 = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        orig_router = NotificationSpy()
        registry = _InflightTaskRegistry({"transcription": 16, "llm": 16})
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        _run_phase(
            cm,
            llm_queue,
            _make_multi_speaker_task(task_1, snapshot["files_loc"]),
            router=orig_router,
            config_llm={"async_calibration_backfill": True},
            inflight_registry=registry,
        )
        assert len(orig_router.calls) == 1
        status_pending = _read_llm_status(cm)
        assert status_pending["calibration_status"] == "pending"
        assert status_pending["calibration_pending_task_id"] == task_1
        assert llm_queue.qsize() == 1
        assert registry.size("llm") == 1

        # Second request arrives while task_1's backfill is genuinely in-flight:
        # must return immediately without waiting or queueing another calibration.
        second_router = NotificationSpy()
        task_2, second_result = _submit_cached_request(
            cm, llm_queue, router=second_router, inflight_registry=registry
        )
        assert llm_queue.qsize() == 1, "live inflight must not enqueue duplicate work"
        assert second_result["status"] == "success"
        assert second_result["data"]["cached"] is True
        assert second_result["data"]["calibration_status"] == CalibrationStatus.PENDING
        assert cm.get_task_by_id(task_2)["calibration_status"] == CalibrationStatus.PENDING
        assert len(orig_router.calls) == 1

        # Backfill completes silently: original task notification count stays 1.
        backfill_task = llm_queue.get_nowait()
        _run_phase(
            cm,
            llm_queue,
            backfill_task,
            router=orig_router,
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
            inflight_registry=registry,
        )
        assert _read_llm_status(cm)["calibration_status"] == "full"
        assert "calibration_pending_task_id" not in _read_llm_status(cm)
        assert registry.size("llm") == 0
        assert len(orig_router.calls) == 1

        # Third request after completion hits the FULL cache with zero LLM work.
        task_3, third_result = _submit_cached_request(
            cm, llm_queue, router=NotificationSpy(), inflight_registry=registry
        )
        assert llm_queue.qsize() == 0
        assert third_result["data"]["cached"] is True
        assert third_result["data"]["calibration_status"] == CalibrationStatus.FULL
        assert cm.get_task_by_id(task_3)["calibration_status"] == CalibrationStatus.FULL
        assert len(orig_router.calls) == 1


class TestSpeakerBackfillChaptersAndNotesConsistency:
    """Issues #431 & #424: multi-speaker backfill recomputes generated chapters
    so anchors & notes slicing stay valid, skips chapters when not generated,
    and keeps notes file/status/export consistent if chapters rewrite invalidates notes."""

    def test_speaker_backfill_rewriting_text_recomputes_chapters_for_view_and_notes(
        self, cm, tmp_path
    ):
        from src.video_transcript_api.api.routes import views as views_mod
        from src.video_transcript_api.api.services.view_token_resolver import (
            ViewTokenResolver,
        )
        from src.video_transcript_api.llm.processors.notes_processor import (
            compute_notes_anchor_fingerprint,
            load_notes_source_segments,
            map_notes_chapter_slices,
        )

        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        view_token = cm.get_task_by_id(task_id)["view_token"]
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)

        original_call = coordinator.llm_client.call.side_effect

        def _rewriting_call(**kwargs):
            if kwargs.get("task_type") == "calibrate_chunk":
                seen.append("calibrate_chunk")
                corrections = []
                for line in kwargs["user_prompt"].splitlines():
                    m = re.match(r"^\[(\d+)\](?:\[[^\]]*\])*:\s*(.*)$", line.strip())
                    if m:
                        corrections.append(
                            {
                                "id": int(m.group(1)),
                                "text": f"Calibrated: {m.group(2)}",
                            }
                        )
                return SimpleNamespace(
                    text="",
                    structured_output={"corrections": corrections},
                    usage=None,
                )
            return original_call(**kwargs)

        coordinator.llm_client.call = MagicMock(side_effect=_rewriting_call)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)
        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        _run_phase(
            cm,
            llm_queue,
            main_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
        )
        assert _count(seen, "chapters") == 1
        cache_dir = _cache_dir(cm)
        chapters_before = json.loads(
            (cache_dir / "llm_chapters.json").read_text(encoding="utf-8")
        )

        backfill_task = llm_queue.get_nowait()
        assert backfill_task["recompute_chapters_on_backfill"] is True
        _run_phase(
            cm,
            llm_queue,
            backfill_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
        )

        assert "calibrate_chunk" in seen
        assert _count(seen, "chapters") == 2

        processed_after = json.loads(
            (cache_dir / "llm_processed.json").read_text(encoding="utf-8")
        )
        chapters_after = json.loads(
            (cache_dir / "llm_chapters.json").read_text(encoding="utf-8")
        )
        assert all(
            d["text"].startswith("Calibrated: ") for d in processed_after["dialogs"]
        )
        assert (
            chapters_after["source"]["fingerprint"]
            != chapters_before["source"]["fingerprint"]
        )

        source_segments, source_kind = load_notes_source_segments(
            cache_dir, source_kind=chapters_after["source"]["kind"]
        )
        assert source_kind == "dialogs"
        recomputed_fp = compute_notes_anchor_fingerprint(source_segments)
        assert chapters_after["source"]["fingerprint"] == recomputed_fp

        notes_mapping = map_notes_chapter_slices(chapters_after, source_segments)
        assert notes_mapping.is_valid is True
        assert len(notes_mapping.slices) >= 2

        view_data = ViewTokenResolver(cm).get_view_data_by_token(view_token)
        assert view_data["transcript_source"] == "structured"
        prepared_view = dict(view_data)
        with patch.object(views_mod, "get_config", return_value={"llm": {}}):
            views_mod._prepare_success_view(prepared_view)
        assert prepared_view["chapters_data"] is not None
        parsed_chapters = json.loads(prepared_view["chapters_data"])
        assert parsed_chapters
        assert all(ch["jump_ok"] is True for ch in parsed_chapters)

    def test_backfill_skips_chapters_when_chapters_not_generated(self, cm, tmp_path):
        # 1. Plain-structured with chapters=False must NOT generate chapters on
        #    backfill (previously failed because plain_structured forced chapters=True).
        _seed_plain_cache(cm)
        plain_task_id = _create_running_task(cm)
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        plain_seen = []
        _install_llm_double(coordinator, plain_seen)
        plain_queue = PrioritizedLLMQueue(maxsize=16)

        plain_snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True
        )
        plain_task = _make_plain_task(plain_task_id, plain_snapshot["files_loc"])
        plain_task["processing_options"] = {
            "calibrate": True,
            "summarize": True,
            "chapters": False,
        }
        _run_phase(
            cm,
            plain_queue,
            plain_task,
            router=NotificationSpy(),
            config_llm={
                "async_calibration_backfill": True,
                "structured_calibration_for_plain": True,
            },
        )
        assert _count(plain_seen, "chapters") == 0
        assert _read_llm_status(cm, use_speaker_recognition=False)["chapters_status"] == "disabled"

        plain_backfill = plain_queue.get_nowait()
        assert plain_backfill["recompute_chapters_on_backfill"] is False
        _run_phase(
            cm,
            plain_queue,
            plain_backfill,
            router=NotificationSpy(),
            config_llm={
                "async_calibration_backfill": True,
                "structured_calibration_for_plain": True,
            },
            already_queued=True,
        )
        assert "calibrate_segment" in plain_seen
        assert "calibrate_chunk" not in plain_seen
        assert _count(plain_seen, "chapters") == 0
        assert _read_llm_status(cm, use_speaker_recognition=False)["calibration_status"] == "full"
        assert _read_llm_status(cm, use_speaker_recognition=False)["chapters_status"] == "disabled"
        assert not (_cache_dir(cm, use_speaker_recognition=False) / "llm_chapters.json").exists()

        # 2. Multi-speaker with chapters=False also adds zero chapters LLM calls.
        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        main_task = _make_multi_speaker_task(task_id, snapshot["files_loc"])
        main_task["processing_options"] = {
            "calibrate": True,
            "summarize": True,
            "chapters": False,
        }
        _run_phase(
            cm,
            llm_queue,
            main_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
        )
        assert _count(seen, "chapters") == 0
        assert _read_llm_status(cm)["chapters_status"] == "disabled"

        backfill_task = llm_queue.get_nowait()
        assert backfill_task["recompute_chapters_on_backfill"] is False
        _run_phase(
            cm,
            llm_queue,
            backfill_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
            already_queued=True,
        )

        assert "calibrate_chunk" in seen
        assert _count(seen, "chapters") == 0
        assert _read_llm_status(cm)["calibration_status"] == "full"
        assert _read_llm_status(cm)["chapters_status"] == "disabled"
        assert not (_cache_dir(cm) / "llm_chapters.json").exists()

    def test_backfill_chapters_recompute_removes_stale_notes_file_and_logs(
        self, cm, tmp_path
    ):
        """#424: if a boundary race or legacy state leaves GENERATED notes on disk
        when backfill recomputes chapters, llm_notes.txt, notes_status, and export
        stay consistent with an explicit warning log (no orphaned file)."""
        from src.video_transcript_api.api.routes import views as views_mod
        from src.video_transcript_api.api.services.view_token_resolver import (
            ViewTokenResolver,
        )
        from src.video_transcript_api.utils.llm_status import NotesStatus

        _seed_multi_speaker_cache(cm)
        task_id = _create_running_task(cm)
        view_token = cm.get_task_by_id(task_id)["view_token"]
        coordinator = _make_coordinator(tmp_path, cm)
        _CURRENT_COORDINATOR["value"] = coordinator
        seen = []
        _install_llm_double(coordinator, seen)
        router = NotificationSpy()
        llm_queue = PrioritizedLLMQueue(maxsize=16)

        snapshot = cm.get_cache(
            PLATFORM, MEDIA_ID, use_speaker_recognition=True, exact_variant=True
        )
        files_loc = snapshot["files_loc"]
        main_task = _make_multi_speaker_task(task_id, files_loc)
        _run_phase(
            cm,
            llm_queue,
            main_task,
            router=router,
            config_llm={"async_calibration_backfill": True},
        )
        backfill_task = llm_queue.get_nowait()

        # Simulate legacy/race-created GENERATED notes on the pre-backfill chapters.
        cm.save_llm_result(
            platform=PLATFORM,
            media_id=MEDIA_ID,
            use_speaker_recognition=True,
            expected_files_loc=files_loc,
            llm_type="notes",
            content="## Opening\n- Stale notes before backfill",
        )
        cm.save_llm_status(
            platform=PLATFORM,
            media_id=MEDIA_ID,
            use_speaker_recognition=True,
            expected_files_loc=files_loc,
            notes_status=NotesStatus.GENERATED,
        )
        cache_dir = _cache_dir(cm)
        assert (cache_dir / "llm_notes.txt").exists()

        sink = LogSink()
        sink_id = loguru_logger.add(sink, level="WARNING")
        try:
            _run_phase(
                cm,
                llm_queue,
                backfill_task,
                router=router,
                config_llm={"async_calibration_backfill": True},
                already_queued=True,
            )
        finally:
            loguru_logger.remove(sink_id)

        assert not (cache_dir / "llm_notes.txt").exists()
        status_after = _read_llm_status(cm)
        assert "notes_status" not in status_after
        assert any("notes-invalidated-by-chapters-recompute" in line for line in sink.lines)

        view_data = ViewTokenResolver(cm).get_view_data_by_token(view_token)
        assert view_data["notes_state"] is None
        assert view_data["notes"] is None
        assert views_mod.is_notes_export_generated(view_data, "notes") is False
        assert views_mod._read_export_content(view_data, "notes") is None
