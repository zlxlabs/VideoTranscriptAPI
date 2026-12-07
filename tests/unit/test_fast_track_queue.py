"""Fast-track priority queue, eligibility, and silent backfill helpers.

Console output is ASCII English only.
"""

import queue

import pytest
from loguru import logger as loguru_logger

from video_transcript_api.api.services.fast_track import (
    PRIORITY_BACKFILL,
    PRIORITY_NORMAL,
    PRIORITY_SHUTDOWN,
    PrioritizedLLMQueue,
    build_backfill_llm_task,
    enqueue_calibration_backfill,
    is_fast_track_eligible,
)
from video_transcript_api.utils.llm_status import CalibrationStatus


def test_calibration_status_pending_matches_sibling_stages():
    assert CalibrationStatus.PENDING == "pending"
    assert isinstance(CalibrationStatus.PENDING, str)


def test_priority_constants():
    assert PRIORITY_SHUTDOWN == 100
    assert PRIORITY_NORMAL == 0
    assert PRIORITY_BACKFILL == 10
    assert PRIORITY_NORMAL < PRIORITY_BACKFILL < PRIORITY_SHUTDOWN


def test_mixed_priorities_are_fifo_within_the_same_band():
    work = PrioritizedLLMQueue()
    work.put({"id": "a"})
    work.put({"id": "b", "queue_priority": PRIORITY_BACKFILL})
    work.put({"id": "c", "queue_priority": PRIORITY_NORMAL})
    work.put({"id": "d", "queue_priority": PRIORITY_BACKFILL})
    work.put(None)
    assert work.unfinished_tasks == 5
    assert [work.get()["id"] for _ in range(4)] == ["a", "c", "b", "d"]
    assert work.get() is None
    for _ in range(5):
        work.task_done()
    assert work.unfinished_tasks == 0
    work.join()


def test_same_priority_dicts_do_not_compare_against_each_other():
    work = PrioritizedLLMQueue()
    for index in range(20):
        work.put_nowait({"i": index, "nested": {"i": index}})
    assert [work.get_nowait()["i"] for _ in range(20)] == list(range(20))


def test_shutdown_sentinel_follows_already_queued_work():
    work = PrioritizedLLMQueue()
    normal = {"id": "normal"}
    backfill = {"id": "backfill", "queue_priority": PRIORITY_BACKFILL}
    work.put(backfill)
    work.put(normal)
    work.put_nowait(None)
    assert work.get_nowait() is normal
    assert work.get_nowait() is backfill
    assert work.get_nowait() is None


def test_shutdown_sentinel_on_empty_queue_is_immediate():
    work = PrioritizedLLMQueue()
    assert work.empty() is True
    work.put_nowait(None)
    assert work.get_nowait() is None


def test_full_empty_and_task_done_match_queue_queue():
    work = PrioritizedLLMQueue(maxsize=1)
    assert work.empty() is True
    assert work.full() is False
    assert work.qsize() == 0
    assert work.unfinished_tasks == 0
    with pytest.raises(queue.Empty):
        work.get_nowait()
    work.put_nowait({"id": 1})
    assert work.full() is True
    assert work.qsize() == 1
    assert work.unfinished_tasks == 1
    with pytest.raises(queue.Full):
        work.put_nowait({"id": 2})
    assert work.unfinished_tasks == 1
    assert work.get_nowait() == {"id": 1}
    assert work.unfinished_tasks == 1
    work.task_done()
    assert work.unfinished_tasks == 0
    assert work.empty() is True
    with pytest.raises(ValueError):
        work.task_done()


def test_non_int_queue_priority_fails_fast():
    work = PrioritizedLLMQueue()
    with pytest.raises(ValueError, match="queue_priority"):
        work.put_nowait({"id": "bad", "queue_priority": "high"})


def _eligible(**overrides):
    params = {
        "enabled": True,
        "calibrate_only": False,
        "calibration_backfill": False,
        "calibrate_requested": True,
        "summarize_requested": True,
        "chapters_requested": False,
        "platform": "youtube",
        "media_id": "abc123",
    }
    params.update(overrides)
    return is_fast_track_eligible(**params)


def test_fast_track_eligible_when_summary_or_chapters_requested():
    assert _eligible() is True
    assert _eligible(summarize_requested=False, chapters_requested=True) is True
    assert _eligible(summarize_requested=True, chapters_requested=True) is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": False},
        {"calibrate_only": True},
        {"calibration_backfill": True},
        {"calibrate_requested": False},
        {"summarize_requested": False, "chapters_requested": False},
        {"platform": None},
        {"platform": ""},
        {"platform": "   "},
        {"media_id": None},
        {"media_id": ""},
        {"media_id": "\t"},
    ],
)
def test_fast_track_ineligible_boundaries(overrides):
    assert _eligible(**overrides) is False


def test_build_backfill_task_does_not_mutate_source_and_drops_perf_tracker():
    tracker = object()
    source = {
        "task_id": "task-1",
        "platform": "youtube",
        "media_id": "m1",
        "perf_tracker": tracker,
        "processing_options": {
            "calibrate": False,
            "summarize": True,
            "chapters": False,
            "extra": "keep",
        },
    }
    built = build_backfill_llm_task(source, plain_structured_active=True)
    assert built is not source
    assert source["perf_tracker"] is tracker
    assert source["processing_options"]["summarize"] is True
    assert source["processing_options"]["calibrate"] is False
    assert "perf_tracker" not in built
    assert built["processing_options"] is not source["processing_options"]
    assert built["processing_options"]["calibrate"] is True
    assert built["processing_options"]["summarize"] is False
    assert built["processing_options"]["chapters"] is True
    assert built["processing_options"]["extra"] == "keep"
    assert built["calibration_backfill"] is True
    assert built["calibrate_only"] is True
    assert built["queue_priority"] == PRIORITY_BACKFILL
    assert built["recompute_chapters_on_backfill"] is True
    assert built["task_id"] == "task-1"


def test_build_backfill_task_without_plain_structured_skips_chapters():
    source = {"task_id": "task-2", "processing_options": {"chapters": True}}
    built = build_backfill_llm_task(source, plain_structured_active=False)
    assert built["processing_options"]["chapters"] is False
    assert built["processing_options"]["calibrate"] is True
    assert built["processing_options"]["summarize"] is False
    assert built["recompute_chapters_on_backfill"] is False
    assert source["processing_options"] == {"chapters": True}


def test_build_backfill_task_creates_processing_options_when_absent():
    built = build_backfill_llm_task({"task_id": "task-3"}, plain_structured_active=True)
    assert built["processing_options"] == {
        "calibrate": True,
        "summarize": False,
        "chapters": True,
    }


def test_enqueue_backfill_returns_true_and_preserves_priority():
    work = PrioritizedLLMQueue()
    work.put_nowait({"task_id": "interactive"})
    backfill = build_backfill_llm_task(
        {"task_id": "backfill-1"}, plain_structured_active=False
    )
    assert enqueue_calibration_backfill(work, backfill) is True
    assert work.get_nowait()["task_id"] == "interactive"
    queued = work.get_nowait()
    assert queued["task_id"] == "backfill-1"
    assert queued["queue_priority"] == PRIORITY_BACKFILL


def test_enqueue_backfill_when_full_logs_and_returns_false():
    work = PrioritizedLLMQueue(maxsize=1)
    work.put_nowait({"task_id": "occupant"})
    messages = []
    sink = loguru_logger.add(
        lambda message: messages.append(str(message)), level="WARNING"
    )
    try:
        ok = enqueue_calibration_backfill(
            work, {"task_id": "backfill-full", "queue_priority": PRIORITY_BACKFILL}
        )
    finally:
        loguru_logger.remove(sink)
    assert ok is False
    assert work.qsize() == 1
    assert work.unfinished_tasks == 1
    text = "".join(messages)
    assert "FAST_TRACK_BACKFILL_ENQUEUE_FULL" in text
    assert "task_id=backfill-full" in text
