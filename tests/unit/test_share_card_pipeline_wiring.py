"""Share cards are published with the summary and structured artifacts."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.artifact_store import CacheGenerationMissingError
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.llm_status import SummaryStatus

VALID_CARD = {
    "version": 1,
    "headline": "吸睛标题",
    "points": ["要点一", "要点二", "要点三"],
    "overview": "结构化概述段落，点明核心论题与结论。",
    "generated_at": "2026-10-15T12:00:00+00:00",
}
VARIANT = dict(platform="youtube", media_id="m1", use_speaker_recognition=False)
CARD_FILE = "llm_share_card.json"


@pytest.fixture
def cache(monkeypatch, tmp_path):
    manager = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    try:
        yield manager
    finally:
        manager.close()


def _seed(cache, *, card=None, summary=False):
    raw = cache.save_cache(
        **VARIANT, url="https://example.com/video", transcript_data="raw", transcript_type="capswriter",
    )
    if card is not None or summary:
        with cache.stage_llm_publication(**VARIANT, expected_files_loc=raw["files_loc"]) as staged:
            if card is not None:
                (staged / CARD_FILE).write_text(json.dumps(card), encoding="utf-8")
            if summary:
                cache.write_llm_artifact(staged, "summary", "cached summary")
    return raw["files_loc"]


def _active_dir(cache):
    return Path(cache.get_cache(**VARIANT, exact_variant=True)["file_path"])


def _run_save(cache, *, lineage=None, task_id="t-card", calibrate_only=False, processing_options=None,
              plain_structured_active=False, result_dict=None, **updates):
    if lineage is None:
        lineage = _seed(cache)
    results = {
        "校对文本": "calibrated body", "内容总结": "summary body",
        "summary_status": SummaryStatus.GENERATED, "stats": {"calibration_status": "full"},
    } if result_dict is None else result_dict
    return llm_ops._save_llm_results(
        **VARIANT, task_id=task_id, calibrate_only=calibrate_only,
        result_dict={**results, **updates, "expected_files_loc": lineage},
        processing_options=processing_options, plain_structured_active=plain_structured_active,
    )


class TestShareCardPersistence:
    def test_generated_writes_contract_file(self, cache):
        result = _run_save(cache, share_card=VALID_CARD)
        card = json.loads((_active_dir(cache) / CARD_FILE).read_bytes())
        assert card == VALID_CARD
        assert result["summary_status"] == SummaryStatus.GENERATED

    def test_no_leftover_temp_files(self, cache):
        _run_save(cache, share_card=VALID_CARD)
        assert not list(cache.cache_dir.rglob("*.tmp"))
        assert not list(cache.cache_dir.rglob(".*tmp*"))

    def test_generation_failure_removes_stale_card_and_logs_error(self, cache, monkeypatch):
        lineage = _seed(cache, card={"version": 1, "headline": "old", "points": ["p"]})
        old = _active_dir(cache)
        before = (old / CARD_FILE).read_bytes()
        logger = Mock()
        monkeypatch.setattr(llm_ops, "logger", logger)
        result = _run_save(cache, lineage=lineage, task_id="t-fail-card", share_card=None,
                           share_card_error="RuntimeError: boom")
        assert not (_active_dir(cache) / CARD_FILE).exists()
        assert (old / CARD_FILE).read_bytes() == before
        assert result["summary_status"] == SummaryStatus.GENERATED
        assert any("t-fail-card" in args[0].format(*args[1:]) and "RuntimeError: boom" in args[0].format(*args[1:])
                   for args, _ in logger.error.call_args_list)

    def test_resummarize_replaces_old_card(self, cache):
        lineage = _seed(cache, card={"version": 1, "headline": "old headline", "points": ["old"]})
        old = _active_dir(cache)
        before = (old / CARD_FILE).read_bytes()
        _run_save(cache, lineage=lineage, share_card=VALID_CARD)
        assert json.loads((_active_dir(cache) / CARD_FILE).read_bytes())["headline"] == VALID_CARD["headline"]
        assert (old / CARD_FILE).read_bytes() == before

    def test_legacy_result_without_card_keeps_published_card(self, cache, monkeypatch):
        lineage = _seed(cache, card={"version": 1, "headline": "untouched", "points": ["p"]})
        old_card = (_active_dir(cache) / CARD_FILE).read_bytes()
        read = Mock(wraps=cache.get_cache_strict)
        monkeypatch.setattr(cache, "get_cache_strict", read)
        result = _run_save(cache, lineage=lineage)
        read.assert_called_once_with("youtube", "m1", use_speaker_recognition=False,
                                     exact_variant=True, include_optional_card=False)
        assert result["summary_status"] == SummaryStatus.GENERATED
        assert (_active_dir(cache) / CARD_FILE).read_bytes() == old_card

    def test_summary_failed_removes_card_from_new_publication_only(self, cache):
        lineage = _seed(cache, card={"version": 1, "headline": "old", "points": ["p"]})
        previous = _active_dir(cache) / CARD_FILE
        old_bytes = previous.read_bytes()
        _run_save(cache, lineage=lineage, summary_status=SummaryStatus.FAILED, share_card=None)
        assert not (_active_dir(cache) / CARD_FILE).exists()
        assert previous.read_bytes() == old_bytes

    def test_calibrate_only_preserves_card(self, cache):
        lineage = _seed(cache, card={"version": 1, "headline": "untouched", "points": ["p"]})
        before = (_active_dir(cache) / CARD_FILE).read_bytes()
        _run_save(cache, lineage=lineage, calibrate_only=True, summary_status=None, share_card=None)
        assert (_active_dir(cache) / CARD_FILE).read_bytes() == before

    def test_card_persistence_failure_aborts_the_entire_publication(self, cache, monkeypatch):
        lineage = _seed(cache, card=VALID_CARD, summary=True)
        old = _active_dir(cache)
        before = {entry.name: entry.read_bytes() for entry in old.iterdir()}
        stages = []

        def fail(path, payload):
            assert payload == VALID_CARD and (path.parent / "llm_summary.txt").is_file()
            stages.append(path.parent)
            raise OSError("disk full")

        monkeypatch.setattr(llm_ops, "_atomic_write_json", fail)
        with pytest.raises(OSError, match="disk full"):
            _run_save(cache, lineage=lineage, task_id="t-card-disk-full", share_card=VALID_CARD,
                      structured_data={"dialogs": []}, plain_structured_active=True)
        stage, = stages
        assert not stage.exists()
        assert _active_dir(cache) == old
        assert {entry.name: entry.read_bytes() for entry in old.iterdir()} == before

    @pytest.mark.parametrize("missing", ["row", "directory"])
    def test_missing_cache_path_fails_without_publishing(self, cache, missing):
        if missing == "directory":
            lineage = _seed(cache)
            directory = _active_dir(cache)
            (directory / "transcript_capswriter.txt").unlink()
            directory.rmdir()
            expected = CacheGenerationMissingError
        else:
            lineage = "missing-generation"
            expected = FileNotFoundError
        with pytest.raises(expected):
            _run_save(cache, lineage=lineage, share_card=VALID_CARD)
        assert not list(cache.cache_dir.rglob("llm_*"))

    def test_not_requested_preserves_card(self, cache):
        lineage = _seed(cache, card={"version": 1, "headline": "untouched", "points": ["p"]}, summary=True)
        before = (_active_dir(cache) / CARD_FILE).read_bytes()
        _run_save(cache, lineage=lineage, summary_status=None, share_card=None,
                  processing_options={"calibrate": True, "summarize": False})
        assert (_active_dir(cache) / CARD_FILE).read_bytes() == before
        assert (_active_dir(cache) / "llm_summary.txt").read_text(encoding="utf-8") == "cached summary"


class TestShareCardBuildResultDictPassthrough:
    def test_build_result_dict_copies_share_card_and_error(self):
        coordinator = {"stats": {}, "share_card": VALID_CARD, "share_card_error": "RuntimeError: boom"}
        result = llm_ops._build_result_dict(coordinator)
        assert result["share_card"] == VALID_CARD
        assert result["share_card_error"] == "RuntimeError: boom"
        omitted = llm_ops._build_result_dict({"stats": {}})
        assert "share_card" not in omitted and "share_card_error" not in omitted

    def test_build_then_save_writes_share_card_file(self, cache):
        result_dict = llm_ops._build_result_dict({
            "calibrated_text": "calibrated body", "summary_text": "summary body", "share_card": VALID_CARD,
            "stats": {"calibration_status": "full", "summary_status": SummaryStatus.GENERATED},
        })
        _run_save(cache, result_dict=result_dict)
        card = json.loads((_active_dir(cache) / CARD_FILE).read_bytes())
        assert card["headline"] == VALID_CARD["headline"]
        assert card["points"] == VALID_CARD["points"]
