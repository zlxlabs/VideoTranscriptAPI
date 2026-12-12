"""Startup preflight must reject the public placeholder API token that ships
in ``config/config.example.jsonc``.

A self-hosted instance started from the shipped example config keeps that
placeholder token verbatim; the config token also stays the owner
control-plane credential in multi-user mode, so accepting the placeholder
hands owner identity to anyone who read the public example. ``api.auth_token``
is therefore rejected in every mode, and the error names only the field path
(never the token value).

Console output is ASCII English only.
"""

import json
import secrets
from pathlib import Path

import commentjson
import pytest

from video_transcript_api.api.config_validation import (
    ConfigError,
    _validate_users_json,
    validate_config,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE_CONFIG = _REPO_ROOT / "config" / "config.example.jsonc"


def _minimal_config(tmp_path: Path, auth_token: str) -> dict:
    return {
        "api": {"host": "127.0.0.1", "port": 8000, "auth_token": auth_token},
        "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "llm": {
            "api_key": "llm-key",
            "base_url": "http://127.0.0.1:1/v1",
            "calibrate_model": "calibrate-model",
            "summary_model": "summary-model",
        },
    }


def _example_auth_token() -> str:
    parsed = commentjson.loads(_EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    return parsed["api"]["auth_token"]


def _generated_token() -> str:
    """A value only this test run knows; never equal to any shipped literal."""
    return f"tok-{secrets.token_hex(16)}"


def test_shipped_example_auth_token_is_rejected(tmp_path):
    placeholder = _example_auth_token()
    with pytest.raises(ConfigError) as exc_info:
        validate_config(_minimal_config(tmp_path, placeholder))

    assert "api.auth_token" in str(exc_info.value)
    assert placeholder not in str(exc_info.value)


def test_shipped_example_config_fails_startup_preflight(tmp_path):
    """The exact file operators copy to config/config.jsonc must not pass."""
    example = commentjson.loads(_EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    with pytest.raises(ConfigError) as exc_info:
        validate_config(example)

    assert "api.auth_token" in str(exc_info.value)
    assert example["api"]["auth_token"] not in str(exc_info.value)


def test_multi_user_table_does_not_excuse_example_auth_token(tmp_path, monkeypatch):
    """A valid users.json must not make the example owner token acceptable.

    Preflight validates the config token before the user table; a deployment
    that already has users.json still falls back to config.api.auth_token for
    the owner control-plane identity, so both must be validated together.
    """
    users_path = tmp_path / "users.json"
    users_path.write_text(
        json.dumps(
            {
                "users": {
                    "sk-tenant-alpha": {
                        "user_id": "tenant_alpha",
                        "name": "Tenant Alpha",
                        "permissions": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VTAPI_USERS_JSON", str(users_path))

    config = _minimal_config(tmp_path, _example_auth_token())
    _validate_users_json(config)

    with pytest.raises(ConfigError) as exc_info:
        validate_config(config)
    assert "api.auth_token" in str(exc_info.value)

    replacement = _generated_token()
    config["api"]["auth_token"] = replacement
    assert validate_config(config)["api"]["auth_token"] == replacement
