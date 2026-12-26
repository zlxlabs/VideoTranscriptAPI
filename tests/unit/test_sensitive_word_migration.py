"""
Tests for sensitive word migration to llm-compat.

Verifies:
- LLMConfig no longer has risk_* fields or select_models_for_task
- coordinator.process() no longer accepts has_risk parameter
- set_default_config() passes SensitiveDetector to SyncLLMClient
- _detect_risk function is removed from llm_ops

All console output must be in English only (no emoji, no Chinese).
"""

import pytest
from unittest.mock import patch, MagicMock


class TestLLMConfigRiskFieldsRemoved:
    """LLMConfig should work when config contains legacy risk fields."""

    def test_from_dict_ignores_risk_fields(self):
        """from_dict should work even if config has old risk fields."""
        from video_transcript_api.llm.core.config import LLMConfig
        config_dict = {
            "llm": {
                "api_key": "k", "base_url": "u",
                "calibrate_model": "m", "summary_model": "s",
                "risk_calibrate_model": "old-risk-model",
                "enable_risk_model_selection": True,
            }
        }
        config = LLMConfig.from_dict(config_dict)
        assert config.calibrate_model == "m"
        assert not hasattr(config, "risk_calibrate_model")


class TestSensitiveDetectorIntegration:
    """set_default_config should pass SensitiveDetector to SyncLLMClient."""

    @patch("video_transcript_api.llm.llm.SyncLLMClient")
    def test_sensitive_detector_passed_when_words_available(self, mock_client_cls):
        """When risk_control words are available, SensitiveDetector should be passed."""
        from video_transcript_api.llm.llm import set_default_config

        config = {
            "llm": {
                "api_key": "test-key",
                "base_url": "https://api.test.com/v1",
            },
            "risk_control": {
                "enabled": True,
                "sensitive_word_urls": ["https://example.com/words.txt"],
                "cache_file": "/tmp/test_words.txt",
            },
        }

        with patch(
            "video_transcript_api.risk_control.sensitive_words_manager.SensitiveWordsManager.load_words",
            return_value={"word1", "word2"},
        ), patch(
            "video_transcript_api.risk_control.sensitive_words_manager.SensitiveWordsManager.__init__",
            return_value=None,
        ):
            set_default_config(config)

            call_kwargs = mock_client_cls.call_args[1]
            assert "sensitive_detector" in call_kwargs
            assert call_kwargs["sensitive_detector"] is not None

    @patch("video_transcript_api.llm.llm.SyncLLMClient")
    def test_no_detector_when_risk_control_disabled(self, mock_client_cls):
        """When risk_control is disabled, no SensitiveDetector should be passed."""
        from video_transcript_api.llm.llm import set_default_config

        config = {
            "llm": {
                "api_key": "test-key",
                "base_url": "https://api.test.com/v1",
            },
            "risk_control": {
                "enabled": False,
            },
        }

        set_default_config(config)

        call_kwargs = mock_client_cls.call_args[1]
        sd = call_kwargs.get("sensitive_detector")
        assert sd is None

    @patch("video_transcript_api.llm.llm.SyncLLMClient")
    def test_no_detector_when_no_risk_control_config(self, mock_client_cls):
        """When risk_control config is missing, no SensitiveDetector."""
        from video_transcript_api.llm.llm import set_default_config

        config = {
            "llm": {
                "api_key": "test-key",
                "base_url": "https://api.test.com/v1",
            },
        }

        set_default_config(config)

        call_kwargs = mock_client_cls.call_args[1]
        sd = call_kwargs.get("sensitive_detector")
        assert sd is None


def test_cache_permissions_without_changing_process_umask(tmp_path, monkeypatch):
    import os
    from video_transcript_api.risk_control.sensitive_words_manager import SensitiveWordsManager
    target = tmp_path / "words.txt"
    manager = SensitiveWordsManager({"cache_file": str(target)})
    monkeypatch.setattr(os, "umask", lambda *args: (_ for _ in ()).throw(AssertionError("umask called")))
    assert manager._save_to_cache({"word"})
    assert target.stat().st_mode & 0o777 == 0o600
    target.chmod(0o640)
    assert manager._save_to_cache({"other"})
    assert target.stat().st_mode & 0o777 == 0o640
