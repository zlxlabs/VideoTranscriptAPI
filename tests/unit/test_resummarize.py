"""Unit tests for the /api/resummarize route.

POST /api/resummarize re-runs ONLY the summary layer for an existing task
(skipping download/transcription/calibration/chapters). It mirrors
/api/recalibrate's skeleton (permission, ownership, inflight registry,
queue backpressure) but builds a summary-only llm_task:
processing_options={"calibrate": False, "summarize": True,
"infer_speaker_names": False, "chapters": False}, transcript taken from the
cached llm_calibrated text (falling back to the raw transcript), and
transcription_data=None to force the plain-text route.

Tests cover:
- permission 403 (reuses the "recalibrate" permission name)
- cross-user ownership 403
- llm_task construction (summary-only options, transcript from
  llm_calibrated, transcription_data=None, cached_speaker_count handoff,
  no calibrate_only)
- llm_calibrated missing -> transcript falls back to the raw transcript
- summary already generated -> 200 already_exists without occupying inflight slot
- in-flight resummarize -> 202 coalesced=True without enqueuing duplicate
- BEGIN IMMEDIATE race checks release pre-registered inflight slot
- language mismatch allows regeneration while matching language converges
- LLM queue full -> 503 and the inserted task row is CAS'd to failed
- inflight registry full -> 503 without inserting the task row
"""

import queue
import sqlite3
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _deploy_lock_blocked(path) -> bool:
    """Cross-process probe: True when a shared holder exists on ``path``."""
    import fcntl
    import os

    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


class TestResummarizeRoute:
    """Drive the real route with a real CacheManager (tmp_path sqlite db +
    real cache files on disk) and inspect both the queued llm_task and the
    freshly-inserted task_status row."""

    _FAKE_USER = {
        "user_id": "resum-user-1",
        "api_key": "sk-test-resum",
        "is_legacy": True,
        "wechat_webhook": None,
    }

    _EXPECTED_OPTIONS = {
        "calibrate": False,
        "summarize": True,
        "infer_speaker_names": False,
        "chapters": False,
    }

    def _seed_original_task(self, cache_manager, *, use_speaker_recognition=False,
                            with_calibrated=False, with_speaker_mapping=False):
        """Create the original (already cached) task /api/resummarize looks
        up by view_token: a task_status row + a video_cache row with a real
        transcript file on disk (get_cache_by_view_token reads both)."""
        task_info = cache_manager.create_task(
            url="https://www.youtube.com/watch?v=abc123",
            platform="youtube",
            media_id="abc123",
            use_speaker_recognition=use_speaker_recognition,
        )
        generation = cache_manager.save_cache(
            platform="youtube",
            url="https://www.youtube.com/watch?v=abc123",
            media_id="abc123",
            use_speaker_recognition=use_speaker_recognition,
            transcript_data="hello transcript body",
            transcript_type="capswriter",
            title="Demo title",
            author="Demo author",
            description="demo description",
        )["files_loc"]
        if with_calibrated:
            cache_manager.save_llm_result(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=use_speaker_recognition,
                expected_files_loc=generation,
                llm_type="calibrated", content="REAL calibrated text",
            )
        if with_speaker_mapping:
            cache_manager.save_llm_result(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=use_speaker_recognition,
                expected_files_loc=generation,
                llm_type="structured",
                content={
                    "speaker_mapping": {"S1": "Alice", "S2": "Bob"},
                    "dialogs": [
                        {"speaker_id": "S1", "speaker": "Alice", "text": "hi"},
                    ],
                },
            )
        return task_info["view_token"]

    def _build_client(self, cache_manager, monkeypatch, *, llm_queue=None,
                      inflight_registry=None, permission=True, audit_logger=None):
        from video_transcript_api.api.services.transcription import verify_token
        from video_transcript_api.api.routes import tasks as tasks_route
        import video_transcript_api.api.context as context_module

        if llm_queue is None:
            llm_queue = queue.Queue(maxsize=10)
        monkeypatch.setattr(context_module, "get_llm_queue", lambda: llm_queue)
        if inflight_registry is None:
            inflight_registry = context_module._InflightTaskRegistry(
                {"transcription": 4, "llm": 4}
            )
        monkeypatch.setattr(
            context_module, "get_inflight_registry", lambda: inflight_registry
        )

        fake_user_manager = MagicMock()
        fake_user_manager.check_permission.return_value = permission
        monkeypatch.setattr(tasks_route, "user_manager", fake_user_manager)
        monkeypatch.setattr(tasks_route, "cache_manager", cache_manager)
        monkeypatch.setattr(tasks_route, "audit_logger", audit_logger or MagicMock())

        app = FastAPI()
        app.include_router(tasks_route.router)

        async def _fake_verify_token():
            return self._FAKE_USER

        app.dependency_overrides[verify_token] = _fake_verify_token
        return TestClient(app), llm_queue

    def test_resummarize_entry_holds_and_releases_the_deploy_busy_lock(
        self, tmp_path, monkeypatch,
    ):
        """#428: a deploy exclusive lock denies admission without enqueuing,
        an accepted task blocks the deploy lock, and the terminal write
        releases the shared flock."""
        import fcntl
        import os

        from video_transcript_api.api.services.terminal_status import (
            finalize_terminal_status_and_notify,
        )
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.busy_lock import (
            configure_busy_lock,
            reset_busy_lock_for_testing,
        )
        from video_transcript_api.utils.task_status import TaskStatus

        lock_path = tmp_path / "busy.lock"
        lock_path.touch()
        reset_busy_lock_for_testing()
        configure_busy_lock(str(lock_path))
        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager)
            client, llm_queue = self._build_client(cache_manager, monkeypatch)

            holder = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                denied = client.post(
                    "/api/resummarize", json={"view_token": view_token}
                )
            finally:
                fcntl.flock(holder, fcntl.LOCK_UN)
                os.close(holder)
            assert denied.status_code == 503
            assert "busy" in denied.json()["detail"] or "lock" in denied.json()["detail"]
            assert llm_queue.empty()

            accepted = client.post("/api/resummarize", json={"view_token": view_token})
            assert accepted.json()["code"] == 202
            task_id = accepted.json()["data"]["task_id"]
            assert _deploy_lock_blocked(lock_path)

            finalize_terminal_status_and_notify(
                task_id,
                TaskStatus.SUCCESS,
                cache_manager=cache_manager,
                suppress_terminal_notification=True,
            )
            assert not _deploy_lock_blocked(lock_path)
        finally:
            cache_manager.close()

    def test_permission_denied_returns_403(self, tmp_path, monkeypatch):
        """resummarize reuses the "recalibrate" permission name -- a user
        without it must be rejected before ever touching the cache."""
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager)
            client, _ = self._build_client(cache_manager, monkeypatch, permission=False)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 403
        finally:
            cache_manager.close()

    def test_llm_task_construction_summary_only(self, tmp_path, monkeypatch):
        """The queued llm_task must express "summary layer only": fixed
        processing_options, transcript from the cached llm_calibrated text,
        transcription_data=None (plain-text route, no second speaker-name
        inference), cached_speaker_count handed back from the persisted
        speaker_mapping, and no calibrate_only flag."""
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(
                cache_manager,
                use_speaker_recognition=True,
                with_calibrated=True,
                with_speaker_mapping=True,
            )
            client, llm_queue = self._build_client(cache_manager, monkeypatch)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 200
            body = resp.json()
            assert body["code"] == 202

            llm_task = llm_queue.get_nowait()
            assert llm_task["processing_options"] == self._EXPECTED_OPTIONS
            assert llm_task["transcript"] == "REAL calibrated text"
            assert llm_task["transcription_data"] is None
            assert llm_task["cached_speaker_count"] == 2
            assert "calibrate_only" not in llm_task, (
                "resummarize must not set calibrate_only -- it is not a "
                "recalibration and must not hit llm_ops's preserve-summary branch"
            )

            new_task = cache_manager.get_task_by_id(body["data"]["task_id"])
            assert new_task is not None
            assert new_task["submitted_by"] == self._FAKE_USER["user_id"]
            assert new_task["processing_options"] == self._EXPECTED_OPTIONS
        finally:
            cache_manager.close()

    def test_transcript_falls_back_to_raw_transcript(self, tmp_path, monkeypatch):
        """When the original task never ran calibration (no llm_calibrated
        in the cache), the summary input falls back to the raw transcript --
        covers tasks submitted with calibrate disabled."""
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager)
            client, llm_queue = self._build_client(cache_manager, monkeypatch)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 200
            assert resp.json()["code"] == 202
            llm_task = llm_queue.get_nowait()
            assert llm_task["transcript"] == "hello transcript body"
            assert llm_task["cached_speaker_count"] is None
        finally:
            cache_manager.close()

    def test_resummarize_handoff_replaces_stale_source_stamp(self, tmp_path, monkeypatch):
        from video_transcript_api.api.services import llm_ops
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import (
            CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY, SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
            TRANSCRIPT_SOURCE_FINGERPRINT_KEY, transcript_source_fingerprint,
        )

        manager = CacheManager(str(tmp_path / "cache"))
        try:
            token = self._seed_original_task(manager, with_calibrated=True)
            variant = {"platform": "youtube", "media_id": "abc123", "use_speaker_recognition": False}
            v1 = manager.get_cache_strict(**variant, exact_variant=True)
            v1_fingerprint = transcript_source_fingerprint(v1["transcript_data"])
            with manager.stage_llm_publication(**variant, expected_files_loc=v1["lineage"]) as staged:
                manager.write_llm_artifact(staged, "summary", "Summary v1")
                manager.write_llm_status(staged, {
                    "calibration_status": "full", "summary_status": "generated",
                    CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY: v1_fingerprint,
                    SUMMARY_TRANSCRIPT_FINGERPRINT_KEY: v1_fingerprint,
                })
            raw_v2 = "New transcript body"
            v2 = manager.save_cache(
                **variant, url="https://www.youtube.com/watch?v=abc123",
                transcript_data=raw_v2, transcript_type="capswriter",
            )
            with manager.stage_llm_publication(**variant, expected_files_loc=v2["files_loc"]) as staged:
                manager.write_llm_artifact(staged, "calibrated", v1["llm_calibrated"])
                manager.write_llm_status(staged, {
                    "calibration_status": "full",
                    CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY: v1_fingerprint,
                })
            client, llm_queue = self._build_client(manager, monkeypatch)
            response = client.post("/api/resummarize", json={"view_token": token})
            assert response.status_code == 200 and response.json()["code"] == 202
            task = llm_queue.get_nowait()
            assert task["expected_files_loc"] == v2["files_loc"] != v1["files_loc"]
            assert task["transcript"] == raw_v2
            assert task[TRANSCRIPT_SOURCE_FINGERPRINT_KEY] == transcript_source_fingerprint(raw_v2)

            # Feed the actual producer payload through the existing result writer.
            monkeypatch.setattr(llm_ops, "cache_manager", manager)
            llm_ops._save_llm_results(
                **variant, task_id=task["task_id"], calibrate_only=False,
                processing_options=task["processing_options"],
                result_dict={
                    "expected_files_loc": task["expected_files_loc"],
                    "内容总结": "Summary v2",
                    "summary_status": "generated",
                    TRANSCRIPT_SOURCE_FINGERPRINT_KEY: task[TRANSCRIPT_SOURCE_FINGERPRINT_KEY],
                },
            )
            manager.update_task_status(task["task_id"], "success")
            snapshot = manager.get_cache_strict(**variant, exact_variant=True)
            assert snapshot["llm_status"][SUMMARY_TRANSCRIPT_FINGERPRINT_KEY] == transcript_source_fingerprint(raw_v2)
            assert snapshot["llm_status"][CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY] == v1_fingerprint
            response = client.post("/api/resummarize", json={"view_token": token})
            assert response.json()["data"]["status"] == "already_exists"
            assert llm_queue.empty()
        finally:
            manager.close()

    def test_summary_already_generated_returns_already_exists(self, tmp_path, monkeypatch):
        """A task whose llm_summary.txt already exists (non-empty) and whose
        llm_status.summary_status is 'generated' converges idempotently to
        code=200 already_exists without enqueuing work or consuming a slot."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            generation = cache_manager.get_cache("youtube", "abc123", exact_variant=True)["lineage"]
            cache_manager.save_llm_result(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                llm_type="summary", content="an existing summary",
            )
            cache_manager.save_llm_status(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                summary_status=SummaryStatus.GENERATED,
                expected_files_loc=generation,
            )
            full_registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            assert full_registry.try_register("llm", "occupied-slot") is True
            audit_logger = MagicMock()
            client, llm_queue = self._build_client(
                cache_manager,
                monkeypatch,
                inflight_registry=full_registry,
                audit_logger=audit_logger,
            )

            with cache_manager._get_cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                task_count_before = cursor.fetchone()[0]

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            with cache_manager._get_cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                task_count_after = cursor.fetchone()[0]

            assert resp.status_code == 200
            body = resp.json()
            assert body["code"] == 200
            assert body["data"] == {
                "view_token": view_token,
                "status": "already_exists",
            }
            assert task_count_after == task_count_before
            assert llm_queue.empty(), "already_exists response must not enqueue any llm_task"
            assert audit_logger.log_api_call.call_args_list[-1].kwargs["status_code"] == 200
        finally:
            cache_manager.close()

    def test_inflight_resummarize_coalesces_without_enqueuing_duplicate(
        self, tmp_path, monkeypatch,
    ):
        """A second POST /api/resummarize while a summary-only task is already
        in-flight must attach and return code=202 coalesced=True without
        creating another task or occupying an inflight registry slot."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            audit_logger = MagicMock()
            client, llm_queue = self._build_client(
                cache_manager,
                monkeypatch,
                inflight_registry=registry,
                audit_logger=audit_logger,
            )

            first = client.post("/api/resummarize", json={"view_token": view_token})
            assert first.status_code == 200
            first_task_id = first.json()["data"]["task_id"]

            # Registry is at capacity (1/1); coalescing still succeeds on fast path.
            second = client.post("/api/resummarize", json={"view_token": view_token})

            assert second.status_code == 200
            body = second.json()
            assert body["code"] == 202
            assert body["data"] == {
                "task_id": first_task_id,
                "view_token": view_token,
                "coalesced": True,
            }
            assert llm_queue.qsize() == 1
            last_audit = audit_logger.log_api_call.call_args_list[-1].kwargs
            assert last_audit["status_code"] == 202
            assert last_audit["task_id"] == first_task_id
        finally:
            cache_manager.close()

    def test_existing_summary_yields_to_inflight_summary_task(
        self, tmp_path, monkeypatch,
    ):
        """A live summary task wins over an already-written llm_summary.txt."""
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            client, llm_queue = self._build_client(cache_manager, monkeypatch)
            first = client.post("/api/resummarize", json={"view_token": view_token})
            assert first.status_code == 200
            first_task_id = first.json()["data"]["task_id"]
            generation = cache_manager.get_cache(
                "youtube", "abc123", exact_variant=True
            )["lineage"]
            cache_manager.save_llm_result(
                platform="youtube",
                media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                llm_type="summary",
                content="stale summary still on disk",
            )
            cache_manager.save_llm_status(
                platform="youtube",
                media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                summary_status=SummaryStatus.GENERATED,
            )

            second = client.post("/api/resummarize", json={"view_token": view_token})

            assert second.status_code == 200
            assert second.json()["code"] == 202
            assert second.json()["data"] == {
                "task_id": first_task_id,
                "view_token": view_token,
                "coalesced": True,
            }
            assert llm_queue.qsize() == 1
        finally:
            cache_manager.close()

    def test_resummarize_rechecks_status_during_admission_and_releases_slot(
        self, tmp_path, monkeypatch,
    ):
        """When summary finishes between the fast-path check and BEGIN IMMEDIATE,
        resummarize converges to code=200 already_exists and releases its
        pre-registered inflight slot."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.api.routes import task_convergence
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            audit_logger = MagicMock()
            client, llm_queue = self._build_client(
                cache_manager,
                monkeypatch,
                inflight_registry=registry,
                audit_logger=audit_logger,
            )

            with cache_manager._get_cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                task_count_before = cursor.fetchone()[0]

            call_index = 0
            original_admit = task_convergence.admit_or_converge_task

            def _complete_before_tx(**kwargs):
                nonlocal call_index
                call_index += 1
                snapshot = kwargs["cache_data"]
                variant = dict(platform="youtube", media_id="abc123", use_speaker_recognition=False)
                with cache_manager.stage_llm_publication(**variant, expected_files_loc=snapshot["lineage"]) as staged:
                    cache_manager.write_llm_artifact(staged, "summary", "freshly generated summary")
                    cache_manager.write_llm_status(staged, {"summary_status": SummaryStatus.GENERATED})
                current = cache_manager.get_cache(**variant, exact_variant=True)
                assert current["files_loc"] != snapshot["files_loc"]
                assert current["lineage"] == snapshot["lineage"]
                assert not snapshot.get("llm_summary")
                return original_admit(**kwargs)

            monkeypatch.setattr(task_convergence, "admit_or_converge_task", _complete_before_tx)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            with cache_manager._get_cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                task_count_after = cursor.fetchone()[0]

            assert call_index == 1
            assert resp.status_code == 200
            assert resp.json()["code"] == 200
            assert resp.json()["data"] == {
                "view_token": view_token,
                "status": "already_exists",
            }
            assert task_count_after == task_count_before
            assert llm_queue.empty()
            assert registry.try_register("llm", "probe-after-resum-ready") is True
            assert audit_logger.log_api_call.call_args_list[-1].kwargs["status_code"] == 200
        finally:
            cache_manager.close()

    def test_resummarize_coalesces_inflight_task_created_during_admission(
        self, tmp_path, monkeypatch,
    ):
        """When another resummarize wins BEGIN IMMEDIATE first, the second
        caller attaches with code=202 coalesced=True and releases its slot."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.api.routes import task_convergence
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            audit_logger = MagicMock()
            client, llm_queue = self._build_client(
                cache_manager,
                monkeypatch,
                inflight_registry=registry,
                audit_logger=audit_logger,
            )
            racing_task_id = "task-resum-racing-winner"

            def _simulate_racing_summary(cursor, token):
                return racing_task_id

            monkeypatch.setattr(
                task_convergence, "find_inflight_summary_task", _simulate_racing_summary
            )

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 200
            assert resp.json()["code"] == 202
            assert resp.json()["data"] == {
                "task_id": racing_task_id,
                "view_token": view_token,
                "coalesced": True,
            }
            assert llm_queue.empty()
            assert registry.try_register("llm", "probe-after-resum-coalesce") is True
            last_audit = audit_logger.log_api_call.call_args_list[-1].kwargs
            assert last_audit["status_code"] == 202
            assert last_audit["task_id"] == racing_task_id
        finally:
            cache_manager.close()

    def test_resummarize_allows_language_mismatch_and_converges_when_matching(
        self, tmp_path, monkeypatch,
    ):
        """An existing zh-CN summary must still be regenerable when server
        language is switched to en, and converge to already_exists when matching."""
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus
        from video_transcript_api.utils.logging.logger import load_config

        config = load_config()
        had_key = "language" in config
        original_language = config.get("language")
        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            generation = cache_manager.get_cache("youtube", "abc123", exact_variant=True)["lineage"]
            cache_manager.save_llm_result(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                llm_type="summary", content="existing zh summary",
            )
            cache_manager.save_llm_status(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                summary_status=SummaryStatus.GENERATED,
                artifact_provenance={
                    "schema_version": "artifact-provenance-v1",
                    "layers": {"summary": {"language": "zh-CN"}},
                },
            )
            client, llm_queue = self._build_client(cache_manager, monkeypatch)

            config["language"] = "en"
            mismatch_resp = client.post("/api/resummarize", json={"view_token": view_token})
            assert mismatch_resp.status_code == 200
            mismatch_body = mismatch_resp.json()
            assert mismatch_body["code"] == 202
            assert mismatch_body["data"].get("coalesced") is not True
            assert llm_queue.qsize() == 1
            llm_queue.get_nowait()
            cache_manager.update_task_status(
                mismatch_body["data"]["task_id"],
                "success",
                platform="youtube",
                media_id="abc123",
            )

            config["language"] = "zh-CN"
            matched_resp = client.post("/api/resummarize", json={"view_token": view_token})
            assert matched_resp.status_code == 200
            assert matched_resp.json()["code"] == 200
            assert matched_resp.json()["data"] == {
                "view_token": view_token,
                "status": "already_exists",
            }
            assert llm_queue.empty()
        finally:
            if had_key:
                config["language"] = original_language
            else:
                config.pop("language", None)
            cache_manager.close()

    def test_summary_failed_is_allowed(self, tmp_path, monkeypatch):
        """The actual repair scenario: summary_status=failed (or a leftover
        empty summary file) must pass the pre-check and be enqueued."""
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            cache_manager.save_llm_status(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                summary_status=SummaryStatus.FAILED,
                expected_files_loc=cache_manager.get_cache("youtube", "abc123", exact_variant=True)["files_loc"],
            )
            client, llm_queue = self._build_client(cache_manager, monkeypatch)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 200
            assert resp.json()["code"] == 202
            assert llm_queue.qsize() == 1
        finally:
            cache_manager.close()

    def test_llm_queue_full_returns_503_and_marks_task_failed(
        self, tmp_path, monkeypatch,
    ):
        """Mirrors TestRecalibrateQueueBackpressure: put_nowait raising
        queue.Full must return 503 AND CAS the already-inserted task row to
        failed -- otherwise the client polls a task_id no worker will ever
        pick up."""
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.task_status import TaskStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager)
            monkeypatch.setattr(
                cache_manager, "generate_task_id", lambda: "task-resum-full"
            )

            full_llm_queue = queue.Queue(maxsize=1)
            full_llm_queue.put_nowait({"placeholder": True})

            client, _ = self._build_client(
                cache_manager, monkeypatch, llm_queue=full_llm_queue,
            )

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 503

            new_task = cache_manager.get_task_by_id("task-resum-full")
            assert new_task is not None, "the raw INSERT must still have created the task row"
            assert new_task["status"] == TaskStatus.FAILED
            assert "LLM 队列已满" in (new_task.get("error_message") or "")
            snapshot = new_task.get("terminal_snapshot")
            assert snapshot is not None, "failed terminal write must carry a snapshot"
            assert snapshot["status"] == TaskStatus.FAILED
        finally:
            cache_manager.close()

    def test_registry_full_returns_503_without_inserting_task_row(
        self, tmp_path, monkeypatch,
    ):
        """Mirrors TestRecalibrateInflightRegistryAdmission: registry-full
        rejection happens before the raw INSERT -- no task row may exist for
        the would-be task_id."""
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.api.context import _InflightTaskRegistry

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager)
            monkeypatch.setattr(
                cache_manager, "generate_task_id", lambda: "task-resum-registry-full"
            )

            full_registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            full_registry.try_register("llm", "already-in-flight")

            client, _ = self._build_client(
                cache_manager, monkeypatch, inflight_registry=full_registry,
            )

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 503
            assert cache_manager.get_task_by_id("task-resum-registry-full") is None
            assert full_registry.try_register("llm", "still-full") is False
        finally:
            cache_manager.close()

    def test_full_registry_still_converges_existing_summary(
        self, tmp_path, monkeypatch,
    ):
        """Capacity exhaustion must not turn a ready summary into HTTP 503."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.llm_status import SummaryStatus

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            generation = cache_manager.get_cache(
                "youtube", "abc123", exact_variant=True
            )["lineage"]
            cache_manager.save_llm_result(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                llm_type="summary", content="an existing summary",
            )
            cache_manager.save_llm_status(
                platform="youtube", media_id="abc123",
                use_speaker_recognition=False,
                expected_files_loc=generation,
                summary_status=SummaryStatus.GENERATED,
            )
            full_registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            assert full_registry.try_register("llm", "occupied-slot") is True
            client, llm_queue = self._build_client(
                cache_manager, monkeypatch, inflight_registry=full_registry,
            )

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 200
            assert resp.json()["code"] == 200
            assert resp.json()["data"]["status"] == "already_exists"
            assert llm_queue.empty()
            assert full_registry.try_register("llm", "still-full-after-ready") is False
        finally:
            cache_manager.close()

    def test_insert_failure_releases_registered_slot(self, tmp_path, monkeypatch):
        """INSERT failure after try_register must not keep the LLM slot."""
        from video_transcript_api.api.context import _InflightTaskRegistry
        from video_transcript_api.cache.cache_manager import CacheManager

        cache_manager = CacheManager(str(tmp_path / "cache"))
        try:
            view_token = self._seed_original_task(cache_manager, with_calibrated=True)
            registry = _InflightTaskRegistry({"transcription": 1, "llm": 1})
            client, llm_queue = self._build_client(
                cache_manager, monkeypatch, inflight_registry=registry,
            )

            class _FailingCursor(sqlite3.Cursor):
                def execute(self, sql, *args):
                    statement = sql if isinstance(sql, str) else ""
                    if statement.lstrip().upper().startswith("INSERT INTO TASK_STATUS"):
                        raise RuntimeError("injected summary insert failure")
                    return sqlite3.Cursor.execute(self, sql, *args)

            class _FailingConnection(sqlite3.Connection):
                def cursor(self, *args, **kwargs):
                    return sqlite3.Connection.cursor(self, factory=_FailingCursor)

            def _failing_connection():
                connection = sqlite3.connect(
                    str(cache_manager.db_path), factory=_FailingConnection
                )
                connection.row_factory = sqlite3.Row
                return connection

            monkeypatch.setattr(cache_manager, "_get_connection", _failing_connection)

            resp = client.post("/api/resummarize", json={"view_token": view_token})

            assert resp.status_code == 500
            assert llm_queue.empty()
            assert registry.try_register("llm", "probe-after-insert-failure") is True
        finally:
            cache_manager.close()


class TestResummarizeOwnership:
    """Mirrors TestRecalibrateOwnership: resummarize also creates a new
    task, burns LLM quota and overwrites the shared summary artifact, so a
    publicly shared view_token must not be enough -- only the original
    task's authoritative submitter may trigger it (fail-closed)."""

    def _seed_original_task(self, cache_manager, *, submitted_by):
        task_info = cache_manager.create_task(
            url="https://www.youtube.com/watch?v=owner-task",
            platform="youtube",
            media_id="owner-task",
            submitted_by=submitted_by,
        )
        cache_manager.save_cache(
            platform="youtube",
            url="https://www.youtube.com/watch?v=owner-task",
            media_id="owner-task",
            use_speaker_recognition=False,
            transcript_data="hello transcript body",
            transcript_type="capswriter",
            title="Demo title",
            author="Demo author",
            description="demo description",
        )
        return task_info

    def _make_backends(self, tmp_path):
        from video_transcript_api.cache.cache_manager import CacheManager
        from video_transcript_api.utils.logging.audit_logger import AuditLogger

        cache_manager = CacheManager(str(tmp_path / "cache"))
        audit_logger = AuditLogger(db_path=str(tmp_path / "audit.db"))
        return cache_manager, audit_logger

    def _build_client(self, cache_manager, audit_logger, monkeypatch, *, user_id):
        from video_transcript_api.api.services.transcription import verify_token
        from video_transcript_api.api.routes import tasks as tasks_route
        import video_transcript_api.api.context as context_module

        fake_llm_queue = queue.Queue(maxsize=10)
        monkeypatch.setattr(context_module, "get_llm_queue", lambda: fake_llm_queue)
        registry = context_module._InflightTaskRegistry({"transcription": 4, "llm": 4})
        monkeypatch.setattr(
            context_module, "get_inflight_registry", lambda: registry
        )

        fake_user_manager = MagicMock()
        fake_user_manager.check_permission.return_value = True
        monkeypatch.setattr(tasks_route, "user_manager", fake_user_manager)
        monkeypatch.setattr(tasks_route, "cache_manager", cache_manager)
        monkeypatch.setattr(tasks_route, "audit_logger", audit_logger)

        app = FastAPI()
        app.include_router(tasks_route.router)

        async def _fake_verify_token():
            return {"user_id": user_id, "api_key": f"sk-{user_id}", "wechat_webhook": None}

        app.dependency_overrides[verify_token] = _fake_verify_token
        return TestClient(app)

    def test_cross_user_resummarize_is_rejected(self, tmp_path, monkeypatch):
        cache_manager, audit_logger = self._make_backends(tmp_path)
        try:
            task_info = self._seed_original_task(cache_manager, submitted_by="owner-user")
            client = self._build_client(
                cache_manager, audit_logger, monkeypatch, user_id="attacker-user",
            )

            resp = client.post(
                "/api/resummarize", json={"view_token": task_info["view_token"]},
            )

            assert resp.status_code == 403
        finally:
            cache_manager.close()

    def test_submitter_can_resummarize_own_task(self, tmp_path, monkeypatch):
        cache_manager, audit_logger = self._make_backends(tmp_path)
        try:
            task_info = self._seed_original_task(cache_manager, submitted_by="owner-user")
            client = self._build_client(
                cache_manager, audit_logger, monkeypatch, user_id="owner-user",
            )

            resp = client.post(
                "/api/resummarize", json={"view_token": task_info["view_token"]},
            )

            assert resp.status_code == 200
            assert resp.json()["code"] == 202
        finally:
            cache_manager.close()
