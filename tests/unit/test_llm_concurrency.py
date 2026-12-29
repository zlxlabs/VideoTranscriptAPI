"""Independent LLM workers must run concurrently and publish complete results."""

import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.task_status import TaskStatus


def test_llm_tasks_run_concurrently(monkeypatch, tmp_path):
    from video_transcript_api.api.services.llm_handoff import LLMJob

    barrier = threading.Barrier(2, timeout=3)
    event_log = []
    sent_terminal = []

    def process(**kwargs):
        title = kwargs["title"]
        event_log.append(("start", title))
        barrier.wait()
        event_log.append(("after_barrier", title))
        return {
            "calibrated_text": f"calibrated-{title}",
            "summary_text": f"summary-{title}",
            "stats": {
                "original_length": 10, "calibrated_length": 8, "summary_length": 5,
                "calibration_status": "full", "summary_status": "generated",
            },
            "models_used": {},
        }

    def notify(**kwargs):
        sent_terminal.append(kwargs)
        return {"fake": True}

    manager = CacheManager(str(tmp_path / "cache"))
    try:
        llm_queue = queue.Queue()
        router = Mock(notify_task_status=notify)
        coordinator = MagicMock(process=process)
        artifact_write = Mock(wraps=manager.write_llm_artifact)
        monkeypatch.setattr(manager, "write_llm_artifact", artifact_write)
        monkeypatch.setattr(llm_ops, "llm_task_queue", llm_queue)
        monkeypatch.setattr(llm_ops, "cache_manager", manager)
        monkeypatch.setattr(llm_ops, "get_notification_router", lambda: router)
        monkeypatch.setattr(llm_ops, "llm_coordinator", coordinator)

        tasks = []
        for idx in range(2):
            url, title = f"https://example.com/video/{idx}", f"Video {idx}"
            variant = dict(platform="youtube", media_id=f"vid-{idx}", use_speaker_recognition=False)
            task_id = manager.create_task(url, **variant)["task_id"]
            assert manager.update_task_status(task_id, TaskStatus.CALIBRATING)
            transcript = f"Transcript {idx}"
            source = manager.save_cache(**variant, url=url, transcript_data=transcript, transcript_type="capswriter")
            payload = {
                **variant, "task_id": task_id, "url": url, "video_title": title,
                "expected_files_loc": source["files_loc"], "transcript": transcript,
                "author": f"Author {idx}", "description": "desc", "transcription_data": None,
                "wechat_webhook": None, "is_generic": False,
            }
            llm_queue.put_nowait(payload if idx == 0 else LLMJob.from_mapping(payload))
            tasks.append((payload, variant))

        executor = ThreadPoolExecutor(max_workers=2)
        try:
            futures = [executor.submit(llm_ops._handle_llm_task, llm_queue.get_nowait()) for _ in tasks]
            for future in futures:
                future.result(timeout=10)
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)

        assert [event for event, _ in event_log] == ["start", "start", "after_barrier", "after_barrier"]
        assert llm_queue.empty() and llm_queue.unfinished_tasks == 0
        assert len(sent_terminal) == 2
        assert sorted(notice["task_id"] for notice in sent_terminal) == sorted(task["task_id"] for task, _ in tasks)
        assert sorted(call.args[1] for call in artifact_write.call_args_list) == [
            "calibrated", "calibrated", "summary", "summary",
        ]
        for task, variant in tasks:
            assert manager.get_task_by_id(task["task_id"])["status"] == TaskStatus.SUCCESS
            current = manager.get_cache(**variant, exact_variant=True)
            assert current["lineage"] == task["expected_files_loc"] != current["files_loc"]
            assert current["llm_calibrated"] == f"calibrated-{task['video_title']}"
            assert current["llm_summary"] == f"summary-{task['video_title']}"
    finally:
        manager.close()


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
    monkeypatch.setattr(llm_ops, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops, "llm_executor", executor)
    thread = threading.Thread(target=llm_ops.process_llm_queue, daemon=True)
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
    monkeypatch.setattr(llm_ops, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops, "llm_executor", executor)
    monkeypatch.setattr(llm_ops, "logger", logger)
    monkeypatch.setattr(llm_ops, "time", SimpleNamespace(sleep=MagicMock()))

    thread = threading.Thread(target=llm_ops.process_llm_queue, daemon=True)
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


def test_llm_pump_aborts_submit_when_stop_event_fires_during_queue_poll(monkeypatch):
    stop_event = threading.Event()

    class StopOnGet(queue.Queue):
        def get(self, *args, **kwargs):
            item = super().get(*args, **kwargs)
            stop_event.set()
            return item

    work_queue = StopOnGet()
    work_queue.put_nowait({"task_id": "stop-during-poll"})
    semaphore = threading.BoundedSemaphore(1)
    runtime = SimpleNamespace(
        llm_stop_event=stop_event,
        llm_submit_semaphore=semaphore,
        inflight_registry=MagicMock(),
    )
    executor = MagicMock()
    logger = MagicMock()
    monkeypatch.setattr(llm_ops, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops, "llm_executor", executor)
    monkeypatch.setattr(llm_ops, "logger", logger)

    llm_ops.process_llm_queue()

    executor.submit.assert_not_called()
    runtime.inflight_registry.release.assert_not_called()
    assert work_queue.empty()
    assert work_queue.unfinished_tasks == 0
    assert semaphore.acquire(blocking=False)
    logger.info.assert_any_call("LLM队列处理器在出队后收到停止信号，放弃提交并退出")


@pytest.mark.parametrize("cancel_succeeds", [True, False])
def test_llm_pump_handles_track_future_failure_by_cancellation_state(monkeypatch, cancel_succeeds):
    stop_event = threading.Event()

    class SingleItemThenStopQueue(queue.Queue):
        def get(self, *args, **kwargs):
            try:
                return super().get(*args, **kwargs)
            except queue.Empty:
                stop_event.set()
                raise

    work_queue = SingleItemThenStopQueue()
    work_queue.put_nowait({"task_id": "track-fail-job", "url": "https://example.com/v"})
    semaphore = threading.BoundedSemaphore(1)
    inflight_registry = MagicMock()
    runtime = SimpleNamespace(
        llm_stop_event=stop_event,
        llm_submit_semaphore=semaphore,
        inflight_registry=inflight_registry,
        track_future=MagicMock(side_effect=RuntimeError("track boom")),
        register_terminal_write_pending=MagicMock(),
    )
    def _record_callback(cb):
        callbacks.append(cb)
        stop_event.set()

    callbacks = []
    future = MagicMock()
    future.cancel.return_value = cancel_succeeds
    future.add_done_callback.side_effect = _record_callback
    executor = MagicMock()
    executor.submit.return_value = future
    finalize = MagicMock(return_value=True)
    monkeypatch.setattr(llm_ops, "get_runtime", lambda: runtime)
    monkeypatch.setattr(llm_ops, "llm_task_queue", work_queue)
    monkeypatch.setattr(llm_ops, "llm_executor", executor)
    monkeypatch.setattr(llm_ops, "finalize_terminal_status_and_notify", finalize)
    monkeypatch.setattr(llm_ops, "get_notification_router", lambda: MagicMock())
    monkeypatch.setattr(llm_ops, "cache_manager", MagicMock())
    monkeypatch.setattr(llm_ops, "time", SimpleNamespace(sleep=MagicMock()))

    llm_ops.process_llm_queue()

    executor.submit.assert_called_once()
    runtime.track_future.assert_called_once_with(future, kind="llm", task_id="track-fail-job")
    future.cancel.assert_called_once_with()

    if cancel_succeeds:
        finalize.assert_called_once()
        assert finalize.call_args.args[:2] == ("track-fail-job", TaskStatus.FAILED)
        inflight_registry.release.assert_called_once_with("llm", "track-fail-job")
        assert work_queue.unfinished_tasks == 0
        assert semaphore.acquire(blocking=False)
        future.add_done_callback.assert_not_called()
    else:
        finalize.assert_not_called()
        inflight_registry.release.assert_not_called()
        assert work_queue.unfinished_tasks == 1
        assert not semaphore.acquire(blocking=False)
        assert len(callbacks) == 1
        callbacks[0](future)
        inflight_registry.release.assert_called_once_with("llm", "track-fail-job")
        assert semaphore.acquire(blocking=False)
