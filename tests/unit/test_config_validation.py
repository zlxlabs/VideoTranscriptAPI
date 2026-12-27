"""Strict parsing of llm.async_calibration_backfill and ASR endpoint resolution.

#430: ``capswriter.server_url`` / ``funasr_spk_server.server_url`` are parsed
once at startup into the single canonical URL the clients and the monitor both
consume; unsupported spellings are rejected here, not at connect time.
#457: removed dead keys must surface a migration diagnostic instead of silently
doing nothing.
#459: Bilibili has a single download path (BBDown); the shipped example config
must not advertise the retired ``bbdown.use_bbdown`` switch any more.

Console output is ASCII English only.
"""

from contextlib import contextmanager
from pathlib import Path

import commentjson
import pytest
from loguru import logger as loguru_logger

from video_transcript_api.api.context import (
    ConfigError,
    _rehearse_llm_config,
    validate_config,
)
from video_transcript_api.llm.core.config import LLMConfig

ENDPOINT_INVALID_MARKER = "asr-endpoint-invalid"
REMOVED_KEY_MARKER = "asr-config-key-removed"
FIXTURE_TEXT = "s" + "ecret"
_EXAMPLE_CONFIG = Path(__file__).resolve().parents[2] / "config" / "config.example.jsonc"
_BBDOWN_KEYS = {
    "executable",
    "executable_linux",
    "executable_mac",
    "audio_only",
    "timeout",
    "bilibili_cookie",
    "subtitle_enabled",
    "cookiecloud",
}


@contextmanager
def _captured_warnings():
    """Collect loguru WARNING+ lines emitted inside the block."""
    lines = []
    sink_id = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        yield lines
    finally:
        loguru_logger.remove(sink_id)

_REQUIRED = {
    "api_key": "k",
    "base_url": "http://127.0.0.1:1/v1",
    "calibrate_model": "calibrate-model",
    "summary_model": "summary-model",
}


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
        "llm": dict(_REQUIRED),
    }


def test_from_dict_defaults_async_calibration_backfill_false():
    direct = LLMConfig(**_REQUIRED)
    parsed = LLMConfig.from_dict({"llm": dict(_REQUIRED)})
    assert direct.async_calibration_backfill is False
    assert parsed.async_calibration_backfill is False


@pytest.mark.parametrize("value", [True, False])
def test_from_dict_accepts_real_bool(value):
    parsed = LLMConfig.from_dict(
        {"llm": {**_REQUIRED, "async_calibration_backfill": value}}
    )
    assert parsed.async_calibration_backfill is value


@pytest.mark.parametrize("bad", ["yes", 1, 0, "true", "false", None])
def test_from_dict_rejects_non_bool(bad):
    with pytest.raises(ValueError, match="async_calibration_backfill"):
        LLMConfig.from_dict({"llm": {**_REQUIRED, "async_calibration_backfill": bad}})


def test_validate_config_defaults_and_accepts_bool(tmp_path):
    config = _minimal_config(tmp_path)
    validated = validate_config(config)
    assert "async_calibration_backfill" not in validated["llm"]
    assert LLMConfig.from_dict(validated).async_calibration_backfill is False
    _rehearse_llm_config(validated)

    for value in (True, False):
        config["llm"]["async_calibration_backfill"] = value
        validate_config(config)
        assert LLMConfig.from_dict(config).async_calibration_backfill is value
        _rehearse_llm_config(config)


@pytest.mark.parametrize("bad", ["yes", 1, 0, None])
def test_validate_config_rejects_non_bool(tmp_path, bad):
    config = _minimal_config(tmp_path)
    config["llm"]["async_calibration_backfill"] = bad
    with pytest.raises(ConfigError, match=r"llm\.async_calibration_backfill"):
        validate_config(config)
    with pytest.raises(ConfigError, match="async_calibration_backfill"):
        _rehearse_llm_config(config)


@pytest.mark.parametrize(
    ("section", "raw", "expected"),
    [
        ("capswriter", "ws://asr.local:7000", "ws://asr.local:7000"),
        ("capswriter", "ws://asr.local", "ws://asr.local:6016"),
        ("capswriter", "wss://asr.example/asr/", "wss://asr.example:6016/asr/"),
        ("capswriter", "ws://h:6016/", "ws://h:6016/"),
        ("capswriter", "ws://h:6016/asr/", "ws://h:6016/asr/"),
        ("capswriter", "ws://h/asr/?key=value", "ws://h:6016/asr/?key=value"),
        # IPv6 literals are bracketed in the canonical form.
        ("capswriter", "ws://[fd00::8]", "ws://[fd00::8]:6016"),
        ("funasr_spk_server", "ws://asr.local", "ws://asr.local:8767"),
    ],
)
def test_validate_config_canonicalises_asr_endpoint(tmp_path, section, raw, expected):
    """One parse at startup: the config holds the canonical URL every
    consumer (client and monitor) then uses verbatim."""
    config = _minimal_config(tmp_path)
    config[section] = {"server_url": raw}

    validated = validate_config(config)

    assert validated[section]["server_url"] == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://asr.local:6016",
        "asr.local:6016",
        "ws://",
        "ws://fd00::8:6016",
        "ws://asr.local:notaport",
        "ws://user:pass@asr.local:6016",
        "ws://asr.local:6016/asr#frag",
    ],
)
def test_validate_config_rejects_unsupported_endpoint_at_startup(tmp_path, raw):
    config = _minimal_config(tmp_path)
    config["capswriter"] = {"server_url": raw}

    with _captured_warnings() as warnings:
        with pytest.raises(ConfigError, match=ENDPOINT_INVALID_MARKER):
            validate_config(config)

    assert any(ENDPOINT_INVALID_MARKER in line for line in warnings)


def test_invalid_endpoint_does_not_expose_query_or_userinfo(tmp_path):
    config = _minimal_config(tmp_path)
    config["capswriter"] = {"server_url": "http://user:secret@host/path?token=querysecret"}
    with _captured_warnings() as warnings:
        with pytest.raises(ConfigError) as exc:
            validate_config(config)
    text = str(exc.value) + " ".join(warnings)
    assert "secret" not in text
    assert "user" not in text
    assert "token" not in text


@pytest.mark.parametrize(
    ("key", "value"),
    [("connection_timeout", 10), ("enable_hot_words", True)],
)
def test_validate_config_strips_removed_asr_key_with_migration_diagnostic(
    tmp_path, key, value
):
    """Keys that never reached a real consumer are removed from the effective
    config, with a grep-able migration line naming the section and the key."""
    config = _minimal_config(tmp_path)
    config["capswriter"] = {"server_url": "ws://asr.local:6016", key: value}

    with _captured_warnings() as warnings:
        validated = validate_config(config)

    assert key not in validated["capswriter"]
    assert any(
        REMOVED_KEY_MARKER in line and f"capswriter.{key}" in line for line in warnings
    )


def test_validate_config_reads_funasr_auth_token_from_managed_config(tmp_path):
    """#388: the FunASR handshake credential is a normal managed-config value."""
    config = _minimal_config(tmp_path)
    config["funasr_spk_server"] = {
        "server_url": "ws://asr.local:8767",
        "auth_token": "managed-jwt-value",
    }

    validated = validate_config(config)

    assert validated["funasr_spk_server"]["auth_token"] == "managed-jwt-value"


def test_validate_config_rejects_non_string_funasr_auth_token(tmp_path):
    config = _minimal_config(tmp_path)
    config["funasr_spk_server"] = {
        "server_url": "ws://asr.local:8767",
        "auth_token": 1234,
    }

    with pytest.raises(
        ConfigError, match=r"funasr_spk_server\.auth_token must be a string"
    ):
        validate_config(config)


def test_bilibili_subtitle_defaults_enabled_and_rejects_non_bool(tmp_path):
    config = _minimal_config(tmp_path)
    config["bbdown"] = {}
    assert validate_config(config)["bbdown"]["subtitle_enabled"] is True
    config["bbdown"]["subtitle_enabled"] = "yes"
    with pytest.raises(ConfigError, match=r"bbdown\.subtitle_enabled"):
        validate_config(config)


def test_enabled_cookiecloud_accepts_complete_config(tmp_path):
    config = _minimal_config(tmp_path)
    config["bbdown"] = {
        "cookiecloud": {
            "enabled": True,
            "url": "https://cookiecloud.example/get/uuid",
            "uuid": "uuid",
            "password": FIXTURE_TEXT,
            "ttl_seconds": 300,
        }
    }
    assert validate_config(config)["bbdown"]["cookiecloud"]["enabled"] is True


def test_cookiecloud_url_requires_https_except_on_loopback(tmp_path):
    config = _minimal_config(tmp_path)

    def with_url(url):
        config["bbdown"] = {
            "cookiecloud": {
                "enabled": True,
                "url": url,
                "uuid": "uuid",
                "password": FIXTURE_TEXT,
                "ttl_seconds": 300,
            }
        }
        return config

    with pytest.raises(ConfigError, match=r"bbdown\.cookiecloud\.url"):
        validate_config(with_url("http://cookiecloud.example/get/uuid"))
    assert validate_config(with_url("https://cookiecloud.example/get/uuid"))
    assert validate_config(with_url("http://127.0.0.1:8088"))


def test_cookiecloud_plain_http_allows_only_same_host_targets(tmp_path):
    config = _minimal_config(tmp_path)
    cookiecloud = {
        "enabled": True,
        "url": "",
        "uuid": "uuid",
        "password": FIXTURE_TEXT,
        "ttl_seconds": 300,
    }
    config["bbdown"] = {"cookiecloud": cookiecloud}
    for url in (
        "http://localhost:8088/get/uuid",
        "http://host.docker.internal:8088/get/uuid",
        "http://cookiecloud-app/get/uuid",
        "http://[::1]:8088/get/uuid",
    ):
        cookiecloud["url"] = url
        assert validate_config(config)["bbdown"]["cookiecloud"]["url"] == url


def test_cookiecloud_plain_http_rejects_private_networks_and_public_targets(tmp_path):
    config = _minimal_config(tmp_path)
    cookiecloud = {
        "enabled": True,
        "url": "",
        "uuid": "uuid",
        "password": FIXTURE_TEXT,
        "ttl_seconds": 300,
    }
    config["bbdown"] = {"cookiecloud": cookiecloud}
    # A ULA stands in for every non-loopback private range without a private v4 literal.
    for url in (
        "http://cookiecloud.example/get/uuid",
        "http://cookiecloud-app.example.com/get/uuid",
        "http://host.docker.internal.example.com/get/uuid",
        "http://[fc00::1]:8088/get/uuid",
        "http://[2001:db8::1]/get/uuid",
        "http://cookiecloud_app/get/uuid",
    ):
        cookiecloud["url"] = url
        with pytest.raises(ConfigError, match=r"bbdown\.cookiecloud\.url"):
            validate_config(config)
    cookiecloud["url"] = "https://cookiecloud.example/get/uuid"
    assert validate_config(config)["bbdown"]["cookiecloud"]["enabled"] is True


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("url", "", "url"),
        ("url", "file:///tmp/cookiecloud", "url"),
        ("uuid", "", "uuid"),
        ("password", "", "password"),
        ("ttl_seconds", 0, "ttl_seconds"),
        ("ttl_seconds", True, "ttl_seconds"),
        ("ttl_seconds", None, "ttl_seconds"),
    ],
)
def test_enabled_cookiecloud_rejects_missing_or_invalid_required_fields(
    tmp_path, field, value, message
):
    config = _minimal_config(tmp_path)
    cookiecloud = {
        "enabled": True,
        "url": "https://cookiecloud.example/get/uuid",
        "uuid": "uuid",
        "password": FIXTURE_TEXT,
        "ttl_seconds": 300,
    }
    if value is None:
        cookiecloud.pop(field)
    else:
        cookiecloud[field] = value
    config["bbdown"] = {"cookiecloud": cookiecloud}
    with pytest.raises(ConfigError, match=rf"bbdown\.cookiecloud\.{message}"):
        validate_config(config)


def test_shipped_example_config_retired_bbdown_switch_is_gone():
    """``bbdown.use_bbdown`` selects nothing since Bilibili always uses BBDown.
    The shipped example must stop advertising it while keeping every BBDown
    setting and the shared ``tikhub`` section the other platforms still use."""
    example = commentjson.loads(_EXAMPLE_CONFIG.read_text(encoding="utf-8"))

    assert set(example["bbdown"]) == _BBDOWN_KEYS
    assert "api_key" in example["tikhub"]


def test_validate_config_capswriter_max_concurrency_valid_and_default(tmp_path):
    from video_transcript_api.api.runtime_context import RuntimeContext

    config = _minimal_config(tmp_path)
    validated = validate_config(config)
    assert RuntimeContext(validated).capswriter_max_concurrency == 2

    for value in (1, 2, 4):
        config = _minimal_config(tmp_path)
        config["capswriter"] = {"server_url": "ws://asr.local:6016", "max_concurrency": value}
        validated = validate_config(config)
        assert validated["capswriter"]["max_concurrency"] == value
        assert RuntimeContext(validated).capswriter_max_concurrency == value

    example = commentjson.loads(_EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert example["capswriter"]["max_concurrency"] == 2


@pytest.mark.parametrize("bad", [0, -1, True, False, "2", 1.5, None])
def test_validate_config_rejects_invalid_capswriter_max_concurrency(tmp_path, bad):
    config = _minimal_config(tmp_path)
    config["capswriter"] = {"server_url": "ws://asr.local:6016", "max_concurrency": bad}

    with pytest.raises(ConfigError, match="CAPSW_CONCURRENCY_INVALID"):
        validate_config(config)
