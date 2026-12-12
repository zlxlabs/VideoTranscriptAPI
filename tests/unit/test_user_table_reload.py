"""users.json edits take effect on the next authentication, without a restart.

``docs/guides/multi_user_setup.md`` promises that disabling a key, rotating a
key, or replacing the file is picked up by validate-then-swap. The table has to
be re-read before ``validate_token`` answers, otherwise a revoked tenant keeps
authenticating until the process restarts, and a corrupt edit must never wipe
the last-known-good table.

These tests write real temporary files, because the reload trigger is the
content digest (sha256) of the file on disk, not an in-memory mock. File
metadata is not a reliable change signal: an in-place rewrite can keep the
inode, the size and the mtime, so the tests below pin that case down.

Console output is ASCII English only.
"""

import json
import os
from pathlib import Path

import pytest

from video_transcript_api.utils.accounts import user_manager as user_manager_module
from video_transcript_api.utils.accounts.user_manager import UserManager

_START_MTIME_NS = 1_700_000_000_000_000_000


def _user(user_id, *, enabled=True, permissions=()):
    return {
        "user_id": user_id,
        "name": user_id.replace("_", " ").title(),
        "enabled": enabled,
        "permissions": list(permissions),
    }


def _write_users(path, users, *, mtime_ns=_START_MTIME_NS):
    path.write_text(json.dumps({"users": users}), encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.fixture
def captured_warnings():
    """Collect warning text emitted through the module's loguru logger."""
    messages = []
    sink_id = user_manager_module.logger.add(
        messages.append, format="{message}", level="WARNING"
    )
    try:
        yield messages
    finally:
        user_manager_module.logger.remove(sink_id)


def test_disabled_key_is_rejected_on_next_auth(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")})
    manager = UserManager(str(path), fallback_config={})

    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    _write_users(path, {"sk-tenant-a": _user("tenant_a", enabled=False)})

    assert manager.validate_token("sk-tenant-a") is None


def test_removed_key_is_rejected_and_added_key_is_accepted(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-old": _user("tenant_old")})
    manager = UserManager(str(path), fallback_config={})

    assert manager.validate_token("sk-tenant-old")["user_id"] == "tenant_old"

    _write_users(path, {"sk-tenant-new": _user("tenant_new")})

    assert manager.validate_token("sk-tenant-old") is None
    assert manager.validate_token("sk-tenant-new")["user_id"] == "tenant_new"


def test_invalid_replacement_keeps_previous_table_and_warns(
    tmp_path, captured_warnings
):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")})
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    path.write_text("{broken json", encoding="utf-8")
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))

    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"
    assert any(
        "users-file-invalid-kept-previous" in message for message in captured_warnings
    )


def test_reloaded_tenant_never_becomes_owner(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")})
    manager = UserManager(str(path), fallback_config={"api": {"auth_token": "owner"}})

    _write_users(
        path,
        {
            "sk-tenant-a": _user("tenant_a", enabled=False),
            "sk-tenant-b": _user("tenant_b"),
        },
    )

    reloaded = manager.validate_token("sk-tenant-b")
    assert reloaded["user_id"] == "tenant_b"
    assert reloaded["is_legacy"] is False
    assert manager.check_permission(reloaded, "admin") is False

    owner = manager.validate_token("owner")
    assert owner["user_id"] == "legacy_user"
    assert owner["is_legacy"] is True


def test_in_place_rewrite_with_unchanged_metadata_is_applied(tmp_path):
    """Same inode, same size, same mtime, different bytes: must reload.

    Metadata alone cannot see this edit, which is exactly why the reload
    trigger is the content digest.
    """
    path = tmp_path / "users.json"
    before_text = json.dumps({"users": {"sk-key-aaaa": _user("tenant_a")}})
    after_text = json.dumps({"users": {"sk-key-bbbb": _user("tenant_b")}})
    assert before_text != after_text
    assert len(before_text) == len(after_text)

    path.write_text(before_text, encoding="utf-8")
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))
    manager = UserManager(str(path), fallback_config={})
    before_stat = path.stat()
    assert manager.validate_token("sk-key-aaaa")["user_id"] == "tenant_a"

    with open(path, "r+b") as handle:
        handle.write(after_text.encode("utf-8"))
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))

    after_stat = path.stat()
    assert after_stat.st_ino == before_stat.st_ino
    assert after_stat.st_size == before_stat.st_size
    assert after_stat.st_mtime_ns == _START_MTIME_NS

    assert manager.validate_token("sk-key-aaaa") is None
    assert manager.validate_token("sk-key-bbbb")["user_id"] == "tenant_b"


def test_transient_read_failure_is_retried_on_next_auth(
    tmp_path, captured_warnings, monkeypatch
):
    """A single read failure must not pin the file as already processed."""
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")})
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    _write_users(path, {"sk-tenant-b": _user("tenant_b")})

    real_read_bytes = Path.read_bytes
    denied = {"armed": True}

    def read_denied(target):
        if denied["armed"] and target == path:
            raise PermissionError(13, "Permission denied", str(path))
        return real_read_bytes(target)

    monkeypatch.setattr(Path, "read_bytes", read_denied)

    kept = manager.validate_token("sk-tenant-a")
    assert kept is not None
    assert kept["user_id"] == "tenant_a"
    warnings = [
        message
        for message in captured_warnings
        if "users-file-invalid-kept-previous" in message
    ]
    assert len(warnings) == 1
    assert "reason=" in warnings[0]
    assert "PermissionError" in warnings[0]

    denied["armed"] = False

    assert manager.validate_token("sk-tenant-a") is None
    assert manager.validate_token("sk-tenant-b")["user_id"] == "tenant_b"


def test_invalid_content_warns_once_per_digest_and_recovers(
    tmp_path, captured_warnings
):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")})
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    path.write_text("{broken json", encoding="utf-8")
    for _ in range(3):
        assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"
    warnings = [
        message
        for message in captured_warnings
        if "users-file-invalid-kept-previous" in message
    ]
    assert len(warnings) == 1

    _write_users(path, {"sk-tenant-b": _user("tenant_b")})

    assert manager.validate_token("sk-tenant-a") is None
    assert manager.validate_token("sk-tenant-b")["user_id"] == "tenant_b"


@pytest.mark.parametrize("explicit", [False, True])
def test_concurrent_reload_preserves_latest_table(tmp_path, monkeypatch, explicit):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "users.json"
    _write_users(path, {"initial": _user("initial")})
    manager = UserManager(str(path))
    _write_users(path, {"old-key": _user("old")})
    first_read = threading.Event()
    release_first = threading.Event()
    second_read = threading.Event()
    original_read = manager._read_users_file_bytes
    calls = 0
    calls_lock = threading.Lock()

    def coordinated_read():
        nonlocal calls
        raw = original_read()
        with calls_lock:
            calls += 1
            call = calls
        if call == 1:
            first_read.set()
            assert release_first.wait(5)
        else:
            second_read.set()
        return raw

    monkeypatch.setattr(manager, "_read_users_file_bytes", coordinated_read)
    reload_users = manager.reload_config if explicit else manager._reload_if_changed
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reload_users)
        try:
            assert first_read.wait(5)
            _write_users(path, {"new-key": _user("new")})
            second = pool.submit(reload_users)
            second_read.wait(0.5)
        finally:
            release_first.set()
        first.result(timeout=5)
        second.result(timeout=5)

    assert set(manager._users_data) == {"new-key"}
