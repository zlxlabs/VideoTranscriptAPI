"""Regression tests for #559: strict cache read contract and save_cache recovery."""

import json
import shutil
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.video_transcript_api.api.services import (
    llm_notes,
    llm_ops,
    llm_presentation,
    transcription,
)
from src.video_transcript_api.cache import artifact_store
from src.video_transcript_api.cache.artifact_store import (
    CacheGenerationCorruptError,
    CacheGenerationMissingError,
)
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


def _active_dir(cm):
    row, = _video_cache_rows(cm)
    return cm.cache_dir / row["files_loc"]


@pytest.fixture
def src_runtime(bound_test_runtime, bind_test_runtime):
    from src.video_transcript_api.api import context

    with bind_test_runtime(bound_test_runtime, context_module=context):
        yield bound_test_runtime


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
def test_staging_fails_fast_on_source_dir_copytree_oserror(tmp_path, monkeypatch, error_type):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]

        def fail_copytree(src, dst, *args, **kwargs):
            Path(dst).mkdir(parents=True, exist_ok=True)
            (Path(dst) / "partial.tmp").write_text("incomplete", encoding="utf-8")
            raise error_type("I/O error while copying generation")

        monkeypatch.setattr(shutil, "copytree", fail_copytree)

        with pytest.raises(error_type, match="I/O error"), cm.stage_llm_publication(
            "youtube", "vid1", False, expected_files_loc=published["files_loc"],
        ):
            pytest.fail("staging must abort before yielding")

        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
        assert (old_dir / "transcript_capswriter.txt").read_text(encoding="utf-8") == "Original raw"
        assert [p for p in old_dir.parent.iterdir()] == [old_dir]
    finally:
        cm.close()


def test_staging_cleanup_failure_does_not_mask_original_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    errors = []
    sink_id = artifact_store.logger.add(errors.append, format="{message}", level="ERROR")
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]
        created_staging = []

        def fail_copytree(src, dst, *args, **kwargs):
            staging = Path(dst)
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "partial.tmp").write_text("incomplete", encoding="utf-8")
            created_staging.append(staging)
            raise shutil.Error("original copytree failure")

        real_rmtree = shutil.rmtree

        def fail_rmtree(path, *args, **kwargs):
            if created_staging and Path(path) == created_staging[0]:
                raise PermissionError("cleanup denied")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "copytree", fail_copytree)
        monkeypatch.setattr(shutil, "rmtree", fail_rmtree)

        with pytest.raises(shutil.Error, match="original copytree failure"), cm.stage_llm_publication(
            "youtube", "vid1", False, expected_files_loc=published["files_loc"],
        ):
            pytest.fail("staging must abort before yielding")

        assert len(created_staging) == 1
        assert any(
            "Failed to clean up unpublished LLM generation" in e
            and str(created_staging[0]) in e
            and "cleanup denied" in e
            for e in errors
        )
        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
        assert (old_dir / "transcript_capswriter.txt").read_text(encoding="utf-8") == "Original raw"
    finally:
        artifact_store.logger.remove(sink_id)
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

        with pytest.raises(CacheGenerationCorruptError) as exc_info:
            cm.get_cache(platform="youtube", media_id="vid1")

        assert exc_info.value.retryable is False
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
        status_file = _active_dir(cm) / "llm_status.json"
        original_bytes = status_file.read_bytes()
        real_open = Path.open

        def deny_status_read(path, mode="r", *args, **kwargs):
            if path.name == "llm_status.json" and path != status_file and "r" in mode:
                raise PermissionError("cannot read staged status")
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", deny_status_read)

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
        gen_dir = _active_dir(cm)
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
        gen_dir = _active_dir(cm)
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
        gen_dir = _active_dir(cm)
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


def test_prewrite_snapshot_corrupt_share_card_does_not_block_publication(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")

        # Default strict read (view/export contract) still rejects corrupt share card.
        with pytest.raises(StorageReadError):
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        llm_ops._save_llm_results(
            task_id="t-corrupt-card-ok",
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            result_dict={
                "expected_files_loc": published["files_loc"],
                "校对文本": "Published calibrated text",
                "内容总结": None,
                "skip_summary": True,
                "summary_status": SummaryStatus.DISABLED,
                "chapters_status": "generated",
                "chapters": [{"title": "Ch 1", "start_seg": 0}],
                "chapters_fingerprint": "fp-ch",
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
                "artifact_sources": {
                    "calibration": {
                        "recipe_version": "calibration-v1",
                        "source_fingerprint": "a" * 64,
                        "generation_kind": "llm",
                    }
                },
            },
            calibrate_only=False,
        )

        active = _active_dir(cm)
        assert active != gen_dir
        assert (active / "llm_calibrated.txt").read_text(encoding="utf-8") == "Published calibrated text"
        assert (active / "llm_chapters.json").exists()
        status_payload = json.loads((active / "llm_status.json").read_text(encoding="utf-8"))
        assert status_payload["calibration_status"] == CalibrationStatus.FULL
        assert "calibration" in status_payload["artifact_provenance"]["layers"]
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
            "notes_status": "success",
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
        read_cache = cm.get_cache_strict
        monkeypatch.setattr(llm_notes, "inflight_result_guard", lambda *a, **k: nullcontext())

        def fail_on_merge_read(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return read_cache(*args, **kwargs)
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
                _facade=llm_ops,
            )

        assert call_count == 2
        assert notes_file.read_bytes() == b"Existing notes bytes"
        updated_status = json.loads(status_file.read_text(encoding="utf-8"))
        assert updated_status == initial_status
    finally:
        cm.close()


@pytest.mark.parametrize(
    "cause",
    [
        None,
        PermissionError("permission denied"),
        FileNotFoundError("Missing primary transcript in /tmp/gen"),
    ],
)
def test_transcription_cache_check_storage_read_error_fails_closed(monkeypatch, cause, src_runtime):
    fake_cache = MagicMock()
    err = StorageReadError(retryable=True)
    if cause is not None:
        err.__cause__ = cause
    fake_cache.get_cache_strict.side_effect = err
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


def test_transcription_cache_check_missing_generation_dir_degrades_to_miss(tmp_path, monkeypatch, src_runtime):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = cm.save_cache(
            platform="bilibili",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Original raw",
            transcript_type="capswriter",
            title="Test Video",
        )
        shutil.rmtree(cm.cache_dir / published["files_loc"])
        monkeypatch.setattr(transcription, "cache_manager", cm)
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
            task_id="t-missing-dir",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
        )

        assert result["status"] == "failed"
        assert downloader_called, "missing generation dir must fall through as cache miss"
        assert any(
            "CACHE-GENERATION-DIR-MISSING-DEGRADED-TO-MISS" in w and "t-missing-dir" in w
            for w in warnings
        )
        rows = _video_cache_rows(cm, platform="bilibili", media_id="BV1xx411c7mD")
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
    finally:
        cm.close()


def test_get_cache_strict_missing_generation_error_only_at_entry(tmp_path):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]

        # Missing primary transcript while generation dir exists: CacheGenerationCorruptError.
        (gen_dir / "transcript_capswriter.txt").unlink()
        with pytest.raises(CacheGenerationCorruptError) as missing_file_exc:
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )
        assert missing_file_exc.value.retryable is False

        # Generation dir itself missing before enumeration: CacheGenerationMissingError.
        shutil.rmtree(gen_dir)
        with pytest.raises(CacheGenerationMissingError) as missing_dir_exc:
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )
        assert isinstance(missing_dir_exc.value, StorageReadError)
        assert missing_dir_exc.value.retryable is True
        with pytest.raises(CacheGenerationMissingError):
            cm.get_cache(url="https://example.com/vid1")
    finally:
        cm.close()


def _simulate_dir_removed_during_read_bytes(monkeypatch, gen_dir: Path):
    removed = []
    real_read_bytes = Path.read_bytes

    def read_bytes_then_vanish(self, *args, **kwargs):
        if not removed and gen_dir in self.parents:
            removed.append(gen_dir)
            shutil.rmtree(gen_dir)
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read_bytes_then_vanish)
    return removed


def test_get_cache_strict_mid_read_disappearance_is_plain_storage_read_error(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        removed = _simulate_dir_removed_during_read_bytes(monkeypatch, gen_dir)

        with pytest.raises(StorageReadError) as exc_info:
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )
        assert removed, "expected generation dir to disappear mid-read after enumeration"
        assert type(exc_info.value) is StorageReadError
    finally:
        cm.close()


def test_transcription_mid_read_disappearance_fails_fast_without_retranscription(tmp_path, monkeypatch, src_runtime):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = cm.save_cache(
            platform="bilibili",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Existing transcript",
            transcript_type="capswriter",
            title="Test Video",
        )
        gen_dir = cm.cache_dir / published["files_loc"]
        _simulate_dir_removed_during_read_bytes(monkeypatch, gen_dir)

        monkeypatch.setattr(transcription, "cache_manager", cm)
        monkeypatch.setattr(transcription, "get_notification_router", lambda: MagicMock())
        save_spy = MagicMock(wraps=cm.save_cache)
        monkeypatch.setattr(cm, "save_cache", save_spy)

        downloader_called = []

        class _RecordingDownloader:
            def get_metadata(self, url):
                downloader_called.append(url)
                raise RuntimeError("must not download")

        monkeypatch.setattr(transcription, "create_downloader", lambda url: _RecordingDownloader())

        result = transcription.process_transcription(
            task_id="t-mid-read-vanish",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
        )

        assert result["status"] == "failed"
        assert not downloader_called
        save_spy.assert_not_called()
        assert not gen_dir.exists()
        rows = _video_cache_rows(cm, platform="bilibili", media_id="BV1xx411c7mD")
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
    finally:
        cm.close()


def test_publication_copytree_staging_cleanup_uses_no_exists_probe(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        old_dir = cm.cache_dir / published["files_loc"]
        real_exists = Path.exists

        def forbid_staging_exists(self, *args, **kwargs):
            if self.parent.name.startswith(".") and self.parent.name.endswith(".generations"):
                raise AssertionError(f"exists() probe on staging dir is forbidden: {self}")
            return real_exists(self, *args, **kwargs)

        def fail_copytree_without_dst(src, dst, *args, **kwargs):
            # Fails before creating staging dst: rmtree must tolerate FileNotFoundError.
            raise shutil.Error("copytree failed before staging mkdir")

        monkeypatch.setattr(Path, "exists", forbid_staging_exists)
        monkeypatch.setattr(shutil, "copytree", fail_copytree_without_dst)

        with pytest.raises(shutil.Error, match="copytree failed before staging mkdir"), cm.stage_llm_publication(
            "youtube", "vid1", False, expected_files_loc=published["files_loc"],
        ):
            pytest.fail("staging must abort before yielding")

        assert list(old_dir.parent.iterdir()) == [old_dir]
        rows = _video_cache_rows(cm)
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
    finally:
        cm.close()


def test_notes_generation_with_corrupt_share_card_succeeds(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")
        (gen_dir / "llm_chapters.json").write_text(
            json.dumps({
                "source": {"kind": "segments", "fingerprint": "fp-1"},
                "chapters": [{"title": "Intro", "start_seg": 0}],
            }),
            encoding="utf-8",
        )

        class _FakeNotesResult:
            status = NotesStatus.GENERATED
            text = "# Fresh notes despite corrupt card"
            fingerprint = "fp-1"
            error = None
            chapter_count = 1

        class _FakeNotesProcessor:
            def __init__(self, **kwargs):
                pass

            def process(self, **kwargs):
                return _FakeNotesResult()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        monkeypatch.setattr(llm_ops, "NotesProcessor", _FakeNotesProcessor)
        monkeypatch.setattr(
            llm_ops, "llm_coordinator", MagicMock(config=MagicMock(get_models=lambda: {}))
        )
        monkeypatch.setattr(llm_ops, "finalize_terminal_status_and_notify", lambda *a, **kwargs: True)
        monkeypatch.setattr(llm_ops, "get_notification_router", lambda: MagicMock())
        monkeypatch.setattr(llm_notes, "inflight_result_guard", lambda *a, **k: nullcontext())
        monkeypatch.setattr(llm_notes, "_validate_notes_commit_fingerprint", lambda **kwargs: None)

        notes_outcome = {}
        llm_notes._handle_notes_generation(
            llm_task={
                "task_id": "t-notes-corrupt-card",
                "platform": "youtube",
                "media_id": "vid1",
                "use_speaker_recognition": False,
                "url": "https://example.com/vid1",
            },
            tracker=MagicMock(
                track=lambda *a, **k: MagicMock(__enter__=lambda s: None, __exit__=lambda *e: False),
                observation=lambda: {},
            ),
            processing_options={},
            expected_files_loc=published["files_loc"],
            notes_outcome=notes_outcome,
            _facade=llm_ops,
        )

        assert notes_outcome["notes_status"] == NotesStatus.GENERATED
        active = _active_dir(cm)
        assert active != gen_dir
        assert (active / "llm_notes.txt").read_text(encoding="utf-8") == _FakeNotesResult.text
        snap = cm.get_cache_strict(
            "youtube", "vid1", use_speaker_recognition=False, exact_variant=True,
            include_optional_card=False,
        )
        assert snap["llm_status"]["notes_status"] == NotesStatus.GENERATED
    finally:
        cm.close()


def test_transcription_cache_hit_with_corrupt_share_card_uses_cache(tmp_path, monkeypatch, src_runtime):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = cm.save_cache(
            platform="bilibili",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Cached transcript body",
            transcript_type="capswriter",
            title="Cached Title",
        )
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")

        monkeypatch.setattr(transcription, "cache_manager", cm)
        monkeypatch.setattr(
            transcription,
            "_try_handle_cache_hit",
            lambda **kwargs: {"status": "success", "cache_data_files_loc": kwargs["cache_data"]["files_loc"]},
        )

        def forbid_downloader(url):
            raise AssertionError("downloader must not be created on valid cache hit")

        monkeypatch.setattr(transcription, "create_downloader", forbid_downloader)

        result = transcription.process_transcription(
            task_id="t-hit-corrupt-card",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
        )

        assert result == {"status": "success", "cache_data_files_loc": published["files_loc"]}
    finally:
        cm.close()


def test_plain_structured_segments_ignores_corrupt_share_card(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = cm.save_cache(
            platform="youtube",
            url="https://example.com/vid1",
            media_id="vid1",
            use_speaker_recognition=False,
            transcript_data="Plain transcript text",
            transcript_type="capswriter",
            title="Plain Video",
            extra_json_data={
                "segments": [
                    {"start_time": 0.0, "end_time": 2.0, "text": "Opening segment"}
                ]
            },
        )
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")

        with pytest.raises(StorageReadError):
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        segments = llm_presentation._resolve_plain_structured_segments(
            {"platform": "youtube", "media_id": "vid1"},
            _facade=llm_ops,
        )

        assert segments is not None
        assert len(segments) == 1
        assert segments[0]["text"] == "Opening segment"
    finally:
        cm.close()


def test_chapter_seed_segments_ignores_corrupt_share_card(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = cm.save_cache(
            platform="youtube",
            url="https://example.com/vid1",
            media_id="vid1",
            use_speaker_recognition=False,
            transcript_data="Plain transcript text",
            transcript_type="capswriter",
            title="Chapter Video",
            extra_json_data={
                "segments": [
                    {"start_time": 0.0, "end_time": 5.0, "text": "Chapter seed segment"},
                    {"start_time": 5.0, "end_time": 10.0, "text": "Second seed segment"},
                ]
            },
        )
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")

        with pytest.raises(StorageReadError):
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        segments, source_kind = llm_notes._resolve_chapters_timeline_segments(
            llm_task={},
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            _facade=llm_ops,
        )

        assert source_kind == "segments"
        assert segments is not None
        assert len(segments) == 2
        assert segments[0]["text"] == "Chapter seed segment"
    finally:
        cm.close()


@pytest.mark.parametrize(
    "failure_kind,expected_retryable",
    [
        ("corrupt_json", False),
        ("non_dict_json", False),
        ("permission_error", True),
    ],
)
def test_save_llm_results_default_path_fails_closed_on_unreadable_status(
    tmp_path, monkeypatch, failure_kind, expected_retryable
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
            content="Existing calibrated bytes",
            expected_files_loc=published["files_loc"],
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="summary",
            content="Existing summary bytes",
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
        gen_dir = _active_dir(cm)
        status_file = gen_dir / "llm_status.json"
        calibrated_file = gen_dir / "llm_calibrated.txt"
        summary_file = gen_dir / "llm_summary.txt"

        real_open = open
        real_read_bytes = Path.read_bytes
        if failure_kind == "corrupt_json":
            status_file.write_text("{corrupt", encoding="utf-8")
        elif failure_kind == "non_dict_json":
            status_file.write_text("[]", encoding="utf-8")
        else:
            def deny_status_read(file, mode="r", *args, **kwargs):
                if Path(file) == status_file and "r" in mode:
                    raise PermissionError("cannot read status")
                return real_open(file, mode, *args, **kwargs)

            def deny_status_read_bytes(self):
                if self == status_file:
                    raise PermissionError("cannot read status")
                return real_read_bytes(self)

            monkeypatch.setattr("builtins.open", deny_status_read)
            monkeypatch.setattr(Path, "read_bytes", deny_status_read_bytes)

        with real_open(status_file, "rb") as f:
            original_status = f.read()
        original_calibrated = calibrated_file.read_bytes()
        original_summary = summary_file.read_bytes()

        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        with pytest.raises(StorageReadError) as exc_info:
            llm_ops._save_llm_results(
                task_id=f"t-default-status-fail-{failure_kind}",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": published["files_loc"],
                    "校对文本": "Must not overwrite calibration",
                    "内容总结": "Must not overwrite summary",
                    "skip_summary": False,
                    "summary_status": SummaryStatus.GENERATED,
                    "stats": {"calibration_status": CalibrationStatus.FULL},
                    "models_used": {},
                },
                calibrate_only=False,
            )

        assert exc_info.value.retryable is expected_retryable
        if failure_kind in ("corrupt_json", "non_dict_json"):
            assert isinstance(exc_info.value, CacheGenerationCorruptError)
        else:
            assert not isinstance(exc_info.value, CacheGenerationCorruptError)
        with real_open(status_file, "rb") as f:
            assert f.read() == original_status
        assert calibrated_file.read_bytes() == original_calibrated
        assert summary_file.read_bytes() == original_summary
    finally:
        cm.close()


@pytest.mark.parametrize("corrupt_target", ["llm_processed.json", "transcript_capswriter.txt"])
def test_save_llm_results_default_path_blocks_on_corrupt_core_sibling(
    tmp_path, monkeypatch, corrupt_target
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
            content="Original calibrated",
            expected_files_loc=published["files_loc"],
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="summary",
            content="Original summary",
            expected_files_loc=published["files_loc"],
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            llm_type="structured",
            content={"dialogs": []},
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

        gen_dir = _active_dir(cm)
        if corrupt_target == "llm_processed.json":
            (gen_dir / "llm_processed.json").write_text("{corrupt", encoding="utf-8")
        else:
            (gen_dir / "transcript_capswriter.txt").write_bytes(b"\xff\xfe\x00bad")

        status_bytes = (gen_dir / "llm_status.json").read_bytes()
        calibrated_bytes = (gen_dir / "llm_calibrated.txt").read_bytes()
        summary_bytes = (gen_dir / "llm_summary.txt").read_bytes()
        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        with pytest.raises(CacheGenerationCorruptError) as exc_info:
            llm_ops._save_llm_results(
                task_id=f"t-corrupt-sibling-{corrupt_target}",
                platform="youtube",
                media_id="vid1",
                use_speaker_recognition=False,
                result_dict={
                    "expected_files_loc": published["files_loc"],
                    "校对文本": "Must not overwrite",
                    "内容总结": "Must not overwrite",
                    "skip_summary": False,
                    "summary_status": SummaryStatus.GENERATED,
                    "stats": {"calibration_status": CalibrationStatus.FULL},
                    "models_used": {},
                },
                calibrate_only=False,
            )

        assert exc_info.value.retryable is False
        assert (gen_dir / "llm_status.json").read_bytes() == status_bytes
        assert (gen_dir / "llm_calibrated.txt").read_bytes() == calibrated_bytes
        assert (gen_dir / "llm_summary.txt").read_bytes() == summary_bytes
    finally:
        cm.close()


def test_save_llm_results_default_path_allows_corrupt_optional_share_card(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published = _seed_capswriter(cm)
        gen_dir = cm.cache_dir / published["files_loc"]
        (gen_dir / "llm_share_card.json").write_text("{corrupt", encoding="utf-8")
        monkeypatch.setattr(llm_ops, "cache_manager", cm)

        result = llm_ops._save_llm_results(
            task_id="t-default-corrupt-card",
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False,
            result_dict={
                "expected_files_loc": published["files_loc"],
                "校对文本": "Fresh calibrated",
                "内容总结": "Fresh summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
            },
            calibrate_only=False,
        )

        assert result["summary_status"] == SummaryStatus.GENERATED
        active = _active_dir(cm)
        assert active != gen_dir
        assert (active / "llm_calibrated.txt").read_text(encoding="utf-8") == "Fresh calibrated"
    finally:
        cm.close()


@pytest.mark.parametrize(
    "corruption_kind",
    ["corrupt_status", "corrupt_processed", "missing_transcript"],
)
def test_corrupt_generation_rebuilds_cleanly_on_resubmit(
    tmp_path, monkeypatch, corruption_kind, src_runtime
):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        url = "https://www.bilibili.com/video/BV1xx411c7mD"
        published = cm.save_cache(
            platform="bilibili",
            url=url,
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Original transcript",
            transcript_type="capswriter",
            title="Original Title",
        )
        old_dir = cm.cache_dir / published["files_loc"]
        if corruption_kind == "corrupt_status":
            (old_dir / "llm_status.json").write_text("{corrupt", encoding="utf-8")
            corrupt_filename = "llm_status.json"
        elif corruption_kind == "corrupt_processed":
            (old_dir / "llm_processed.json").write_text("{corrupt", encoding="utf-8")
            corrupt_filename = "llm_processed.json"
        else:
            (old_dir / "transcript_capswriter.txt").unlink()
            corrupt_filename = None

        error_logs = []
        monkeypatch.setattr(
            "src.video_transcript_api.cache.artifact_store.logger.error",
            lambda msg, *args, **kwargs: error_logs.append(
                msg.format(*args) if args else str(msg)
            ),
        )
        monkeypatch.setattr(
            transcription.logger,
            "error",
            lambda msg, *args, **kwargs: error_logs.append(
                msg.format(*args) if args else str(msg)
            ),
        )
        monkeypatch.setattr(transcription, "cache_manager", cm)
        monkeypatch.setattr(transcription, "create_downloader", lambda u: MagicMock())
        monkeypatch.setattr(
            transcription, "_run_youtube_api_fast_path", lambda **kwargs: None
        )

        rebuilt_holder = {}

        def fake_standard_asr(**kwargs):
            rebuilt = cm.save_cache(
                platform="bilibili",
                url=url,
                media_id="BV1xx411c7mD",
                use_speaker_recognition=False,
                transcript_data="Rebuilt clean transcript",
                transcript_type="capswriter",
                title="Rebuilt Title",
            )
            rebuilt_holder["rebuilt"] = rebuilt
            return {"status": "success", "files_loc": rebuilt["files_loc"]}

        monkeypatch.setattr(
            transcription, "_run_standard_download_and_asr", fake_standard_asr
        )

        result = transcription.process_transcription(
            task_id=f"t-rebuild-{corruption_kind}",
            url=url,
        )

        rebuilt = rebuilt_holder["rebuilt"]
        assert result == {"status": "success", "files_loc": rebuilt["files_loc"]}
        assert rebuilt["files_loc"] != published["files_loc"]
        assert any("CACHE-GENERATION-CORRUPT-DEGRADED-TO-MISS" in m for m in error_logs)
        assert any("cache-generation-corrupt-recovering" in m for m in error_logs)

        new_dir = cm.cache_dir / rebuilt["files_loc"]
        if corrupt_filename is not None:
            assert not (new_dir / corrupt_filename).exists()

        quarantined_dir = old_dir.parent.parent / f".BV1xx411c7mD.corrupt" / old_dir.name
        assert quarantined_dir.is_dir()
        if corrupt_filename is not None:
            assert (quarantined_dir / corrupt_filename).read_text(encoding="utf-8") == "{corrupt"

        snap = cm.get_cache_strict(
            "bilibili", "BV1xx411c7mD", use_speaker_recognition=False,
            exact_variant=True, include_optional_card=False,
        )
        assert snap is not None
        assert snap["transcript_data"] == "Rebuilt clean transcript"

        monkeypatch.setattr(llm_ops, "cache_manager", cm)
        save_res = llm_ops._save_llm_results(
            task_id=f"t-post-rebuild-{corruption_kind}",
            platform="bilibili",
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            result_dict={
                "expected_files_loc": rebuilt["files_loc"],
                "校对文本": "Clean calibrated",
                "内容总结": "Clean summary",
                "skip_summary": False,
                "summary_status": SummaryStatus.GENERATED,
                "stats": {"calibration_status": CalibrationStatus.FULL},
                "models_used": {},
            },
            calibrate_only=False,
        )
        assert save_res["summary_status"] == SummaryStatus.GENERATED

        # A subsequent save_cache must NOT remove the quarantined corrupt generation.
        cm.save_cache(
            platform="bilibili",
            url=url,
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Second clean transcript",
            transcript_type="capswriter",
            title="Second Title",
        )
        assert quarantined_dir.is_dir()
    finally:
        cm.close()


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: PermissionError("denied"),
        lambda: OSError(5, "EIO"),
        lambda: FileNotFoundError("disappeared mid-read"),
    ],
)
def test_non_corrupt_read_errors_fail_fast_in_transcription_and_save_cache(
    tmp_path, monkeypatch, exc_factory, src_runtime
):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        url = "https://www.bilibili.com/video/BV1xx411c7mD"
        published = cm.save_cache(
            platform="bilibili",
            url=url,
            media_id="BV1xx411c7mD",
            use_speaker_recognition=False,
            transcript_data="Healthy transcript",
            transcript_type="capswriter",
            title="Healthy Title",
        )
        old_dir = cm.cache_dir / published["files_loc"]
        transcript_file = old_dir / "transcript_capswriter.txt"
        real_read_bytes = Path.read_bytes

        def fail_transcript_read(self):
            if self == transcript_file:
                raise exc_factory()
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", fail_transcript_read)

        with pytest.raises(StorageReadError) as read_exc:
            cm.get_cache_strict(
                "bilibili", "BV1xx411c7mD", use_speaker_recognition=False,
                exact_variant=True, include_optional_card=False,
            )
        assert read_exc.value.retryable is True
        assert not isinstance(read_exc.value, CacheGenerationCorruptError)
        assert not isinstance(read_exc.value, CacheGenerationMissingError)

        monkeypatch.setattr(transcription, "cache_manager", cm)

        def forbid_downloader(u):
            raise AssertionError("downloader must not be invoked on transient StorageReadError")

        monkeypatch.setattr(transcription, "create_downloader", forbid_downloader)
        monkeypatch.setattr(
            transcription,
            "finalize_terminal_status_and_notify",
            lambda *a, **k: True,
        )

        res = transcription.process_transcription(
            task_id="t-transient-fail-fast",
            url=url,
        )
        assert res["status"] == "failed"

        with pytest.raises(OSError):
            cm.save_cache(
                platform="bilibili",
                url=url,
                media_id="BV1xx411c7mD",
                use_speaker_recognition=False,
                transcript_data="Must not replace",
                transcript_type="capswriter",
                title="Must not replace",
            )

        rows = _video_cache_rows(cm, platform="bilibili", media_id="BV1xx411c7mD")
        assert len(rows) == 1
        assert rows[0]["files_loc"] == published["files_loc"]
        assert real_read_bytes(transcript_file) == b"Healthy transcript"
    finally:
        cm.close()


def test_invalid_files_loc_and_sqlite_error_stay_plain_storage_read_error(tmp_path, monkeypatch):
    import sqlite3

    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        _seed_capswriter(cm)
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE video_cache SET files_loc = ? WHERE platform = ? AND media_id = ?",
                ("../escape", "youtube", "vid1"),
            )
        with pytest.raises(StorageReadError) as loc_exc:
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )
        assert type(loc_exc.value) is StorageReadError
        assert loc_exc.value.retryable is False

        def raise_sqlite(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(cm, "_get_cursor", raise_sqlite)
        with pytest.raises(StorageReadError) as db_exc:
            cm.get_cache_strict(
                "youtube", "vid1", use_speaker_recognition=False, exact_variant=True
            )
        assert type(db_exc.value) is StorageReadError
        assert db_exc.value.retryable is True
    finally:
        cm.close()


def _bili_save(cm, text):
    return cm.save_cache(
        platform="bilibili",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        media_id="BV1xx411c7mD",
        use_speaker_recognition=False,
        transcript_data=text,
        transcript_type="capswriter",
    )


def _fail_quarantine_mkdir(monkeypatch):
    real_mkdir = Path.mkdir

    def _mkdir(self, *args, **kwargs):
        if self.name.endswith(".corrupt"):
            raise OSError(13, "quarantine mkdir denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _mkdir)


def _seed_corrupt_status(cm):
    published = _bili_save(cm, "Original transcript")
    old_dir = cm.cache_dir / published["files_loc"]
    (old_dir / "llm_status.json").write_text("{corrupt", encoding="utf-8")
    return published, old_dir


def _strict_bili(cm):
    return cm.get_cache_strict(
        "bilibili",
        "BV1xx411c7mD",
        use_speaker_recognition=False,
        exact_variant=True,
        include_optional_card=False,
    )


def test_quarantine_mkdir_oserror_still_returns_committed_generation(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        published, _old_dir = _seed_corrupt_status(cm)
        _fail_quarantine_mkdir(monkeypatch)
        saved = _bili_save(cm, "Rebuilt after quarantine fail")
        assert saved is not None
        assert saved["files_loc"] != published["files_loc"]
        assert not (cm.cache_dir / saved["files_loc"] / "llm_status.json").exists()
        snap = _strict_bili(cm)
        assert snap["files_loc"] == saved["files_loc"]
        assert snap["transcript_data"] == "Rebuilt after quarantine fail"
    finally:
        cm.close()


def test_failed_quarantine_corrupt_generation_survives_next_save(tmp_path, monkeypatch):
    cm = CacheManager(cache_dir=str(tmp_path))
    try:
        _published, old_dir = _seed_corrupt_status(cm)
        _fail_quarantine_mkdir(monkeypatch)
        first = _bili_save(cm, "Rebuilt after quarantine fail")
        preserved = old_dir.with_name(f".corrupt-{old_dir.name}")
        assert first is not None
        assert preserved.is_dir()
        assert (preserved / "llm_status.json").read_text(encoding="utf-8") == "{corrupt"
        second = _bili_save(cm, "Second clean transcript")
        assert second is not None
        assert second["files_loc"] != first["files_loc"]
        assert preserved.is_dir()
        assert (preserved / "llm_status.json").read_text(encoding="utf-8") == "{corrupt"
        snap = _strict_bili(cm)
        assert snap["transcript_data"] == "Second clean transcript"
        assert snap["files_loc"] == second["files_loc"]
    finally:
        cm.close()
