"""Regression tests for #559: strict cache read contract and save_cache recovery."""

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.video_transcript_api.api.services import llm_notes, llm_ops, transcription
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.errors import StorageReadError
from src.video_transcript_api.utils.llm_status import (
    CalibrationStatus,
    NotesStatus,
    SummaryStatus,
)


def _seed_capswriter(cm: CacheManager, *, media_id: str = "vid1", text: str = "Original raw"):
    return cm.save_cache(
        platform="youtube",
        url=f"https://example.com/{media_id}",
        media_id=media_id,
        use_speaker_recognition=False,
        transcript_data=text,
        transcript_type="capswriter",
        title="Test Video",
    )


def _video_cache_rows(cm: CacheManager, platform: str = "youtube", media_id: str = "vid1"):
    with cm._get_cursor() as cursor:
        cursor.execute(
            "SELECT id, files_loc FROM video_cache WHERE platform = ? AND media_id = ?",
            (platform, media_id),
        )
        return [dict(row) for row in cursor.fetchall()]


def test_save_cache_recovers_from_missing_generation_dir(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]
        shutil.rmtree(old_dir)
        assert not old_dir.exists()

        warnings = []
        monkeypatch.setattr(
            "src.video_transcript_api.cache.artifact_store.logger.warning",
            lambda msg, *args, **kwargs: warnings.append(msg.format(*args)),
        )
        rmtree_targets = []
        real_rmtree = shutil.rmtree

        def track_rmtree(path, *args, **kwargs):
            rmtree_targets.append(Path(path))
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", track_rmtree)

        recovered = _seed_capswriter(cm, text="Recovered transcript")
        assert recovered is not None
        assert recovered["files_loc"] != published["files_loc"]
        assert old_dir not in rmtree_targets
        assert any("cache-generation-dir-missing-recovering" in w for w in warnings)

        snap = cm.get_cache_strict(
            "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
        )
        assert snap is not None
        assert snap["transcript_data"] == "Recovered transcript"
    finally:
        cm.close()


def test_save_cache_fails_fast_on_source_dir_stat_permission_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]
        real_stat = Path.stat

        def deny_old_dir(self, *args, **kwargs):
            if self == old_dir:
                raise PermissionError("permission denied")
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", deny_old_dir)

        with pytest.raises(PermissionError):
            _seed_capswriter(cm, text="Must not replace")

        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
        assert (old_dir / "transcript_capswriter.txt").read_text(encoding="utf-8") == "Original raw"
    finally:
        cm.close()


@pytest.mark.parametrize("error_type", [OSError, shutil.Error])
def test_save_cache_fails_fast_on_source_dir_copytree_oserror(tmp_path, monkeypatch, error_type):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]

        def fail_copytree(src, dst, *args, **kwargs):
            Path(dst).mkdir(parents=True, exist_ok=True)
            (Path(dst) / "partial.tmp").write_text("incomplete", encoding="utf-8")
            raise error_type("I/O error while copying generation")

        monkeypatch.setattr(shutil, "copytree", fail_copytree)

        with pytest.raises(error_type, match="I/O error"):
            _seed_capswriter(cm, text="Must not replace")

        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
        assert (old_dir / "transcript_capswriter.txt").read_text(encoding="utf-8") == "Original raw"
        assert [p for p in old_dir.parent.iterdir()] == [old_dir]
    finally:
        cm.close()


@pytest.mark.parametrize("lookup_by", ["identity", "url"])
def test_get_cache_missing_dir_raises_and_preserves_row(tmp_path, lookup_by):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        shutil.rmtree(cm.cache_dir / published["files_loc"])

        with pytest.raises(StorageReadError) as exc_info:
            if lookup_by == "identity":
                cm.get_cache(platform="youtube", media_id="vid1")
            else:
                cm.get_cache(url="https://example.com/vid1")

        assert exc_info.value.retryable is True
        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
    finally:
        cm.close()


def test_get_cache_missing_transcript_raises_and_preserves_row(tmp_path):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        (cm.cache_dir / published["files_loc"] / "transcript_capswriter.txt").unlink()

        with pytest.raises(StorageReadError) as exc_info:
            cm.get_cache(platform="youtube", media_id="vid1")

        assert exc_info.value.retryable is True
        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
    finally:
        cm.close()


def test_save_llm_status_permission_error_fails_closed_and_preserves_bytes(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            calibration_status=CalibrationStatus.FULL,
            summary_status=SummaryStatus.GENERATED,
            expected_files_loc=published["files_loc"],
        )
        status_file = cm.cache_dir / published["files_loc"] / "llm_status.json"
        original_bytes = status_file.read_bytes()
        real_open = open

        def deny_status_read(file, mode="r", *args, **kwargs):
            if Path(file) == status_file and "r" in mode:
                raise PermissionError("cannot read status")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr("builtins.open", deny_status_read)

        with pytest.raises(StorageReadError) as exc_info:
            cm.save_llm_status(
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                chapters_status="generated",
                expected_files_loc=published["files_loc"],
            )

        assert exc_info.value.retryable is True
        assert status_file.read_bytes() == original_bytes
    finally:
        cm.close()


def test_publish_downgrade_guard_fails_closed_on_storage_read_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="calibrated",
            content="Published full calibration",
            expected_files_loc=published["files_loc"],
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            calibration_status=CalibrationStatus.FULL,
            summary_status=SummaryStatus.GENERATED,
            expected_files_loc=published["files_loc"],
        )
        status_file = gen_dir / "llm_status.json"
        calibrated_file = gen_dir / "llm_calibrated.txt"
        status_file.write_text("{corrupt", encoding="utf-8")
        original_status = status_file.read_bytes()
        original_calibrated = calibrated_file.read_bytes()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        with pytest.raises(StorageReadError):
            llm_ops._save_llm_results(
                task_id="t-downgrade",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": published["files_loc"],
                    "校对文本": "Degraded fallback text",
                    "内容总结": None,
                    "skip_summary": True,
                    "summary_status": SummaryStatus.DISABLED,
                    "stats": {"calibration_status": CalibrationStatus.NONE},
                    "models_used": {},
                },
                calibrate_only=False,
            )

        assert calibrated_file.read_bytes() == original_calibrated
        assert status_file.read_bytes() == original_status
    finally:
        cm.close()


def test_layered_snapshot_fails_closed_on_storage_read_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="calibrated",
            content="Existing calibration",
            expected_files_loc=published["files_loc"],
        )
        status_file = gen_dir / "llm_status.json"
        status_file.write_text("{corrupt", encoding="utf-8")
        original_calibrated = (gen_dir / "llm_calibrated.txt").read_bytes()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        with pytest.raises(StorageReadError):
            llm_ops._save_llm_results(
                task_id="t-layered",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": published["files_loc"],
                    "校对文本": "Placeholder",
                    "内容总结": "Fresh summary",
                    "skip_summary": False,
                    "summary_status": SummaryStatus.GENERATED,
                    "stats": {"calibration_status": CalibrationStatus.DISABLED},
                    "models_used": {},
                },
                calibrate_only=False,
                processing_options={"calibrate": False, "summarize": True},
            )

        assert (gen_dir / "llm_calibrated.txt").read_bytes() == original_calibrated
        assert status_file.read_text(encoding="utf-8") == "{corrupt"
    finally:
        cm.close()


@pytest.mark.parametrize("trigger", ["provenance", "chapters_invalidation"])
def test_prewrite_publication_snapshot_fails_closed_preserving_bytes(
    tmp_path, monkeypatch, trigger
):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="calibrated",
            content="Existing calibration bytes",
            expected_files_loc=published["files_loc"],
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="notes",
            content="Existing notes bytes",
            expected_files_loc=published["files_loc"],
        )
        status_file = gen_dir / "llm_status.json"
        status_file.write_text("{corrupt", encoding="utf-8")
        calibrated_file = gen_dir / "llm_calibrated.txt"
        notes_file = gen_dir / "llm_notes.txt"
        original_calibrated = calibrated_file.read_bytes()
        original_notes = notes_file.read_bytes()
        original_status = status_file.read_bytes()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        result_dict = {
            "expected_files_loc": published["files_loc"],
            "校对文本": "Replacement calibration",
            "内容总结": None,
            "skip_summary": True,
            "summary_status": SummaryStatus.DISABLED,
            "stats": {"calibration_status": CalibrationStatus.FULL},
            "models_used": {},
        }
        if trigger == "provenance":
            result_dict["artifact_sources"] = {
                "calibration": {
                    "recipe_version": "calibration-v1",
                    "source_fingerprint": "a" * 64,
                    "generation_kind": "llm",
                }
            }
        else:
            result_dict["chapters_status"] = "generated"
            result_dict["chapters"] = [{"title": "Ch 1", "start_seg": 0}]
            result_dict["chapters_fingerprint"] = "fp-ch"

        with pytest.raises(StorageReadError):
            llm_ops._save_llm_results(
                task_id=f"t-prewrite-{trigger}",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict=result_dict,
                calibrate_only=False,
            )

        assert calibrated_file.read_bytes() == original_calibrated
        assert notes_file.read_bytes() == original_notes
        assert status_file.read_bytes() == original_status
    finally:
        cm.close()


def test_notes_commit_merge_fails_closed_on_storage_read_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        status_file = gen_dir / "llm_status.json"
        initial_status = {
            "calibration_status": "full",
            "artifact_provenance": {
                "schema_version": "artifact-provenance-v1",
                "layers": {"calibration": {"language": "zh-CN"}},
            },
        }
        status_file.write_text(json.dumps(initial_status), encoding="utf-8")
        notes_file = gen_dir / "llm_notes.txt"
        notes_file.write_bytes(b"Existing notes bytes")
        chapters_file = gen_dir / "llm_chapters.json"
        chapters_file.write_text(
            json.dumps({
                "source": {"kind": "segments", "fingerprint": "fp-1"},
                "chapters": [{"title": "Intro", "start_seg": 0}],
            }),
            encoding="utf-8",
        )

        class _FakeNotesResult:
            status = NotesStatus.GENERATED
            text = "# Notes"
            fingerprint = "fp-1"
            error = None

        class _FakeNotesProcessor:
            def __init__(self, **kwargs):
                pass

            def process(self, **kwargs):
                return _FakeNotesResult()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        monkeypatch.setattr(llm_ops, "NotesProcessor", _FakeNotesProcessor)
        monkeypatch.setattr(llm_ops, "llm_coordinator", MagicMock(config=MagicMock(get_models=lambda: {})))
        monkeypatch.setattr(llm_notes, "_validate_notes_commit_fingerprint", lambda **kwargs: None)
        call_count = 0

        def fail_on_merge_read(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return None
            raise StorageReadError(retryable=True)

        monkeypatch.setattr(cm, "get_cache_strict", fail_on_merge_read)

        with pytest.raises(StorageReadError):
            llm_notes._handle_notes_generation(
                llm_task={
                    "task_id": "t-notes",
                    "platform": "youtube",
                    "media_id": "vid1",
                    "use_speaker_recognition": False,
                    "url": "https://example.com/vid1",
                },
                tracker=MagicMock(track=lambda *a, **k: MagicMock(__enter__=lambda s: None, __exit__=lambda *e: False)),
                processing_options={},
                expected_files_loc=published["files_loc"],
                notes_outcome={},
            )

        assert call_count == 2
        assert notes_file.read_bytes() == b"Existing notes bytes"
        updated_status = json.loads(status_file.read_text(encoding="utf-8"))
        assert updated_status["calibration_status"] == "full"
        assert updated_status["notes_status"] == NotesStatus.FAILED
        assert updated_status["artifact_provenance"] == initial_status["artifact_provenance"]
    finally:
        cm.close()


def test_transcription_cache_check_storage_read_error_fails_closed(monkeypatch):
    fake_cache = MagicMock()
    fake_cache.get_cache_strict.side_effect = StorageReadError(retryable=True)
    fake_cache.update_task_status.return_value = True
    fake_cache.get_task_by_id.return_value = None
    fake_cache.is_terminal_notification_pending.return_value = False
    monkeypatch.setattr(transcription, "cache_manager", fake_cache)
    monkeypatch.setattr(transcription, "get_notification_router", lambda: MagicMock())

    warnings = []
    monkeypatch.setattr(
        transcription.logger,
        "warning",
        lambda msg, *args, **kwargs: warnings.append(str(msg)),
    )

    downloader_called = []

    class _RecordingDownloader:
        def get_metadata(self, url):
            downloader_called.append(url)
            raise RuntimeError("stop after miss")

    monkeypatch.setattr(transcription, "create_downloader", lambda url: _RecordingDownloader())

    result = transcription.process_transcription(
        task_id="t-degrade",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )

    assert result["status"] == "failed"
    assert not downloader_called, "cache StorageReadError must not trigger transcription"
    fake_cache.save_cache.assert_not_called()
