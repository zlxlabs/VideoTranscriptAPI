"""users.json edits take effect on the next authentication, without a restart.

``docs/guides/multi_user_setup.md`` promises that disabling a key, rotating a
key, or replacing the file is picked up by validate-then-swap. The table has to
be re-read before ``validate_token`` answers, otherwise a revoked tenant keeps
authenticating until the process restarts, and a corrupt edit must never wipe
the last-known-good table.

These tests write real temporary files and adjust their timestamps explicitly,
because the reload trigger is the on-disk file identity (inode, size, mtime,
ctime), not an in-memory mock. A preserved mtime must still reload when the
size, the bytes, or the inode changes.

Console output is ASCII English only.
"""

import json
import os
import time

import pytest

from video_transcript_api.utils.accounts import user_manager as user_manager_module
from video_transcript_api.utils.accounts.user_manager import UserManager

_START_MTIME_NS = 1_700_000_000_000_000_000
_NEXT_MTIME_NS = _START_MTIME_NS + 1_000_000_000


def _user(user_id, *, enabled=True, permissions=()):
    return {
        "user_id": user_id,
        "name": user_id.replace("_", " ").title(),
        "enabled": enabled,
        "permissions": list(permissions),
    }


def _write_users(path, users, *, mtime_ns):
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
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})

    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    _write_users(
        path, {"sk-tenant-a": _user("tenant_a", enabled=False)}, mtime_ns=_NEXT_MTIME_NS
    )

    assert manager.validate_token("sk-tenant-a") is None


def test_removed_key_is_rejected_and_added_key_is_accepted(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-old": _user("tenant_old")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})

    assert manager.validate_token("sk-tenant-old")["user_id"] == "tenant_old"

    _write_users(path, {"sk-tenant-new": _user("tenant_new")}, mtime_ns=_NEXT_MTIME_NS)

    assert manager.validate_token("sk-tenant-old") is None
    assert manager.validate_token("sk-tenant-new")["user_id"] == "tenant_new"


def test_invalid_replacement_keeps_previous_table_and_warns(
    tmp_path, captured_warnings
):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    path.write_text("{broken json", encoding="utf-8")
    os.utime(path, ns=(_NEXT_MTIME_NS, _NEXT_MTIME_NS))

    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"
    assert any(
        "users-file-invalid-kept-previous" in message for message in captured_warnings
    )


def test_reloaded_tenant_never_becomes_owner(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={"api": {"auth_token": "owner"}})

    _write_users(
        path,
        {
            "sk-tenant-a": _user("tenant_a", enabled=False),
            "sk-tenant-b": _user("tenant_b"),
        },
        mtime_ns=_NEXT_MTIME_NS,
    )

    reloaded = manager.validate_token("sk-tenant-b")
    assert reloaded["user_id"] == "tenant_b"
    assert reloaded["is_legacy"] is False
    assert manager.check_permission(reloaded, "admin") is False

    owner = manager.validate_token("owner")
    assert owner["user_id"] == "legacy_user"
    assert owner["is_legacy"] is True


def test_same_mtime_content_and_size_change_reloads(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"
    original_size = path.stat().st_size

    _write_users(
        path,
        {
            "sk-tenant-a": _user("tenant_a", enabled=False),
            "sk-tenant-b": _user("tenant_b"),
        },
        mtime_ns=_START_MTIME_NS,
    )
    replaced = path.stat()
    assert replaced.st_mtime_ns == _START_MTIME_NS
    assert replaced.st_size != original_size

    assert manager.validate_token("sk-tenant-a") is None
    loaded = manager.validate_token("sk-tenant-b")
    assert loaded["user_id"] == "tenant_b"
    assert loaded["is_legacy"] is False


def test_same_mtime_and_size_content_change_reloads(tmp_path):
    path = tmp_path / "users.json"
    before = {"sk-key-aaaa": _user("tenant_a")}
    after = {"sk-key-bbbb": _user("tenant_b")}
    before_text = json.dumps({"users": before})
    after_text = json.dumps({"users": after})
    assert before_text != after_text
    assert len(before_text) == len(after_text)

    path.write_text(before_text, encoding="utf-8")
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-key-aaaa")["user_id"] == "tenant_a"

    # ext4 keeps ctime unchanged when a same-length rewrite and utime land in
    # the same timestamp tick. The gap makes ctime move while mtime is restored.
    time.sleep(0.05)
    path.write_text(after_text, encoding="utf-8")
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))
    replaced = path.stat()
    assert replaced.st_mtime_ns == _START_MTIME_NS
    assert replaced.st_size == len(before_text.encode("utf-8"))

    assert manager.validate_token("sk-key-aaaa") is None
    loaded = manager.validate_token("sk-key-bbbb")
    assert loaded["user_id"] == "tenant_b"
    assert loaded["is_legacy"] is False


def test_replaced_inode_with_restored_mtime_reloads(tmp_path):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"
    previous_ino = path.stat().st_ino

    replacement = tmp_path / "users.json.replacement"
    _write_users(
        replacement, {"sk-tenant-b": _user("tenant_b")}, mtime_ns=_START_MTIME_NS
    )
    os.replace(replacement, path)
    os.utime(path, ns=(_START_MTIME_NS, _START_MTIME_NS))
    replaced = path.stat()
    assert replaced.st_ino != previous_ino
    assert replaced.st_mtime_ns == _START_MTIME_NS

    assert manager.validate_token("sk-tenant-a") is None
    loaded = manager.validate_token("sk-tenant-b")
    assert loaded["user_id"] == "tenant_b"
    assert loaded["is_legacy"] is False


def test_stat_permission_error_keeps_previous_table_and_warns(
    tmp_path, captured_warnings, monkeypatch
):
    path = tmp_path / "users.json"
    _write_users(path, {"sk-tenant-a": _user("tenant_a")}, mtime_ns=_START_MTIME_NS)
    manager = UserManager(str(path), fallback_config={})
    assert manager.validate_token("sk-tenant-a")["user_id"] == "tenant_a"

    target = os.path.abspath(path)
    real_stat = os.stat

    def stat_denies_users_file(filename, *args, **kwargs):
        if os.path.abspath(filename) == target:
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(filename, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_denies_users_file)

    kept = manager.validate_token("sk-tenant-a")
    assert kept is not None
    assert kept["user_id"] == "tenant_a"
    assert kept["is_legacy"] is False
    warnings = [
        message
        for message in captured_warnings
        if "users-file-invalid-kept-previous" in message
    ]
    assert len(warnings) == 1
    assert "reason=" in warnings[0]
    assert "PermissionError" in warnings[0]

    kept_again = manager.validate_token("sk-tenant-a")
    assert kept_again["user_id"] == "tenant_a"
    assert kept_again["is_legacy"] is False
    warnings_again = [
        message
        for message in captured_warnings
        if "users-file-invalid-kept-previous" in message
    ]
    assert warnings_again == warnings
