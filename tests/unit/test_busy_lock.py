"""Real-fcntl tests for the service-side deploy busy lock.

Console output is English-only. MagicMock is not used to fake flock.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import os
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger as loguru_logger

from video_transcript_api.api.services import terminal_status as ts
from video_transcript_api.api.services.terminal_status import (
    finalize_terminal_status_and_notify,
)
from video_transcript_api.utils import busy_lock
from video_transcript_api.utils.busy_lock import (
    BusyLock,
    BusyLockConfigError,
    acquire_for_task,
    configure_busy_lock,
    release_for_task,
)
from video_transcript_api.utils.task_status import TaskStatus


def _host_ex_blocked(path: str) -> bool:
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _hold_host_ex(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _release_host_ex(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _provision(path: str) -> None:
    """Pre-create the lock file the way the deployment side does.

    The service itself never creates the lock file or its directory (gate
    round 7: self-provisioning lands on the container layer with a foreign
    inode, silently voiding mutual exclusion); tests stand in for the deploy
    side here.
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if not os.path.exists(path):
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o666))


def _reset_posture() -> None:
    """Clear the process-global startup posture and every held fd."""
    busy_lock.reset_busy_lock_for_testing()


@pytest.fixture(autouse=True)
def _isolated_busy_lock_posture():
    """Each test states its own posture; startup resolution is process-global."""
    _reset_posture()
    yield
    _reset_posture()


# ---------------------------------------------------------------------------
# Startup tri-state: existing path / explicit disabled / unusable => no start
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_value", [None, ""])
def test_startup_posture_missing_or_empty_fails_with_grepable_code(monkeypatch, raw_value):
    """#425: a missing or empty value must abort startup, never pick a default."""
    if raw_value is None:
        # None means "read the process environment": make it genuinely absent.
        monkeypatch.delenv(busy_lock.LOCK_PATH_ENV, raising=False)
    with pytest.raises(BusyLockConfigError, match="busy-lock-config-missing") as exc_info:
        configure_busy_lock(raw_value)
    message = str(exc_info.value)
    # The failure must name both legal choices, not just complain.
    assert "existing deploy lock file" in message
    assert "disabled" in message
    assert busy_lock._lock_resolved is False
    with pytest.raises(BusyLockConfigError, match="busy-lock-config-missing"):
        acquire_for_task("task-unresolved")


@pytest.mark.parametrize(
    "raw_value",
    [" disabled", "disabled ", "Disabled", "DISABLED", "disabled\n", "\tdisabled", "   "],
)
def test_startup_posture_rejects_near_miss_disabled_spellings(raw_value):
    """Only the exact literal opts out; near misses are unusable, not disabled.

    A trimmed or case-folded comparison would silently ship an unprotected
    admission path for a typo like "Disabled", so every other spelling must
    abort startup with the grep-able invalid code.
    """
    with pytest.raises(BusyLockConfigError, match="busy-lock-config-invalid") as exc_info:
        configure_busy_lock(raw_value)
    assert busy_lock._lock_resolved is False
    message = str(exc_info.value)
    assert "only the exact literal 'disabled' disables the lock" in message


def test_startup_posture_existing_path_admits_under_shared_flock(tmp_path):
    path = str(tmp_path / ".deploy-state" / "busy.lock")
    _provision(path)
    assert configure_busy_lock(path) == path
    assert acquire_for_task("task-existing-path") is True
    assert _host_ex_blocked(path)
    release_for_task("task-existing-path")
    assert not _host_ex_blocked(path)


def test_startup_posture_disabled_admits_without_any_fd(tmp_path):
    """Explicit `disabled` is the only way to run without deploy mutual exclusion."""
    seen: list[str] = []
    sink_id = loguru_logger.add(lambda message: seen.append(message.record["message"]))
    try:
        assert configure_busy_lock("disabled") is None
    finally:
        loguru_logger.remove(sink_id)
    assert any("busy-lock-disabled" in item for item in seen)
    # No lock file exists, yet admission is allowed: the instance opted out.
    assert acquire_for_task("task-disabled") is True
    release_for_task("task-disabled")
    assert not (tmp_path / "busy.lock").exists()


@pytest.mark.parametrize("kind", ["missing", "directory", "parent-is-a-file"])
def test_startup_posture_unusable_path_fails_with_grepable_code(tmp_path, kind):
    """Unusable paths fail startup without relying on permission bits.

    The third case used to chmod a provisioned file to 0o000, which a privileged
    CI user can still read; a path whose parent is a regular file is unusable for
    every uid.
    """
    if kind == "missing":
        path = str(tmp_path / "no-such-dir" / "busy.lock")
    elif kind == "directory":
        path = str(tmp_path / "lock-dir")
        os.makedirs(path)
    else:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        path = str(blocker / "busy.lock")
    with pytest.raises(BusyLockConfigError, match="busy-lock-config-invalid") as exc_info:
        configure_busy_lock(path)
    message = str(exc_info.value)
    assert "existing deploy lock file" in message
    assert "disabled" in message


def test_unresolved_posture_never_admits_silently():
    """No startup resolution means no admission: fail fast, not fail open."""
    with pytest.raises(BusyLockConfigError):
        acquire_for_task("task-never-configured")


def test_reconfigure_with_same_value_is_a_noop(tmp_path, monkeypatch):
    """#425: repeating the exact same posture in-process does nothing."""
    first_seen: list[str] = []
    sink_id = loguru_logger.add(lambda m: first_seen.append(m.record["message"]))
    try:
        assert configure_busy_lock("disabled") is None
    finally:
        loguru_logger.remove(sink_id)
    assert sum("busy-lock-disabled" in item for item in first_seen) == 1

    repeat_seen: list[str] = []
    sink_id = loguru_logger.add(lambda m: repeat_seen.append(m.record["message"]))
    try:
        assert configure_busy_lock("disabled") is None
        monkeypatch.setenv(busy_lock.LOCK_PATH_ENV, "disabled")
        assert configure_busy_lock() is None
    finally:
        loguru_logger.remove(sink_id)
    assert repeat_seen == []

    busy_lock.reset_busy_lock_for_testing()
    path = str(tmp_path / "busy.lock")
    _provision(path)
    assert configure_busy_lock(path) == path

    def fail_if_resolved(_raw):
        raise AssertionError("same-value reconfigure must be a no-op")

    monkeypatch.setattr(busy_lock, "resolve_busy_lock_path", fail_if_resolved)
    assert configure_busy_lock(path) == path
    monkeypatch.setenv(busy_lock.LOCK_PATH_ENV, path)
    assert configure_busy_lock() == path


def test_reconfigure_with_different_value_raises_conflict_and_preserves_posture(
    tmp_path, monkeypatch,
):
    """#425: once resolved, a conflicting posture fails fast and keeps the first."""
    path_a = str(tmp_path / "a.lock")
    path_b = str(tmp_path / "b.lock")
    _provision(path_a)
    _provision(path_b)

    assert configure_busy_lock(path_a) == path_a
    for conflicting in (path_b, "disabled"):
        seen: list[str] = []
        sink_id = loguru_logger.add(lambda m: seen.append(m.record["message"]))
        try:
            with pytest.raises(
                BusyLockConfigError, match="busy-lock-config-conflict"
            ):
                configure_busy_lock(conflicting)
        finally:
            loguru_logger.remove(sink_id)
        assert any("busy-lock-config-conflict" in item for item in seen)
        assert not any("busy-lock-disabled" in item for item in seen)
        assert busy_lock.configured_busy_lock_path() == path_a

    busy_lock.reset_busy_lock_for_testing()
    assert configure_busy_lock("disabled") is None
    monkeypatch.delenv(busy_lock.LOCK_PATH_ENV, raising=False)
    for conflicting in (path_a, "", None):
        seen = []
        sink_id = loguru_logger.add(lambda m: seen.append(m.record["message"]))
        try:
            with pytest.raises(
                BusyLockConfigError, match="busy-lock-config-conflict"
            ):
                configure_busy_lock(conflicting)
        finally:
            loguru_logger.remove(sink_id)
        assert any("busy-lock-config-conflict" in item for item in seen)
        assert busy_lock.configured_busy_lock_path() is None


# ---------------------------------------------------------------------------
# BusyLock + mapping: real flock
# ---------------------------------------------------------------------------


def test_shared_lock_blocks_host_ex_and_release_allows_it(tmp_path):
    path = str(tmp_path / ".deploy-state" / "busy.lock")
    _provision(path)
    shared = BusyLock(path)
    assert shared.acquire() is True
    assert shared.disabled is False
    assert _host_ex_blocked(path)
    shared.release()
    assert not _host_ex_blocked(path)


def test_exclusive_holder_makes_acquire_return_false(tmp_path):
    path = str(tmp_path / ".deploy-state" / "busy.lock")
    _provision(path)
    seed = BusyLock(path)
    assert seed.acquire() is True
    seed.release()
    holder = _hold_host_ex(path)
    try:
        denied = BusyLock(path)
        assert denied.acquire() is False
        assert denied.disabled is False
    finally:
        _release_host_ex(holder)
    allowed = BusyLock(path)
    assert allowed.acquire() is True
    allowed.release()


def test_two_shared_holders_block_exclusive_until_both_release(tmp_path):
    path = str(tmp_path / ".deploy-state" / "busy.lock")
    _provision(path)
    first = BusyLock(path)
    second = BusyLock(path)
    assert first.acquire() is True
    assert second.acquire() is True
    assert _host_ex_blocked(path)
    first.release()
    assert _host_ex_blocked(path)
    second.release()
    assert not _host_ex_blocked(path)


def test_uncreatable_path_disables_and_denies_once(tmp_path):
    """Fail-closed: init infrastructure failure denies admission, warns once."""
    BusyLock._warned_paths.clear()
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    path = str(blocker / "busy.lock")
    seen: list[str] = []
    sink_id = loguru_logger.add(lambda message: seen.append(message.record["message"]))
    try:
        first = BusyLock(path)
        assert first.acquire() is False
        assert first.disabled is True
        # Repeat call hits the disabled short-circuit; it must also deny.
        assert first.acquire() is False
        second = BusyLock(path)
        assert second.acquire() is False
        assert second.disabled is True
    finally:
        loguru_logger.remove(sink_id)
    warns = [item for item in seen if "BUSY LOCK WARN" in item]
    assert len(warns) == 1


def test_flock_os_error_denies_admission_and_warns_reason(monkeypatch, tmp_path):
    """Fail-closed: non-BlockingIOError flock OSError denies, warns mount/permission."""
    path = str(tmp_path / "busy.lock")
    _provision(path)
    seed = BusyLock(path)
    assert seed.acquire() is True
    seed.release()
    # Seed creation already consumed this path's once-only warn; reset so the
    # flock-failure warn below is the one under observation.
    BusyLock._warned_paths.clear()

    def refuse(fd, flags):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(fcntl, "flock", refuse)
    seen: list[str] = []
    sink_id = loguru_logger.add(lambda message: seen.append(message.record["message"]))
    try:
        denied = BusyLock(path)
        assert denied.acquire() is False
        assert denied.disabled is True
    finally:
        loguru_logger.remove(sink_id)
    monkeypatch.undo()  # restore real flock before exercising the lock file again
    # No shared fd leaked: host exclusive lock is still acquirable.
    assert not _host_ex_blocked(path)
    warns = [item for item in seen if "BUSY LOCK WARN" in item]
    assert len(warns) == 1
    assert any("permission denied" in item for item in warns)


def test_missing_lock_file_denies_and_warns(monkeypatch, tmp_path):
    """Round 7: the service never self-provisions the lock file.

    File missing (dir exists) and parent dir missing are both ENOENT ->
    disabled + admission False + one-shot "lock file missing" warn.
    """
    for path in (
        str(tmp_path / "busy.lock"),
        str(tmp_path / "no-such-dir" / "busy.lock"),
    ):
        BusyLock._warned_paths.clear()
        seen: list[str] = []
        sink_id = loguru_logger.add(
            lambda message: seen.append(message.record["message"])
        )
        try:
            denied = BusyLock(path)
            assert denied.acquire() is False
            assert denied.disabled is True
        finally:
            loguru_logger.remove(sink_id)
        warns = [item for item in seen if "BUSY LOCK WARN" in item]
        assert len(warns) == 1
        assert any("lock file missing" in item for item in warns)


def test_acquire_for_task_blocks_ex_until_release_for_task(tmp_path):
    path = str(tmp_path / "busy.lock")
    _provision(path)
    assert acquire_for_task("task-a", path=path) is True
    assert _host_ex_blocked(path)
    release_for_task("task-a")
    assert not _host_ex_blocked(path)
    release_for_task("task-missing")


def test_exclusive_holder_rejects_acquire_for_task_without_storing(tmp_path):
    path = str(tmp_path / "busy.lock")
    _provision(path)
    seed = BusyLock(path)
    assert seed.acquire() is True
    seed.release()
    holder = _hold_host_ex(path)
    try:
        assert acquire_for_task("task-blocked", path=path) is False
    finally:
        _release_host_ex(holder)
    release_for_task("task-blocked")
    assert acquire_for_task("task-blocked", path=path) is True
    assert _host_ex_blocked(path)
    release_for_task("task-blocked")
    assert not _host_ex_blocked(path)


def test_finalize_releases_held_shared_lock(tmp_path):
    path = str(tmp_path / "busy.lock")
    _provision(path)
    assert acquire_for_task("task-term", path=path) is True
    assert _host_ex_blocked(path)
    cache_manager = MagicMock()
    cache_manager.update_task_status.return_value = True
    written = finalize_terminal_status_and_notify(
        "task-term",
        TaskStatus.SUCCESS,
        cache_manager=cache_manager,
        suppress_terminal_notification=True,
    )
    assert written is True
    assert not _host_ex_blocked(path)


def test_finalize_releases_lock_before_notification_delivery(monkeypatch, tmp_path):
    """Gate round 9: lock released right after terminal CAS wins, BEFORE
    delivery runs; moving release back behind delivery turns this red.
    """
    path = str(tmp_path / "busy.lock")
    _provision(path)
    assert acquire_for_task("task-pre-notify", path=path) is True
    observed: list[bool] = []

    def probe_delivery(*args, **kwargs):
        observed.append(not _host_ex_blocked(path))

    monkeypatch.setattr(ts, "deliver_terminal_notification", probe_delivery)
    cache_manager = MagicMock()
    cache_manager.update_task_status.return_value = True
    written = finalize_terminal_status_and_notify(
        "task-pre-notify", TaskStatus.SUCCESS, cache_manager=cache_manager,
    )
    assert written is True
    assert observed == [True]
    assert not _host_ex_blocked(path)


def test_finalize_releases_lock_on_cas_loss_and_defer(monkeypatch, tmp_path):
    """Gate round 9: CAS-loss and defer-delivery early exits drop the lock too."""
    path = str(tmp_path / "busy.lock")
    _provision(path)
    calls: list[str] = []
    monkeypatch.setattr(
        ts, "deliver_terminal_notification", lambda *a, **k: calls.append("called")
    )
    cache_manager = MagicMock()
    cache_manager.update_task_status.return_value = False
    assert acquire_for_task("task-cas-loss", path=path) is True
    assert finalize_terminal_status_and_notify(
        "task-cas-loss", TaskStatus.SUCCESS, cache_manager=cache_manager,
    ) is False
    assert not _host_ex_blocked(path)

    cache_manager.update_task_status.return_value = True
    assert acquire_for_task("task-defer", path=path) is True
    assert finalize_terminal_status_and_notify(
        "task-defer", TaskStatus.SUCCESS, cache_manager=cache_manager, defer_delivery=True,
    ) is True
    assert calls == []
    assert not _host_ex_blocked(path)


def test_finalize_releases_lock_on_post_cas_exception(monkeypatch, tmp_path):
    """Gate round 11: post-CAS exception path releases busy lock via idempotent finally."""
    path = str(tmp_path / "busy.lock")
    _provision(path)
    assert acquire_for_task("task-post-cas-exc", path=path) is True
    assert _host_ex_blocked(path)

    cache_manager = MagicMock()
    cache_manager.update_task_status.return_value = True

    monkeypatch.setattr(
        ts.logger, "info", MagicMock(side_effect=RuntimeError("post-cas crash"))
    )

    with pytest.raises(RuntimeError, match="post-cas crash"):
        finalize_terminal_status_and_notify(
            "task-post-cas-exc", TaskStatus.SUCCESS, cache_manager=cache_manager,
        )

    assert not _host_ex_blocked(path)


# ---------------------------------------------------------------------------
# HTTP admission: real flock, mocked task persistence
# ---------------------------------------------------------------------------


_FAKE_USER_INFO = {
    "user_id": "test-user",
    "api_key": "sk-test-key-123456",
    "wechat_webhook": None,
}


async def _fake_verify_token():
    return _FAKE_USER_INFO


def _transcribe_client(monkeypatch, tmp_path, mock_cache_manager, queue=None):
    lock_path = str(tmp_path / "busy.lock")
    _provision(lock_path)
    configure_busy_lock(lock_path)
    from video_transcript_api.api.routes import tasks as tasks_route
    from video_transcript_api.api.services.transcription import verify_token

    monkeypatch.setattr(tasks_route, "cache_manager", mock_cache_manager)
    monkeypatch.setattr(tasks_route, "audit_logger", MagicMock())
    if queue is None:
        queue = asyncio.Queue(maxsize=10)
    monkeypatch.setattr(tasks_route, "get_task_queue", lambda: queue)

    app = FastAPI()
    app.include_router(tasks_route.router)
    app.dependency_overrides[verify_token] = _fake_verify_token
    return TestClient(app)


@pytest.fixture()
def mock_cache_manager():
    mock = MagicMock()
    mock.generate_task_id.return_value = "task-busy-1"
    mock.create_task.return_value = {
        "task_id": "task-busy-1",
        "view_token": "vt-busy-1",
    }
    mock.update_task_status.return_value = True
    return mock


def test_http_ex_holder_returns_503_then_release_restores_202(
    monkeypatch, tmp_path, mock_cache_manager, bound_test_runtime,
):
    """E2E: deploy-side exclusive flock yields HTTP 503; release restores 202.

    Also locks the no-gap invariant: 503 must not create a task row, and a
    successful 202 must keep shared flock until terminal write.
    """
    path = str(tmp_path / "busy.lock")
    _provision(path)
    client = _transcribe_client(monkeypatch, tmp_path, mock_cache_manager)
    seed = BusyLock(path)
    assert seed.acquire() is True
    seed.release()

    holder = _hold_host_ex(path)
    try:
        denied = client.post(
            "/api/transcribe",
            json={"url": "https://www.youtube.com/watch?v=abc123"},
        )
        assert denied.status_code == 503
        assert "lock unavailable" in denied.json()["detail"]
        mock_cache_manager.create_task.assert_not_called()
    finally:
        _release_host_ex(holder)

    accepted = client.post(
        "/api/transcribe",
        json={"url": "https://www.youtube.com/watch?v=abc123"},
    )
    assert accepted.status_code == 200
    body = accepted.json()
    assert body["code"] == 202
    mock_cache_manager.create_task.assert_called_once()
    assert _host_ex_blocked(path)

    finalize_terminal_status_and_notify(
        "task-busy-1",
        TaskStatus.SUCCESS,
        cache_manager=mock_cache_manager,
        suppress_terminal_notification=True,
    )
    assert not _host_ex_blocked(path)


def test_admit_new_task_takes_slot_and_lock_then_release_drops_both(tmp_path):
    """#428: the single admission entry owns the slot and the flock together."""
    from video_transcript_api.api.inflight_registry import (
        _InflightTaskRegistry,
        admit_new_task,
        release_task_admission,
    )

    path = str(tmp_path / "busy.lock")
    _provision(path)
    configure_busy_lock(path)
    registry = _InflightTaskRegistry({"transcription": 1})
    assert admit_new_task(registry, "transcription", "task-1") is None
    assert registry.size("transcription") == 1
    assert _host_ex_blocked(path)
    # Capacity denial for a second task takes no lock fd and no slot.
    assert admit_new_task(registry, "transcription", "task-2") == "task_capacity_reached"
    assert registry.size("transcription") == 1
    release_task_admission(registry, "transcription", "task-1")
    assert registry.size("transcription") == 0
    assert not _host_ex_blocked(path)


def test_admit_new_task_denied_by_exclusive_holder_keeps_no_slot(tmp_path):
    """#428: an exclusive deploy lock denies admission without enqueuing anything."""
    from video_transcript_api.api.inflight_registry import (
        _InflightTaskRegistry,
        admit_new_task,
    )

    path = str(tmp_path / "busy.lock")
    _provision(path)
    configure_busy_lock(path)
    registry = _InflightTaskRegistry({"llm": 2})
    holder = _hold_host_ex(path)
    try:
        assert admit_new_task(registry, "llm", "task-busy") == "service_busy"
    finally:
        _release_host_ex(holder)
    assert registry.size("llm") == 0
    assert not _host_ex_blocked(path)


def test_admit_new_task_returns_the_slot_when_lock_acquisition_raises(
    tmp_path, monkeypatch,
):
    """#428: an exception mid-admission must not keep the in-flight slot or fd."""
    from video_transcript_api.api.inflight_registry import (
        _InflightTaskRegistry,
        admit_new_task,
    )

    path = str(tmp_path / "busy.lock")
    _provision(path)
    configure_busy_lock(path)
    registry = _InflightTaskRegistry({"llm": 2})
    baseline = len(os.listdir("/proc/self/fd"))

    def explode(_task_id):
        raise RuntimeError("flock infrastructure exploded")

    monkeypatch.setattr(
        "video_transcript_api.api.inflight_registry.acquire_for_task", explode
    )
    with pytest.raises(RuntimeError, match="flock infrastructure exploded"):
        admit_new_task(registry, "llm", "task-exploded")
    assert registry.size("llm") == 0, "a raised admission must not keep the slot"
    assert len(os.listdir("/proc/self/fd")) == baseline
    assert not _host_ex_blocked(path)


def test_admit_new_task_returns_the_slot_when_posture_is_unresolved():
    """The real exception path (startup never resolved) also frees the slot."""
    from video_transcript_api.api.inflight_registry import (
        _InflightTaskRegistry,
        admit_new_task,
    )

    _reset_posture()
    registry = _InflightTaskRegistry({"transcription": 1})
    with pytest.raises(BusyLockConfigError, match="busy-lock-config-missing"):
        admit_new_task(registry, "transcription", "task-unresolved")
    assert registry.size("transcription") == 0
    # The slot is reusable: the very same registry still admits one task.
    assert registry.try_register("transcription", "task-after-raise") is True


def test_denied_and_rolled_back_admission_leaks_no_fd(tmp_path):
    """#428: capacity denial, lock denial, and rollback all close their fds."""
    path = str(tmp_path / "busy.lock")
    _provision(path)
    configure_busy_lock(path)
    baseline = len(os.listdir("/proc/self/fd"))
    holder = _hold_host_ex(path)
    try:
        assert acquire_for_task("task-denied") is False
    finally:
        _release_host_ex(holder)
    assert len(os.listdir("/proc/self/fd")) == baseline
    assert acquire_for_task("task-rolled-back") is True
    assert len(os.listdir("/proc/self/fd")) == baseline + 1
    release_for_task("task-rolled-back")
    assert len(os.listdir("/proc/self/fd")) == baseline


def test_reentrant_acquire_raises_and_keeps_original_fd(tmp_path):
    """Reentrant acquire() must raise RuntimeError instead of silently opening
    a second flock and overwriting self._fd. The original fd must survive the
    failed call: the shared lock stays held (host exclusive probe stays
    blocked) and release() unlocks via the original fd.
    """
    path = str(tmp_path / "busy.lock")
    _provision(path)
    lock = BusyLock(path)
    assert lock.acquire() is True
    original_fd = lock._fd
    with pytest.raises(RuntimeError, match="reentrant"):
        lock.acquire()
    assert lock._fd is original_fd
    assert _host_ex_blocked(path)
    lock.release()
    assert not _host_ex_blocked(path)


def _compose_lines(name: str) -> list[str]:
    compose = os.path.join(os.path.dirname(__file__), "..", "..", "docker", name)
    with open(os.path.normpath(compose), encoding="utf-8") as handle:
        return handle.read().splitlines()


def test_public_compose_selects_disabled_explicitly():
    """#425: the public compose has no .deploy-state mount, so it must say so."""
    lines = _compose_lines("docker-compose.yml")
    selected = [line.strip() for line in lines if "VTA_BUSY_LOCK_PATH" in line]
    assert selected == ["- VTA_BUSY_LOCK_PATH=disabled"]
    assert not [line for line in lines if ".deploy-state:" in line]


def test_compose_seed_selects_production_lock_path_and_mount():
    lines = _compose_lines("docker-compose.deploy.yml")
    selected = [line.strip() for line in lines if "VTA_BUSY_LOCK_PATH" in line]
    assert selected == ["- VTA_BUSY_LOCK_PATH=/app/.deploy-state/busy.lock"]
    mounts = [line for line in lines if "deploy-state:" in line]
    assert len(mounts) == 1
    assert "./.deploy-state:/app/.deploy-state" in mounts[0]
