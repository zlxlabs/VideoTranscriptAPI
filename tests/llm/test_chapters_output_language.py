"""Output-language contract tests for chapter generation.

The per-field language hard gate is removed; drift on the full gist text is
observed once with a WARNING and never blocks delivery. All model responses
are mocked at the LLMClient.call() boundary; no real network calls are made.
Console-visible test output uses English only.
"""

from io import StringIO
from unittest.mock import Mock, patch

from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.processors import chapters_processor, chapters_validation
from video_transcript_api.llm.processors.chapters_validation import (
    CHAPTERS_OUTPUT_LANGUAGE_WARNING,
    observe_chapters_output_language,
)
from video_transcript_api.llm.prompts import CHAPTERS_SYSTEM_PROMPT
from video_transcript_api.utils.llm_status import ChaptersStatus


def _processor_for_response(chapters):
    response = Mock()
    response.structured_output = {"chapters": chapters}
    client = Mock()
    client.call.return_value = response
    config = LLMConfig(
        api_key="test-key",
        base_url="https://llm.invalid",
        calibrate_model="test-model",
        summary_model="test-model",
        chapters_model="test-model",
        min_chapters_threshold=1,
    )
    return chapters_processor.ChaptersProcessor(client, config), client


def _segments():
    return [
        {"text": "Transcript segment one.", "start_time": 0, "end_time": 120},
        {"text": "Transcript segment two.", "start_time": 120, "end_time": 240},
    ]


def _capture_validation_logs():
    captured_log = StringIO()
    sink_id = chapters_validation.logger.add(
        captured_log, format="{level.name} {message}"
    )
    return captured_log, sink_id


def _language_warnings(captured_log):
    return [
        line
        for line in captured_log.getvalue().splitlines()
        if CHAPTERS_OUTPUT_LANGUAGE_WARNING in line
    ]


def _process(processor, *, language):
    with patch(
        "video_transcript_api.llm.prompts.localized.get_language",
        return_value=language,
    ):
        return processor.process(_segments(), title="Video")


def test_english_mode_full_chinese_gist_warns_once_and_delivers():
    chapters = [
        {
            "title": "项目背景与目标",
            "gist": "本章节介绍项目启动的背景，并说明团队希望解决的核心问题。",
            "start_seg": 0,
        },
        {
            "title": "方案设计与实施",
            "gist": "本章节说明团队采用的实施方案，以及各阶段的具体安排。",
            "start_seg": 1,
        },
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="en")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    assert result.error is None
    assert len(result.chapters) == 2
    client.call.assert_called_once()
    assert "Write every chapter title and gist in English" in client.call.call_args.kwargs[
        "system_prompt"
    ]
    warnings = _language_warnings(captured_log)
    assert len(warnings) == 1
    assert f"{CHAPTERS_OUTPUT_LANGUAGE_WARNING}: expected=en detected=zh chapters=2" in warnings[0]
    assert warnings[0].startswith("WARNING")


def test_chinese_mode_full_english_gist_warns_once_and_delivers():
    chapters = [
        {
            "title": "Project goals",
            "gist": "This chapter explains the project's goals and the problem to solve.",
            "start_seg": 0,
        },
        {
            "title": "Implementation plan",
            "gist": "This chapter describes the proposed approach and the concrete steps.",
            "start_seg": 1,
        },
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="zh")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    assert result.error is None
    client.call.assert_called_once()
    warnings = _language_warnings(captured_log)
    assert len(warnings) == 1
    assert f"{CHAPTERS_OUTPUT_LANGUAGE_WARNING}: expected=zh detected=en chapters=2" in warnings[0]
    assert "ERROR" not in captured_log.getvalue()


def test_zh_mode_english_proper_noun_titles_no_warning():
    chapters = [
        {
            "title": "PICO Space Pro 上手体验",
            "gist": "本章节上手体验这款设备的核心功能，并总结适合的使用场景。",
            "start_seg": 0,
        },
        {
            "title": "翻唱 Someone Like You",
            "gist": "本章节复盘翻唱过程中的气息处理，并分享副歌情绪的表达技巧。",
            "start_seg": 1,
        },
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="zh")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    assert [chapter.title for chapter in result.chapters] == [
        "PICO Space Pro 上手体验",
        "翻唱 Someone Like You",
    ]
    client.call.assert_called_once()
    assert _language_warnings(captured_log) == []


def test_en_mode_chinese_proper_noun_title_no_warning():
    chapters = [
        {
            "title": "Dream of the Red Chamber 红楼梦",
            "gist": "This chapter introduces the novel's background and its author.",
            "start_seg": 0,
        },
        {
            "title": "Legacy and adaptations",
            "gist": "This chapter covers later adaptations across media formats.",
            "start_seg": 1,
        },
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="en")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    assert "红楼梦" in result.chapters[0].title
    client.call.assert_called_once()
    assert _language_warnings(captured_log) == []


def test_zh_mode_gist_beyond_2000_chars_participates_in_detection():
    # First gist fills the legacy 2000-char sampling window with English; the
    # Chinese gist sits entirely beyond it. Full-text scan (sample_size=None)
    # must classify the joined gists as zh, so no warning fires.
    chapters = [
        {"title": "Overview", "gist": "word " * 400, "start_seg": 0},
        {"title": "总结", "gist": "总结" * 500, "start_seg": 1},
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="zh")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    client.call.assert_called_once()
    assert _language_warnings(captured_log) == []


def test_no_signal_numeric_gists_deliver_without_warning():
    chapters = [
        {"title": "Chapter One", "gist": "12345 !@#$% 67890", "start_seg": 0},
        {"title": "Chapter Two", "gist": "98765 --- ####", "start_seg": 1},
    ]
    processor, client = _processor_for_response(chapters)
    captured_log, sink_id = _capture_validation_logs()
    try:
        result = _process(processor, language="zh")
    finally:
        chapters_validation.logger.remove(sink_id)

    assert result.status is ChaptersStatus.GENERATED
    assert len(result.chapters) == 2
    client.call.assert_called_once()
    assert _language_warnings(captured_log) == []


def test_observe_chapters_output_language_returns_detected_or_none():
    en_chapters = [{"gist": "This chapter explains the deployment pipeline."}]
    zh_chapters = [{"gist": "本章节说明部署流水线的各个阶段。"}]
    numeric_chapters = [{"gist": "12345 !@#$%"}]
    assert observe_chapters_output_language(en_chapters, expected_language="zh") == "en"
    assert observe_chapters_output_language(zh_chapters, expected_language="zh") == "zh"
    assert observe_chapters_output_language(numeric_chapters, expected_language="zh") is None


def test_chinese_system_prompt_carries_simplified_chinese_output_contract():
    assert "简体中文" in CHAPTERS_SYSTEM_PROMPT
    assert "保留原文" in CHAPTERS_SYSTEM_PROMPT
    assert "专有名词" in CHAPTERS_SYSTEM_PROMPT

    chapters = [
        {"title": "项目背景", "gist": "本章节介绍项目启动的背景与目标。", "start_seg": 0},
        {"title": "方案设计", "gist": "本章节说明实施方案与各阶段安排。", "start_seg": 1},
    ]
    processor, client = _processor_for_response(chapters)
    _process(processor, language="zh")
    system_prompt = client.call.call_args.kwargs["system_prompt"]
    assert "简体中文" in system_prompt
    assert "保留原文" in system_prompt


def test_english_mode_accepts_english_chapters():
    chapters = [
        {
            "title": "Project goals",
            "gist": "This chapter explains the project's goals and the problem the team aims to solve.",
            "start_seg": 0,
        },
        {
            "title": "Implementation plan",
            "gist": "This chapter describes the proposed approach and the steps for carrying it out.",
            "start_seg": 1,
        },
    ]
    processor, client = _processor_for_response(chapters)

    result = _process(processor, language="en")

    assert result.status is ChaptersStatus.GENERATED
    assert [chapter.title for chapter in result.chapters] == [
        "Project goals",
        "Implementation plan",
    ]
    client.call.assert_called_once()
