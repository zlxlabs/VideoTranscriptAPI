"""
LLM task concurrency test.

Verifies that multiple LLM tasks can run concurrently via the thread pool,
not serialized by the queue processor.

All console output must be in English only (no emoji, no Chinese).
"""

import datetime
import queue
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from video_transcript_api.api.services import llm_ops as llm_ops_module


class _DummyQueue:
    def __init__(self):
        self.completed = 0

    def task_done(self):
        self.completed += 1


class _DummyCacheManager:
    def __init__(self):
        self.saved = []
        self._outbox = {}
        self.tasks = {}

    @contextmanager
    def media_lock(self, platform, media_id):
        """No-op stand-in mirroring CacheManager.media_lock's public contract.

        _save_llm_results wraps its layered-cache check/write/merge section
        in this per-media lock; a no-op keeps these tests exercising true
        cross-task concurrency (the real lock only serializes tasks sharing
        the same media, and each task here uses a distinct media_id anyway).
        """
        yield

    def invalidate_llm_status(
        self, platform, media_id, use_speaker_recognition, *, expected_files_loc
    ):
        """No-op stand-in for the write-ahead status-file revocation
        (S1, PR3 review hardening): _save_llm_results calls this before
        rewriting any product file so a mid-rewrite failure can't leave a
        stale llm_status.json vouching for a torn result. This fake never
        persisted a status file in the first place, so there is nothing to
        return/delete -- an empty dict matches the real implementation's
        "no prior status" case.

        use_speaker_recognition (V1, PR3 review hardening): accepted (and
        required, mirroring the real signature) purely so this fake stays
        call-compatible with _save_llm_results -- the real parameter exists
        to target the correct cache variant's directory, which this no-op
        fake has no notion of.
        """
        return {}

    def save_llm_result(
        self, *, platform, media_id, use_speaker_recognition, llm_type, content,
        expected_files_loc,
    ):
        self.saved.append(
            {
                "platform": platform,
                "media_id": media_id,
                "llm_type": llm_type,
                "content": content,
            }
        )
        return True

    def get_task_by_id(self, task_id):
        return self.tasks.setdefault(
            task_id,
            {"task_id": task_id, "view_token": f"token-{task_id}", "notify_targets": {}},
        )

    def update_task_llm_config(self, task_id, models_used):
        pass

    def save_llm_status(self, *, platform, media_id, use_speaker_recognition,
                         calibration_status=None, calibration_stats=None,
                         summary_status=None, chapters_status=None,
                         expected_files_loc, base_status=None,
                         clear_fields=None):
        """No-op stand-in for the honest-status-model llm_status.json writer.

        Intentionally does NOT append to self.saved (that list is asserted
        against as "2 tasks x 2 results each" -- calibrated + summary text).
        chapters_status accepted for call-compatibility with T6 wiring.
        """
        return True

    def get_cache_strict(self, *args, **kwargs):
        kwargs.pop("include_optional_card", None)
        return self.get_cache(*args, **kwargs)

    def get_cache(self, platform=None, media_id=None, url=None,
                  use_speaker_recognition=None, exact_variant: bool = False):
        """No-op cache lookup for chapters timeline gradient / status merge."""
        return None

    def update_task_status(self, task_id, status, **kwargs):
        self.get_task_by_id(task_id).update(kwargs)
        # Real CacheManager.update_task_status is a compare-and-set that
        # returns True on a genuine win (see H2 fix, local codex review
        # round 7: _handle_llm_task now gates its completion notification
        # on this return value). This double has no terminal-stickiness
        # model of its own, so it always reports a win.
        if status in ("success", "failed"):
            self._outbox.setdefault(task_id, {
                "task_id": task_id, "status": status,
                "error_message": kwargs.get("error_message"),
                "completed_at": "dummy-completed",
                "notified_at": None, "attempts": 0,
            })
        return True

    def list_unattempted_terminal_notifications(self, limit=20):
        # I4: unsent rows are always listed; attempts never filters.
        return [r for r in self._outbox.values() if r["notified_at"] is None][:limit]

    def is_terminal_notification_pending(self, task_id):
        row = self._outbox.get(task_id)
        return row is not None and row["notified_at"] is None

    def mark_terminal_notification_attempted(self, task_id):
        row = self._outbox.get(task_id)
        if row is not None and row["notified_at"] is None:
            row["attempts"] += 1

    def mark_terminal_notification_sent(self, task_id):
        row = self._outbox.get(task_id)
        if row is not None:
            row["notified_at"] = "sent"


class _DummyNotifier:
    def __init__(self, webhook=None):
        self.webhook = webhook
        self.sent = []

    def send_text(self, message, skip_risk_control=False):
        self.sent.append((self.webhook, message))

    def _clean_url(self, url):
        return url


@pytest.fixture()
def patched_llm_environment(monkeypatch):
    """Patch llm_ops module dependencies for isolated testing."""
    dummy_queue = _DummyQueue()
    dummy_cache = _DummyCacheManager()
    sent_terminal = []

    class _FakeRouter:
        def send_text(self, content, **kwargs):
            return {"fake": True}
        def notify_task_status(self, **kwargs):
            sent_terminal.append(kwargs)
            return {"fake": True}

    # Patch llm_ops module-level variables
    monkeypatch.setattr(llm_ops_module, "llm_task_queue", dummy_queue)
    monkeypatch.setattr(llm_ops_module, "cache_manager", dummy_cache)
    monkeypatch.setattr(llm_ops_module, "get_notification_router", lambda: _FakeRouter())
    monkeypatch.setattr(llm_ops_module, "time", SimpleNamespace(sleep=lambda *_: None))

    return {
        "queue": dummy_queue,
        "cache": dummy_cache,
        "sent_terminal": sent_terminal,
    }


def test_llm_tasks_run_concurrently(monkeypatch, patched_llm_environment):
    """Two LLM tasks should run concurrently (not serialized)."""
    from video_transcript_api.api.services.llm_handoff import LLMJob

    barrier = threading.Barrier(2, timeout=2)
    event_log = []

    # Mock llm_coordinator.process to use barrier for synchronization
    def mock_coordinator_process(**kwargs):
        task_title = kwargs.get("title", "unknown")
        event_log.append(("start", task_title))
        barrier.wait()  # Both tasks must reach here before either proceeds
        event_log.append(("after_barrier", task_title))
        return {
            "calibrated_text": f"calibrated-{task_title}",
            "summary_text": f"summary-{task_title}",
            # summary_status must mirror the fact that a real summary_text was
            # produced -- this mock stands in for LLMCoordinator.process(),
            # which always sets stats.summary_status alongside summary_text.
            "stats": {
                "original_length": 10, "calibrated_length": 8, "summary_length": 5,
                "calibration_status": "full", "summary_status": "generated",
            },
            "models_used": {},
        }

    mock_coordinator = MagicMock()
    mock_coordinator.process = mock_coordinator_process
    monkeypatch.setattr(llm_ops_module, "llm_coordinator", mock_coordinator)

    # Disable task_lock to allow true concurrency
    from contextlib import contextmanager

    @contextmanager
    def noop_lock(task_id):
        yield

    monkeypatch.setattr(llm_ops_module, "task_lock", noop_lock)

    tasks = []
    for idx in range(2):
        tasks.append({
            "task_id": f"task-{idx}",
            "url": f"https://example.com/video/{idx}",
            "platform": "youtube",
            "media_id": f"vid-{idx}",
            "expected_files_loc": f"generation-{idx}",
            "video_title": f"Video {idx}",
            "author": f"Author {idx}",
            "description": "desc",
            "transcript": f"Transcript {idx}",
            "use_speaker_recognition": False,
            "transcription_data": None,
            "wechat_webhook": None,
            "is_generic": False,
        })

    threads = [
        threading.Thread(target=llm_ops_module._handle_llm_task, args=(task,))
        for task in (tasks[0], LLMJob.from_mapping(tasks[1]))
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive(), "LLM worker thread did not finish"

    # Both start events should appear before any after_barrier event
    start_events = [evt for evt, _ in event_log if evt == "start"]
    assert len(start_events) == 2, f"Expected 2 start events, got {len(start_events)}"

    # Queue should have completed both tasks
    assert patched_llm_environment["queue"].completed == 2

    # Each task is delivered through exactly one terminal status notification.
    assert len(patched_llm_environment["sent_terminal"]) == 2

    # Each task saves calibrated and summary results
    assert len(patched_llm_environment["cache"].saved) == 4  # 2 tasks x 2 results each


@pytest.mark.parametrize("next_step", ["stop-saturated", "stop-on-acquire", "submit"])
def test_llm_pump_keeps_job_in_queue_until_capacity_opens(monkeypatch, next_step):
    work_queue = queue.Queue(maxsize=1)
    payload = {"task_id": "waiting-job", "provider_extension": True}
    work_queue.put_nowait(payload)
    stop_event = threading.Event()
    semaphore = threading.BoundedSemaphore(1)
    assert semaphore.acquire(blocking=False)

    # Wait for a real timed-out acquisition, not for an arbitrary sleep.
    acquire = semaphore.acquire
    blocked = threading.Event()

    def observed_acquire(*args, **kwargs):
        acquired = acquire(*args, **kwargs)
        if not acquired:
            blocked.set()
        elif next_step == "stop-on-acquire":
            stop_event.set()
        return acquired

    monkeypatch.setattr(semaphore, "acquire", observed_acquire)
    tracked = threading.Event()
    runtime = SimpleNamespace(
        llm_stop_event=stop_event, llm_submit_semaphore=semaphore,
        inflight_registry=MagicMock(), track_future=MagicMock(side_effect=lambda *_, **__: tracked.set()),
    )
    executor = MagicMock()
    monkeypatch.setattr(llm_ops_module, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops_module, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops_module, "llm_executor", executor)
    thread = threading.Thread(target=llm_ops_module.process_llm_queue, daemon=True)
    thread.start()
    try:
        assert blocked.wait(3), "pump never tried to acquire a saturated slot"
        assert work_queue.qsize() == 1
        assert work_queue.unfinished_tasks == 1
        executor.submit.assert_not_called()
        if next_step != "stop-saturated":
            semaphore.release()
        if next_step == "stop-on-acquire":
            assert stop_event.wait(3), "pump never acquired the newly available slot"
        if next_step == "submit":
            assert tracked.wait(3), "pump did not submit after capacity became available"
            assert work_queue.empty()
            executor.submit.assert_called_once()
            job = executor.submit.call_args.args[-1]
            from video_transcript_api.api.services.llm_handoff import LLMJob

            assert isinstance(job, LLMJob)
            assert job.to_dict() == payload
            runtime.track_future.assert_called_once_with(
                executor.submit.return_value, kind="llm", task_id=job.task_id,
            )
    finally:
        stop_event.set()
        thread.join(timeout=3)
        assert not thread.is_alive()

    if next_step != "submit":
        executor.submit.assert_not_called()
        runtime.inflight_registry.release.assert_not_called()
        assert work_queue.qsize() == 1
        assert work_queue.get_nowait() is payload
    assert work_queue.unfinished_tasks == 1  # Neither stop nor submit completes a job.
    if next_step == "stop-on-acquire":
        assert acquire(blocking=False)  # The pump returned the newly acquired permit.
    else:
        assert not acquire(blocking=False)  # The current owner still holds the permit.
    semaphore.release()


@pytest.mark.parametrize("exit_path", ["empty-timeout", "sentinel", "invalid-payload"])
def test_llm_pump_releases_permit_when_nothing_is_submitted(monkeypatch, exit_path):
    stop_event = threading.Event()

    class StopAfterTimeout(queue.Queue):
        def get(self, *args, **kwargs):
            try:
                return super().get(*args, **kwargs)
            except queue.Empty:
                stop_event.set()
                raise

    work_queue = StopAfterTimeout()
    if exit_path == "invalid-payload":
        work_queue.put_nowait({"transcript": "Missing task ID"})
    if exit_path != "empty-timeout":
        work_queue.put_nowait(None)
    semaphore = threading.BoundedSemaphore(1)
    runtime = SimpleNamespace(
        llm_stop_event=stop_event, llm_submit_semaphore=semaphore, inflight_registry=MagicMock(),
    )
    executor = MagicMock()
    logger = MagicMock()
    monkeypatch.setattr(llm_ops_module, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops_module, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops_module, "llm_executor", executor)
    monkeypatch.setattr(llm_ops_module, "logger", logger)
    monkeypatch.setattr(llm_ops_module, "time", SimpleNamespace(sleep=MagicMock()))

    thread = threading.Thread(target=llm_ops_module.process_llm_queue, daemon=True)
    thread.start()
    thread.join(timeout=3)
    stop_event.set()
    assert not thread.is_alive(), f"pump did not exit: {exit_path}"
    executor.submit.assert_not_called()
    assert work_queue.empty()
    assert work_queue.unfinished_tasks == 0
    assert semaphore.acquire(blocking=False)
    if exit_path == "invalid-payload":
        logger.exception.assert_called_once()
        assert "llm-job-missing-task-id" in logger.exception.call_args.args[0]
    else:
        logger.exception.assert_not_called()
