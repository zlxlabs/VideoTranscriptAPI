"""Parallel summary/chapters branch tests for LLMCoordinator.process().

Card 1 of the vta-fast-track-pipeline design (plan: agent-records). Locked
behaviours:
- With both summary and chapters requested in the same round, the two
  branches really run concurrently in distinct worker threads (proven with
  a threading.Barrier, not wall-clock sleeps), and the contextvars audit
  context (task_id + stage) propagates into each branch without cross-talk.
- share_card stays on the summary branch right after a GENERATED summary;
  a chapters failure never touches summary/share_card and a summary
  failure never touches chapters.
- Single-branch rounds (skip_summary=True / skip_chapters=True) behave
  exactly like the former serial pipeline.

All LLM calls are mocked; no real request is ever sent.
Console output must be English only.
"""

from __future__ import annotations

from unittest.mock import Mock as _UsageRecorderMock

import threading
from unittest.mock import Mock, patch

import pytest

from video_transcript_api.llm import LLMCoordinator
from video_transcript_api.llm.core.usage_context import (
    bind_task_id,
    get_context,
    reset_context_for_testing,
)
from video_transcript_api.utils.llm_status import ChaptersStatus, SummaryStatus

CONFIG_DICT = {
    "llm": {
        "api_key": "test_key",
        "base_url": "http://test.api.com",
        "calibrate_model": "test-model",
        "summary_model": "test-summary-model",
        "key_info_model": "test-model",
        "speaker_model": "test-model",
        "min_summary_threshold": 500,
        "min_chapters_threshold": 200,
        "segmentation": {},
        "structured_calibration": {},
    }
}

VALID_CARD = {
    "headline": "Catchy headline",
    "points": ["point one", "point two"],
}

TIMELINE_SEGMENTS = [
    {
        "text": f"Timeline segment {i} talks about topic {i} in reasonable "
        "depth for the chapter splitter. ",
        "start_time": i * 60,
        "end_time": i * 60 + 60,
    }
    for i in range(4)
]

CHAPTERS_OK = [
    {"title": "Opening part", "gist": "First part of the talk.", "start_seg": 0},
    {"title": "Deep dive part", "gist": "Second part of the talk.", "start_seg": 2},
]


def _summary_ok_response():
    response = Mock()
    # Length must clear the English S-band floor (600 chars) so the floor
    # guard does not turn this into a retry/FAILED round.
    response.text = "## Overview\nGenerated summary body. " * 20
    response.structured_output = None
    return response


def _chapters_ok_response():
    response = Mock()
    response.structured_output = {"chapters": [dict(c) for c in CHAPTERS_OK]}
    response.text = ""
    return response


def _mock_llm_response(*args, **kwargs):
    """Route mocked LLM calls by task_type (coordinator round-trip)."""
    task_type = kwargs.get("task_type", "")

    if task_type in ("summary",):
        return _summary_ok_response()
    if task_type in ("chapters",):
        return _chapters_ok_response()

    response = Mock()
    if task_type in ("key_info", "key_info_extraction"):
        response.structured_output = {
            "names": [],
            "places": [],
            "technical_terms": [],
            "brands": [],
            "abbreviations": {},
            "foreign_terms": [],
            "other_entities": [],
        }
        response.text = ""
    elif task_type == "share_card":
        response.structured_output = dict(VALID_CARD)
        response.text = ""
    else:
        response.text = "Calibrated long text. " * 100
        response.structured_output = None

    return response


def _make_coordinator():
    with patch("video_transcript_api.llm.core.llm_client.LLMClient.call"):
        return LLMCoordinator(
            config_dict=CONFIG_DICT,
            cache_dir="./test_cache_dir",
            media_cache_manager=object(),
            usage_recorder=_UsageRecorderMock(),
        )


def _run_process(coordinator, **overrides):
    kwargs = {
        "content": "Long enough text for summary. " * 100,
        "title": "Test Title",
        "platform": "youtube",
        "timeline_segments": [dict(s) for s in TIMELINE_SEGMENTS],
        "timeline_segments_kind": "segments",
        "expected_files_loc": None,
        "use_speaker_recognition": False,
    }
    kwargs.update(overrides)
    return coordinator.process(**kwargs)


@pytest.fixture(autouse=True)
def _english_output_language(monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.llm.processors.summary_processor.get_language",
        lambda: "en",
    )
    monkeypatch.setattr(
        "video_transcript_api.llm.prompts.localized.get_language",
        lambda: "en",
    )
    monkeypatch.setattr(
        "video_transcript_api.llm.processors.chapters_processor.is_english",
        lambda: True,
    )


@pytest.fixture(autouse=True)
def _clean_call_context():
    reset_context_for_testing()
    yield
    reset_context_for_testing()


class TestParallelBranches:
    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_summary_and_chapters_run_concurrently_with_context(self, mock_call):
        """Both branches must really overlap: each branch head blocks on a
        shared Barrier (a serial pipeline times out here and both rounds end
        FAILED) inside its own worker thread, with task_id propagated and no
        stage cross-talk."""
        barrier = threading.Barrier(2, timeout=2.0)
        observed = {}

        def racing_response(*args, **kwargs):
            task_type = kwargs.get("task_type", "")
            if task_type in ("summary", "chapters", "share_card"):
                ctx = get_context()
                observed[task_type] = {
                    "task_id": ctx["task_id"],
                    "stage": ctx["stage"],
                    "thread": threading.get_ident(),
                }
                if task_type in ("summary", "chapters"):
                    # Both branch heads must be alive at the same time.
                    barrier.wait()
            return _mock_llm_response(*args, **kwargs)

        bind_task_id("task-parallel-round")
        mock_call.side_effect = racing_response
        coordinator = _make_coordinator()

        result = _run_process(coordinator)

        stats = result["stats"]
        assert stats["summary_status"] == SummaryStatus.GENERATED
        assert stats["chapters_status"] == ChaptersStatus.GENERATED
        assert observed["summary"]["task_id"] == "task-parallel-round"
        assert observed["summary"]["stage"] == "summary"
        assert observed["chapters"]["task_id"] == "task-parallel-round"
        assert observed["chapters"]["stage"] == "chapters"
        assert observed["share_card"]["task_id"] == "task-parallel-round"
        assert observed["share_card"]["stage"] == "share_card"
        assert (
            observed["summary"]["thread"] != observed["chapters"]["thread"]
        ), "branches must run in distinct worker threads"
        assert result["share_card"] is not None
        assert result["share_card_error"] is None

    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_chapters_failure_does_not_touch_summary_or_share_card(self, mock_call):
        """A chapters-branch exception stays contained: summary and share card
        still come back GENERATED with a valid card."""

        def failing_chapters(*args, **kwargs):
            if kwargs.get("task_type") == "chapters":
                raise RuntimeError("chapters backend exploded")
            return _mock_llm_response(*args, **kwargs)

        mock_call.side_effect = failing_chapters
        coordinator = _make_coordinator()

        result = _run_process(coordinator)

        assert result["stats"]["summary_status"] == SummaryStatus.GENERATED
        assert result["summary_text"] is not None
        assert result["share_card"] is not None
        assert result["share_card_error"] is None
        assert result["stats"]["chapters_status"] == ChaptersStatus.FAILED
        assert "chapters backend exploded" in result["stats"]["chapters_error"]

    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_summary_failure_does_not_touch_chapters(self, mock_call):
        """A summary-branch exception stays contained: chapters still come
        back GENERATED and no share card is attempted."""

        def failing_summary(*args, **kwargs):
            if kwargs.get("task_type") in ("summary", "share_card"):
                raise RuntimeError("summary backend exploded")
            return _mock_llm_response(*args, **kwargs)

        mock_call.side_effect = failing_summary
        coordinator = _make_coordinator()

        result = _run_process(coordinator)

        assert result["stats"]["summary_status"] == SummaryStatus.FAILED
        assert result["summary_text"] is None
        assert result["share_card"] is None
        assert result["share_card_error"] is None
        assert result["stats"]["chapters_status"] == ChaptersStatus.GENERATED
        assert result["stats"]["chapters"]
        assert not any(
            c.kwargs.get("task_type") == "share_card"
            for c in mock_call.call_args_list
        )

    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_skip_summary_keeps_chapters_serial_behaviour(self, mock_call):
        """skip_summary=True: no summary/share-card attempt, chapters behaves
        like the former serial pipeline (sync, honest statuses)."""
        mock_call.side_effect = _mock_llm_response
        coordinator = _make_coordinator()

        result = _run_process(coordinator, skip_summary=True)

        assert result["summary_text"] is None
        assert result["share_card"] is None
        assert result["share_card_error"] is None
        assert result["stats"]["summary_status"] is None
        assert result["stats"]["chapters_status"] == ChaptersStatus.GENERATED
        assert result["stats"]["chapters_source_kind"] == "segments"
        assert not any(
            c.kwargs.get("task_type") == "summary"
            for c in mock_call.call_args_list
        )
        assert not any(
            c.kwargs.get("task_type") == "share_card"
            for c in mock_call.call_args_list
        )

    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_skip_chapters_keeps_summary_and_share_card_behaviour(self, mock_call):
        """skip_chapters=True: summary + share card behave like the former
        serial pipeline; chapters stays 'not attempted' (None status)."""
        mock_call.side_effect = _mock_llm_response
        coordinator = _make_coordinator()

        result = _run_process(coordinator, skip_chapters=True)

        assert result["stats"]["summary_status"] == SummaryStatus.GENERATED
        assert result["summary_text"] is not None
        assert result["share_card"] is not None
        assert result["stats"]["chapters_status"] is None
        assert result["stats"]["chapters_source_kind"] is None
        assert result["stats"]["chapters"] == []
        assert not any(
            c.kwargs.get("task_type") == "chapters"
            for c in mock_call.call_args_list
        )

    @patch("video_transcript_api.llm.core.llm_client.LLMClient.call")
    def test_both_skipped_keeps_round_unattempted(self, mock_call):
        """skip_summary=True + skip_chapters=True: neither branch may run at
        all -- both statuses stay None ('not attempted this round')."""
        mock_call.side_effect = _mock_llm_response
        coordinator = _make_coordinator()

        result = _run_process(coordinator, skip_summary=True, skip_chapters=True)

        assert result["stats"]["summary_status"] is None
        assert result["stats"]["chapters_status"] is None
        assert result["stats"]["chapters_source_kind"] is None
        assert result["share_card"] is None
        assert result["share_card_error"] is None
        assert not any(
            c.kwargs.get("task_type") in ("summary", "chapters", "share_card")
            for c in mock_call.call_args_list
        )
