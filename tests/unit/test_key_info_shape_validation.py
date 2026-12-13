"""Regression: key-info model output shape, and no silent LLM disk cache.

Invalid list elements must be dropped before they reach prompt join.
A non-list field fails the same way as a failed extraction (empty KeyInfo).
LLMCoordinator must be given a media cache; the legacy accessor must
inject one instead of falling through to the deleted month-keyed cache.

Console output is English only.
"""

from unittest.mock import Mock as _UsageRecorderMock

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from loguru import logger

from video_transcript_api.llm.coordinator import LLMCoordinator
from video_transcript_api.llm.core.key_info_extractor import (
    KeyInfo,
    KeyInfoExtractor,
)

_EMPTY_KEY_INFO = {
    "names": [],
    "places": [],
    "technical_terms": [],
    "brands": [],
    "abbreviations": [],
    "foreign_terms": [],
    "other_entities": [],
}


def _llm_config():
    return {
        "llm": {
            "api_key": "test-key",
            "base_url": "http://test.invalid",
            "calibrate_model": "test-model",
            "summary_model": "test-model",
        }
    }


@pytest.fixture
def warnings_sink():
    """Capture loguru WARNING+ lines. caplog does not see loguru sinks."""
    messages = []
    sink_id = logger.add(
        lambda message: messages.append(str(message.record["message"])),
        level="WARNING",
    )
    try:
        yield messages
    finally:
        logger.remove(sink_id)


def test_extract_drops_invalid_elements_and_keeps_strings(warnings_sink):
    """Mixed elements are dropped; an all-string payload is copied into the prompt."""
    mixed = {
        "names": ["", "AliceKept", 987654, {"id": "obj-token"}],
        "places": ["Tokyo"],
        "technical_terms": ["PyTorch", 1, {"name": "obj-term"}],
        "brands": [],
        "abbreviations": [],
        "foreign_terms": [],
        "other_entities": [],
    }
    clean = {
        "names": ["Alice", "Bob"],
        "places": ["Tokyo"],
        "technical_terms": ["PyTorch"],
        "brands": ["OpenAI"],
        "abbreviations": ["AI"],
        "foreign_terms": ["fine-tuning"],
        "other_entities": ["2024"],
    }
    llm = MagicMock()
    llm.call.return_value = SimpleNamespace(structured_output=mixed)
    extractor = KeyInfoExtractor(llm_client=llm, model="test-model")

    mixed_info = extractor.extract(title="Mixed title")
    mixed_prompt = mixed_info.format_for_prompt()

    assert mixed_info.names == ["AliceKept"]
    assert mixed_info.places == ["Tokyo"]
    assert mixed_info.technical_terms == ["PyTorch"]
    assert "AliceKept" in mixed_prompt
    assert "Tokyo" in mixed_prompt
    assert "PyTorch" in mixed_prompt
    assert "987654" not in mixed_prompt
    assert "obj-token" not in mixed_prompt
    assert "obj-term" not in mixed_prompt
    assert ", AliceKept" not in mixed_prompt
    assert "key-info-invalid-element-dropped" in "\n".join(warnings_sink)

    warnings_sink.clear()
    llm.call.return_value = SimpleNamespace(structured_output=clean)
    clean_info = extractor.extract(title="Clean title", author="Ann", description="Desc")
    clean_prompt = clean_info.format_for_prompt()

    assert clean_info.to_dict() == clean
    assert "- \u4eba\u540d\uff08\u6b63\u786e\u5199\u6cd5\uff09: Alice, Bob" in clean_prompt
    assert "Tokyo" in clean_prompt
    assert "PyTorch" in clean_prompt
    assert "OpenAI" in clean_prompt
    assert "fine-tuning" in clean_prompt
    assert "2024" in clean_prompt
    assert "key-info-invalid-element-dropped" not in "\n".join(warnings_sink)


def test_extractor_rejects_legacy_positional_arguments():
    """Removed cache arguments must not bind by position to model or author.

    Before the cache layer was deleted, KeyInfoExtractor took cache_manager as
    the second positional argument and extract() took platform/media_id after
    description. A stale positional caller has to fail loudly instead of
    silently passing a cache object as model.
    """
    llm = MagicMock()

    with pytest.raises(TypeError, match="positional"):
        KeyInfoExtractor(llm, "test-model")
    with pytest.raises(TypeError, match="positional"):
        KeyInfoExtractor(llm, None, "test-model")

    extractor = KeyInfoExtractor(llm_client=llm, model="test-model")

    with pytest.raises(TypeError, match="positional"):
        extractor.extract("Only title", "Author")

    llm.call.return_value = SimpleNamespace(structured_output=_EMPTY_KEY_INFO)
    assert extractor.extract("Only title").to_dict() == _EMPTY_KEY_INFO


def test_non_list_key_info_field_returns_empty_key_info():
    """A field that is not a list fails closed, same as an extraction error."""
    llm = MagicMock()
    llm.call.return_value = SimpleNamespace(
        structured_output={
            "names": "Alice",
            "places": [],
            "technical_terms": [],
            "brands": [],
            "abbreviations": [],
            "foreign_terms": [],
            "other_entities": [],
        }
    )
    extractor = KeyInfoExtractor(llm_client=llm, model="test-model")

    info = extractor.extract(title="Bad structure")

    assert isinstance(info, KeyInfo)
    assert info.to_dict() == _EMPTY_KEY_INFO
    llm.call.assert_called_once()


def test_coordinator_omitting_media_cache_manager_raises(tmp_path):
    """Omitting media_cache_manager must fail before any disk cache is built."""
    with pytest.raises(TypeError, match="media_cache_manager"):
        LLMCoordinator(config_dict=_llm_config(), cache_dir=str(tmp_path))


def test_coordinator_none_media_cache_manager_raises(tmp_path):
    """Explicit None must not fall through to the deleted LLM disk cache."""
    with pytest.raises(TypeError, match="media_cache_manager"):
        LLMCoordinator(
            config_dict=_llm_config(),
            cache_dir=str(tmp_path),
            media_cache_manager=None,
            usage_recorder=_UsageRecorderMock(),
        )


def test_legacy_get_llm_coordinator_passes_media_cache(monkeypatch):
    """The unbound runtime accessor injects the media cache manager."""
    import video_transcript_api.api.context as context

    sentinel = object()
    captured = {}

    class _FakeCoordinator:
        def __init__(self, config_dict, cache_dir, media_cache_manager=None, **kwargs):
            captured["cache_dir"] = cache_dir
            captured["media_cache_manager"] = media_cache_manager

    monkeypatch.setattr(context, "_legacy_llm_coordinator", None)
    monkeypatch.setattr(
        context,
        "get_config",
        lambda: {"storage": {"cache_dir": "/tmp/vta-cache-not-used"}},
    )
    monkeypatch.setattr(context, "get_cache_manager", lambda: sentinel)
    monkeypatch.setattr(
        "video_transcript_api.llm.LLMCoordinator",
        _FakeCoordinator,
    )

    first = context.get_llm_coordinator()
    second = context.get_llm_coordinator()

    assert first is second
    assert captured["cache_dir"] == "/tmp/vta-cache-not-used"
    assert captured["media_cache_manager"] is sentinel
