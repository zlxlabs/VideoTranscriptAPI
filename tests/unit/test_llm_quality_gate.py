"""#343 F1/F2/F4 quality-gate regressions. HTTP tests use OpenAI JSON fixtures."""

from __future__ import annotations

from unittest.mock import Mock as _UsageRecorderMock

import json
from io import StringIO
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest

from video_transcript_api.llm.core.config import LLMConfig
from video_transcript_api.llm.core.key_info_extractor import KeyInfo
from video_transcript_api.llm.core.llm_client import LLMClient
from video_transcript_api.llm.llm import LLMTruncatedError, call_llm_api, set_default_config
from video_transcript_api.llm.processors.chapters_processor import ChaptersProcessor
from video_transcript_api.llm.processors.chapters_validation import (
    CHAPTERS_OUTPUT_LANGUAGE_WARNING,
    _validate_and_normalize_start_segs,
    observe_chapters_output_language,
)
from video_transcript_api.llm.processors.chapters_validation import (
    logger as chapters_validation_logger,
)
from video_transcript_api.llm.processors.notes_processor import (
    NotesProcessor,
    compute_notes_anchor_fingerprint,
)
from video_transcript_api.llm.processors.speaker_aware_processor import (
    SpeakerAwareProcessor,
)
from video_transcript_api.llm.processors.summary_processor import SummaryProcessor
from video_transcript_api.llm.validators.unified_quality_validator import (
    UnifiedQualityValidator,
)
from video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    ChaptersStatus,
    NotesStatus,
    SummaryStatus,
)
from video_transcript_api.utils.logging.logger import load_config

_LONG_ZH = "这是一段足够长的中文内容，用来满足总结下限并模拟完整模型输出。" * 10
_INPUT_ZH = "原文字幕内容填充。" * 70
_LONG_TURN = "这是一段足够长的口播原文，校对应当保留主体内容而不是压成几个字。" * 2
_TRUNC = LLMTruncatedError("LLM-TRUNCATED: finish_reason=length")


def _chat_body(content: str, finish_reason: str, *, refusal: str | None = None) -> dict:
    message = {"role": "assistant", "content": content}
    if refusal is not None:
        message["refusal"] = refusal
    return {
        "id": "chatcmpl-quality-gate",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "test-model",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": {"prompt_tokens": 16, "completion_tokens": 48, "total_tokens": 64},
    }


def _install_http(bodies: list[dict]) -> list[httpx.Request]:
    captured: list[httpx.Request] = []
    queue = list(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=queue.pop(0))

    from video_transcript_api.llm import llm as llm_mod
    llm_mod.get_sync_client()._http = httpx.Client(
        base_url="https://api.test.invalid/v1",
        headers={"Authorization": "Bearer test-key"},
        transport=httpx.MockTransport(handler),
    )
    return captured


def _llm_http_config(**llm_extra):
    from video_transcript_api.llm import llm as llm_mod
    saved = (llm_mod._default_config, llm_mod._sync_client)
    llm_cfg = {
        "api_key": "test-key",
        "base_url": "https://api.test.invalid/v1",
        **llm_extra,
    }
    set_default_config({"llm": llm_cfg})
    try:
        yield
    finally:
        current = llm_mod._sync_client
        if current is not None and current is not saved[1]:
            current.close()
        llm_mod._default_config, llm_mod._sync_client = saved


@pytest.fixture
def llm_http():
    yield from _llm_http_config(max_retries=0, text_output={"max_retries": 0})


@pytest.fixture
def llm_http_default_retries():
    yield from _llm_http_config(
        content_fallbacks={"deepseek-v4-pro": ["deepseek-v4-flash"]},
    )


def _summary_processor() -> SummaryProcessor:
    return SummaryProcessor(
        llm_client=LLMClient(api_key="test-key", base_url="https://api.test.invalid/v1", usage_recorder=_UsageRecorderMock()),
        config=LLMConfig(
            api_key="test-key",
            base_url="https://api.test.invalid/v1",
            calibrate_model="test-model",
            summary_model="test-model",
            min_summary_threshold=500,
            summary_reasoning_effort="disabled",
        ),
    )


def test_length_finish_reason_raises(llm_http):
    _install_http([_chat_body(_LONG_ZH, "length")])
    with pytest.raises(LLMTruncatedError, match="LLM-TRUNCATED"):
        call_llm_api(model="test-model", prompt="p", system_prompt="s", task_type="summary")


def test_stop_finish_reason_returns_content(llm_http):
    _install_http([_chat_body(_LONG_ZH, "stop")])
    assert call_llm_api(
        model="test-model", prompt="p", system_prompt="s", task_type="summary"
    ) == _LONG_ZH


def test_summary_length_is_not_generated(llm_http):
    _install_http([_chat_body(_LONG_ZH, "length"), _chat_body(_LONG_ZH, "length")])
    result = _summary_processor().process(text=_INPUT_ZH, title="标题")
    assert result.status is SummaryStatus.FAILED
    assert result.text is None


def test_summary_truncation_retry_changes_prompt(llm_http):
    captured = _install_http([
        _chat_body(_LONG_ZH, "length"),
        _chat_body(_LONG_ZH, "stop"),
    ])
    result = _summary_processor().process(text=_INPUT_ZH, title="标题")
    assert result.status is SummaryStatus.GENERATED
    assert result.text == _LONG_ZH
    assert len(captured) == 2
    first = json.loads(captured[0].content)["messages"][-1]["content"]
    second = json.loads(captured[1].content)["messages"][-1]["content"]
    assert second != first
    assert "被截断" in second


def test_summary_stop_path_unchanged(llm_http):
    captured = _install_http([_chat_body(_LONG_ZH, "stop")])
    result = _summary_processor().process(text=_INPUT_ZH, title="标题")
    assert result.status is SummaryStatus.GENERATED
    assert result.text == _LONG_ZH
    assert len(captured) == 1


def _speaker(retries: int = 0) -> SpeakerAwareProcessor:
    config = MagicMock(spec=LLMConfig)
    config.calibrate_model = "test-model"
    config.calibrate_reasoning_effort = None
    config.max_calibration_retries = retries
    config.structured_fallback_strategy = "original"
    config.structured_validation_enabled = False
    config.calibration_concurrent_limit = 1
    config.min_calibrate_ratio = 0.8
    config.chunk_time_budget = 300
    config.min_correction_coverage = 0.5
    return SpeakerAwareProcessor(
        config=config,
        llm_client=MagicMock(),
        key_info_extractor=MagicMock(),
        speaker_inferencer=MagicMock(),
        quality_validator=MagicMock(),
    )


def _dialog(text: str) -> dict:
    return {
        "speaker": "A",
        "text": text,
        "start_time": "00:00:00",
        "end_time": "00:00:10",
        "duration": 10.0,
    }


def _calibrate(processor, chunk, corrections=None, error=None):
    if error is not None:
        processor.llm_client.call = MagicMock(side_effect=error)
    else:
        result = MagicMock()
        result.structured_output = {"corrections": corrections}
        processor.llm_client.call = MagicMock(return_value=result)
    return processor._calibrate_chunks(
        chunks=[chunk],
        original_chunks=[chunk],
        key_info=KeyInfo(
            names=[], places=[], technical_terms=[], brands=[],
            abbreviations=[], foreign_terms=[], other_entities=[],
        ),
        speaker_mapping={"A": "Alice"},
        title="t",
        description="",
        selected_models={
            "calibrate_model": "test-model",
            "calibrate_reasoning_effort": None,
        },
        language="zh",
    )[1]


def test_complete_calibration_is_full():
    edited = _LONG_TURN.replace("口播原文", "口播内容")
    stats = _calibrate(
        _speaker(),
        [_dialog(_LONG_TURN), _dialog(_LONG_TURN)],
        [{"id": 0, "text": edited}, {"id": 1, "text": edited}],
    )
    assert stats["calibration_status"] is CalibrationStatus.FULL


def test_condensed_long_turns_are_not_full():
    stats = _calibrate(
        _speaker(),
        [_dialog(_LONG_TURN), _dialog(_LONG_TURN)],
        [{"id": 0, "text": "压缩了"}, {"id": 1, "text": "也压缩"}],
    )
    assert stats["calibration_status"] is not CalibrationStatus.FULL
    assert stats["partial_count"] == 1


def test_short_filler_turns_are_not_killed():
    stats = _calibrate(
        _speaker(),
        [_dialog("嗯那个对对"), _dialog("好的好的")],
        [{"id": 0, "text": "对"}, {"id": 1, "text": "好"}],
    )
    assert stats["calibration_status"] is CalibrationStatus.FULL


def test_calibration_truncated_is_not_full():
    stats = _calibrate(
        _speaker(retries=0),
        [_dialog(_LONG_TURN), _dialog(_LONG_TURN)],
        error=_TRUNC,
    )
    assert stats["calibration_status"] is not CalibrationStatus.FULL
    assert stats["failed_count"] == 1


def test_chapters_all_english_pass():
    raw = [
        {"title": "Project goals", "gist": "This chapter explains the project goals in English.", "start_seg": 0},
        {"title": "Implementation plan", "gist": "This chapter describes the proposed approach and next steps.", "start_seg": 1},
    ]
    normalized, error = _validate_and_normalize_start_segs(raw, [0, 1])
    assert error is None
    assert [item["title"] for item in normalized] == ["Project goals", "Implementation plan"]


def test_chinese_chapter_not_rejected_by_validator():
    raw = [
        {"title": "Project goals", "gist": "This chapter explains the project goals in English.", "start_seg": 0},
        {
            "title": "项目背景与目标",
            "gist": "本章节介绍项目启动的背景，并说明团队希望解决的核心问题。",
            "start_seg": 1,
        },
    ]
    normalized, error = _validate_and_normalize_start_segs(raw, [0, 1])
    assert error is None
    assert normalized is not None
    assert normalized[1]["title"] == "项目背景与目标"


def test_chinese_title_with_english_proper_noun_passes():
    raw = [
        {"title": "FastAPI 缓存", "gist": "本章介绍 FastAPI 请求处理链路与中间件注册方式。", "start_seg": 0},
        {"title": "部署与观测", "gist": "说明生产环境的日志、指标与告警配置。", "start_seg": 1},
    ]
    normalized, error = _validate_and_normalize_start_segs(raw, [0, 1])
    assert error is None
    assert normalized[0]["title"] == "FastAPI 缓存"


def test_single_cjk_term_in_english_gist_not_rejected():
    raw = [
        {
            "title": "部署与观测",
            "gist": "This chapter covers the 缓存 layer for production traffic.",
            "start_seg": 0,
        },
        {"title": "方案设计", "gist": "本章说明实施方案与阶段安排。", "start_seg": 1},
    ]
    normalized, error = _validate_and_normalize_start_segs(raw, [0, 1])
    assert error is None
    assert normalized is not None


def test_full_english_gist_observed_as_drift_in_zh():
    raw = [
        {
            "title": "项目背景",
            "gist": "This chapter explains the project goals in English.",
            "start_seg": 0,
        },
        {
            "title": "Implementation plan",
            "gist": "This chapter describes the proposed approach and next steps.",
            "start_seg": 1,
        },
    ]
    normalized, error = _validate_and_normalize_start_segs(raw, [0, 1])
    assert error is None  # validator no longer rejects on language
    assert (
        observe_chapters_output_language(normalized, expected_language="zh") == "en"
    )


def test_chapters_truncated_is_not_generated():
    client = Mock()
    client.call.side_effect = _TRUNC
    processor = ChaptersProcessor(
        client,
        LLMConfig(
            api_key="test-key",
            base_url="https://api.test.invalid/v1",
            calibrate_model="test-model",
            summary_model="test-model",
            chapters_model="test-model",
            min_chapters_threshold=1,
        ),
    )
    result = processor.process(
        [
            {"text": "Transcript segment one with enough body.", "start_time": 0, "end_time": 120},
            {"text": "Transcript segment two with enough body.", "start_time": 120, "end_time": 240},
        ],
        title="Video",
    )
    assert result.status is ChaptersStatus.FAILED
    assert "LLM-TRUNCATED" in (result.error or "")


def test_notes_truncated_is_not_generated():
    class RaisingClient:
        def call(self, **kwargs):
            raise _TRUNC

    segments = [
        {"start_time": 0, "end_time": 5, "speaker": "Alice", "text": "第一句包含足够上下文避免密度重试。"},
        {"start_time": 5, "end_time": 10, "speaker": "Bob", "text": "第二句同样带有足够上下文。"},
    ]
    chapters = {
        "source": {"kind": "dialogs", "fingerprint": compute_notes_anchor_fingerprint(segments)},
        "chapters": [
            {"title": "第一章", "gist": "开场", "start_seg": 0, "end_seg": 0},
            {"title": "第二章", "gist": "后续", "start_seg": 1, "end_seg": 1},
        ],
    }
    config = LLMConfig(
        api_key="test-key",
        base_url="https://api.test.invalid/v1",
        calibrate_model="test-model",
        summary_model="test-model",
        notes_model="test-model",
        notes_concurrency=1,
    )
    with patch(
        "video_transcript_api.llm.processors.notes_processor.get_language",
        return_value="zh",
    ):
        result = NotesProcessor(RaisingClient(), config).process(
            chapters=chapters, structured_data={"dialogs": segments}
        )
    assert result.status is NotesStatus.FAILED
    assert "LLM-TRUNCATED" in (result.error or "")


_CORR_JSON = json.dumps(
    {"corrections": [{"id": 0, "text": _LONG_TURN}, {"id": 1, "text": _LONG_TURN}]},
    ensure_ascii=False,
)
_LENGTH_BODIES = [_chat_body(_CORR_JSON, "length")] * 3


def _http_speaker(*, validate: bool = False) -> SpeakerAwareProcessor:
    client = LLMClient(api_key="test-key", base_url="https://api.test.invalid/v1", usage_recorder=_UsageRecorderMock())
    weights = {
        "accuracy": 0.4, "completeness": 0.3, "fluency": 0.2, "format": 0.1,
    }
    validator = UnifiedQualityValidator(
        llm_client=client,
        model="test-model",
        reasoning_effort=None,
        score_weights=weights,
        overall_score_threshold=8.0,
        minimum_single_score=7.0,
    )
    config = LLMConfig(
        api_key="test-key",
        base_url="https://api.test.invalid/v1",
        calibrate_model="test-model",
        summary_model="test-model",
        calibration_concurrent_limit=1,
        structured_fallback_strategy="original",
        structured_validation_enabled=validate,
    )
    return SpeakerAwareProcessor(
        config=config,
        llm_client=client,
        key_info_extractor=MagicMock(),
        speaker_inferencer=MagicMock(),
        quality_validator=validator,
    )


def _http_calibrate(processor: SpeakerAwareProcessor):
    chunk = [_dialog(_LONG_TURN), _dialog(_LONG_TURN)]
    return processor._calibrate_chunks(
        chunks=[chunk],
        original_chunks=[chunk],
        key_info=KeyInfo(
            names=[], places=[], technical_terms=[], brands=[],
            abbreviations=[], foreign_terms=[], other_entities=[],
        ),
        speaker_mapping={"A": "Alice"},
        title="t",
        description="",
        selected_models={
            "calibrate_model": processor.config.calibrate_model,
            "calibrate_reasoning_effort": None,
        },
        language="zh",
    )[1]


def test_calibration_length_does_not_replay(llm_http_default_retries):
    captured = _install_http(list(_LENGTH_BODIES))
    stats = _http_calibrate(_http_speaker())
    assert len(captured) == 1
    assert stats["failed_count"] == 1
    assert stats["calibration_status"] is not CalibrationStatus.FULL


def test_validation_length_does_not_replay(llm_http_default_retries):
    captured = _install_http([
        _chat_body(_CORR_JSON, "stop"),
        _chat_body(_CORR_JSON, "length"),
        _chat_body(_CORR_JSON, "length"),
        _chat_body(_CORR_JSON, "length"),
    ])
    stats = _http_calibrate(_http_speaker(validate=True))
    assert len(captured) == 2
    assert captured[0].content != captured[1].content
    assert stats["calibration_status"] is not CalibrationStatus.FULL


def test_length_plus_text_refusal_raises_once(llm_http_default_retries):
    captured = _install_http([
        _chat_body("I cannot assist with this request.", "length"),
        _chat_body(_LONG_ZH, "stop"),
    ])
    with pytest.raises(LLMTruncatedError, match="LLM-TRUNCATED"):
        call_llm_api(
            model="deepseek-v4-pro",
            prompt="p",
            system_prompt="s",
            task_type="summary",
        )
    assert len(captured) == 1


def test_length_plus_message_refusal_raises_once(llm_http_default_retries):
    captured = _install_http([
        _chat_body("", "length", refusal="I cannot assist with this request."),
        _chat_body(_LONG_ZH, "stop"),
    ])
    with pytest.raises(LLMTruncatedError, match="LLM-TRUNCATED"):
        call_llm_api(
            model="deepseek-v4-pro",
            prompt="p",
            system_prompt="s",
            task_type="summary",
        )
    assert len(captured) == 1


def _chapters_processor():
    client = Mock()
    processor = ChaptersProcessor(
        client,
        LLMConfig(
            api_key="test-key",
            base_url="https://api.test.invalid/v1",
            calibrate_model="test-model",
            summary_model="test-model",
            chapters_model="test-model",
            min_chapters_threshold=1,
        ),
    )
    return processor, client


def _zh_segments():
    return [
        {"text": "分段一内容足够长用于生成章节。", "start_time": 0, "end_time": 120},
        {"text": "分段二内容足够长用于生成章节。", "start_time": 120, "end_time": 240},
    ]


@pytest.mark.parametrize(
    "title",
    ["2026", "本章介绍项目的实施方案。"],
    ids=["no-signal", "chinese"],
)
def test_chapters_processor_en_delivers_despite_foreign_title(monkeypatch, title):
    monkeypatch.setitem(load_config(), "language", "en")
    processor, client = _chapters_processor()
    client.call.return_value = Mock(structured_output={"chapters": [
        {"title": "Project goals", "gist": "This chapter explains the goals.", "start_seg": 0},
        {"title": title, "gist": "This chapter explains the implementation.", "start_seg": 1},
    ]})
    result, warnings = _process_capturing_warnings(processor, [
        {"text": "Transcript segment one.", "start_time": 0, "end_time": 120},
        {"text": "Transcript segment two.", "start_time": 120, "end_time": 240},
    ], title="Video")
    assert result.status is ChaptersStatus.GENERATED
    assert result.chapters[1].title == title
    assert warnings == []


def _process_capturing_warnings(processor, segments, title):
    captured = StringIO()
    sink_id = chapters_validation_logger.add(captured, format="{level.name} {message}")
    try:
        result = processor.process(segments, title=title)
    finally:
        chapters_validation_logger.remove(sink_id)
    warnings = [
        line
        for line in captured.getvalue().splitlines()
        if CHAPTERS_OUTPUT_LANGUAGE_WARNING in line
    ]
    return result, warnings


def test_chapters_processor_zh_full_english_gist_warns_and_delivers():
    processor, client = _chapters_processor()
    client.call.return_value = Mock(structured_output={"chapters": [
        {"title": "项目背景", "gist": "This chapter explains the project goals.", "start_seg": 0},
        {
            "title": "Implementation plan",
            "gist": "This chapter describes the approach and steps.",
            "start_seg": 1,
        },
    ]})
    result, warnings = _process_capturing_warnings(processor, _zh_segments(), title="视频")
    assert result.status is ChaptersStatus.GENERATED
    assert result.error is None
    assert len(warnings) == 1
    assert (
        f"{CHAPTERS_OUTPUT_LANGUAGE_WARNING}: expected=zh detected=en chapters=2"
        in warnings[0]
    )


def test_chapters_processor_zh_fastapi_cache_title_passes():
    processor, client = _chapters_processor()
    client.call.return_value = Mock(structured_output={"chapters": [
        {"title": "FastAPI 缓存", "gist": "本章介绍 FastAPI 请求处理链路。", "start_seg": 0},
        {"title": "部署与观测", "gist": "说明生产环境的日志、指标与告警配置。", "start_seg": 1},
    ]})
    result = processor.process(_zh_segments(), title="视频")
    assert result.status is ChaptersStatus.GENERATED
    assert result.chapters[0].title == "FastAPI 缓存"


def test_chapters_processor_zh_mixed_gist_delivers_without_warning():
    processor, client = _chapters_processor()
    client.call.return_value = Mock(structured_output={"chapters": [
        {
            "title": "项目背景",
            "gist": "This chapter explains the project goals in English.",
            "start_seg": 0,
        },
        {
            "title": "方案设计",
            "gist": "本章详细说明实施方案、阶段安排与验收标准，覆盖全部里程碑。",
            "start_seg": 1,
        },
    ]})
    result, warnings = _process_capturing_warnings(processor, _zh_segments(), title="视频")
    assert result.status is ChaptersStatus.GENERATED
    assert result.error is None
    assert warnings == []
