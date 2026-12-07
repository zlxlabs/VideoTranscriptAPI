"""Strict parsing of llm.async_calibration_backfill.

Console output is ASCII English only.
"""

from pathlib import Path

import pytest

from video_transcript_api.api.context import (
    ConfigError,
    _rehearse_llm_config,
    validate_config,
)
from video_transcript_api.llm.core.config import LLMConfig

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
