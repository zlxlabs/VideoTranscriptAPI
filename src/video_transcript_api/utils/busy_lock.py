"""Deploy busy lock: each accepted task holds a shared flock on the deploy lock.

The deploy script takes an exclusive flock on the same bind-mounted file. This
module only does non-blocking shared admission against an EXISTING lock file:
the service never creates the lock file or its directory. A self-created file
would land on the container layer with a different inode than the host deploy
lock, silently voiding mutual exclusion — equivalent to fail-open. Provisioning
is the deployment side's job (host deploy script / first-manual-deploy ``touch
busy.lock``).

Startup posture is a tri-state resolved exactly once (#425, see
``configure_busy_lock``): ``VTA_BUSY_LOCK_PATH`` names an existing readable
regular file, or the exact literal ``disabled``, or the process must not start.
There is no implicit default path and no empty-value fallback: a missing or
blank value is a provisioning error, not an invitation to guess.

Fail-closed at runtime: when a previously usable lock file disappears, stops
being a regular file, or flock itself fails (permission problems), the instance
disables itself, logs one grep-able BUSY LOCK WARN, and admission DENIES new
tasks — a broken lock must never degrade into an unprotected admission path.
"""
from __future__ import annotations

import errno
import fcntl
import os
import threading
from typing import Optional

from .logging import setup_logger

logger = setup_logger("busy_lock")

LOCK_PATH_ENV = "VTA_BUSY_LOCK_PATH"
DISABLED_VALUE = "disabled"


class BusyLockConfigError(RuntimeError):
    """Startup-time busy lock posture is unusable; the process must not serve."""


# 启动期解析出的唯一一份判定状态（进程级）。None 表示显式 disabled；
# _lock_resolved=False 表示还没有人解析过——准入一律 fail fast，绝不静默放行。
_lock_path: str | None = None
_lock_resolved = False
_posture_lock = threading.Lock()


def _mount_reason(exc: OSError) -> str:
    """Coarse mount/permission bucket for the one-shot warn line."""
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "permission denied"
    return "deploy-state mount/filesystem problem"


def resolve_busy_lock_path(raw_value: str | None) -> str | None:
    """Resolve the tri-state posture; raise when it is unusable.

    Only the exact literal ``disabled`` opts out. Anything else that is not the
    path of an existing readable regular file is invalid and aborts startup —
    including near misses such as ``" disabled"``, ``"disabled "``,
    ``"Disabled"`` or ``"disabled\n"``. Guessing what an operator meant is how
    an unprotected admission path gets shipped, so the value is compared
    verbatim and never trimmed.

    Returns the lock file path, or None for the explicit ``disabled`` value.
    """
    if raw_value is None or raw_value == "":
        raise BusyLockConfigError(
            f"busy-lock-config-missing: {LOCK_PATH_ENV} is unset or empty; set it "
            f"to the path of an existing deploy lock file, or to '{DISABLED_VALUE}' "
            "to run without deploy mutual exclusion"
        )
    if raw_value == DISABLED_VALUE:
        logger.warning(
            f"busy-lock-disabled: {LOCK_PATH_ENV}=disabled; this instance holds no "
            "deploy busy lock, so deployments cannot exclude its in-flight tasks"
        )
        return None
    if not os.path.isfile(raw_value):
        raise BusyLockConfigError(
            f"busy-lock-config-invalid: {LOCK_PATH_ENV}={raw_value!r} is not an "
            "existing regular file (only the exact literal "
            f"'{DISABLED_VALUE}' disables the lock); set it to the path of an "
            f"existing deploy lock file, or to '{DISABLED_VALUE}' to run without "
            "deploy mutual exclusion"
        )
    try:
        os.close(os.open(raw_value, os.O_RDONLY))
    except OSError as exc:
        raise BusyLockConfigError(
            f"busy-lock-config-invalid: {LOCK_PATH_ENV}={raw_value!r} is not "
            f"readable ({_mount_reason(exc)}: {exc}); set it to the path of an "
            f"existing deploy lock file, or to '{DISABLED_VALUE}' to run without "
            "deploy mutual exclusion"
        ) from exc
    return raw_value


def configure_busy_lock(raw_value: str | None = None) -> str | None:
    """Resolve and remember the posture — the single startup entry (#425).

    ``raw_value`` defaults to the process environment. The posture may only be
    determined once per process: repeating the exact same value is a no-op,
    while any conflicting value logs a warning and raises BusyLockConfigError
    (``busy-lock-config-conflict``), leaving the original posture untouched.
    """
    global _lock_path, _lock_resolved
    if raw_value is None:
        raw_value = os.environ.get(LOCK_PATH_ENV)
    with _posture_lock:
        if _lock_resolved:
            current_raw = DISABLED_VALUE if _lock_path is None else _lock_path
            if raw_value == current_raw:
                return _lock_path
            message = (
                "busy-lock-config-conflict: busy lock posture is already "
                f"configured as {current_raw!r} and cannot be changed to "
                f"{raw_value!r} within the same process"
            )
            logger.warning(message)
            raise BusyLockConfigError(message)
        path = resolve_busy_lock_path(raw_value)
        _lock_path = path
        _lock_resolved = True
        return path


def configured_busy_lock_path() -> str | None:
    """Return the resolved posture; None means explicitly disabled.

    Raises BusyLockConfigError when startup never resolved anything: admission
    must not invent a posture.
    """
    with _posture_lock:
        if not _lock_resolved:
            raise BusyLockConfigError(
                "busy-lock-config-missing: busy lock posture was never resolved; the "
                f"process lifespan must call configure_busy_lock() with {LOCK_PATH_ENV}"
            )
        return _lock_path


def reset_busy_lock_for_testing() -> None:
    """Test-only reset for the process-global posture and held task locks.

    Production code must never call this: the posture is resolved once per
    process by ``configure_busy_lock()`` and cannot be silently overwritten.
    """
    global _lock_path, _lock_resolved
    with _posture_lock:
        _lock_path = None
        _lock_resolved = False
    with _held_locks_guard:
        held = list(_held_locks.values())
        _held_locks.clear()
    for lock in held:
        lock.release()


class BusyLock:
    """One shared flock fd covering a single task lifetime.

    ``acquire()`` is the production admission entry: if an exclusive holder
    exists it returns False immediately. Init or flock infrastructure errors
    also mark the instance disabled and return False — admission fails
    closed (the caller answers 503) instead of serving without mutual
    exclusion.
    """

    _warned_paths: set[str] = set()

    def __init__(self, path: str):
        self.path = path
        self._fd: Optional[int] = None
        self._disabled = False

    @property
    def disabled(self) -> bool:
        """True once a lock-infrastructure failure denied this instance."""
        return self._disabled

    def _warn(self, message: str) -> None:
        if self.path in self._warned_paths:
            return
        self._warned_paths.add(self.path)
        logger.warning("BUSY LOCK WARN: " + message)

    def acquire(self) -> bool:
        """Non-blocking shared flock admission.

        False means denied: either the deploy holds the exclusive lock, or
        the lock infrastructure is unavailable (fail-closed).

        Reentrant calls on an instance that already holds the shared flock
        raise RuntimeError instead of silently opening a second flock and
        overwriting ``self._fd`` (which would leak the first fd and leave
        the original lock undiscoverable for release()).
        """
        if self._fd is not None:
            raise RuntimeError(
                f"reentrant acquire on {self.path}: this BusyLock already "
                "holds a shared flock; call acquire() once per instance"
            )
        if self._disabled:
            return False
        # 只读打开既有文件：不 makedirs、不带 O_CREAT（契约见模块注释）。
        # 目录不存在与文件不存在同为 ENOENT，同走「缺失」分支。
        try:
            fd = os.open(self.path, os.O_RDONLY)
            if not os.path.isfile(self.path):
                os.close(fd)
                self._disabled = True
                self._warn(
                    f"busy lock path {self.path} is not a regular file "
                    "(deploy-state mount misconfigured); "
                    "admission now denies new tasks until the mount is fixed"
                )
                return False
        except OSError as exc:
            self._disabled = True
            if exc.errno == errno.ENOENT:
                self._warn(
                    f"lock file missing — deployment mount likely broken: "
                    f"{self.path} ({exc}); "
                    "admission now denies new tasks until the mount is fixed"
                )
            else:
                self._warn(
                    f"cannot initialize {self.path} "
                    f"({_mount_reason(exc)}: {exc}); "
                    "admission now denies new tasks until it is fixed"
                )
            return False

        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self._fd = fd
                # Fail-closed admission: the shared flock above is the only
                # allow path; a disabled instance can never admit a task.
                return not self._disabled
            except BlockingIOError:
                os.close(fd)
                return False
            except OSError as exc:
                self._disabled = True
                self._warn(
                    f"cannot acquire {self.path} "
                    f"({_mount_reason(exc)}: {exc}); "
                    "admission now denies new tasks until it is fixed"
                )
                os.close(fd)
                return False
        except BaseException:
            os.close(fd)
            raise

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


_held_locks: dict[str, BusyLock] = {}
_held_locks_guard = threading.Lock()


def acquire_for_task(task_id: str, path: str | None = None) -> bool:
    """Open a dedicated fd and hold shared flock until release_for_task.

    ``path`` is the test/integration seam; production callers rely on the
    startup-resolved posture (explicitly disabled admits without any fd).
    """
    target = configured_busy_lock_path() if path is None else path
    if target is None:
        return True
    lock = BusyLock(target)
    if not lock.acquire():
        return False
    with _held_locks_guard:
        previous = _held_locks.pop(task_id, None)
        _held_locks[task_id] = lock
    if previous is not None:
        previous.release()
    # Held shared flock on a healthy lock instance is the only allow path.
    return not lock.disabled


def release_for_task(task_id: str) -> None:
    """Close the fd held for task_id. Unknown ids are a no-op."""
    with _held_locks_guard:
        lock = _held_locks.pop(task_id, None)
    if lock is not None:
        lock.release()
