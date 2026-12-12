"""users.json edits take effect on the next authentication, without a restart.

``docs/guides/multi_user_setup.md`` promises that disabling a key, rotating a
key, or replacing the file is picked up by validate-then-swap. The table has to
be re-read before ``validate_token`` answers, otherwise a revoked tenant keeps
authenticating until the process restarts, and a corrupt edit must never wipe
the last-known-good table.

These tests write real temporary files and move their mtime explicitly, because
mtime is the reload trigger (a file boundary, not an in-memory mock).

Console output is ASCII English only.
"""

import json
import os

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
