"""Wallclock cap for in-flight registered tasks (#350 / #337 CE-1).

Hung LLM/transcription work stays in the process registry until its future
completes. Periodic reconcile previously excluded every registered id, so a
never-returning call leaked the slot forever. These tests drive the real
registry, the production wallclock helper, and CacheManager SQLite rows.
Console output: English only.
"""
import concurrent.futures
import datetime
import importlib
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from video_transcript_api.api.context import (
    RuntimeContext, _InflightTaskRegistry, publish_inflight_result,
    run_inflight_with_runtime, validate_config,
)
from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import (
    MAX_EXPECTED_TASK_DURATION_SECONDS,
    RUNTIME_RECONCILE_GRACE_SECONDS,
    CacheManager,
)
from video_transcript_api.utils.task_status import TaskStatus

from tests.unit.test_inflight_registry import _minimal_config

app_module = importlib.import_module("src.video_transcript_api.api.app")


def _registry(transcription: int = 1, llm: int = 1) -> _InflightTaskRegistry:
    return _InflightTaskRegistry({"transcription": transcription, "llm": llm})


def _cache(tmp_path: Path) -> CacheManager:
    return CacheManager(
        cache_dir=str(tmp_path / "cache"), db_path=str(tmp_path / "cache.db"),
    )


def _calibrating(cm: CacheManager, url: str) -> str:
    task_id = cm.create_task(url=url)["task_id"]
    cm.update_task_status(task_id, TaskStatus.CALIBRATING)
    return task_id


def _backdate(cm: CacheManager, task_id: str, *, older_than: float) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    created = (now - datetime.timedelta(seconds=older_than)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    with cm._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET created_at = ? WHERE task_id = ?",
            (created, task_id),
        )


def _fail_wallclock(cm, registry, *, now: float, max_wallclock: float):
    return app_module.fail_inflight_wallclock_exceeded(
        cm, registry, MagicMock(),
        max_wallclock_seconds=max_wallclock, now=now,
    )


def _reconcile_pair(cm, registry, *, now_mono: float, now_dt, max_wallclock: float):
    n_wall = _fail_wallclock(cm, registry, now=now_mono, max_wallclock=max_wallclock)
    n_orphan = cm.reconcile_runtime_orphaned_tasks(
        exclude_task_ids=registry.all_task_ids(), now=now_dt,
    )
    return n_wall, n_orphan


class TestInflightRegistryWallclock:
    def test_not_started_is_never_overdue(self):
        registry = _registry()
        registry.try_register("llm", "t1")
        assert registry.overdue_entries(0, now=10**9) == []

    def test_boundary_is_strict_greater_than(self):
        registry = _registry()
        registry.try_register("llm", "t1")
        registry.mark_started("llm", "t1", now=0.0)
        limit = MAX_EXPECTED_TASK_DURATION_SECONDS
        assert registry.overdue_entries(limit, now=float(limit)) == []
        assert registry.overdue_entries(limit, now=float(limit) + 0.1) == [
            ("llm", "t1")
        ]

    def test_mark_started_first_call_wins(self):
        registry = _registry()
        registry.try_register("llm", "t1")
        registry.mark_started("llm", "t1", now=100.0)
        registry.mark_started("llm", "t1", now=500.0)
        registry.register_internal("llm", "t1")
        assert registry.overdue_entries(50, now=140.0) == []
        assert registry.overdue_entries(50, now=160.0) == [("llm", "t1")]

    def test_worker_records_start_only_after_executor_queue(self, tmp_path):
        runtime = RuntimeContext(_minimal_config(tmp_path, queue_size=1))
        registry = runtime.inflight_registry
        assert registry.try_register("transcription", "t1") is True
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            blocker = concurrent.futures.Future()
            pool.submit(blocker.result, timeout=5)
            future = pool.submit(
                run_inflight_with_runtime, runtime, "transcription", "t1",
                registry.overdue_entries, 0,
            )
            runtime.track_future(future, task_id="t1")
            try:
                assert registry.overdue_entries(0, now=10**9) == []
            finally:
                blocker.set_result(None)
            assert future.result(timeout=5) == [("transcription", "t1")]
        assert registry.overdue_entries(0, now=10**9) == []


class TestWallclockReconcileSqlite:
    def test_missing_task_row_is_not_a_wallclock_failure_and_does_not_publish(self, tmp_path):
        cm = _cache(tmp_path)
        runtime = RuntimeContext(_minimal_config(tmp_path))
        artifact = tmp_path / "result.txt"
        with pytest.raises(RuntimeError, match=r"^TASK-ROW-MISSING:"):
            run_inflight_with_runtime(
                runtime, "llm", "missing", publish_inflight_result,
                cm, "missing", lambda: artifact.write_bytes(b"unpublished result"),
            )
        assert not artifact.exists()

    def test_overdue_cas_failed_releases_slot_and_admits_new(self, tmp_path):
        cm = _cache(tmp_path)
        registry = _registry(llm=1)
        task_id = _calibrating(cm, "https://example.com/hang")
        registry.register_internal("llm", task_id)
        registry.mark_started("llm", task_id, now=0.0)
        assert registry.try_register("llm", "fresh") is False

        now_dt = datetime.datetime.now(datetime.timezone.utc)
        n_wall, n_orphan = _reconcile_pair(
            cm, registry,
            now_mono=float(MAX_EXPECTED_TASK_DURATION_SECONDS) + 1.0,
            now_dt=now_dt,
            max_wallclock=float(MAX_EXPECTED_TASK_DURATION_SECONDS),
        )

        row = cm.get_task_by_id(task_id)
        assert n_wall == 1
        assert n_orphan == 0
        assert row["status"] == "failed"
        assert app_module.TASK_WALLCLOCK_EXCEEDED in (row["error_message"] or "")
        assert registry.size("llm") == 0
        assert registry.try_register("llm", "fresh") is True
        registry.mark_started("llm", "fresh", now=0.0)
        assert registry.overdue_entries(
            MAX_EXPECTED_TASK_DURATION_SECONDS, now=1.0,
        ) == []

    def test_late_success_does_not_overwrite_or_notify_success(self, tmp_path, monkeypatch):
        from tests.integration.test_llm_stage_terminal_state import _llm_task

        cm = _cache(tmp_path)
        runtime = RuntimeContext(_minimal_config(tmp_path))
        runtime.inflight_registry = registry = _registry()
        task_id = _calibrating(cm, "https://example.com/late")
        task = _llm_task(task_id)
        generation = cm.save_cache(
            platform="youtube", media_id="vid1", url=task["url"],
            transcript_data="Original", transcript_type="capswriter", use_speaker_recognition=False,
        )["files_loc"]
        task["expected_files_loc"] = generation
        artifact = cm.cache_dir / generation / "llm_calibrated.txt"
        artifact.write_bytes(b"Previous result")
        arrived, release = threading.Event(), threading.Event()

        def process(**_kwargs):
            arrived.set()
            assert release.wait(5)
            return {"calibrated_text": "Late result"}

        monkeypatch.setattr(llm_ops, "llm_coordinator", MagicMock(process=process))
        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        monkeypatch.setattr(llm_ops, "llm_task_queue", MagicMock())
        registry.register_internal("llm", task_id)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            late = pool.submit(run_inflight_with_runtime, runtime, "llm", task_id, llm_ops._handle_llm_task, task)
            try:
                assert arrived.wait(5)
                assert _fail_wallclock(cm, registry, now=10**9, max_wallclock=60) == 1
                assert registry.try_register("llm", "fresh")
                fresh = pool.submit(run_inflight_with_runtime, runtime, "llm", "fresh", registry.size, "llm")
                assert fresh.result(timeout=5) == 1
                assert not late.done()
            finally:
                release.set()
            late.result(timeout=5)

        assert artifact.read_bytes() == b"Previous result"
        assert cm.update_task_status(task_id, TaskStatus.SUCCESS) is False
        row = cm.get_task_by_id(task_id)
        assert row["status"] == "failed"
        assert app_module.TASK_WALLCLOCK_EXCEEDED in (row["error_message"] or "")
        notifs = [
            n for n in cm.list_unattempted_terminal_notifications(limit=20)
            if n["task_id"] == task_id
        ]
        assert [n["status"] for n in notifs] == ["failed"]

    @pytest.mark.parametrize("stage, has_speaker", [
        ("speaker_inference", True), ("key_info", True), ("key_info", False),
    ])
    def test_late_coordinator_cache_writes_are_rejected(self, tmp_path, monkeypatch, stage, has_speaker):
        from types import SimpleNamespace

        from video_transcript_api.api.app import fail_inflight_wallclock_exceeded as sweep
        from tests.integration.test_llm_stage_terminal_state import _llm_task

        runtime = RuntimeContext(_minimal_config(tmp_path))
        runtime.start()
        try:
            cm = runtime.cache_manager
            task_id = _calibrating(cm, "https://example.com/v1")
            dialogs = [{"speaker": "Speaker1", "text": "I'm Alice.", "start_time": 0.0}]
            task = _llm_task(task_id)
            task.update(use_speaker_recognition=has_speaker, transcription_data=dialogs if has_speaker else None,
                        processing_options={"calibrate": not has_speaker, "summarize": False, "chapters": False})
            generation = cm.save_cache(
                platform="youtube", media_id="vid1", url=task["url"],
                transcript_data={"segments": dialogs}, transcript_type="funasr",
                use_speaker_recognition=True,
            )["files_loc"]
            task["expected_files_loc"] = generation
            cm.save_speaker_mapping("youtube", "vid1", {
                "mapping": {"Speaker1": "Previous"}, "low_confidence": [],
                "meta": {"Speaker1": {"name": "Previous", "confidence": 0.9, "applied": True}},
            }, input_fingerprint="previous-input", speakers=["Speaker1"],
                expected_files_loc=generation, use_speaker_recognition=True)
            active = cm.get_cache("youtube", "vid1", use_speaker_recognition=True, exact_variant=True)
            assert active["lineage"] == generation and active["files_loc"] != generation
            mapping = Path(active["file_path"]) / "speaker_mapping.json"
            previous = mapping.read_bytes()
            arrived, release = threading.Event(), threading.Event()

            def call(*, task_type, **_kwargs):
                if task_type == stage:
                    arrived.set()
                    assert release.wait(5)
                    return SimpleNamespace(structured_output={
                        "names": ["Alice"], "speaker_mapping": {"Speaker1": "Alice"},
                    })
                # No earlier key-info result to publish in the speaker-inference case.
                raise TimeoutError(f"No response for {task_type}")

            monkeypatch.setattr(runtime.llm_coordinator.llm_client, "call", call)
            runtime.inflight_registry.register_internal("llm", task_id)
            runtime.llm_queue.put(task)
            late = runtime.llm_executor.submit(
                run_inflight_with_runtime, runtime, "llm", task_id,
                llm_ops._handle_llm_task, runtime.llm_queue.get(),
            )
            try:
                assert arrived.wait(5)
                assert sweep(cm, runtime.inflight_registry, runtime.logger, now=10**9, max_wallclock_seconds=60) == 1
            finally:
                release.set()
            late.result(timeout=5)
            assert cm.get_cache("youtube", "vid1", use_speaker_recognition=True, exact_variant=True)["files_loc"] == active["files_loc"]
            assert mapping.read_bytes() == previous
            assert not list(cm.cache_dir.rglob("key_info.json"))
            row = cm.get_task_by_id(task_id)
            assert row["status"] == "failed"
            assert row["error_message"].startswith(app_module.TASK_WALLCLOCK_EXCEEDED + ":")
            assert [n[0] for n in cm._get_connection().execute("SELECT status FROM task_terminal_notifications")] == ["failed"]
        finally:
            runtime.close()

    def test_under_wallclock_registered_task_is_not_killed(self, tmp_path):
        cm = _cache(tmp_path)
        registry = _registry()
        task_id = _calibrating(cm, "https://example.com/long")
        registry.register_internal("llm", task_id)
        registry.mark_started("llm", task_id, now=0.0)
        _backdate(cm, task_id, older_than=RUNTIME_RECONCILE_GRACE_SECONDS + 60)
        now_dt = datetime.datetime.now(datetime.timezone.utc)

        n_wall, n_orphan = _reconcile_pair(
            cm, registry,
            now_mono=float(MAX_EXPECTED_TASK_DURATION_SECONDS),
            now_dt=now_dt,
            max_wallclock=float(MAX_EXPECTED_TASK_DURATION_SECONDS),
        )

        assert n_wall == 0
        assert n_orphan == 0
        assert cm.get_task_by_id(task_id)["status"] == "calibrating"
        assert task_id in registry.all_task_ids()

    def test_unregistered_orphan_still_converges_via_grace(self, tmp_path):
        cm = _cache(tmp_path)
        registry = _registry()
        task_id = _calibrating(cm, "https://example.com/orphan")
        _backdate(cm, task_id, older_than=RUNTIME_RECONCILE_GRACE_SECONDS + 60)
        now_dt = datetime.datetime.now(datetime.timezone.utc)

        n_wall, n_orphan = _reconcile_pair(
            cm, registry,
            now_mono=10**9,
            now_dt=now_dt,
            max_wallclock=float(MAX_EXPECTED_TASK_DURATION_SECONDS),
        )

        assert n_wall == 0
        assert n_orphan == 1
        assert cm.get_task_by_id(task_id)["status"] == "failed"
        assert app_module.TASK_WALLCLOCK_EXCEEDED not in (
            cm.get_task_by_id(task_id)["error_message"] or ""
        )


class TestMaintenanceWiresWallclock:
    def test_wallclock_write_error_logs_and_retries_next_cycle(self, monkeypatch, tmp_path):
        from tests.cache.test_periodic_maintenance import _StopLoop

        cm = _cache(tmp_path)
        task_id = _calibrating(cm, "https://example.com/locked")
        runtime = RuntimeContext(_minimal_config(tmp_path))
        registry = runtime.inflight_registry
        registry.register_internal("llm", task_id)
        registry.mark_started("llm", task_id, now=0.0)
        cm._get_connection().execute("PRAGMA busy_timeout = 0")
        lock = sqlite3.connect(str(cm.db_path), timeout=0)
        lock.execute("BEGIN IMMEDIATE")
        audit = MagicMock()
        logger = MagicMock()
        monkeypatch.setattr(app_module, "get_cache_manager", lambda: cm)
        monkeypatch.setattr(app_module, "get_audit_logger", lambda: audit)
        monkeypatch.setattr(app_module, "get_logger", lambda: logger)
        monkeypatch.setattr(app_module, "get_runtime", lambda: runtime)
        monkeypatch.setattr(cm, "cleanup_expired_local_upload_receiving", lambda *_a, **_kw: 0)
        first_cycle = []

        async def sleep(_seconds):
            if not first_cycle:
                first_cycle.append((cm.get_task_by_id(task_id)["status"], registry.size("llm")))
                lock.rollback()
                return
            raise _StopLoop()

        monkeypatch.setattr(app_module.asyncio, "sleep", sleep)
        try:
            with pytest.raises(_StopLoop):
                app_module.asyncio.run(app_module._periodic_maintenance({
                    "concurrent": {"task_wallclock_seconds": 1},
                    "storage": {"task_status_retention_days": 0, "audit_log_retention_days": 0},
                }))
        finally:
            lock.close()

        assert first_cycle == [("calibrating", 1)]
        assert cm.get_task_by_id(task_id)["status"] == "failed"
        assert registry.size("llm") == 0
        logger.exception.assert_called_once()
        with cm._get_cursor() as cursor:
            snapshot = cursor.execute(
                "SELECT status FROM task_audit_snapshots WHERE task_id=?", (task_id,),
            ).fetchone()
            assert tuple(snapshot) == ("failed",)
        audit.cleanup_old_logs.assert_not_called()
        cm.close()

    def test_maintenance_runs_wallclock_before_orphan_reconcile(self, monkeypatch, tmp_path):
        from tests.cache.test_periodic_maintenance import (
            _FakeRuntimeForMaintenance,
            _build_fake_managers,
            _run_one_maintenance_pass,
        )

        cache_manager, audit_logger = _build_fake_managers()
        cache_manager.reconcile_runtime_orphaned_tasks.return_value = 0
        order = []

        def fake_wallclock(*_a, **kwargs):
            order.append(("wallclock", kwargs.get("max_wallclock_seconds")))
            return 0

        def fake_reconcile(*_a, **kwargs):
            order.append(("reconcile", kwargs.get("exclude_task_ids")))
            return 0

        monkeypatch.setattr(
            app_module, "fail_inflight_wallclock_exceeded", fake_wallclock,
        )
        cache_manager.reconcile_runtime_orphaned_tasks.side_effect = fake_reconcile
        runtime = _FakeRuntimeForMaintenance()

        config = validate_config(_minimal_config(tmp_path))
        assert config["concurrent"]["task_wallclock_seconds"] == 86400
        config["concurrent"]["task_wallclock_seconds"] = 80000
        _run_one_maintenance_pass(monkeypatch, validate_config(config), cache_manager, audit_logger, runtime=runtime)

        assert order[0] == ("wallclock", 80000)
        assert order[1][0] == "reconcile"
