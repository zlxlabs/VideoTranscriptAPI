"""Public-entry regressions for issue #343 F3 and F5."""

from unittest.mock import Mock

import pytest

from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.segmenters.dialog_segmenter import DialogSegmenter
from video_transcript_api.risk_control.text_sanitizer import TextSanitizer


@pytest.mark.parametrize(
    ("texts", "expected_lengths"),
    [
        pytest.param(["a" * 750, "b" * 750, "c" * 50], [1500, 50], id="regular"),
        pytest.param(["a" * 3000, "b" * 50], [1500, 1500, 50], id="split-dialog"),
    ],
)
def test_short_dialog_tail_stays_separate_when_merge_exceeds_cap(texts, expected_lengths):
    config = Mock(
        spec=LLMConfig,
        min_chunk_length=300,
        max_chunk_length=1500,
        preferred_chunk_length=800,
    )
    dialogs = [{"speaker": "A", "text": text} for text in texts]

    chunks = DialogSegmenter(config).segment(dialogs)

    assert "".join(dialog["text"] for chunk in chunks for dialog in chunk) == "".join(texts)
    actual_lengths = [sum(len(dialog["text"]) for dialog in chunk) for chunk in chunks]
    assert actual_lengths == expected_lengths


@pytest.mark.parametrize(
    ("words", "matched_words"),
    [
        pytest.param({"xy", "yz", "bad"}, {"XY", "YZ", "BAD"}, id="overlap"),
        pytest.param({"xyz", "yz", "bad"}, {"XYZ", "YZ", "BAD"}, id="nested"),
    ],
)
def test_sanitizer_removes_only_the_union_outside_urls(words, matched_words):
    result = TextSanitizer(words).sanitize("left XYZ! https://example.com/XYZ BAD right.")

    assert result["has_sensitive"] is True
    assert set(result["sensitive_words"]) == matched_words
    assert result["sanitized_text"] == "left ! https://example.com/XYZ  right."


@pytest.mark.parametrize(
    ("word", "text", "matched", "remaining"),
    [
        pytest.param("xy", "\u0130XY!", "XY", "\u0130!", id="after-expansion"),
        pytest.param("\u0307x", "\u0130XY!", "\u0130X", "Y!", id="inside-expansion"),
        pytest.param("xi", "\u0130 X\u0130!", "X\u0130", "\u0130 !", id="ends-inside-expansion"),
        pytest.param("a\u03c2", "\u0130 A\u03a3!", "A\u03a3", "\u0130 !", id="contextual-lowercase"),
        pytest.param(
            "xy", "\u0130 https://e.invalid/XY XY! xy?", "XY",
            "\u0130 https://e.invalid/XY ! ?", id="remove-all-outside-url",
        ),
    ],
)
def test_sanitizer_reports_and_removes_original_unicode_spans(word, text, matched, remaining):
    assert TextSanitizer({word}).sanitize(text) == {
        "has_sensitive": True,
        "sensitive_words": [matched],
        "sanitized_text": remaining,
    }


@pytest.mark.parametrize("text_type", ["general", "summary"])
def test_sanitizer_ignores_url_only_match_after_unicode_expansion(text_type):
    text = "\u0130 https://e.invalid/X"

    assert TextSanitizer({"x"}).sanitize(text, text_type=text_type) == {
        "has_sensitive": False,
        "sensitive_words": [],
        "sanitized_text": text,
    }
