"""RuntimeContext start/stop with the prioritized LLM queue.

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
    tmp_path: Path, busy_lock_value: str | None
) -> subprocess.CompletedProcess[str]:
    """Start the real FastAPI lifespan (create_app + TestClient) in a bare process.

    ``busy_lock_value`` None means the variable is absent from the child env.
    """
    import json

    config_file = tmp_path / "probe-config.json"
    config_file.write_text(json.dumps(_minimal_config(tmp_path)), encoding="utf-8")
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


def test_context_and_fast_track_import_without_a_cycle():
    forward = _run_import(
        "import video_transcript_api.api.context as context\n"
        "from video_transcript_api.api.services.fast_track import PrioritizedLLMQueue\n"
        "import queue\n"
        "legacy = context.get_llm_queue()\n"
        "assert isinstance(legacy, PrioritizedLLMQueue)\n"
        "assert isinstance(legacy, queue.Queue)\n"
        "assert context.get_llm_queue() is legacy\n"
        "print('import-ok')\n"
    )
    assert forward.returncode == 0, forward.stderr
    assert "import-ok" in forward.stdout

    reverse = _run_import(
        "import video_transcript_api.api.services as services\n"
        "import video_transcript_api.api.context as context\n"
        "from video_transcript_api.api.services.fast_track import PrioritizedLLMQueue\n"
        "assert services.process_llm_queue.__name__ == 'process_llm_queue'\n"
        "assert context.RuntimeContext.__name__ == 'RuntimeContext'\n"
        "assert PrioritizedLLMQueue.__name__ == 'PrioritizedLLMQueue'\n"
        "print('import-ok')\n"
    )
    assert reverse.returncode == 0, reverse.stderr
    assert "import-ok" in reverse.stdout


def test_runtime_start_stop_drains_priority_order_then_shutdown_sentinel(tmp_path):
    """Only this thread calls get() on llm_queue.

    close() enqueues the shutdown sentinel; the same thread drains it
    afterwards. No background consumer shares the queue.
    """
    from video_transcript_api.api.context import RuntimeContext
    from video_transcript_api.api.services.fast_track import (
        PRIORITY_BACKFILL,
        PrioritizedLLMQueue,
    )

    runtime = RuntimeContext(_minimal_config(tmp_path))
    runtime.start()
    try:
        assert isinstance(runtime.llm_queue, PrioritizedLLMQueue)
        assert runtime.llm_thread is None

        runtime.llm_queue.put_nowait(
            {"task_id": "backfill-1", "queue_priority": PRIORITY_BACKFILL}
        )
        runtime.llm_queue.put_nowait({"task_id": "normal-1"})

        first = runtime.llm_queue.get_nowait()
        runtime.llm_queue.task_done()
        second = runtime.llm_queue.get_nowait()
        runtime.llm_queue.task_done()
        assert first["task_id"] == "normal-1"
        assert second["task_id"] == "backfill-1"
        assert runtime.llm_queue.unfinished_tasks == 0

        assert runtime.close() is True
        assert runtime.llm_queue.get_nowait() is None
        runtime.llm_queue.task_done()
        assert runtime.closed is True
    finally:
        if not runtime.closed:
            runtime.close()
