"""
Unit tests for LLM JSON structured output functionality.

Tests the new JSON Schema structured output feature including:
- Model-based JSON mode selection
- Required field validation
- JSON extraction from responses
- StructuredResult handling
"""
import pytest
from unittest.mock import patch, MagicMock

from video_transcript_api.llm.llm import (
    _get_json_mode_for_model,
    _validate_required_fields,
    _extract_json_from_response,
    _schema_to_prompt_instruction,
    set_default_config,
    get_default_config,
    reset_llm_stats,
    get_llm_stats,
    StructuredResult,
    call_llm_api,
)


class _FakeChatResult:
    """Minimal llm-compat ChatResult stand-in (str() yields the content)."""

    def __init__(self, content: str = ""):
        self.content = content
        self.fallback_from = None
        self.model = "test"

    def __str__(self) -> str:
        return self.content


class TestGetJsonModeForModel:
    """Tests for _get_json_mode_for_model function."""

    def test_deepseek_uses_json_object(self):
        """DeepSeek models should use json_object mode."""
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {
                        "deepseek*": "json_object",
                        "*": "json_schema"
                    },
                    "enable_fallback": True
                }
            }
        }

        assert _get_json_mode_for_model("deepseek-v4-flash", config) == "json_object"
        assert _get_json_mode_for_model("deepseek-v4-pro", config) == "json_object"
        assert _get_json_mode_for_model("DEEPSEEK-V4-FLASH", config) == "json_object"

    def test_gpt_uses_json_schema(self):
        """GPT models should use json_schema mode."""
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {
                        "deepseek*": "json_object",
                        "*": "json_schema"
                    },
                    "enable_fallback": True
                }
            }
        }

        assert _get_json_mode_for_model("gpt-4o", config) == "json_schema"
        assert _get_json_mode_for_model("gpt-4-turbo", config) == "json_schema"
        assert _get_json_mode_for_model("gpt-3.5-turbo", config) == "json_schema"

    def test_qwen_uses_json_object(self):
        """Qwen models should use json_object mode."""
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {
                        "deepseek*": "json_object",
                        "qwen*": "json_object",
                        "*": "json_schema"
                    },
                    "enable_fallback": True
                }
            }
        }

        assert _get_json_mode_for_model("qwen-plus", config) == "json_object"
        assert _get_json_mode_for_model("qwen-max", config) == "json_object"

    def test_fallback_disabled_uses_json_schema(self):
        """When enable_fallback is false, always use json_schema."""
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {
                        "deepseek*": "json_object",
                        "*": "json_schema"
                    },
                    "enable_fallback": False
                }
            }
        }

        assert _get_json_mode_for_model("deepseek-v4-flash", config) == "json_schema"

    def test_empty_config_uses_json_schema(self):
        """Empty config should default to json_schema."""
        config = {}
        assert _get_json_mode_for_model("any-model", config) == "json_schema"

    def test_pattern_order_matters(self):
        """First matching pattern should be used."""
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {
                        "deepseek-v4-flash": "json_object",
                        "deepseek*": "json_schema",
                        "*": "json_schema"
                    },
                    "enable_fallback": True
                }
            }
        }

        assert _get_json_mode_for_model("deepseek-v4-flash", config) == "json_object"
        assert _get_json_mode_for_model("deepseek-v4-pro", config) == "json_schema"


class TestDefaultJsonModeMapping:
    """#426: the model -> JSON mode default must live in exactly one place.

    DeepSeek / Qwen / GLM do not support json_schema, so an empty config (or
    the example config, which omits ``llm.json_output`` entirely) must send
    them json_object. Every other model keeps the strict json_schema path.
    An explicit ``mode_by_model`` still overrides the default.
    """

    def test_empty_config_pins_compat_models_to_json_object(self):
        empty = {}
        for model in (
            "deepseek-v4-flash",
            "deepseek-v4-pro",
            "qwen-plus",
            "Qwen-Max",
            "glm-4",
            "GLM-3-Turbo",
        ):
            assert _get_json_mode_for_model(model, empty) == "json_object", model

        # Positive control in the same test: other models stay on strict.
        assert _get_json_mode_for_model("gpt-4o", {}) == "json_schema"
        assert _get_json_mode_for_model("gemini-2.5-flash", {}) == "json_schema"

        # An explicit mode_by_model still wins over the default.
        explicit = {
            "llm": {
                "json_output": {
                    "mode_by_model": {"deepseek*": "json_schema", "*": "json_schema"}
                }
            }
        }
        assert _get_json_mode_for_model("deepseek-v4-flash", explicit) == "json_schema"

    @patch("video_transcript_api.llm.llm.get_sync_client")
    def test_call_without_config_sends_json_object_for_deepseek(self, mock_get_client):
        """End-to-end: no config passed at all -> the compat layer sees
        response_format=json_object for a DeepSeek model, and a legal response
        still parses."""
        client = MagicMock()
        client.chat.return_value = _FakeChatResult(
            content='{"corrections": []}'
        )
        mock_get_client.return_value = client
        set_default_config(None)

        result = call_llm_api(
            model="deepseek-v4-flash",
            prompt="p",
            task_type="calibration",
            response_schema={"type": "object", "required": ["corrections"]},
        )

        assert result.success is True
        assert client.chat.call_args.kwargs["response_format"] == {"type": "json_object"}

        # Positive control on the same path: gpt-4o keeps json_schema+strict.
        strict_client = MagicMock()
        strict_client.chat.return_value = _FakeChatResult(content='{"corrections": []}')
        mock_get_client.return_value = strict_client
        call_llm_api(
            model="gpt-4o",
            prompt="p",
            task_type="calibration",
            response_schema={"type": "object", "required": ["corrections"]},
        )
        response_format = strict_client.chat.call_args.kwargs["response_format"]
        assert response_format["type"] == "json_schema"
        assert response_format["json_schema"]["strict"] is True


class TestJsonObjectSelfCorrectionKeepsInput:
    """#445: the Self-Correction round must not drop the original request.

    The retry used to send only the previous answer plus the format error;
    the original user input and the schema instructions were gone, so the
    model had nothing left to correct against.
    """

    @patch("video_transcript_api.llm.llm.get_sync_client")
    def test_retry_messages_carry_input_schema_previous_answer_and_error(
        self, mock_get_client
    ):
        client = MagicMock()
        client.chat.side_effect = [
            _FakeChatResult(content='{"wrong": true}'),
            _FakeChatResult(content='{"ok": 1}'),
        ]
        mock_get_client.return_value = client

        schema = {"type": "object", "required": ["ok"]}
        result = call_llm_api(
            model="deepseek-v4-flash",
            prompt="ORIGINAL-USER-INPUT",
            task_type="calibration",
            response_schema=schema,
            config={"llm": {"json_output": {"max_retries": 1}}},
            force_json_mode="json_object",
        )

        assert result.success is True
        assert client.chat.call_count == 2
        retry_messages = client.chat.call_args.args[1]
        joined = "\n".join(message["content"] for message in retry_messages)
        assert "ORIGINAL-USER-INPUT" in joined, "original user input dropped"
        assert "JSON Schema" in joined, "schema instructions dropped"
        assert "{\"wrong\": true}" in joined, "previous answer dropped"
        assert "Missing required fields: ok" in joined, "validation error dropped"


class TestValidateRequiredFields:
    """Tests for _validate_required_fields function."""

    def test_valid_json_with_all_required_fields(self):
        """Valid JSON with all required fields should pass."""
        schema = {"required": ["name", "age"]}
        parsed_json = {"name": "test", "age": 18}

        valid, error = _validate_required_fields(parsed_json, schema)
        assert valid is True
        assert error == ""

    def test_missing_required_field(self):
        """Missing required field should fail."""
        schema = {"required": ["name", "age"]}
        parsed_json = {"name": "test"}

        valid, error = _validate_required_fields(parsed_json, schema)
        assert valid is False
        assert "age" in error

    def test_multiple_missing_fields(self):
        """Multiple missing fields should be reported."""
        schema = {"required": ["name", "age", "email"]}
        parsed_json = {"name": "test"}

        valid, error = _validate_required_fields(parsed_json, schema)
        assert valid is False
        assert "age" in error
        assert "email" in error

    def test_non_dict_input(self):
        """Non-dict input should fail."""
        schema = {"required": ["name"]}

        valid, error = _validate_required_fields([1, 2, 3], schema)
        assert valid is False
        assert "not a dict" in error

        valid, error = _validate_required_fields("string", schema)
        assert valid is False
        assert "not a dict" in error

    def test_empty_required_list(self):
        """Empty required list should always pass."""
        schema = {"required": []}
        parsed_json = {}

        valid, error = _validate_required_fields(parsed_json, schema)
        assert valid is True

    def test_no_required_key_in_schema(self):
        """Schema without required key should pass."""
        schema = {"type": "object"}
        parsed_json = {}

        valid, error = _validate_required_fields(parsed_json, schema)
        assert valid is True


class TestExtractJsonFromResponse:
    """Tests for _extract_json_from_response function."""

    def test_extract_from_json_code_block(self):
        """Should extract JSON from ```json ... ``` block."""
        response = '''Here is the result:
```json
{"name": "test", "value": 42}
```
'''
        result = _extract_json_from_response(response)
        assert result == '{"name": "test", "value": 42}'

    def test_extract_from_plain_code_block(self):
        """Should extract from plain ``` ... ``` block."""
        response = '''```
{"name": "test"}
```'''
        result = _extract_json_from_response(response)
        assert result == '{"name": "test"}'

    def test_plain_json_response(self):
        """Should handle plain JSON without code blocks."""
        response = '{"name": "test", "value": 42}'
        result = _extract_json_from_response(response)
        assert result == '{"name": "test", "value": 42}'

    def test_strip_whitespace(self):
        """Should strip leading/trailing whitespace."""
        response = '''
{"name": "test"}
   '''
        result = _extract_json_from_response(response)
        assert result == '{"name": "test"}'


class TestSchemaToPromptInstruction:
    """Tests for _schema_to_prompt_instruction function."""

    def test_generates_instruction_with_schema(self):
        """Should generate instruction containing schema."""
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string"}
            },
            "required": ["name"]
        }

        instruction = _schema_to_prompt_instruction(schema)

        assert "JSON Schema" in instruction
        assert '"name"' in instruction
        assert '"type": "string"' in instruction
        assert "required" in instruction

    def test_empty_schema_returns_empty_string(self):
        """Empty schema should return empty string."""
        assert _schema_to_prompt_instruction({}) == ""
        assert _schema_to_prompt_instruction(None) == ""


class TestForceJsonMode:
    """Tests for the force_json_mode override on call_llm_api.

    json_schema mode (see _call_with_json_schema_mode) fails outright with no
    retry, while json_object mode has a Self-Correction retry loop. Callers
    that need the retry path (e.g. chapters generation) must be able to force
    json_object regardless of the model-name-based mode_by_model mapping.
    force_json_mode defaults to None so all existing callers are unaffected.
    """

    def teardown_method(self):
        set_default_config(None)

    @patch("video_transcript_api.llm.llm._call_with_json_object_mode")
    @patch("video_transcript_api.llm.llm._call_with_json_schema_mode")
    def test_force_json_object_skips_model_based_selection(self, mock_schema_call, mock_object_call):
        """A model that resolves to json_schema by pattern must use json_object
        when force_json_mode='json_object' is passed."""
        mock_object_call.return_value = StructuredResult(success=True, data={"chapters": []})
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {"*": "json_schema"},
                    "enable_fallback": True,
                }
            }
        }

        call_llm_api(
            model="gpt-4o",
            prompt="p",
            task_type="chapters",
            response_schema={"type": "object", "required": ["chapters"]},
            config=config,
            force_json_mode="json_object",
        )

        mock_object_call.assert_called_once()
        mock_schema_call.assert_not_called()

    @patch("video_transcript_api.llm.llm._call_with_json_object_mode")
    @patch("video_transcript_api.llm.llm._call_with_json_schema_mode")
    def test_no_force_uses_model_based_selection(self, mock_schema_call, mock_object_call):
        """Default behavior (force_json_mode=None) must be unchanged."""
        mock_schema_call.return_value = StructuredResult(success=True, data={})
        config = {
            "llm": {
                "json_output": {
                    "mode_by_model": {"*": "json_schema"},
                    "enable_fallback": True,
                }
            }
        }

        call_llm_api(
            model="gpt-4o",
            prompt="p",
            task_type="key_info",
            response_schema={"type": "object"},
            config=config,
        )

        mock_schema_call.assert_called_once()
        mock_object_call.assert_not_called()


class TestDefaultConfig:
    """Tests for default config management."""

    def teardown_method(self):
        """Reset config after each test."""
        set_default_config(None)

    def test_set_and_get_default_config(self):
        """Should store and retrieve default config."""
        config = {"llm": {"api_key": "test"}}
        set_default_config(config)
        assert get_default_config() == config

    def test_initial_config_is_none(self):
        """Initial config should be None."""
        set_default_config(None)
        assert get_default_config() is None


class TestLLMStats:
    """Tests for LLM statistics tracking."""

    def setup_method(self):
        """Reset stats before each test."""
        reset_llm_stats()

    def test_initial_stats_are_zero(self):
        """Initial stats should all be zero."""
        stats = get_llm_stats()
        assert stats.text_calls == 0
        assert stats.json_schema_calls == 0
        assert stats.json_object_calls == 0

    def test_reset_stats(self):
        """Reset should clear all stats."""
        stats = get_llm_stats()
        stats.text_calls = 10
        stats.json_schema_calls = 5

        reset_llm_stats()
        stats = get_llm_stats()

        assert stats.text_calls == 0
        assert stats.json_schema_calls == 0


class TestStructuredResult:
    """Tests for StructuredResult dataclass."""

    def test_success_result(self):
        """Success result should have data and no error."""
        result = StructuredResult(success=True, data={"key": "value"})
        assert result.success is True
        assert result.data == {"key": "value"}
        assert result.error is None

    def test_failure_result(self):
        """Failure result should have error and no data."""
        result = StructuredResult(success=False, error="Something went wrong")
        assert result.success is False
        assert result.data is None
        assert result.error == "Something went wrong"

    def test_default_values(self):
        """Default values should be None."""
        result = StructuredResult(success=True)
        assert result.data is None
        assert result.error is None
