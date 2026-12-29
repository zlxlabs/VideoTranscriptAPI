"""RuntimeContext lifespan and queue lifecycle tests.

Console output is ASCII English only.
"""

import os
import subprocess
import sys
from pathlib import Path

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


def test_busy_lock_posture_missing_or_empty_fails_the_real_lifespan(tmp_path):
    """#425: no implicit lock path -- an unset or blank value aborts startup."""
    for busy_lock_value in (None, ""):
        completed = _run_lifespan_probe(tmp_path, busy_lock_value)
        assert completed.returncode != 0
        assert "busy-lock-config-missing" in completed.stderr
        # The startup failure must name both legal choices, not just complain.
        assert "existing deploy lock file" in completed.stderr
        assert "disabled" in completed.stderr
        assert "lifespan-started" not in completed.stdout


def test_busy_lock_posture_existing_path_starts_the_real_lifespan(tmp_path):
    lock_path = tmp_path / ".deploy-state" / "busy.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.touch()
    completed = _run_lifespan_probe(tmp_path, str(lock_path))
    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout


def test_busy_lock_posture_disabled_starts_and_warns_once(tmp_path):
    completed = _run_lifespan_probe(tmp_path, "disabled")
    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout
    combined = completed.stdout + completed.stderr
    assert combined.count("busy-lock-disabled") == 1


def test_busy_lock_posture_unusable_path_fails_the_real_lifespan(tmp_path):
    completed = _run_lifespan_probe(tmp_path, str(tmp_path / "missing-dir" / "busy.lock"))
    assert completed.returncode != 0
    assert "busy-lock-config-invalid" in completed.stderr
    assert "existing deploy lock file" in completed.stderr
    assert "disabled" in completed.stderr


def test_busy_lock_posture_near_miss_spelling_fails_the_real_lifespan(tmp_path):
    """#425: only the exact literal disables the lock; " disabled" must not."""
    completed = _run_lifespan_probe(tmp_path, " disabled")
    assert completed.returncode != 0
    assert "busy-lock-config-invalid" in completed.stderr
    assert "lifespan-started" not in completed.stdout


def test_lifespan_starts_with_retired_async_calibration_enabled(tmp_path):
    config = _minimal_config(tmp_path)
    config["llm"]["async_calibration_backfill"] = True

    completed = _run_lifespan_probe(tmp_path, "disabled", config=config)

    assert completed.returncode == 0, completed.stderr
    assert "lifespan-started" in completed.stdout
    combined = completed.stdout + completed.stderr
    assert combined.count("deprecated-async-calibration-backfill") == 1


def test_context_and_services_import_without_a_cycle():
    """Import the modules in both orders without installing runtime resources."""
    forward = _run_import(
        "import video_transcript_api.api.context as context\n"
        "import video_transcript_api.api.services as services\n"
        "assert context.get_llm_queue.__name__ == 'get_llm_queue'\n"
        "assert services.process_llm_queue.__name__ == 'process_llm_queue'\n"
        "print('import-ok')\n"
    )
    assert forward.returncode == 0, forward.stderr
    assert "import-ok" in forward.stdout

    reverse = _run_import(
        "import video_transcript_api.api.services as services\n"
        "import video_transcript_api.api.context as context\n"
        "assert services.process_llm_queue.__name__ == 'process_llm_queue'\n"
        "assert context.RuntimeContext.__name__ == 'RuntimeContext'\n"
        "print('import-ok')\n"
    )
    assert reverse.returncode == 0, reverse.stderr
    assert "import-ok" in reverse.stdout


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
