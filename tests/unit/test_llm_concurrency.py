"""Independent LLM workers must run concurrently and publish complete results."""

import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, Mock

from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.task_status import TaskStatus


def test_llm_tasks_run_concurrently(monkeypatch, tmp_path):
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
            llm_queue.put_nowait(payload)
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
        for task, variant in tasks:
            assert manager.get_task_by_id(task["task_id"])["status"] == TaskStatus.SUCCESS
            current = manager.get_cache(**variant, exact_variant=True)
            assert current["lineage"] == task["expected_files_loc"] != current["files_loc"]
            assert current["llm_calibrated"] == f"calibrated-{task['video_title']}"
            assert current["llm_summary"] == f"summary-{task['video_title']}"
    finally:
        manager.close()
