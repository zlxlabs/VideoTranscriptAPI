"""RuntimeContext start/stop with the prioritized LLM queue.

Console output is ASCII English only.
"""

import os
import subprocess
import sys
import threading
import time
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


def _run_import(script: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(PROJECT_ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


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
    from video_transcript_api.api.context import RuntimeContext
    from video_transcript_api.api.services.fast_track import (
        PRIORITY_BACKFILL,
        PrioritizedLLMQueue,
    )

    runtime = RuntimeContext(_minimal_config(tmp_path))
    runtime.start()
    assert isinstance(runtime.llm_queue, PrioritizedLLMQueue)

    normal = {"task_id": "normal-1"}
    backfill = {"task_id": "backfill-1", "queue_priority": PRIORITY_BACKFILL}
    runtime.llm_queue.put_nowait(backfill)
    runtime.llm_queue.put_nowait(normal)

    seen = []

    def consume():
        while True:
            item = runtime.llm_queue.get()
            runtime.llm_queue.task_done()
            seen.append(item)
            if item is None:
                return

    thread = threading.Thread(target=consume, name="llm-sentinel-test", daemon=True)
    runtime.llm_thread = thread
    thread.start()

    deadline = time.monotonic() + 5
    while len(seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [item["task_id"] for item in seen] == ["normal-1", "backfill-1"]

    assert runtime.close() is True
    thread.join(timeout=5)
    assert thread.is_alive() is False
    assert seen[-1] is None
    assert runtime.closed is True
