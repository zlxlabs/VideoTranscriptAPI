"""LLM publication failure must never expose a partially written generation."""
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.task_status import TaskStatus


VARIANT = dict(platform="youtube", media_id="vid1", use_speaker_recognition=True)
URL = "https://example.com/v1"


@pytest.fixture
def cm(tmp_path, monkeypatch):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    yield manager
    manager.close()


def _row(cm):
    with cm._get_cursor() as cursor:
        return dict(cursor.execute("SELECT files_loc, lineage, updated_at FROM video_cache").fetchone())


def _bytes(directory):
    return {f.relative_to(directory): f.read_bytes() for f in directory.rglob("*") if f.is_file()}


def _mapping(name):
    return {
        "speaker_mapping": {
            "mapping": {"S1": name},
            "meta": {"S1": {"name": name, "confidence": 0.95}},
        },
        "speakers": ["S1"],
        "input_fingerprint": "speaker-input",
    }


def _seed(cm):
    lineage = cm.save_cache(**VARIANT, url=URL, transcript_data="raw transcript", transcript_type="capswriter")["files_loc"]
    with cm.stage_llm_publication(**VARIANT, expected_files_loc=lineage) as staged:
        cm.write_llm_artifact(staged, "calibrated", "OLD calibrated")
        cm.write_llm_artifact(staged, "summary", "OLD summary")
        cm.write_llm_artifact(staged, "structured", {"dialogs": [{"text": "old dialog"}]})
        cm.write_speaker_mapping(staged, **_mapping("Old name"))
        cm.write_llm_status(staged, {
            "calibration_status": "full", "summary_status": "generated",
            "calibration_stats": {"total_segments": 3}, "future_field": {"kept": True},
        })
    return lineage


def _publish(lineage, *, calibrate_only=False):
    return llm_ops._save_llm_results(
        "next-task", **VARIANT, calibrate_only=calibrate_only,
        result_dict={
            "校对文本": "NEW calibrated",
            "内容总结": "NEW summary",
            "summary_status": None if calibrate_only else "generated",
            "stats": {"calibration_status": "full"},
            "structured_data": {"dialogs": [{"text": "new dialog"}]},
            "speaker_mapping_write": _mapping("New name"),
            "expected_files_loc": lineage,
        },
    )


@pytest.mark.parametrize("failed_file", ["llm_summary.txt", "llm_processed.json", "llm_status.json"])
def test_mid_publication_write_failure_preserves_pointer_and_every_byte(cm, monkeypatch, failed_file):
    lineage = _seed(cm)
    row_before = _row(cm)
    directory = cm.cache_dir / row_before["files_loc"]
    old_bytes = _bytes(directory)
    generations_before = set(directory.parent.iterdir())
    real_write = cm._atomic_write
    attempted = []

    def fail_write(path, writer):
        if path.name == failed_file:
            attempted.append(path.parent)
            assert path.parent != directory
            assert (path.parent / "llm_calibrated.txt").read_bytes() == b"NEW calibrated"
            assert b"New name" in (path.parent / "speaker_mapping.json").read_bytes()
            assert _row(cm) == row_before
            assert _bytes(directory) == old_bytes
            raise OSError(f"injected {failed_file} write")
        real_write(path, writer)

    monkeypatch.setattr(cm, "_atomic_write", fail_write)
    with pytest.raises(OSError, match=f"injected {failed_file} write"):
        _publish(lineage)
    assert len(attempted) == 1
    assert not attempted[0].exists()
    assert _row(cm) == row_before
    assert set(directory.parent.iterdir()) == generations_before
    assert _bytes(directory) == old_bytes


def test_sqlite_pointer_switch_failure_cleans_unpublished_directory(cm):
    lineage = _seed(cm)
    row_before = _row(cm)
    directory = cm.cache_dir / row_before["files_loc"]
    old_bytes = _bytes(directory)
    generations_before = set(directory.parent.iterdir())
    with cm._get_cursor() as cursor:
        cursor.execute("""CREATE TRIGGER fail_llm_publish BEFORE UPDATE OF files_loc ON video_cache
            BEGIN SELECT RAISE(ABORT, 'injected pointer switch'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected pointer switch"):
        _publish(lineage)
    assert _row(cm) == row_before
    assert set(directory.parent.iterdir()) == generations_before
    assert _bytes(directory) == old_bytes


@pytest.mark.parametrize("fail", [False, True])
def test_full_reprocess_task_reports_committed_result_or_failure(cm, monkeypatch, fail):
    lineage = _seed(cm)
    before = _row(cm)
    task_id = cm.create_task(url=URL, platform="youtube", media_id="vid1")["task_id"]
    cm.update_task_status(task_id, TaskStatus.CALIBRATING)
    coordinator = MagicMock()
    coordinator.process.return_value = {
        "calibrated_text": "NEW calibrated", "summary_text": "NEW summary",
        "stats": {"calibration_status": "full", "summary_status": "generated"},
        "models_used": {},
    }
    monkeypatch.setattr(llm_ops, "llm_coordinator", coordinator)
    monkeypatch.setattr(llm_ops, "llm_task_queue", MagicMock())
    monkeypatch.setattr(llm_ops, "_render_completion_body", MagicMock())
    monkeypatch.setattr(llm_ops, "get_notification_router", MagicMock())
    monkeypatch.setattr(llm_ops, "_generate_title_if_needed", lambda _, title, __: title)
    monkeypatch.setattr(llm_ops, "_prepare_llm_content", lambda _, transcript, __: transcript)
    if fail:
        real_write = cm._atomic_write

        def fail_summary(path, writer):
            if path.name == "llm_summary.txt":
                raise OSError("injected summary write")
            real_write(path, writer)

        monkeypatch.setattr(cm, "_atomic_write", fail_summary)

    llm_ops._handle_llm_task({
        **VARIANT, "task_id": task_id, "url": URL, "video_title": "Demo", "author": "Alice",
        "expected_files_loc": lineage, "transcript": "raw transcript", "transcription_data": None,
        "processing_options": {"calibrate": True, "summarize": True},
    })
    assert cm.get_task_by_id(task_id)["status"] == ("failed" if fail else "success")
    snapshot = cm.get_cache(**VARIANT, exact_variant=True)
    assert snapshot["llm_calibrated"] == ("OLD calibrated" if fail else "NEW calibrated")
    assert snapshot["llm_summary"] == ("OLD summary" if fail else "NEW summary")
    assert snapshot["llm_status"]["calibration_status"] == "full"
    assert snapshot["llm_status"]["summary_status"] == "generated"
    assert (snapshot["files_loc"] == before["files_loc"]) is fail


def test_recalibrate_only_keeps_summary_and_merges_mapping_in_new_generation(cm):
    lineage = _seed(cm)
    prior = cm.cache_dir / _row(cm)["files_loc"]
    old_bytes = _bytes(prior)
    _publish(lineage, calibrate_only=True)
    snapshot = cm.get_cache(**VARIANT, exact_variant=True)
    directory = Path(snapshot["file_path"])
    assert directory != prior
    assert snapshot["lineage"] == lineage
    assert snapshot["llm_calibrated"] == "NEW calibrated"
    assert snapshot["llm_processed"]["dialogs"] == [{"text": "new dialog"}]
    assert snapshot["llm_summary"] == "OLD summary"
    assert snapshot["llm_status"]["calibration_status"] == "full"
    assert snapshot["llm_status"]["summary_status"] == "generated"
    assert snapshot["llm_status"]["future_field"] == {"kept": True}
    assert b"New name" in (directory / "speaker_mapping.json").read_bytes()
    assert _bytes(prior) == old_bytes
