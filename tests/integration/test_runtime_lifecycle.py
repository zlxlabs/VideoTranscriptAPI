"""RuntimeContext lifespan and queue lifecycle tests.

Console output is ASCII English only.
"""

import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _minimal_config(tmp_path: Path) -> dict:
    return {
        "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "token-ok"},
        "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "web": {"base_url": "http://localhost:8000"},
        "llm": {
            "api_key": "test-llm-key",
            "base_url": "http://127.0.0.1:1/v1",
            "calibrate_model": "test-calibrate-model",
            "summary_model": "test-summary-model",
        },
        "log": {"file": str(tmp_path / "app.log")},
    }


def _run_import(
    script: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(PROJECT_ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra_env is not None:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_lifespan_probe(
    tmp_path: Path, busy_lock_value: str | None, *, config: dict | None = None,
) -> subprocess.CompletedProcess[str]:
    """Start the real FastAPI lifespan (create_app + TestClient) in a bare process.

    ``busy_lock_value`` None means the variable is absent from the child env.
    """
    import json

    config_file = tmp_path / "probe-config.json"
    if config is None:
        config = _minimal_config(tmp_path)
    config_file.write_text(json.dumps(config), encoding="utf-8")
    script = (
        "import json\n"
        "from fastapi.testclient import TestClient\n"
        "from video_transcript_api.api.app import create_app\n"
        f"config = json.loads(open({str(config_file)!r}).read())\n"
        "app = create_app(config_loader=lambda: config, start_background=False)\n"
        "with TestClient(app) as client:\n"
        "    assert client.get('/livez').status_code == 200\n"
        "print('lifespan-started')\n"
    )
    extra_env = {"VTAPI_CONFIG": str(config_file)}
    if busy_lock_value is not None:
        extra_env["VTA_BUSY_LOCK_PATH"] = busy_lock_value
    return _run_import(script, extra_env)


def _isolated_probe_dir(root: Path, key: str) -> Path:
    probe_dir = root / key
    probe_dir.mkdir(parents=True, exist_ok=False)
    return probe_dir


_TEST_PROBE_KEYS: dict[str, tuple[str, ...]] = {
    "test_busy_lock_posture_missing_or_empty_fails_the_real_lifespan": (
        "missing",
        "empty",
    ),
    "test_busy_lock_posture_existing_path_starts_the_real_lifespan": ("existing",),
    "test_busy_lock_posture_disabled_starts_and_warns_once": ("disabled",),
    "test_busy_lock_posture_unusable_path_fails_the_real_lifespan": ("unusable",),
    "test_busy_lock_posture_near_miss_spelling_fails_the_real_lifespan": (
        "near_miss",
    ),
    "test_lifespan_starts_with_retired_async_calibration_enabled": (
        "retired_async_calibration",
    ),
    "test_context_and_services_import_without_a_cycle": (
        "import_forward",
        "import_reverse",
    ),
}


@pytest.fixture(scope="module")
def _bare_process_probes(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, subprocess.CompletedProcess[str]]:
    """Run only the selected independent bare-process probes in parallel.

    Each probe gets its own isolated subdirectory so no config, audit DB, or
    cache path is shared across concurrent subprocesses.
    """
    selected_keys = {
        key
        for item in request.session.items
        if getattr(item, "module", None) is request.module
        for key in _TEST_PROBE_KEYS.get(item.originalname, ())
    }
    if not selected_keys:
        return {}

    probe_root = tmp_path_factory.mktemp("runtime-lifecycle-probes")

    def _run_existing() -> subprocess.CompletedProcess[str]:
        existing_dir = _isolated_probe_dir(probe_root, "existing")
        lock_path = existing_dir / ".deploy-state" / "busy.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.touch()
        return _run_lifespan_probe(existing_dir, str(lock_path))

    def _run_unusable() -> subprocess.CompletedProcess[str]:
        unusable_dir = _isolated_probe_dir(probe_root, "unusable")
        return _run_lifespan_probe(
            unusable_dir, str(unusable_dir / "missing-dir" / "busy.lock")
        )

    def _run_retired_async_calibration() -> subprocess.CompletedProcess[str]:
        retired_dir = _isolated_probe_dir(probe_root, "retired_async_calibration")
        retired_config = _minimal_config(retired_dir)
        retired_config["llm"]["async_calibration_backfill"] = True
        return _run_lifespan_probe(retired_dir, "disabled", config=retired_config)

    tasks = {
        "missing": lambda: _run_lifespan_probe(
            _isolated_probe_dir(probe_root, "missing"), None
        ),
        "empty": lambda: _run_lifespan_probe(
            _isolated_probe_dir(probe_root, "empty"), ""
        ),
        "existing": _run_existing,
        "disabled": lambda: _run_lifespan_probe(
            _isolated_probe_dir(probe_root, "disabled"), "disabled"
        ),
        "unusable": _run_unusable,
        "near_miss": lambda: _run_lifespan_probe(
            _isolated_probe_dir(probe_root, "near_miss"), " disabled"
        ),
        "retired_async_calibration": _run_retired_async_calibration,
        "import_forward": lambda: _run_import(
            "import video_transcript_api.api.context as context\n"
            "import video_transcript_api.api.services as services\n"
            "assert context.get_llm_queue.__name__ == 'get_llm_queue'\n"
            "assert services.process_llm_queue.__name__ == 'process_llm_queue'\n"
            "print('import-ok')\n"
        ),
        "import_reverse": lambda: _run_import(
            "import video_transcript_api.api.services as services\n"
            "import video_transcript_api.api.context as context\n"
            "assert services.process_llm_queue.__name__ == 'process_llm_queue'\n"
            "assert context.RuntimeContext.__name__ == 'RuntimeContext'\n"
            "print('import-ok')\n"
        ),
    }

    selected_tasks = {key: tasks[key] for key in sorted(selected_keys)}
    with ThreadPoolExecutor(max_workers=min(4, len(selected_tasks))) as executor:
        futures = {key: executor.submit(fn) for key, fn in selected_tasks.items()}
        return {key: future.result() for key, future in futures.items()}


def test_busy_lock_posture_missing_or_empty_fails_the_real_lifespan(_bare_process_probes):
    """#425: no implicit lock path -- an unset or blank value aborts startup."""
    for probe_key in ("missing", "empty"):
        completed = _bare_process_probes[probe_key]
        assert completed.returncode != 0
        assert "busy-lock-config-missing" in completed.stderr
        # The startup failure must name both legal choices, not just complain.
        assert "existing deploy lock file" in completed.stderr
        assert "disabled" in completed.stderr
        assert "lifespan-started" not in completed.stdout


def test_busy_lock_posture_existing_path_starts_the_real_lifespan(_bare_process_probes):
    completed = _bare_process_probes["existing"]
    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout


def test_busy_lock_posture_disabled_starts_and_warns_once(_bare_process_probes):
    completed = _bare_process_probes["disabled"]
    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout
    combined = completed.stdout + completed.stderr
    assert combined.count("busy-lock-disabled") == 1


def test_busy_lock_posture_unusable_path_fails_the_real_lifespan(_bare_process_probes):
    completed = _bare_process_probes["unusable"]
    assert completed.returncode != 0
    assert "busy-lock-config-invalid" in completed.stderr
    assert "existing deploy lock file" in completed.stderr
    assert "disabled" in completed.stderr


def test_busy_lock_posture_near_miss_spelling_fails_the_real_lifespan(_bare_process_probes):
    """#425: only the exact literal disables the lock; " disabled" must not."""
    completed = _bare_process_probes["near_miss"]
    assert completed.returncode != 0
    assert "busy-lock-config-invalid" in completed.stderr
    assert "lifespan-started" not in completed.stdout


def test_lifespan_starts_with_retired_async_calibration_enabled(_bare_process_probes):
    completed = _bare_process_probes["retired_async_calibration"]

    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout
    combined = completed.stdout + completed.stderr
    assert combined.count("deprecated-async-calibration-backfill") == 1


def test_context_and_services_import_without_a_cycle(_bare_process_probes):
    """Import the modules in both orders without installing runtime resources."""
    forward = _bare_process_probes["import_forward"]
    assert forward.returncode == 0, forward.stderr
    assert "import-ok" in forward.stdout

    reverse = _bare_process_probes["import_reverse"]
    assert reverse.returncode == 0, reverse.stderr
    assert "import-ok" in reverse.stdout


def test_runtime_imports_legacy_audit_once_without_touching_source(tmp_path):
    from contextlib import closing

    from video_transcript_api.api.context import RuntimeContext
    from video_transcript_api.cache.cache_manager import CacheManager
    from video_transcript_api.utils.logging.audit_logger import AuditLogger

    config = _minimal_config(tmp_path)
    cache = CacheManager(config["storage"]["cache_dir"])
    with closing(sqlite3.connect(cache.db_path)) as main, main:
        main.execute("""
            INSERT INTO task_status (task_id, view_token, url, status, title)
            VALUES ('task-old', 'stale-view', 'https://example.com', 'success', 'Live title')
        """)
    cache.close()
    legacy_path = Path(config["storage"]["audit_db"])
    legacy = AuditLogger(legacy_path)
    legacy.close()
    with closing(sqlite3.connect(legacy_path)) as source:
        # Leave the committed data in WAL, as after an interrupted old process.
        source.execute("PRAGMA wal_autocheckpoint=0")
        source.executescript("""
            DROP INDEX idx_llm_usage_user_time;
            ALTER TABLE llm_usage DROP COLUMN user_id;
            INSERT INTO api_audit_logs (id, api_key_masked, endpoint, user_id, task_id, wechat_webhook)
                VALUES (17, 'legacy-key', '/api/transcribe', 'owner', 'task-old', 'webhook');
            INSERT INTO task_audit_snapshots (task_id, title, status, content_expired, observability_json)
                VALUES ('task-old', 'Archived task', 'success', 1, '{"counters":{"cache_hit":1}}');
            INSERT INTO llm_usage (id, task_id, stage, model, total_tokens, created_at)
                VALUES (21, 'task-old', 'summary', 'legacy-model', 10, '2025-07-01');
        """)
        legacy_wal = legacy_path.with_name("audit.db-wal")
        before = legacy_path.read_bytes(), legacy_wal.read_bytes()
        main_path = Path(config["storage"]["cache_dir"]) / "cache.db"
        for _ in range(2):
            runtime = RuntimeContext(config)
            runtime.start()
            try:
                assert Path(runtime.audit_logger.db_path).samefile(main_path)
                with closing(sqlite3.connect(main_path)) as main:
                    for table in ("api_audit_logs", "task_audit_snapshots", "llm_usage"):
                        columns = ", ".join(row[1] for row in source.execute(f"PRAGMA table_info({table})"))
                        expected = source.execute(f"SELECT {columns} FROM {table}").fetchall()
                        assert len(expected) == 1
                        assert main.execute(f"SELECT {columns} FROM {table}").fetchall() == expected
                    assert main.execute("SELECT user_id FROM llm_usage").fetchall() == [(None,)]
            finally:
                runtime.close()
            assert (legacy_path.read_bytes(), legacy_wal.read_bytes()) == before


def test_runtime_backfills_only_missing_legacy_terminal_snapshots_once(tmp_path):
    from contextlib import closing

    from video_transcript_api.api.context import RuntimeContext
    from video_transcript_api.cache.cache_manager import CacheManager

    config = _minimal_config(tmp_path)
    cache = CacheManager(config["storage"]["cache_dir"])
    with closing(sqlite3.connect(cache.db_path)) as main:
        main.executescript("""
            INSERT INTO task_status (task_id, view_token, url, status, terminal_snapshot)
            VALUES ('old-ok', 'live-view', 'https://example.com', 'success',
                    '{"result":{"notes_status":"generated","transcript":"not audit data"}}'),
                   ('old-failed', 'failed-view', 'https://example.com', 'failed', NULL),
                   ('old-queued', 'queued-view', 'https://example.com', 'queued', NULL);
        """)
        cache.close()
        first = RuntimeContext(config)
        first.start()
        try:
            assert main.execute("""
                SELECT task_id, status, view_token, observability_json
                FROM task_audit_snapshots ORDER BY task_id
            """).fetchall() == [
                ("old-failed", "failed", "failed-view", None),
                ("old-ok", "success", "live-view", '{"notes_status": "generated"}'),
            ]
            assert main.execute("SELECT name FROM migration_meta").fetchall() == [("legacy_terminal_snapshots",)]
            main.execute("UPDATE task_audit_snapshots SET archived_at = '2000-01-01'")
            main.commit()
        finally:
            first.close()

        # A terminal row written outside the new terminal writer must not cause a second migration.
        with main:
            main.execute("""
                INSERT INTO task_status (task_id, view_token, url, status)
                VALUES ('after-upgrade', 'later-view', 'https://example.com', 'failed')
            """)
        second = RuntimeContext(config)
        second.start()
        try:
            assert main.execute("""
                SELECT task_id, archived_at FROM task_audit_snapshots
                WHERE task_id IN ('old-ok', 'old-failed', 'after-upgrade') ORDER BY task_id
            """).fetchall() == [("old-failed", "2000-01-01"), ("old-ok", "2000-01-01")]
            assert main.execute("SELECT name FROM migration_meta").fetchall() == [("legacy_terminal_snapshots",)]
        finally:
            second.close()


def test_runtime_aborts_start_and_rolls_back_if_backfill_receipt_fails(tmp_path):
    from contextlib import closing

    from loguru import logger

    from video_transcript_api.api.context import RuntimeContext
    from video_transcript_api.cache.cache_manager import CacheManager

    config = _minimal_config(tmp_path)
    cache = CacheManager(config["storage"]["cache_dir"])
    with closing(sqlite3.connect(cache.db_path)) as main:
        main.executescript("""
            INSERT INTO task_status (task_id, view_token, url, status)
            VALUES ('old-ok', 'live-view', 'https://example.com', 'success');
            CREATE TABLE migration_meta (name TEXT PRIMARY KEY);
            CREATE TRIGGER deny_backfill_receipt BEFORE INSERT ON migration_meta
            WHEN NEW.name = 'legacy_terminal_snapshots'
            BEGIN
                SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM task_audit_snapshots WHERE task_id = 'old-ok')
                    THEN RAISE(ABORT, 'receipt attempted before snapshot') END;
                SELECT RAISE(ABORT, 'backfill receipt write failed');
            END;
        """)
        cache.close()
        runtime = RuntimeContext(config)
        messages = []
        sink = logger.add(messages.append, level="ERROR")
        try:
            with pytest.raises(sqlite3.IntegrityError, match="backfill receipt write failed"):
                runtime.start()
            assert not runtime.started
            assert any("legacy-terminal-snapshot-backfill-failed" in message for message in messages)
            assert main.execute("SELECT task_id FROM task_audit_snapshots").fetchall() == []
            assert main.execute("SELECT name FROM migration_meta").fetchall() == []
            assert main.execute("SELECT status FROM task_status WHERE task_id = 'old-ok'").fetchone() == ("success",)
        finally:
            logger.remove(sink)
            runtime.close()


def test_runtime_does_not_import_main_db_through_a_hardlink(tmp_path):
    from video_transcript_api.api.context import RuntimeContext

    config = _minimal_config(tmp_path)
    first = RuntimeContext(config)
    first.start()
    first.audit_logger.log_api_call("example-key", "owner", "/api/transcribe")
    main_path = first.cache_manager.db_path
    first.close()

    Path(config["storage"]["audit_db"]).hardlink_to(main_path)
    second = RuntimeContext(config)
    second.start()
    try:
        with second.audit_logger._get_cursor() as cursor:
            assert cursor.execute("SELECT COUNT(*) FROM api_audit_logs").fetchone() == (1,)
            assert cursor.execute("SELECT name FROM migration_meta").fetchall() == [("legacy_terminal_snapshots",)]
    finally:
        second.close()


def test_runtime_start_stop_drains_fifo_then_shutdown_sentinel(tmp_path, bind_test_runtime):
    """Only this thread calls get() on llm_queue.

    close() enqueues the shutdown sentinel; the same thread drains it
    afterwards. No background consumer shares the queue.
    """
    import queue

    from video_transcript_api.api.context import LLM_QUEUE_MAXSIZE, RuntimeContext, get_llm_queue

    runtime = RuntimeContext(_minimal_config(tmp_path))
    runtime.start()
    try:
        with bind_test_runtime(runtime):
            llm_queue = get_llm_queue()
            assert type(llm_queue) is queue.Queue
            assert llm_queue.maxsize == LLM_QUEUE_MAXSIZE
            assert get_llm_queue() is llm_queue is runtime.llm_queue
        assert runtime.llm_thread is None

        runtime.llm_queue.put_nowait({"task_id": "first"})
        runtime.llm_queue.put_nowait({"task_id": "second"})

        first = runtime.llm_queue.get_nowait()
        runtime.llm_queue.task_done()
        second = runtime.llm_queue.get_nowait()
        runtime.llm_queue.task_done()
        assert first["task_id"] == "first"
        assert second["task_id"] == "second"
        assert runtime.llm_queue.unfinished_tasks == 0

        assert runtime.close() is True
        assert runtime.llm_queue.get_nowait() is None
        runtime.llm_queue.task_done()
        assert runtime.closed is True
    finally:
        if not runtime.closed:
            runtime.close()


@pytest.mark.filterwarnings(
    "ignore:Exception in thread terminal-notify-dispatcher:pytest.PytestUnhandledThreadExceptionWarning"
)
def test_health_reports_degraded_when_terminal_notify_thread_crashes_and_livez_stays_ok(
    tmp_path, monkeypatch
):
    """#447: real lifespan starts terminal-notify-dispatcher; if list query raises and
    the thread exits without stop_event, /health turns degraded with diagnostic field,
    /livez stays 200, and orderly shutdown does not report an abnormal exit."""
    from fastapi.testclient import TestClient
    from video_transcript_api.api.app import create_app
    from video_transcript_api.api.context import bind_runtime, unbind_runtime
    from video_transcript_api.api.routes import health as health_routes
    from video_transcript_api.cache import CacheManager

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    config = _minimal_config(tmp_path)

    async def _ws_ok(url: str, name: str):
        return {"healthy": True}

    monkeypatch.setattr(health_routes, "_check_websocket_service", _ws_ok)
    monkeypatch.setattr(
        health_routes, "_check_disk_space", lambda: {"healthy": True, "free_gb": 100.0}
    )
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )
    monkeypatch.setattr(
        CacheManager,
        "list_unattempted_terminal_notifications",
        lambda self, **kwargs: (_ for _ in ()).throw(RuntimeError("simulated list query error")),
    )

    app = create_app(config_loader=lambda: config, start_background=True)
    with TestClient(app) as client:
        runtime = app.state.runtime
        assert runtime.terminal_notify_thread is not None
        runtime.terminal_notify_thread.join(timeout=5)
        assert not runtime.terminal_notify_thread.is_alive()
        assert not runtime.terminal_notify_stop_event.is_set()

        livez_resp = client.get("/livez")
        assert livez_resp.status_code == 200
        assert livez_resp.json() == {"status": "ok"}

        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        payload = health_resp.json()
        assert payload["status"] == "degraded"
        assert payload["checks"]["sqlite"]["healthy"] is True
        consumer_check = payload["checks"]["terminal_notify"]
        assert consumer_check["healthy"] is False
        assert consumer_check["state"] == "exited"
        assert consumer_check["error"] == "terminal_status_consumer_exited"

    # After orderly shutdown, stop_event is set so consumer check must not false-alarm
    token = bind_runtime(runtime)
    try:
        assert runtime.terminal_notify_stop_event.is_set()
        after_shutdown = health_routes._check_terminal_notify_consumer()
        assert after_shutdown["healthy"] is True
        assert after_shutdown["state"] == "stopped"
    finally:
        unbind_runtime(token)
