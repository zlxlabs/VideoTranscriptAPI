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


def test_get_user_manager_raises_runtime_user_manager_unbound_when_no_runtime_bound():
    """Calling api.context.get_user_manager without a bound RuntimeContext must fail explicitly."""
    import pytest
    from video_transcript_api.api.context import get_user_manager

    with pytest.raises(RuntimeError, match="runtime_user_manager_unbound"):
        get_user_manager()


def test_runtime_risk_control_loads_once_and_isolates_consecutive_apps(tmp_path, monkeypatch):
    """Enabled RuntimeContext loads risk words once and isolates consecutive apps."""
    from unittest.mock import MagicMock, patch
    from fastapi.testclient import TestClient
    from video_transcript_api.api.app import create_app
    from video_transcript_api.api.context import bind_runtime, unbind_runtime
    from video_transcript_api.llm import llm as llm_mod
    from video_transcript_api.utils.notifications.channel import _apply_risk_control_safe
    from video_transcript_api.utils.notifications.wechat import WechatNotifier

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )

    shared_cache = str(tmp_path / "shared_rc.txt")
    url_one = "https://fixtures.invalid/rc-one.txt"
    url_two = "https://fixtures.invalid/rc-two.txt"
    fetch_calls = []

    def fake_get(url, timeout=30, **_kwargs):
        fetch_calls.append(url)
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = "firstsecretword\n" if url == url_one else "secondsecretword\n"
        return resp

    cfg_one = _minimal_config(tmp_path / "app1")
    cfg_one["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": [url_one],
        "cache_file": shared_cache,
    }

    with patch("requests.get", side_effect=fake_get):
        app_one = create_app(config_loader=lambda: cfg_one, start_background=True)
        with TestClient(app_one):
            assert fetch_calls == [url_one]
            detector = llm_mod.get_sync_client()._sensitive_detector
            assert detector is not None
            assert "firstsecretword" in detector._words

            token = bind_runtime(app_one.state.runtime)
            try:
                assert _apply_risk_control_safe("contains firstsecretword") != "contains firstsecretword"
                assert (
                    WechatNotifier(webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1")
                    ._apply_risk_control_safe("contains firstsecretword")
                    != "contains firstsecretword"
                )
            finally:
                unbind_runtime(token)

    # Second app with risk_control disabled must not inherit app_one's snapshot.
    cfg_disabled = _minimal_config(tmp_path / "app2")
    cfg_disabled["risk_control"] = {"enabled": False}
    app_disabled = create_app(config_loader=lambda: cfg_disabled, start_background=True)
    with TestClient(app_disabled):
        assert llm_mod.get_sync_client()._sensitive_detector is None
        token = bind_runtime(app_disabled.state.runtime)
        try:
            assert _apply_risk_control_safe("contains firstsecretword") == "contains firstsecretword"
        finally:
            unbind_runtime(token)

    # Third app sharing cache_file with a new URL must fetch its own snapshot once (no first-wins).
    fetch_calls.clear()
    cfg_two = _minimal_config(tmp_path / "app3")
    cfg_two["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": [url_two],
        "cache_file": shared_cache,
    }
    with patch("requests.get", side_effect=fake_get):
        app_two = create_app(config_loader=lambda: cfg_two, start_background=True)
        with TestClient(app_two):
            assert fetch_calls == [url_two]
            detector = llm_mod.get_sync_client()._sensitive_detector
            assert detector is not None
            assert "secondsecretword" in detector._words
            assert "firstsecretword" not in detector._words

            token = bind_runtime(app_two.state.runtime)
            try:
                assert _apply_risk_control_safe("contains secondsecretword") != "contains secondsecretword"
                assert _apply_risk_control_safe("contains firstsecretword") == "contains firstsecretword"
            finally:
                unbind_runtime(token)


def test_consecutive_runtimes_isolate_terminology_risk_control_and_user_manager(tmp_path, monkeypatch):
    """E2E: consecutive RuntimeContext instances isolate terminology, risk_control, and UserManager."""
    import json
    from unittest.mock import MagicMock, patch
    from fastapi.testclient import TestClient
    from video_transcript_api.api.app import create_app
    from video_transcript_api.api.context import get_user_manager, run_with_runtime

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )

    users_one = tmp_path / "users_one.json"
    users_one.write_text(
        json.dumps({"users": {"tok-one": {"user_id": "user_one", "name": "One", "permissions": []}}}),
        encoding="utf-8",
    )
    users_two = tmp_path / "users_two.json"
    users_two.write_text(
        json.dumps({"users": {"tok-two": {"user_id": "user_two", "name": "Two", "permissions": []}}}),
        encoding="utf-8",
    )

    def fake_get(url, timeout=30, **_kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = "wordone\n" if "one" in url else "wordtwo\n"
        return resp

    monkeypatch.setenv("VTAPI_USERS_JSON", str(users_one))
    cfg_one = _minimal_config(tmp_path / "rt1")
    cfg_one["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/one.txt"],
        "cache_file": str(tmp_path / "rc1.txt"),
    }
    with patch("requests.get", side_effect=fake_get):
        app_one = create_app(config_loader=lambda: cfg_one, start_background=True)
        with TestClient(app_one) as client_one:
            rt1 = app_one.state.runtime
            assert client_one.get("/api/users/profile", headers={"Authorization": "Bearer tok-one"}).status_code == 200
            assert client_one.get("/api/users/profile", headers={"Authorization": "Bearer tok-two"}).status_code == 401
            assert run_with_runtime(rt1, lambda: get_user_manager().validate_token("tok-one")["user_id"]) == "user_one"

    monkeypatch.setenv("VTAPI_USERS_JSON", str(users_two))
    cfg_two = _minimal_config(tmp_path / "rt2")
    cfg_two["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/two.txt"],
        "cache_file": str(tmp_path / "rc2.txt"),
    }
    with patch("requests.get", side_effect=fake_get):
        app_two = create_app(config_loader=lambda: cfg_two, start_background=True)
        with TestClient(app_two) as client_two:
            rt2 = app_two.state.runtime
            assert rt2 is not rt1
            assert rt2.terminology_db is not rt1.terminology_db
            assert rt2.user_manager is not rt1.user_manager
            assert rt2.risk_control is not rt1.risk_control
            assert client_two.get("/api/users/profile", headers={"Authorization": "Bearer tok-two"}).status_code == 200
            assert client_two.get("/api/users/profile", headers={"Authorization": "Bearer tok-one"}).status_code == 401
            assert run_with_runtime(rt2, lambda: get_user_manager().validate_token("tok-two")["user_id"]) == "user_two"


def test_wordlist_refresh_updates_llm_detector_and_notification_sanitizer_together(tmp_path, monkeypatch):
    """Live refresh on shared RiskControl manager updates both LLM detector and notifiers."""
    from unittest.mock import MagicMock, patch
    from fastapi.testclient import TestClient
    from video_transcript_api.api.app import create_app
    from video_transcript_api.llm import llm as llm_mod
    from video_transcript_api.utils.notifications.channel import _apply_risk_control_safe

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )

    state = {"words": "initialword\n"}

    def fake_get(url, timeout=30, **_kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = state["words"]
        return resp

    cfg = _minimal_config(tmp_path / "refresh_app")
    cfg["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/live.txt"],
        "cache_file": str(tmp_path / "live_cache.txt"),
    }

    with patch("requests.get", side_effect=fake_get):
        app = create_app(config_loader=lambda: cfg, start_background=True)
        with TestClient(app):
            detector = llm_mod.get_sync_client()._sensitive_detector
            assert detector is not None
            assert detector.contains_any(["initialword text"]) is True
            assert detector.contains_any(["refreshedword text"]) is False
            assert _apply_risk_control_safe("has refreshedword") == "has refreshedword"

            state["words"] = "refreshedword\n"
            app.state.runtime.risk_control._words_manager.load_words()

            assert detector.contains_any(["refreshedword text"]) is True
            assert detector.contains_any(["initialword text"]) is False
            assert _apply_risk_control_safe("has refreshedword") != "has refreshedword"
            assert _apply_risk_control_safe("has initialword") == "has initialword"


def test_unbound_background_thread_reads_active_runtime_risk_control(tmp_path, monkeypatch):
    """A worker thread without ContextVar sees the active runtime risk_control until shutdown."""
    import threading
    from unittest.mock import MagicMock, patch
    from fastapi.testclient import TestClient
    from video_transcript_api import risk_control
    from video_transcript_api.api.app import create_app

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )

    def fake_get(url, timeout=30, **_kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = "threadsecret\n"
        return resp

    cfg = _minimal_config(tmp_path / "thread_rc")
    cfg["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/thread.txt"],
        "cache_file": str(tmp_path / "thread_cache.txt"),
    }

    with patch("requests.get", side_effect=fake_get):
        app = create_app(config_loader=lambda: cfg, start_background=True)
        with TestClient(app):
            result = {}

            def worker():
                result["enabled"] = risk_control.is_enabled()
                result["sanitized"] = risk_control.sanitize_text("leak threadsecret now")

            t = threading.Thread(target=worker)
            t.start()
            t.join()

            assert result["enabled"] is True
            assert result["sanitized"]["has_sensitive"] is True

    # After shutdown, no active runtime remains and risk control is no longer reported active.
    assert risk_control.is_enabled() is False


def test_overlapping_app_shutdown_preserves_other_app_llm_config(tmp_path, monkeypatch):
    """Shutting down app1 must not clear app2's default LLM config or active runtime."""
    from unittest.mock import MagicMock, patch
    from fastapi.testclient import TestClient
    from video_transcript_api import risk_control
    from video_transcript_api.api.app import create_app
    from video_transcript_api.llm import llm as llm_mod

    monkeypatch.setenv("VTA_BUSY_LOCK_PATH", "disabled")
    monkeypatch.setattr(
        "video_transcript_api.utils.asr_monitor.start_asr_monitor",
        lambda _cfg: None,
    )

    def fake_get(url, timeout=30, **_kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = "app1word\n" if "app1" in url else "app2word\n"
        return resp

    cfg1 = _minimal_config(tmp_path / "overlap1")
    cfg1["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/app1.txt"],
        "cache_file": str(tmp_path / "overlap1.txt"),
    }
    cfg2 = _minimal_config(tmp_path / "overlap2")
    cfg2["risk_control"] = {
        "enabled": True,
        "sensitive_word_urls": ["https://fixtures.invalid/app2.txt"],
        "cache_file": str(tmp_path / "overlap2.txt"),
    }

    with patch("requests.get", side_effect=fake_get):
        app1 = create_app(config_loader=lambda: cfg1, start_background=True)
        app2 = create_app(config_loader=lambda: cfg2, start_background=True)

        client1 = TestClient(app1)
        client1.__enter__()
        client2 = TestClient(app2)
        client2.__enter__()
        try:
            client1.__exit__(None, None, None)
            assert llm_mod.get_default_config() is app2.state.runtime.config
            client = llm_mod.get_sync_client()
            assert "app2word" in client._sensitive_detector._words
            assert risk_control.sanitize_text("see app2word")["has_sensitive"] is True
        finally:
            client2.__exit__(None, None, None)

    assert llm_mod.get_default_config() is None
    assert risk_control.is_enabled() is False
