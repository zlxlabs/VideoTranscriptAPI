"""Strict structured-output contract on the real production consumers (#434).

Each production consumer is driven through its real code path (real LLMClient,
only the llm-compat SyncLLMClient boundary is faked) with an empty config, i.e.
exactly what an out-of-the-box / example config produces. Every payload that
goes out as ``json_schema`` must be strict-clean (closed objects with a complete
``required`` list); the dynamic-map speaker schema must go out as
``json_object`` instead of pretending to fit strict.
"""

from unittest.mock import Mock as _UsageRecorderMock

import json
from unittest.mock import patch


def _collect_strict_violations(node, path="--", problems=None):
    """List every place where ``node`` breaks the OpenAI strict contract.

    Strict structured outputs require, for each object node: a closed object
    (``additionalProperties: false``) and every property listed in
    ``required``. Dynamic maps (``additionalProperties`` holding a schema)
    cannot satisfy this and must run the compatible json_object mode instead.
    """
    if problems is None:
        problems = []
    if not isinstance(node, dict):
        return problems

    if node.get("type") == "object" or "properties" in node:
        if node.get("additionalProperties", True) is not False:
            problems.append(f"{path}: additionalProperties is not False")
        properties = node.get("properties") or {}
        required = node.get("required")
        if not isinstance(required, list) or sorted(required) != sorted(properties):
            problems.append(f"{path}: required does not list every property")
        for key, child in properties.items():
            _collect_strict_violations(child, f"{path}.{key}", problems)

    if node.get("type") == "array":
        _collect_strict_violations(node.get("items"), f"{path}[]", problems)

    for child in node.get("anyOf") or ():
        _collect_strict_violations(child, f"{path}|anyOf", problems)

    return problems


class _FakeChatResult:
    """Minimal llm-compat ChatResult stand-in (str() yields the content)."""

    def __init__(self, content):
        self.content = content
        self.fallback_from = None
        self.model = "test"

    def __str__(self):
        return self.content


class _RecordingSyncClient:
    """Fake llm-compat client: records response_format, replays payloads."""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def chat(self, model, messages, **kwargs):
        self.calls.append(
            {
                "model": model,
                "messages": messages,
                "response_format": kwargs.get("response_format"),
            }
        )
        return _FakeChatResult(json.dumps(self.payloads.pop(0), ensure_ascii=False))

    def response_formats(self):
        return [call["response_format"] for call in self.calls]


class TestProductionStrictContract:
    """#434: capture the response_format four real consumers actually emit.

    Each consumer is driven through its real code path (real LLMClient, only
    the llm-compat SyncLLMClient boundary is faked) with an empty config, i.e.
    exactly what an out-of-the-box / example config produces. Every payload
    that goes out as ``json_schema`` must be strict-clean (closed objects with
    a complete ``required`` list); the dynamic-map speaker schema must go out
    as ``json_object`` instead of pretending to be strict.
    """

    MODEL = "gpt-4o"

    def _recorder(self, payloads):
        return _RecordingSyncClient(payloads)

    @staticmethod
    def _llm_client():
        from video_transcript_api.llm.core.llm_client import LLMClient

        return LLMClient(
            api_key="test-key",
            base_url="https://example.invalid/v1",
            config={},
            usage_recorder=_UsageRecorderMock(),
        )

    def _patch(self, recorder):
        return patch(
            "video_transcript_api.llm.llm.get_sync_client", return_value=recorder
        )

    def test_key_info_extractor_strict_payload_is_closed_and_complete(self):
        from video_transcript_api.llm.core.key_info_extractor import KeyInfoExtractor

        payload = {
            "names": ["Alice"],
            "places": [],
            "technical_terms": [],
            "brands": [],
            "abbreviations": [],
            "foreign_terms": [],
            "other_entities": [],
        }
        recorder = self._recorder([payload])
        extractor = KeyInfoExtractor(llm_client=self._llm_client(), model=self.MODEL)

        with self._patch(recorder):
            key_info = extractor.extract("Title")

        assert key_info.names == ["Alice"]
        formats = recorder.response_formats()
        assert len(formats) == 1
        assert formats[0]["type"] == "json_schema"
        assert formats[0]["json_schema"]["strict"] is True
        assert _collect_strict_violations(formats[0]["json_schema"]["schema"]) == []

    def test_share_card_processor_strict_payload_is_closed_and_complete(self):
        from video_transcript_api.llm.core.config import LLMConfig
        from video_transcript_api.llm.processors.share_card_processor import (
            ShareCardProcessor,
        )

        recorder = self._recorder(
            [{"headline": "Title", "points": ["Point"], "overview": "An overview."}]
        )
        processor = ShareCardProcessor(
            llm_client=self._llm_client(),
            config=LLMConfig.from_dict(
                {
                    "llm": {
                        "api_key": "test-key",
                        "base_url": "https://example.invalid/v1",
                        "calibrate_model": self.MODEL,
                        "summary_model": self.MODEL,
                        "summary_reasoning_effort": "disabled",
                        "min_summary_threshold": 0,
                    }
                }
            ),
        )

        with self._patch(recorder):
            result = processor.process(
                summary_text="A summary body long enough to be valid.",
                title="Title",
                selected_models={"share_card_model": self.MODEL},
            )

        assert result.card is not None, result.error
        formats = recorder.response_formats()
        assert len(formats) == 1
        assert formats[0]["type"] == "json_schema"
        assert _collect_strict_violations(formats[0]["json_schema"]["schema"]) == []

    def test_unified_quality_validator_strict_payload_is_closed_and_complete(self):
        from video_transcript_api.llm.validators.unified_quality_validator import (
            UnifiedQualityValidator,
        )

        payload = {
            "scores": {
                "accuracy": 9,
                "completeness": 9,
                "fluency": 9,
                "format": 9,
            },
            "issues": [],
            "deleted_content_analysis": "",
            "recommendation": "keep",
        }
        recorder = self._recorder([payload])
        validator = UnifiedQualityValidator(
            llm_client=self._llm_client(),
            model=self.MODEL,
            reasoning_effort=None,
            score_weights={
                "accuracy": 0.4,
                "completeness": 0.3,
                "fluency": 0.2,
                "format": 0.1,
            },
            overall_score_threshold=8.0,
            minimum_single_score=7.0,
        )

        with self._patch(recorder):
            result = validator.validate("original text", "calibrated text")

        assert result["passed"] is True, result
        assert result["scores"]["accuracy"] == 9
        formats = recorder.response_formats()
        assert len(formats) == 1
        assert formats[0]["type"] == "json_schema"
        assert _collect_strict_violations(formats[0]["json_schema"]["schema"]) == []

    def test_speaker_inferencer_uses_compatible_mode_for_dynamic_maps(self):
        """The speaker schema maps unknown label keys -> values; strict mode
        cannot express that, so the call must go out as json_object."""
        from video_transcript_api.llm.core.speaker_inferencer import SpeakerInferencer

        payload = {
            "speaker_mapping": {"Speaker1": "Speaker1", "Speaker2": "Speaker2"},
            "confidence": {"Speaker1": 0.1, "Speaker2": 0.1},
            "candidates": {"Speaker1": [], "Speaker2": []},
            "roles": {},
            "reasoning": "no evidence",
        }
        recorder = self._recorder([payload])
        inferencer = SpeakerInferencer(
            llm_client=self._llm_client(),
            cache_manager=None,
            model=self.MODEL,
        )
        dialogs = [
            {"speaker": "Speaker1", "text": "Hello there", "start_time": 0.0},
            {"speaker": "Speaker2", "text": "Hi back", "start_time": 1.0},
        ]

        with self._patch(recorder):
            result = inferencer.infer(
                speakers=["Speaker1", "Speaker2"],
                dialogs=dialogs,
                title="Title",
            )

        assert result["source"] == "llm"
        assert set(result["mapping"]) == {"Speaker1", "Speaker2"}
        formats = recorder.response_formats()
        assert formats and all(fmt == {"type": "json_object"} for fmt in formats)


def test_prefixed_models_use_compatible_mode():
    from video_transcript_api.llm.llm import _get_json_mode_for_model

    for model in ("deepseek/deepseek-chat", "openrouter/qwen-2", "gateway/GLM-4"):
        assert _get_json_mode_for_model(model, {}) == "json_object"
    assert _get_json_mode_for_model("gateway/gpt-4o", {}) == "json_schema"


def test_json_object_recursively_enforces_schema():
    from video_transcript_api.llm.llm import _validate_required_fields

    schema = {
        "type": "object", "required": ["entries"], "additionalProperties": False,
        "properties": {"entries": {"type": "array", "items": {
            "type": "object", "required": ["kind", "value"],
            "properties": {"kind": {"enum": ["a", "b"]},
                           "value": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
            "additionalProperties": False,
        }}, "mapping": {"type": "object", "additionalProperties": {"type": "string"}}},
    }
    valid = {"entries": [{"kind": "a", "value": None}], "mapping": {"x": "ok"}}
    assert _validate_required_fields(valid, schema) == (True, "")
    for invalid in (
        {"entries": "bad"}, {"entries": [{"kind": "c", "value": 1}]},
        {"entries": [{"kind": "a", "value": True}]}, {"entries": [{}]},
        {"entries": [{"kind": "a", "value": 1, "extra": 1}]},
        {"entries": [], "mapping": {"x": 3}},
    ):
        assert not _validate_required_fields(invalid, schema)[0], invalid


def test_prefixed_json_object_rejects_invalid_payload_then_accepts_correction():
    from video_transcript_api.llm.llm import call_llm_api

    schema = {"type": "object", "required": ["items"], "properties": {
        "items": {"type": "array", "items": {"type": "integer"}},
    }}
    recorder = _RecordingSyncClient([{"items": ["bad"]}, {"items": [2]}])
    with patch("video_transcript_api.llm.llm.get_sync_client", return_value=recorder):
        result = call_llm_api("deepseek/deepseek-chat", "prompt", response_schema=schema,
                              config={"llm": {"json_output": {"max_retries": 1}}})
    assert result.success is True
    assert result.data == {"items": [2]}
    assert recorder.response_formats() == [{"type": "json_object"}] * 2
    assert "Format error:" in recorder.calls[1]["messages"][-1]["content"]


def test_model_mode_mapping_preserves_qualified_patterns_and_order():
    from video_transcript_api.llm.llm import _get_json_mode_for_model

    config = {"llm": {"json_output": {"mode_by_model": {
        "vendor/deepseek*": "json_schema", "deepseek*": "json_object",
        "*/specific": "json_object", "gateway*": "json_object",
    }}}}
    assert _get_json_mode_for_model("vendor/deepseek-chat", config) == "json_schema"
    assert _get_json_mode_for_model("other/deepseek-chat", config) == "json_object"
    assert _get_json_mode_for_model("gateway/other", config) == "json_object"
    assert _get_json_mode_for_model("a/vendor/deepseek-chat", config) == "json_object"
    assert _get_json_mode_for_model("other/specific", config) == "json_object"


def test_schema_enum_numeric_equality_excludes_boolean_even_when_nested():
    from video_transcript_api.llm.llm import _validate_required_fields

    def valid(value, enum, field_type=None):
        field = {"enum": enum}
        if field_type is not None:
            field["type"] = field_type
        return _validate_required_fields({"value": value}, {"properties": {"value": field}})[0]

    assert valid(1.0, [1], "integer")
    assert valid(1, [1.0], "number")
    assert valid({"a": [1.0]}, [{"a": [1]}])
    assert not valid(True, [1])
    assert not valid(False, [0])
    assert not valid(1, [True])
    assert not valid(True, [1], "integer")
    assert not valid(False, [0], "number")
    assert not valid({"a": [True]}, [{"a": [1]}])
