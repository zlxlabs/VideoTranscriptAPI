"""Unit tests for CacheManager."""
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import src.video_transcript_api.cache.cache_manager as cache_manager_module
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.errors import StorageReadError
from src.video_transcript_api.utils.task_status import TaskStatus


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def cache_dir(tmp_path):
    """Provide a temporary cache directory."""
    return tmp_path / "cache"


@pytest.fixture
def cm(cache_dir):
    """Create a CacheManager with a temporary directory."""
    manager = CacheManager(cache_dir=str(cache_dir))
    yield manager
    manager.close()


def _save_sample_capswriter(cm, media_id="vid1", platform="youtube"):
    """Helper: save a capswriter transcript and return the result dict."""
    return cm.save_cache(
        platform=platform,
        url=f"https://example.com/{media_id}",
        media_id=media_id,
        use_speaker_recognition=False,
        transcript_data="Hello world. This is a test transcript.",
        transcript_type="capswriter",
        title="Test Video",
        author="Author",
        description="A test video",
    )


def _save_sample_funasr(cm, media_id="vid2", platform="bilibili"):
    """Helper: save a funasr transcript and return the result dict."""
    funasr_data = {
        "speakers": ["Speaker1", "Speaker2"],
        "segments": [
            {"speaker": "Speaker1", "text": "Hello", "start": 0, "end": 1},
            {"speaker": "Speaker2", "text": "Hi", "start": 1, "end": 2},
        ],
    }
    return cm.save_cache(
        platform=platform,
        url=f"https://example.com/{media_id}",
        media_id=media_id,
        use_speaker_recognition=True,
        transcript_data=funasr_data,
        transcript_type="funasr",
        title="FunASR Video",
        author="Author2",
        description="A funasr test",
    )


# ---------------------------------------------------------------------------
# save_cache
# ---------------------------------------------------------------------------

class TestSaveCache:
    """Tests for CacheManager.save_cache."""

    def test_returns_dict_on_success(self, cm):
        result = _save_sample_capswriter(cm)
        assert result is not None
        assert result["platform"] == "youtube"
        assert result["media_id"] == "vid1"

    def test_creates_directory_structure(self, cm, cache_dir):
        _save_sample_capswriter(cm)
        # Directory should exist under cache_dir/youtube/YYYY/YYYYMM/vid1
        dirs = list(cache_dir.rglob("vid1"))
        assert len(dirs) == 1
        assert dirs[0].is_dir()

    def test_capswriter_creates_txt_file(self, cm, cache_dir):
        _save_sample_capswriter(cm)
        txt_files = list(cache_dir.rglob("transcript_capswriter.txt"))
        assert len(txt_files) == 1
        content = txt_files[0].read_text(encoding="utf-8")
        assert "Hello world" in content

    def test_funasr_creates_json_file(self, cm, cache_dir):
        _save_sample_funasr(cm)
        json_files = list(cache_dir.rglob("transcript_funasr.json"))
        assert len(json_files) == 1
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert "speakers" in data
        assert len(data["segments"]) == 2

    def test_extra_json_data_saved(self, cm, cache_dir):
        extra = {"compat": True, "segments": []}
        cm.save_cache(
            platform="youtube",
            url="https://example.com/extra",
            media_id="extra1",
            use_speaker_recognition=False,
            transcript_data="text content",
            transcript_type="capswriter",
            extra_json_data=extra,
        )
        json_files = list(cache_dir.rglob("transcript_capswriter.json"))
        assert len(json_files) == 1
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert data["compat"] is True


# ---------------------------------------------------------------------------
# save_cache -- atomic write (G5, local codex review round 6)
# ---------------------------------------------------------------------------

class TestSaveCacheAtomicWrite:
    """save_cache's three transcript writes (transcript_funasr.json,
    transcript_capswriter.txt, transcript_capswriter.json) used to `open(path,
    "w")` straight at the final path -- truncating any pre-existing file
    before the new content was fully written. A crash/exception between
    truncation and completion (disk full, process killed) would permanently
    destroy an otherwise-intact prior transcript. The fix writes to a
    same-directory temp file first and only replaces the final path via
    os.replace() once the write has fully succeeded -- mocking os.replace()
    to fail proves the final path is never touched until the new content is
    completely ready."""

    def test_funasr_json_replace_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        _save_sample_funasr(cm)
        target = next(cache_dir.rglob("transcript_funasr.json"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        result = cm.save_cache(
            platform="bilibili",
            url="https://example.com/vid2",
            media_id="vid2",
            use_speaker_recognition=True,
            transcript_data={"speakers": ["Corrupted"], "segments": []},
            transcript_type="funasr",
        )

        assert result is None
        assert target.read_bytes() == original_bytes, (
            "a failed os.replace() must never leave the original transcript truncated"
        )
        assert list(target.parent.glob(".transcript_funasr.json.*.tmp")) == []

    def test_capswriter_txt_replace_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        _save_sample_capswriter(cm)
        target = next(cache_dir.rglob("transcript_capswriter.txt"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        result = cm.save_cache(
            platform="youtube",
            url="https://example.com/vid1",
            media_id="vid1",
            use_speaker_recognition=False,
            transcript_data="corrupted replacement text",
            transcript_type="capswriter",
        )

        assert result is None
        assert target.read_bytes() == original_bytes
        assert list(target.parent.glob(".transcript_capswriter.txt.*.tmp")) == []

    def test_extra_json_data_replace_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        cm.save_cache(
            platform="youtube",
            url="https://example.com/extra2",
            media_id="extra2",
            use_speaker_recognition=False,
            transcript_data="text content",
            transcript_type="capswriter",
            extra_json_data={"compat": True, "segments": []},
        )
        target = next(cache_dir.rglob("transcript_capswriter.json"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        result = cm.save_cache(
            platform="youtube",
            url="https://example.com/extra2",
            media_id="extra2",
            use_speaker_recognition=False,
            transcript_data="text content 2",
            transcript_type="capswriter",
            extra_json_data={"compat": False, "segments": ["corrupted"]},
        )

        assert result is None
        assert target.read_bytes() == original_bytes
        assert list(target.parent.glob(".transcript_capswriter.json.*.tmp")) == []


# ---------------------------------------------------------------------------
# get_cache
# ---------------------------------------------------------------------------

class TestGetCache:
    """Tests for CacheManager.get_cache."""

    def test_returns_saved_capswriter_data(self, cm):
        _save_sample_capswriter(cm)
        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert result is not None
        assert result["transcript_type"] == "capswriter"
        assert "Hello world" in result["transcript_data"]

    def test_returns_saved_funasr_data(self, cm):
        _save_sample_funasr(cm)
        result = cm.get_cache(
            platform="bilibili", media_id="vid2", use_speaker_recognition=True
        )
        assert result is not None
        assert result["transcript_type"] == "funasr"
        assert len(result["transcript_data"]["speakers"]) == 2

    def test_returns_none_for_missing(self, cm):
        result = cm.get_cache(platform="youtube", media_id="nonexistent")
        assert result is None

    @pytest.mark.parametrize("missing", ["directory", "transcript"])
    def test_missing_published_artifacts_preserve_row_and_recover(self, cm, cache_dir, missing):
        generation = _save_sample_capswriter(cm)["files_loc"]
        directory = cache_dir / generation
        artifact = directory if missing == "directory" else directory / "transcript_capswriter.txt"
        hidden = artifact.rename(artifact.with_name(artifact.name + ".offline"))
        statements = []
        conn = cm._get_connection()
        conn.set_trace_callback(statements.append)
        try:
            with pytest.raises(StorageReadError) as error:
                cm.get_cache("youtube", "vid1", strict=True)
            assert error.value.retryable
        finally:
            conn.set_trace_callback(None)
            hidden.rename(artifact)
        assert not any("DELETE FROM VIDEO_CACHE" in sql.upper() for sql in statements)
        assert cm.get_cache("youtube", "vid1", strict=True)["files_loc"] == generation

    @pytest.mark.parametrize("missing", ["directory", "transcript"])
    def test_non_strict_get_cache_returns_none_without_deleting_row(
        self, cm, cache_dir, monkeypatch, missing
    ):
        from src.video_transcript_api.cache import artifact_store

        generation = _save_sample_capswriter(cm)["files_loc"]
        directory = cache_dir / generation
        artifact = directory if missing == "directory" else directory / "transcript_capswriter.txt"
        hidden = artifact.rename(artifact.with_name(artifact.name + ".offline"))
        statements = []
        logged = []
        conn = cm._get_connection()
        conn.set_trace_callback(statements.append)
        monkeypatch.setattr(artifact_store.logger, "error", lambda msg, *args: logged.append(msg))
        try:
            assert cm.get_cache("youtube", "vid1", strict=False) is None
        finally:
            conn.set_trace_callback(None)
            hidden.rename(artifact)
        assert any(msg.startswith("STORAGE_READ_FAILED: get_cache:") for msg in logged)
        assert not any("DELETE FROM VIDEO_CACHE" in sql.upper() for sql in statements)
        assert cm.get_cache("youtube", "vid1", strict=True)["files_loc"] == generation

    @pytest.mark.parametrize("sidecar", ["llm_status", "llm_processed", "llm_chapters"])
    def test_observed_json_sidecar_io_failure_is_retryable(self, cm, cache_dir, monkeypatch, sidecar):
        generation = _save_sample_capswriter(cm)["files_loc"]
        artifact = cache_dir / generation / f"{sidecar}.json"
        artifact.write_text("{}", encoding="utf-8")
        real_open = Path.open
        failure = OSError("injected sidecar I/O error")

        def open_with_fault(path, *args, **kwargs):
            if path == artifact:
                raise failure
            return real_open(path, *args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr(Path, "open", open_with_fault)
            with pytest.raises(StorageReadError) as error:
                cm.get_cache("youtube", "vid1", strict=True)
        assert error.value.retryable
        assert error.value.__cause__ is failure
        assert cm.get_cache("youtube", "vid1", strict=True)[sidecar] == {}

    @pytest.mark.parametrize("sidecar", ["llm_processed", "llm_chapters"])
    def test_strict_get_cache_raises_on_corrupted_json_sidecar(self, cm, cache_dir, sidecar):
        generation = _save_sample_capswriter(cm)["files_loc"]
        artifact = cache_dir / generation / f"{sidecar}.json"
        artifact.write_text("{not valid json!!", encoding="utf-8")
        with pytest.raises(StorageReadError) as error:
            cm.get_cache("youtube", "vid1", strict=True)
        assert error.value.retryable is False
        assert isinstance(error.value.__cause__, json.JSONDecodeError)
        # Default non-strict read keeps existing degraded behavior for resubmission/cache checks.
        non_strict = cm.get_cache("youtube", "vid1")
        assert non_strict is not None
        assert sidecar not in non_strict
        artifact.write_text("{}", encoding="utf-8")
        assert cm.get_cache("youtube", "vid1", strict=True)[sidecar] == {}

    def test_returns_none_when_no_params(self, cm):
        result = cm.get_cache()
        assert result is None

    def test_query_by_url(self, cm):
        _save_sample_capswriter(cm)
        result = cm.get_cache(url="https://example.com/vid1")
        assert result is not None
        assert result["media_id"] == "vid1"

    def test_returns_metadata_fields(self, cm):
        _save_sample_capswriter(cm)
        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert result["title"] == "Test Video"
        assert result["author"] == "Author"
        assert result["platform"] == "youtube"


# ---------------------------------------------------------------------------
# save_llm_result
# ---------------------------------------------------------------------------

class TestSaveLLMResult:
    """Tests for CacheManager.save_llm_result."""

    def test_save_calibrated(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="calibrated",
            content="Calibrated text here.",
        )
        assert ok is True
        files = list(cache_dir.rglob("llm_calibrated.txt"))
        assert len(files) == 1
        assert files[0].read_text(encoding="utf-8") == "Calibrated text here."

    def test_save_summary(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="summary",
            content="Summary bullet points.",
        )
        assert ok is True
        files = list(cache_dir.rglob("llm_summary.txt"))
        assert len(files) == 1

    def test_save_structured(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        structured = {"sections": [{"title": "Intro", "content": "Hello"}]}
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="structured",
            content=structured,
        )
        assert ok is True
        files = list(cache_dir.rglob("llm_processed.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["format_version"] == "v3"
        assert data["sections"][0]["title"] == "Intro"

    def test_structured_rejects_non_dict(self, cm):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="structured",
            content="not a dict",
        )
        assert ok is False

    def test_returns_false_for_missing_cache(self, cm):
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="nonexistent",
            use_speaker_recognition=False, expected_files_loc="missing-generation",
            llm_type="calibrated",
            content="text",
        )
        assert ok is False

    def test_unknown_llm_type_returns_false(self, cm):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="unknown_type",
            content="text",
        )
        assert ok is False

    def test_get_cache_includes_llm_results(self, cm):
        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="calibrated",
            content="Calibrated.",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="summary",
            content="Summary.",
        )
        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert "llm_calibrated" in result
        assert result["llm_calibrated"] == "Calibrated."
        assert "llm_summary" in result
        assert result["llm_summary"] == "Summary."

    def test_get_cache_keeps_generation_layers_on_language_mismatch(self, cm):
        from video_transcript_api.cache.cache_manager import (
            language_mismatched_generation_layers,
        )
        from video_transcript_api.utils.logging.logger import load_config

        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="calibrated",
            content="Calibrated.",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="summary",
            content="Chinese summary.",
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            calibration_status="full",
            summary_status="generated",
            artifact_provenance={
                "schema_version": "artifact-provenance-v1",
                "layers": {
                    "calibration": {"language": "zh-CN"},
                    "summary": {"language": "zh-CN"},
                },
            },
        )
        config = load_config()
        had_key = "language" in config
        original = config.get("language")
        config["language"] = "en"
        try:
            result = cm.get_cache(platform="youtube", media_id="vid1")
            assert "llm_calibrated" in result
            assert result["llm_calibrated"] == "Calibrated."
            assert result["llm_summary"] == "Chinese summary."
            mismatches = language_mismatched_generation_layers(result)
            assert ("summary", "zh-CN", "en") in mismatches
            assert all(item[0] != "calibration" for item in mismatches)
        finally:
            if had_key:
                config["language"] = original
            else:
                config.pop("language", None)

    def test_get_cache_keeps_legacy_summary_when_language_is_zh_cn(self, cm):
        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="summary",
            content="Legacy summary.",
        )
        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert result["llm_summary"] == "Legacy summary."

    def test_notes_layer_preserves_existing_artifacts_and_status(self, cm):
        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="calibrated",
            content="Calibrated layer.",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="summary",
            content="Summary layer.",
        )
        cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="chapters",
            content={"chapters": [{"title": "Chapter"}]},
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            calibration_status="full",
            summary_status="generated",
            chapters_status="generated",
        )

        assert cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="notes",
            content="Notes layer.",
        ) is True
        status = cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            notes_status="generated",
        )

        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert result["llm_calibrated"] == "Calibrated layer."
        assert result["llm_summary"] == "Summary layer."
        assert result["llm_notes"] == "Notes layer."
        assert result["llm_chapters"]["chapters"][0]["title"] == "Chapter"
        assert status["calibration_status"] == "full"
        assert status["summary_status"] == "generated"
        assert status["chapters_status"] == "generated"
        assert status["notes_status"] == "generated"

    def test_save_chapters_and_get_cache(self, cm, cache_dir):
        """llm_type=chapters writes llm_chapters.json and get_cache reads it back."""
        published = _save_sample_capswriter(cm)
        payload = {
            "source": {
                "kind": "segments",
                "segment_count": 2,
                "fingerprint": "abc",
                "generated_at": "2026-07-19T00:00:00+00:00",
            },
            "chapters": [
                {
                    "index": 0,
                    "title": "Intro",
                    "gist": "Opening remarks.",
                    "start_seg": 0,
                    "end_seg": 1,
                    "start_time": 0.0,
                    "end_time": 12.3,
                }
            ],
        }
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="chapters",
            content=payload,
        )
        assert ok is True
        files = list(cache_dir.rglob("llm_chapters.json"))
        assert len(files) == 1
        on_disk = json.loads(files[0].read_text(encoding="utf-8"))
        assert on_disk["format_version"] == "v1"
        assert on_disk["chapters"][0]["start_seg"] == 0

        result = cm.get_cache(platform="youtube", media_id="vid1")
        assert "llm_chapters" in result
        assert result["llm_chapters"]["chapters"][0]["title"] == "Intro"

    def test_chapters_rejects_non_dict(self, cm):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="chapters",
            content="not a dict",
        )
        assert ok is False

    def test_save_llm_status_merges_chapters_status(self, cm):
        """chapters_status merges without wiping calibration/summary."""
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            calibration_status="full",
            summary_status="generated",
        )
        cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            chapters_status="generated",
        )
        result = cm.get_cache(platform="youtube", media_id="vid1")
        status = result["llm_status"]
        assert status["calibration_status"] == "full"
        assert status["summary_status"] == "generated"
        assert status["chapters_status"] == "generated"

    def test_chapters_status_column_migration_idempotent(self, cm):
        """Fresh CacheManager DB includes chapters_status; re-migrate is safe."""
        with cm._get_cursor() as cursor:
            cursor.execute("PRAGMA table_info(task_status)")
            columns = [col[1] for col in cursor.fetchall()]
        assert "chapters_status" in columns
        # Second migrate must not raise.
        cm._migrate_database()
        with cm._get_cursor() as cursor:
            cursor.execute("PRAGMA table_info(task_status)")
            columns2 = [col[1] for col in cursor.fetchall()]
        assert "chapters_status" in columns2

    def test_update_task_status_writes_chapters_status(self, cm):
        task = cm.create_task(url="https://example.com/x", processing_options={})
        ok = cm.update_task_status(
            task["task_id"],
            TaskStatus.SUCCESS,
            chapters_status="generated",
            skip_archive=True,
        )
        assert ok is True
        row = cm.get_task_by_id(task["task_id"])
        assert row["chapters_status"] == "generated"


# ---------------------------------------------------------------------------
# save_llm_result -- atomic write (G5, local codex review round 6)
# ---------------------------------------------------------------------------

class TestSaveLLMResultAtomicWrite:
    """save_llm_result's three writes (llm_calibrated.txt, llm_summary.txt,
    llm_processed.json) used to `open(path, "w")` straight at the final
    path -- truncating any pre-existing, fully-processed result before the
    new content was fully written. A crash/exception mid-write (disk full,
    process killed) would permanently destroy an otherwise-complete prior
    result. The fix writes to a same-directory temp file first and only
    replaces the final path via os.replace() once the write has fully
    succeeded."""

    def test_structured_write_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        """The exact scenario named in the review: json.dump() itself raises
        partway through -- proving the target llm_processed.json (which
        still holds a complete, real result from an earlier run) is left
        byte-for-byte untouched, not truncated to empty/partial JSON."""
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="structured",
            content={"sections": [{"title": "Original", "content": "Good real result"}]},
        )
        assert ok is True
        target = next(cache_dir.rglob("llm_processed.json"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.json, "dump",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full mid-write")),
        )

        ok2 = cm.save_llm_result(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            llm_type="structured",
            content={"sections": [{"title": "Corrupted", "content": "should never land"}]},
        )

        assert ok2 is False
        assert target.read_bytes() == original_bytes, (
            "a json.dump() failure mid-write must not truncate/corrupt the "
            "existing llm_processed.json"
        )
        assert list(target.parent.glob(".llm_processed.json.*.tmp")) == [], (
            "no orphaned temp file should be left behind either"
        )

    def test_calibrated_write_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            llm_type="calibrated", content="Original good calibrated text.", expected_files_loc=published["files_loc"],
        )
        target = next(cache_dir.rglob("llm_calibrated.txt"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        ok = cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            llm_type="calibrated", content="corrupted replacement", expected_files_loc=published["files_loc"],
        )

        assert ok is False
        assert target.read_bytes() == original_bytes
        assert list(target.parent.glob(".llm_calibrated.txt.*.tmp")) == []

    def test_summary_write_failure_preserves_existing_file(
        self, cm, cache_dir, monkeypatch
    ):
        published = _save_sample_capswriter(cm)
        cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            llm_type="summary", content="Original good summary.", expected_files_loc=published["files_loc"],
        )
        target = next(cache_dir.rglob("llm_summary.txt"))
        original_bytes = target.read_bytes()

        monkeypatch.setattr(
            cache_manager_module.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        ok = cm.save_llm_result(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            llm_type="summary", content="corrupted replacement", expected_files_loc=published["files_loc"],
        )

        assert ok is False
        assert target.read_bytes() == original_bytes
        assert list(target.parent.glob(".llm_summary.txt.*.tmp")) == []


# ---------------------------------------------------------------------------
# list_cache
# ---------------------------------------------------------------------------

class TestListCache:
    """Tests for CacheManager.list_cache."""

    def test_empty_returns_empty_list(self, cm):
        assert cm.list_cache() == []

    def test_returns_saved_records(self, cm):
        _save_sample_capswriter(cm, media_id="a")
        _save_sample_capswriter(cm, media_id="b")
        results = cm.list_cache()
        assert len(results) == 2

    def test_filter_by_platform(self, cm):
        _save_sample_capswriter(cm, media_id="a", platform="youtube")
        _save_sample_funasr(cm, media_id="b", platform="bilibili")
        results = cm.list_cache(platform="youtube")
        assert len(results) == 1
        assert results[0]["platform"] == "youtube"

    def test_pagination_limit(self, cm):
        for i in range(5):
            _save_sample_capswriter(cm, media_id=f"v{i}")
        results = cm.list_cache(limit=3)
        assert len(results) == 3

    def test_pagination_offset(self, cm):
        for i in range(5):
            _save_sample_capswriter(cm, media_id=f"v{i}")
        all_results = cm.list_cache(limit=100)
        offset_results = cm.list_cache(limit=100, offset=2)
        assert len(offset_results) == len(all_results) - 2


# ---------------------------------------------------------------------------
# get_cache_stats
# ---------------------------------------------------------------------------

class TestGetCacheStats:
    """Tests for CacheManager.get_cache_stats."""

    def test_empty_stats(self, cm):
        stats = cm.get_cache_stats()
        assert stats["total_records"] == 0
        assert stats["platform_stats"] == {}

    def test_counts_records(self, cm):
        _save_sample_capswriter(cm, media_id="a")
        _save_sample_funasr(cm, media_id="b")
        stats = cm.get_cache_stats()
        assert stats["total_records"] == 2

    def test_platform_stats(self, cm):
        _save_sample_capswriter(cm, media_id="a", platform="youtube")
        _save_sample_capswriter(cm, media_id="b", platform="youtube")
        _save_sample_funasr(cm, media_id="c", platform="bilibili")
        stats = cm.get_cache_stats()
        assert stats["platform_stats"]["youtube"] == 2
        assert stats["platform_stats"]["bilibili"] == 1

    def test_speaker_recognition_stats(self, cm):
        _save_sample_capswriter(cm, media_id="a")  # speaker=False
        _save_sample_funasr(cm, media_id="b")      # speaker=True
        stats = cm.get_cache_stats()
        assert stats["speaker_recognition_stats"][False] == 1
        assert stats["speaker_recognition_stats"][True] == 1

    def test_cache_size_present(self, cm):
        _save_sample_capswriter(cm)
        stats = cm.get_cache_stats()
        assert "cache_size_mb" in stats
        assert stats["cache_size_mb"] >= 0


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------

class TestThreadSafety:
    """Tests for per-thread database connections."""

    def test_get_connection_returns_per_thread_connections(self, cm):
        """_get_connection should return different connections in different threads."""
        main_conn = cm._get_connection()
        thread_conn = [None]

        def worker():
            thread_conn[0] = cm._get_connection()

        t = threading.Thread(target=worker)
        t.start()
        t.join()

        assert thread_conn[0] is not None
        assert thread_conn[0] is not main_conn

    def test_concurrent_saves_do_not_raise(self, cm):
        """Multiple threads saving concurrently should not raise exceptions."""
        errors = []

        def worker(idx):
            try:
                cm.save_cache(
                    platform="youtube",
                    url=f"https://example.com/thread{idx}",
                    media_id=f"thread{idx}",
                    use_speaker_recognition=False,
                    transcript_data=f"Transcript from thread {idx}",
                    transcript_type="capswriter",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"
        results = cm.list_cache()
        assert len(results) == 5


# ---------------------------------------------------------------------------
# llm_config fallback for cache-hit tasks
# ---------------------------------------------------------------------------

class TestLLMConfigFallback:
    """Tests for llm_config fallback when viewing cache-hit tasks.

    When the same URL is submitted multiple times, later cache-hit tasks
    have no llm_config. The view should fall back to the llm_config from
    an earlier task under the same view_token.
    """

    def _create_task_at_time(self, cm, url, timestamp, llm_config_dict=None):
        """Helper: create a task at a specific timestamp, optionally with llm_config."""
        task_info = cm.create_task(url=url, platform="youtube", media_id="vid1")
        task_id = task_info["task_id"]
        cm.update_task_status(task_id, "success", platform="youtube", media_id="vid1")
        # Force a specific created_at to control ordering
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET created_at = ? WHERE task_id = ?",
                (timestamp, task_id),
            )
        if llm_config_dict:
            cm.update_task_llm_config(task_id, llm_config_dict)
        return task_info

    def test_fallback_returns_llm_config_from_earlier_task(self, cm):
        """Cache-hit task should inherit llm_config from the original LLM task."""
        _save_sample_capswriter(cm)
        config = {"calibrate_model": "deepseek-v4", "summary_model": "deepseek-v4"}

        # T=00:00: LLM task with config
        self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 00:00:00", config
        )
        # T=01:00: cache-hit task, no config
        cache_hit = self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 01:00:00"
        )

        view_data = cm.get_view_data_by_token(cache_hit["view_token"])
        assert view_data is not None
        assert view_data.get("llm_config") is not None
        assert view_data["llm_config"]["calibrate_model"] == "deepseek-v4"

    def test_fallback_returns_most_recent_llm_config(self, cm):
        """When multiple tasks have llm_config, the most recent one wins."""
        _save_sample_capswriter(cm)
        old_config = {"calibrate_model": "old-model", "summary_model": "old-model"}
        new_config = {"calibrate_model": "new-model", "summary_model": "new-model"}

        # T=00:00: first LLM task
        self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 00:00:00", old_config
        )
        # T=01:00: second LLM task (recalibrate)
        self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 01:00:00", new_config
        )
        # T=02:00: cache-hit task
        cache_hit = self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 02:00:00"
        )

        view_data = cm.get_view_data_by_token(cache_hit["view_token"])
        assert view_data["llm_config"]["calibrate_model"] == "new-model"

    def test_no_fallback_needed_when_latest_task_has_config(self, cm):
        """Direct llm_config on the latest task should be used without fallback."""
        _save_sample_capswriter(cm)
        config = {"calibrate_model": "direct-model", "summary_model": "direct-model"}

        task = self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 00:00:00", config
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["llm_config"]["calibrate_model"] == "direct-model"

    def test_no_llm_config_anywhere_returns_none(self, cm):
        """If no task under this view_token has llm_config, return None."""
        _save_sample_capswriter(cm)
        cache_hit = self._create_task_at_time(
            cm, "https://example.com/vid1", "2026-01-01 00:00:00"
        )

        view_data = cm.get_view_data_by_token(cache_hit["view_token"])
        assert view_data is not None
        assert view_data.get("llm_config") is None


# ---------------------------------------------------------------------------
# get_task_by_view_token 排序优先级
# ---------------------------------------------------------------------------

class TestGetTaskByViewToken:
    """回归测试：get_task_by_view_token 的三段式排序（success 最高 / failed 垫底 / 其余按最新）。

    生产事故复现：某 URL 先失败留下一条 status='failed' 记录，后来同一 URL
    重新提交并进入 status='calibrating'（LLM 校对/总结中）。旧的 SQL 用
    CASE status WHEN ... 穷举分支，未列出 'calibrating'，导致它落入 ELSE
    分支、优先级比 'failed' 还低，页面因此展示了过时的失败记录。
    """

    def _create_task_at_time(self, cm, url, status, timestamp, media_id="vid1", platform="youtube"):
        """Helper: create a task with a specific status at a specific timestamp.

        同一 url 重复调用会复用同一个 view_token（不同 task_id），
        用于模拟同一任务多次提交在不同状态下留下的多条记录。
        """
        task_info = cm.create_task(url=url, platform=platform, media_id=media_id)
        task_id = task_info["task_id"]
        cm.update_task_status(task_id, status, platform=platform, media_id=media_id)
        # Force a specific created_at to control ordering
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET created_at = ? WHERE task_id = ?",
                (timestamp, task_id),
            )
        return task_info

    def test_calibrating_beats_earlier_failed(self, cm):
        """核心回归场景：更晚的 calibrating 记录应该战胜更早的 failed 记录。"""
        url = "https://example.com/vid1"
        failed_task = self._create_task_at_time(
            cm, url, "failed", "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, url, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_task_by_view_token(failed_task["view_token"])
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != failed_task["task_id"]

    def test_success_beats_earlier_failed(self, cm):
        """success 优先级仍然高于 failed（既有语义不变）。"""
        url = "https://example.com/vid1"
        failed_task = self._create_task_at_time(
            cm, url, "failed", "2026-01-01 00:00:00"
        )
        success_task = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 01:00:00"
        )

        result = cm.get_task_by_view_token(failed_task["view_token"])
        assert result is not None
        assert result["task_id"] == success_task["task_id"]

    def test_success_beats_later_non_terminal(self, cm):
        """success 优先级仍然最高，不会被 created_at 更晚的非终态任务反超。"""
        url = "https://example.com/vid1"
        success_task = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        processing_task = self._create_task_at_time(
            cm, url, TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )

        result = cm.get_task_by_view_token(success_task["view_token"])
        assert result is not None
        assert result["task_id"] == success_task["task_id"]
        assert result["task_id"] != processing_task["task_id"]

    def test_non_terminal_group_returns_latest(self, cm):
        """多条非终态记录（无 success/failed）时，返回 created_at 最新的一条。"""
        url = "https://example.com/vid1"
        queued_task = self._create_task_at_time(
            cm, url, TaskStatus.QUEUED, "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, url, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_task_by_view_token(queued_task["view_token"])
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != queued_task["task_id"]


class TestGetTaskByViewTokenSkipsExpiredCandidates:
    """K4（本地 codex review 第 8 轮）：get_task_by_view_token 此前只取排序后
    的第一条候选，一旦它的审计快照标记 content_expired 就直接整体返回
    None——同一 view_token 下若还有排序更靠后、仍然有效（未过期）的兄弟
    任务，会被这条过期候选连带遮蔽（例如清理流程在"标记过期"与"物理删除"
    之间崩溃残留、或新任务复用了同一 view_token）。修复后应跳过过期候选，
    继续看排序更靠后的下一条，全部过期才整体返回 None。
    """

    def _create_task_at_time(self, cm, url, status, timestamp, media_id="vid1", platform="youtube"):
        """同 TestGetTaskByViewToken._create_task_at_time：同一 url 重复调用
        会复用同一个 view_token（不同 task_id）。"""
        task_info = cm.create_task(url=url, platform=platform, media_id=media_id)
        task_id = task_info["task_id"]
        cm.update_task_status(task_id, status, platform=platform, media_id=media_id)
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET created_at = ? WHERE task_id = ?",
                (timestamp, task_id),
            )
        return task_info

    def test_expired_success_does_not_shadow_valid_processing_sibling(self, cm):
        """过期的 success 候选（排序最优先）应该被跳过，转而返回仍有效的
        processing 兄弟任务，而不是整体误判为"任务不存在"。"""
        url = "https://example.com/vid-expired-sibling"
        expired_success = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        valid_processing = self._create_task_at_time(
            cm, url, TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )

        class _FakeAuditLogger:
            def get_task_snapshot(self, task_id):
                if task_id == expired_success["task_id"]:
                    return {"content_expired": True}
                return None

        cm.audit_logger = _FakeAuditLogger()

        result = cm.get_task_by_view_token(expired_success["view_token"])

        assert result is not None
        assert result["task_id"] == valid_processing["task_id"]

    def test_all_expired_candidates_return_none(self, cm):
        """同一 view_token 下所有候选都过期时，才整体返回 None（既有的
        "拒绝已撤销 view_token" 语义保留，只是判定粒度从"第一条候选"
        收紧到"全部候选"）。"""
        url = "https://example.com/vid-all-expired"
        task_a = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        task_b = self._create_task_at_time(
            cm, url, TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )
        expired_ids = {task_a["task_id"], task_b["task_id"]}

        class _FakeAuditLogger:
            def get_task_snapshot(self, task_id):
                if task_id in expired_ids:
                    return {"content_expired": True}
                return None

        cm.audit_logger = _FakeAuditLogger()

        result = cm.get_task_by_view_token(task_a["view_token"])

        assert result is None


class TestListTasksByViewTokenSkipsExpiredCandidates:
    """R1（PR3 review hardening）：list_tasks_by_view_token 此前无条件返回
    task_status 表里同一 view_token 下的全部行，不检查审计快照的
    content_expired 状态——撤销（expire_task_snapshot）只清空
    task_audit_snapshots 里对应行的 view_token/置 content_expired=1，不触碰
    cache.db 的 task_status 行（那是清理流程"归档->撤销 capability->物理
    删除"三步中的第三步，可能因为进程崩溃而没有执行到）。routes/audit.py
    的 check_view_token_ownership 把这个方法的返回值当"正面归属证据"
    采信，若不过滤，已撤销任务的原提交者能凭这行残留证据继续对同一
    view_token 下别人仍然有效的任务判定为"拥有"。

    修复：与 get_task_by_view_token 的 K4 修复同一处理方式——逐行查一次
    audit_logger.get_task_snapshot，content_expired 为真的行直接跳过，不
    出现在返回列表里。
    """

    def _create_task(self, cm, url, *, submitted_by, media_id="vid1", platform="youtube"):
        return cm.create_task(
            url=url, platform=platform, media_id=media_id, submitted_by=submitted_by,
        )

    def test_expired_candidate_excluded_valid_sibling_kept(self, cm):
        """A 的任务已被撤销（content_expired=True），B 的任务仍然有效且
        共享同一个 view_token：返回列表里只应该有 B，不能再包含 A——否则
        A 会被 check_view_token_ownership 误判为对该 view_token 拥有正面
        归属证据。"""
        url = "https://example.com/vid-r1-shared"
        task_a = self._create_task(cm, url, submitted_by="user-a")
        task_b = self._create_task(cm, url, submitted_by="user-b")

        class _FakeAuditLogger:
            def get_task_snapshot(self, task_id):
                if task_id == task_a["task_id"]:
                    return {"content_expired": True}
                return None

        cm.audit_logger = _FakeAuditLogger()

        result = cm.list_tasks_by_view_token(task_a["view_token"])

        result_task_ids = {row["task_id"] for row in result}
        assert task_a["task_id"] not in result_task_ids
        assert task_b["task_id"] in result_task_ids
        assert {row["task_id"]: row["submitted_by"] for row in result} == {
            task_b["task_id"]: "user-b",
        }

    def test_no_audit_logger_wired_returns_all_rows_unfiltered(self, cm):
        """cache_manager.audit_logger 为 None（未接线，如部分测试/工具脚本
        场景）时不过滤，保留此前的行为——与 get_task_by_view_token 对
        audit_logger 缺失场景的处理方式一致，不新增第二套语义。"""
        url = "https://example.com/vid-r1-no-audit-logger"
        task_a = self._create_task(cm, url, submitted_by="user-a")

        assert cm.audit_logger is None
        result = cm.list_tasks_by_view_token(task_a["view_token"])

        assert {row["task_id"] for row in result} == {task_a["task_id"]}


# ---------------------------------------------------------------------------
# get_existing_task_by_url 排序优先级
# ---------------------------------------------------------------------------

class TestGetExistingTaskByUrl:
    """回归测试：get_existing_task_by_url 的三段式排序（success 最高 / failed 垫底 / 其余按最新）。

    与 TestGetTaskByViewToken 是同一种 bug 模式的姊妹场景：查重逻辑按
    (url, use_speaker_recognition) 而非 view_token 查找现有任务，旧的 CASE
    语句同样未列出 calibrating（也未列出 failed），两者都落入 ELSE 分支，
    导致更早的 failed 记录可能掩盖更晚的、仍在处理甚至已成功的记录，
    使 create_task 的去重逻辑误判并复用了错误的旧任务。
    """

    def _create_task_at_time(self, cm, url, status, timestamp,
                              use_speaker_recognition=False, media_id="vid1", platform="youtube"):
        """Helper: create a task with a specific status at a specific timestamp.

        同一 url（+ use_speaker_recognition）重复调用会复用同一个 view_token
        （不同 task_id），用于模拟同一 URL 多次提交在不同状态下留下的多条记录。
        """
        task_info = cm.create_task(
            url=url, use_speaker_recognition=use_speaker_recognition,
            platform=platform, media_id=media_id,
        )
        task_id = task_info["task_id"]
        cm.update_task_status(task_id, status, platform=platform, media_id=media_id)
        # Force a specific created_at to control ordering
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET created_at = ? WHERE task_id = ?",
                (timestamp, task_id),
            )
        return task_info

    def test_calibrating_beats_earlier_failed(self, cm):
        """核心回归场景：更晚的 calibrating 记录应该战胜更早的 failed 记录。"""
        url = "https://example.com/existing-url-vid1"
        failed_task = self._create_task_at_time(
            cm, url, "failed", "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, url, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_url(url, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != failed_task["task_id"]

    def test_success_beats_earlier_failed(self, cm):
        """success 优先级仍然高于 failed（既有语义不变）。"""
        url = "https://example.com/existing-url-vid2"
        failed_task = self._create_task_at_time(
            cm, url, "failed", "2026-01-01 00:00:00"
        )
        success_task = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_url(url, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == success_task["task_id"]
        assert result["task_id"] != failed_task["task_id"]

    def test_success_beats_later_non_terminal(self, cm):
        """success 优先级仍然最高，不会被 created_at 更晚的非终态任务反超。"""
        url = "https://example.com/existing-url-vid3"
        success_task = self._create_task_at_time(
            cm, url, TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        processing_task = self._create_task_at_time(
            cm, url, TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_url(url, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == success_task["task_id"]
        assert result["task_id"] != processing_task["task_id"]

    def test_non_terminal_group_returns_latest(self, cm):
        """多条非终态记录（无 success/failed）时，返回 created_at 最新的一条。"""
        url = "https://example.com/existing-url-vid4"
        queued_task = self._create_task_at_time(
            cm, url, TaskStatus.QUEUED, "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, url, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_url(url, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != queued_task["task_id"]


# ---------------------------------------------------------------------------
# get_existing_task_by_media 排序优先级
# ---------------------------------------------------------------------------

class TestGetExistingTaskByMedia:
    """回归测试：get_existing_task_by_media 的三段式排序（success 最高 / failed 垫底 / 其余按最新）。

    与 TestGetTaskByViewToken / TestGetExistingTaskByUrl 是同一种 bug 模式的第三次
    复制粘贴传播：语义去重逻辑按 (platform, media_id, use_speaker_recognition) 而非
    view_token/url 查找现有任务，旧的 CASE 语句是更早的穷举写法（success/
    processing/queued 三个分支 + ELSE），既没有列出 calibrating 也没有列出
    failed，两者都落入 ELSE 分支，导致更早的 failed 记录可能掩盖同一
    (platform, media_id) 下更晚的、仍在处理甚至已成功的记录。
    """

    def _create_task_at_time(self, cm, platform, media_id, status, timestamp,
                              use_speaker_recognition=False):
        """Helper: create a task with a specific status at a specific timestamp.

        每次调用使用按 timestamp 派生的不同 url，确保测试只通过
        (platform, media_id, use_speaker_recognition) 关联多条记录，不依赖
        URL 精确匹配路径，用于模拟同一媒体不同 URL 格式多次提交在不同状态下
        留下的多条记录。
        """
        url = f"https://example.com/media-test/{platform}/{media_id}?t={timestamp}"
        task_info = cm.create_task(
            url=url, use_speaker_recognition=use_speaker_recognition,
            platform=platform, media_id=media_id,
        )
        task_id = task_info["task_id"]
        cm.update_task_status(task_id, status, platform=platform, media_id=media_id)
        # Force a specific created_at to control ordering
        with cm._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET created_at = ? WHERE task_id = ?",
                (timestamp, task_id),
            )
        return task_info

    def test_calibrating_beats_earlier_failed(self, cm):
        """核心回归场景：更晚的 calibrating 记录应该战胜更早的 failed 记录。"""
        platform, media_id = "youtube", "media-vid1"
        failed_task = self._create_task_at_time(
            cm, platform, media_id, "failed", "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_media(platform, media_id, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != failed_task["task_id"]

    def test_success_beats_earlier_failed(self, cm):
        """success 优先级仍然高于 failed（既有语义不变）。"""
        platform, media_id = "youtube", "media-vid2"
        failed_task = self._create_task_at_time(
            cm, platform, media_id, "failed", "2026-01-01 00:00:00"
        )
        success_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.SUCCESS, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_media(platform, media_id, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == success_task["task_id"]
        assert result["task_id"] != failed_task["task_id"]

    def test_success_beats_later_non_terminal(self, cm):
        """success 优先级仍然最高，不会被 created_at 更晚的非终态任务反超。"""
        platform, media_id = "youtube", "media-vid3"
        success_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.SUCCESS, "2026-01-01 00:00:00"
        )
        processing_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.PROCESSING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_media(platform, media_id, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == success_task["task_id"]
        assert result["task_id"] != processing_task["task_id"]

    def test_non_terminal_group_returns_latest(self, cm):
        """多条非终态记录（无 success/failed）时，返回 created_at 最新的一条。"""
        platform, media_id = "youtube", "media-vid4"
        queued_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.QUEUED, "2026-01-01 00:00:00"
        )
        calibrating_task = self._create_task_at_time(
            cm, platform, media_id, TaskStatus.CALIBRATING, "2026-01-01 01:00:00"
        )

        result = cm.get_existing_task_by_media(platform, media_id, use_speaker_recognition=False)
        assert result is not None
        assert result["task_id"] == calibrating_task["task_id"]
        assert result["task_id"] != queued_task["task_id"]


# ---------------------------------------------------------------------------
# task_status.calibration_status / summary_status columns (migration)
# ---------------------------------------------------------------------------

class TestLLMStatusColumnMigration:
    """Tests for the calibration_status/summary_status column migration."""

    def test_columns_exist_after_init(self, cm):
        with cm._get_cursor() as cursor:
            cursor.execute("PRAGMA table_info(task_status)")
            columns = [col[1] for col in cursor.fetchall()]
        assert "calibration_status" in columns
        assert "summary_status" in columns
        assert "progress" in columns

    def test_legacy_rebuild_preserves_rows_and_progress(self, tmp_path):
        db_path = tmp_path / "legacy-progress.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE task_status (
                task_id TEXT PRIMARY KEY,
                view_token TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                platform TEXT,
                media_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                progress TEXT,
                title TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO task_status
                (task_id, view_token, url, platform, media_id, status, progress, title)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-task",
                "legacy-view",
                "https://example.com/legacy",
                "youtube",
                "legacy-media",
                "processing",
                json.dumps({"stage": "notes", "done": 1, "total": 2}),
                "Legacy title",
            ),
        )
        conn.commit()
        conn.close()

        cm = CacheManager(cache_dir=str(tmp_path / "cache"), db_path=str(db_path))
        try:
            task = cm.get_task_by_id("legacy-task")
            assert task["url"] == "https://example.com/legacy"
            assert task["progress"] == {"stage": "notes", "done": 1, "total": 2}
        finally:
            cm.close()

        cm = CacheManager(cache_dir=str(tmp_path / "cache"), db_path=str(db_path))
        try:
            assert cm.get_task_by_id("legacy-task")["title"] == "Legacy title"
            with cm._get_cursor() as cursor:
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [column[1] for column in cursor.fetchall()]
            assert columns.count("progress") == 1
        finally:
            cm.close()

    def test_legacy_alter_table_adds_progress_preserves_rows(self, tmp_path):
        """Upgrade path: pre-progress schema gains the column via ALTER TABLE.

        Uses a table without view_token UNIQUE so migration takes the
        ADD COLUMN branch rather than full table rebuild. Existing rows
        must stay intact with NULL progress.
        """
        db_path = tmp_path / "legacy-no-progress.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE task_status (
                task_id TEXT PRIMARY KEY,
                view_token TEXT NOT NULL,
                url TEXT NOT NULL,
                platform TEXT,
                media_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                title TEXT
            )
            """
        )
        rows = [
            (
                "alter-task-1",
                "alter-view-1",
                "https://example.com/alter-1",
                "youtube",
                "alter-media-1",
                "processing",
                "Alter title 1",
            ),
            (
                "alter-task-2",
                "alter-view-2",
                "https://example.com/alter-2",
                "bilibili",
                "alter-media-2",
                "queued",
                "Alter title 2",
            ),
            (
                "alter-task-3",
                "alter-view-3",
                "https://example.com/alter-3",
                "youtube",
                "alter-media-3",
                "success",
                "Alter title 3",
            ),
        ]
        conn.executemany(
            """
            INSERT INTO task_status
                (task_id, view_token, url, platform, media_id, status, title)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        # Precondition: no progress column before CacheManager init.
        pre_columns = [
            col[1] for col in conn.execute("PRAGMA table_info(task_status)").fetchall()
        ]
        assert "progress" not in pre_columns
        conn.close()

        cm = CacheManager(cache_dir=str(tmp_path / "cache-alter"), db_path=str(db_path))
        try:
            with cm._get_cursor() as cursor:
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [column[1] for column in cursor.fetchall()]
            assert columns.count("progress") == 1

            for task_id, view_token, url, platform, media_id, status, title in rows:
                task = cm.get_task_by_id(task_id)
                assert task is not None
                assert task["view_token"] == view_token
                assert task["url"] == url
                assert task["platform"] == platform
                assert task["media_id"] == media_id
                assert task["status"] == status
                assert task["title"] == title
                assert task["progress"] is None

            with cm._get_cursor() as cursor:
                cursor.execute(
                    "SELECT task_id, progress FROM task_status ORDER BY task_id"
                )
                sql_rows = cursor.fetchall()
            assert len(sql_rows) == 3
            for sql_row in sql_rows:
                # sqlite3.Row or tuple depending on row_factory
                progress_value = sql_row["progress"] if hasattr(sql_row, "keys") else sql_row[1]
                assert progress_value is None
        finally:
            cm.close()

    def test_migration_is_idempotent(self, cache_dir):
        """Re-initializing CacheManager against the same on-disk DB (simulating
        a process restart) must not error and must not duplicate the columns."""
        cm1 = CacheManager(cache_dir=str(cache_dir))
        cm1.close()

        cm2 = CacheManager(cache_dir=str(cache_dir))
        try:
            with cm2._get_cursor() as cursor:
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]
            assert columns.count("calibration_status") == 1
            assert columns.count("summary_status") == 1
        finally:
            cm2.close()


class TestViewTokenIssuedSourceBackfill:
    """Upgrade path for the per-token issuance record.

    A share source is the address recorded when the token was handed out, not
    an inference over surviving task rows. Tokens issued before that record
    existed get one backfill from the oldest surviving row.
    """

    @staticmethod
    def _legacy_db(tmp_path, rows):
        db_path = tmp_path / "legacy-issued-source.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE task_status (
                task_id TEXT PRIMARY KEY,
                view_token TEXT NOT NULL,
                url TEXT NOT NULL,
                platform TEXT,
                media_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                title TEXT
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO task_status
                (task_id, view_token, url, platform, media_id, status, title)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        conn.close()
        return db_path

    @staticmethod
    def _issued_source(cm, view_token):
        with cm._get_cursor() as cursor:
            cursor.execute(
                "SELECT issued_url FROM view_token_issued_source "
                "WHERE view_token = ?",
                (view_token,),
            )
            row = cursor.fetchone()
        return None if row is None else row["issued_url"]

    def test_backfill_uses_oldest_surviving_row_once(self, tmp_path):
        """Legacy tokens are backfilled from their oldest row, and never again."""
        db_path = self._legacy_db(
            tmp_path,
            [
                (
                    "legacy-first",
                    "view-legacy",
                    "https://example.com/first",
                    "youtube",
                    "legacy-media",
                    "success",
                    "First",
                ),
                (
                    "legacy-second",
                    "view-legacy",
                    "https://example.com/second",
                    "youtube",
                    "legacy-media",
                    "success",
                    "Second",
                ),
                (
                    "legacy-blank",
                    "view-blank",
                    "",
                    "generic",
                    "legacy-blank-media",
                    "success",
                    "Blank",
                ),
                (
                    "legacy-blank-sibling",
                    "view-blank",
                    "https://example.com/later",
                    "generic",
                    "legacy-blank-media",
                    "success",
                    "Later",
                ),
            ],
        )

        cm = CacheManager(cache_dir=str(tmp_path / "cache-legacy"), db_path=str(db_path))
        try:
            assert self._issued_source(cm, "view-legacy") == "https://example.com/first"
            # A token whose oldest row carried no address still gets a record,
            # so its share shows nothing instead of borrowing a sibling
            # address and a later migration run has nothing left to guess.
            assert self._issued_source(cm, "view-blank") == ""
            with cm._get_cursor() as cursor:
                cursor.execute(
                    "DELETE FROM task_status "
                    "WHERE task_id IN ('legacy-first', 'legacy-blank')"
                )
        finally:
            cm.close()

        # Restart: the surviving oldest rows are now the later siblings, but
        # the backfill already ran and must not rewrite either source.
        cm = CacheManager(cache_dir=str(tmp_path / "cache-legacy"), db_path=str(db_path))
        try:
            assert self._issued_source(cm, "view-legacy") == "https://example.com/first"
            assert self._issued_source(cm, "view-blank") == ""
        finally:
            cm.close()

    def test_first_issuance_wins_over_later_reuse(self, cm):
        """A new token records its own address; reuse never overwrites it."""
        owner = cm.create_task(
            url="https://example.com/owner",
            platform="youtube",
            media_id="issued-source-media",
        )
        assert self._issued_source(cm, owner["view_token"]) == "https://example.com/owner"

        reuse = cm.create_task(
            url="https://example.com/sibling",
            platform="youtube",
            media_id="issued-source-media",
        )
        assert reuse["view_token"] == owner["view_token"]
        assert self._issued_source(cm, owner["view_token"]) == "https://example.com/owner"


class TestUpdateTaskStatusLLMStatusColumns:
    """Tests for update_task_status writing the new calibration_status/summary_status columns."""

    def test_sets_calibration_and_summary_status_columns(self, cm):
        task = cm.create_task(url="https://example.com/colvid", platform="youtube", media_id="colvid")
        cm.update_task_status(
            task["task_id"], "success", platform="youtube", media_id="colvid",
            calibration_status="full", summary_status="generated",
        )
        row = cm.get_task_by_id(task["task_id"])
        assert row["calibration_status"] == "full"
        assert row["summary_status"] == "generated"

    def test_omitted_status_columns_stay_null(self, cm):
        task = cm.create_task(url="https://example.com/colvid2", platform="youtube", media_id="colvid2")
        cm.update_task_status(task["task_id"], "queued")
        row = cm.get_task_by_id(task["task_id"])
        assert row["calibration_status"] is None
        assert row["summary_status"] is None

    def test_progress_roundtrip_serializes_json_object(self, cm):
        task = cm.create_task(url="https://example.com/progress")
        progress = {"stage": "notes", "done": 2, "total": 5}

        assert cm.update_task_status(
            task["task_id"], TaskStatus.PROCESSING, progress=progress
        ) is True

        assert cm.get_task_by_id(task["task_id"])["progress"] == progress


class TestUpdateTaskProgress:
    """Tests for the progress-only task metadata update."""

    def test_roundtrip_serializes_progress_json(self, cm):
        task = cm.create_task(url="https://example.com/progress-only")
        progress = {"z": "最后", "stage": "notes", "a": 2}

        assert cm.update_task_progress(task["task_id"], progress) is True

        assert cm.get_task_by_id(task["task_id"])["progress"] == progress
        with cm._get_cursor() as cursor:
            cursor.execute(
                "SELECT progress FROM task_status WHERE task_id = ?",
                (task["task_id"],),
            )
            assert cursor.fetchone()["progress"] == json.dumps(
                progress, ensure_ascii=False, sort_keys=True
            )

    def test_returns_false_for_missing_task_id(self, cm):
        assert cm.update_task_progress(
            "missing-progress-task", {"stage": "notes", "done": 1, "total": 1}
        ) is False

    def test_terminal_row_rejects_progress_overwrite(self, cm):
        task = cm.create_task(url="https://example.com/progress-terminal")
        assert cm.update_task_status(
            task["task_id"], TaskStatus.SUCCESS, skip_archive=True
        ) is True
        before = cm.get_task_by_id(task["task_id"])

        assert cm.update_task_progress(
            task["task_id"], {"stage": "notes", "done": 1, "total": 1}
        ) is False

        after = cm.get_task_by_id(task["task_id"])
        assert after["progress"] == before["progress"]
        assert after["terminal_snapshot"] == before["terminal_snapshot"]


# ---------------------------------------------------------------------------
# save_llm_status: llm_status.json read-modify-write (honest status model)
# ---------------------------------------------------------------------------

class TestSaveLLMStatus:
    """Tests for CacheManager.save_llm_status / llm_status.json persistence."""

    def test_writes_new_status_file(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        ok = cm.save_llm_status(
            platform="youtube",
            media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            calibration_status="full",
            calibration_stats={
                "total_segments": 2, "calibrated_segments": 2,
                "fallback_segments": 0, "low_quality_segments": 0,
            },
            summary_status="generated",
        )
        assert ok["calibration_status"] == "full"
        assert ok["summary_status"] == "generated"
        files = list(cache_dir.rglob("llm_status.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["calibration_status"] == "full"
        assert data["summary_status"] == "generated"
        assert data["calibration_stats"]["total_segments"] == 2
        assert "updated_at" in data

    def test_merge_preserves_untouched_fields(self, cm, cache_dir):
        """A later call that only updates calibration_status must not clobber
        the summary_status written by a previous call. This is what makes the
        calibrate_only recalibrate path (no summary re-run) safe: it can update
        calibration_status without accidentally erasing a prior GENERATED summary_status."""
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", summary_status="generated", expected_files_loc=published["files_loc"],
        )
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="partial", expected_files_loc=published["files_loc"],
            # summary_status intentionally omitted (None) -> must be preserved
        )
        files = list(cache_dir.rglob("llm_status.json"))
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["calibration_status"] == "partial"
        assert data["summary_status"] == "generated"

    def test_base_status_restores_unknown_fields_and_clears_explicit_fields(
        self, cm, cache_dir
    ):
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", notes_status="generated", expected_files_loc=published["files_loc"],
        )
        status_file = list(cache_dir.rglob("llm_status.json"))[0]
        persisted = json.loads(status_file.read_text(encoding="utf-8"))
        persisted["future_layer_status"] = "generated"
        status_file.write_text(json.dumps(persisted), encoding="utf-8")

        base_status = cm.invalidate_llm_status(
            "youtube", "vid1", use_speaker_recognition=False, expected_files_loc=published["files_loc"],
        )
        result = cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            summary_status="generated", base_status=base_status, expected_files_loc=published["files_loc"],
            clear_fields=("notes_status",),
        )

        assert result["calibration_status"] == "full"
        assert result["summary_status"] == "generated"
        assert result["future_layer_status"] == "generated"
        assert "notes_status" not in result

    def test_raises_when_cache_missing(self, cm):
        with pytest.raises(FileNotFoundError):
            cm.save_llm_status(
                platform="youtube", media_id="does-not-exist",
                use_speaker_recognition=False, calibration_status="full", expected_files_loc="missing-generation",
            )

    def test_concurrent_updates_to_different_fields_do_not_lose_either(
        self, cm, cache_dir, monkeypatch
    ):
        """Regression for the cross-task read-modify-write race (codex-review R2):
        two threads concurrently call save_llm_status for the SAME media, one
        updating only calibration_status (e.g. a recalibrate task) and the
        other updating only summary_status (e.g. a summary-backfill task).

        Without a per-media lock, the read-merge-write is not atomic across
        threads: both can read the same pre-update snapshot, then each writes
        its own merge back, and whichever writes last silently reverts the
        other's field to its pre-update value (a classic lost update).

        To make the race deterministic instead of relying on timing luck, the
        read step (json.load, used by both save_llm_status's own read and its
        internal get_cache() call) is slowed down so both threads are
        guaranteed to have read their snapshot before either writes back --
        this is the worst-case interleaving the per-media lock must prevent.
        With the lock, the second thread's critical section cannot start
        until the first's read-modify-write has fully completed, so its read
        always observes the first thread's write and neither field is lost.
        """
        published = _save_sample_capswriter(cm)
        # Seed a baseline file so both threads' reads hit an *existing*
        # llm_status.json (the slow-read hook only fires on json.load, which
        # is only invoked when there is a file to parse).
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="none", expected_files_loc=published["files_loc"],
        )

        original_load = json.load

        def slow_load(*args, **kwargs):
            result = original_load(*args, **kwargs)
            time.sleep(0.05)
            return result

        monkeypatch.setattr(cache_manager_module.json, "load", slow_load)

        barrier = threading.Barrier(2)
        errors = []

        def update_calibration():
            try:
                barrier.wait()
                cm.save_llm_status(
                    platform="youtube", media_id="vid1",
                    use_speaker_recognition=False, expected_files_loc=published["files_loc"],
                    calibration_status="full",
                )
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        def update_summary():
            try:
                barrier.wait()
                cm.save_llm_status(
                    platform="youtube", media_id="vid1",
                    use_speaker_recognition=False, expected_files_loc=published["files_loc"],
                    summary_status="generated",
                )
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [
            threading.Thread(target=update_calibration),
            threading.Thread(target=update_summary),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"
        files = list(cache_dir.rglob("llm_status.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["calibration_status"] == "full", (
            "calibration_status lost to a concurrent write -- read-modify-write "
            "was not serialized per (platform, media_id)"
        )
        assert data["summary_status"] == "generated", (
            "summary_status lost to a concurrent write -- read-modify-write "
            "was not serialized per (platform, media_id)"
        )

    def test_write_is_atomic_concurrent_readers_never_see_partial_json(
        self, cm, cache_dir, monkeypatch
    ):
        """The write path must go through a temp-file-then-os.replace swap so
        a concurrent reader polling llm_status.json during a write always sees
        either the fully-old or fully-new content, never a truncated/empty
        file. A direct `open(path, 'w')` truncates the file immediately (at
        open time), so a slow writer leaves a 0-byte file on disk for the
        entire write duration -- exactly the window this test probes by
        slowing down json.dump and busy-polling the file from another thread.
        """
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="none", expected_files_loc=published["files_loc"],
        )
        status_file = list(cache_dir.rglob("llm_status.json"))[0]

        original_dump = json.dump

        def slow_dump(*args, **kwargs):
            result = original_dump(*args, **kwargs)
            time.sleep(0.05)
            return result

        monkeypatch.setattr(cache_manager_module.json, "dump", slow_dump)

        read_errors = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    text = status_file.read_text(encoding="utf-8")
                    json.loads(text)
                except json.JSONDecodeError as exc:
                    read_errors.append(str(exc) or "empty/partial content")
                except FileNotFoundError:
                    pass

        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        try:
            cm.save_llm_status(
                platform="youtube", media_id="vid1", use_speaker_recognition=False,
                calibration_status="full", expected_files_loc=published["files_loc"],
            )
        finally:
            stop.set()
            reader_thread.join()

        assert read_errors == [], (
            f"Concurrent reader observed truncated/partial JSON: {read_errors}"
        )

        # No leftover .tmp artifact after a successful atomic swap.
        tmp_files = [
            f for f in status_file.parent.iterdir()
            if f.name.startswith("llm_status.json.tmp")
        ]
        assert tmp_files == []

    def test_corrupted_status_file_does_not_crash_save(self, cm, cache_dir):
        """save_llm_status's own read-merge-write must tolerate a corrupted
        (e.g. truncated by a crash mid-write) existing llm_status.json by
        treating it as empty and rewriting cleanly, rather than raising."""
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", expected_files_loc=published["files_loc"],
        )
        status_files = list(cache_dir.rglob("llm_status.json"))
        status_files[0].write_text("{not valid json!!", encoding="utf-8")

        ok = cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            summary_status="generated", expected_files_loc=published["files_loc"],
        )
        assert ok["summary_status"] == "generated"
        data = json.loads(status_files[0].read_text(encoding="utf-8"))
        assert data["summary_status"] == "generated"

    @pytest.mark.parametrize("strict", [False, True])
    def test_corrupted_status_file_does_not_crash_get_cache(self, cm, cache_dir, strict):
        """A hand-corrupted llm_status.json must not raise from get_cache;
        downstream readers see no llm_status key and fall back to their
        legacy-compat inference instead of crashing."""
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", summary_status="generated", expected_files_loc=published["files_loc"],
        )
        status_files = list(cache_dir.rglob("llm_status.json"))
        status_files[0].write_text("{not valid json!!", encoding="utf-8")

        result = cm.get_cache(platform="youtube", media_id="vid1", strict=strict)
        assert result is not None
        assert "llm_status" not in result


class TestSaveLLMStatusChaptersError:
    """chapters_error persistence contract (production incident
    task_1f8a978a541f40ba8ffe47b0d01e15cf): the chapters failure reason used
    to live only in app.log, invisible in llm_status.json. It must now be
    persisted on FAILED, and explicitly cleared when a later re-run reaches
    GENERATED (a stale error next to a generated status would be a new silent
    contradiction)."""

    def _write(self, cm, published, **kwargs):
        return cm.save_llm_status(
            platform="youtube", media_id="vid1",
            use_speaker_recognition=False, expected_files_loc=published["files_loc"], **kwargs,
        )

    def _status_data(self, cache_dir):
        files = list(cache_dir.rglob("llm_status.json"))
        assert len(files) == 1
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_failed_status_persists_chapters_error(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        self._write(
            cm, published,
            chapters_status="failed",
            chapters_error="Semantic validation failed after retry: ...",
        )
        data = self._status_data(cache_dir)
        assert data["chapters_status"] == "failed"
        assert data["chapters_error"] == (
            "Semantic validation failed after retry: ..."
        )

    def test_generated_after_failed_clears_stale_error(self, cm, cache_dir):
        """Re-run reaching GENERATED must not leave the old failure reason in
        llm_status.json (jq must read null / key absent)."""
        published = _save_sample_capswriter(cm)
        self._write(
            cm, published,
            chapters_status="failed",
            chapters_error="Semantic validation failed after retry: ...",
        )
        self._write(cm, published, chapters_status="generated")  # re-run, no error passed
        data = self._status_data(cache_dir)
        assert data["chapters_status"] == "generated"
        assert "chapters_error" not in data

    def test_generated_forces_clear_even_if_error_passed(self, cm, cache_dir):
        """The invariant lives in save_llm_status: a caller mistakenly passing
        an error alongside generated status cannot produce the contradiction."""
        published = _save_sample_capswriter(cm)
        self._write(
            cm, published,
            chapters_status="failed",
            chapters_error="Semantic validation failed after retry: ...",
        )
        self._write(
            cm, published,
            chapters_status="generated",
            chapters_error="stale mistake",
        )
        data = self._status_data(cache_dir)
        assert data["chapters_status"] == "generated"
        assert "chapters_error" not in data

    def test_untouched_layers_preserve_status_and_error(self, cm, cache_dir):
        """A call that touches neither chapters field (e.g. recalibrate-only)
        must preserve both the old status and the old error unchanged."""
        published = _save_sample_capswriter(cm)
        self._write(
            cm, published,
            chapters_status="failed",
            chapters_error="Semantic validation failed after retry: ...",
        )
        self._write(cm, published, summary_status="generated")
        data = self._status_data(cache_dir)
        assert data["chapters_status"] == "failed"
        assert data["chapters_error"] == (
            "Semantic validation failed after retry: ..."
        )


class TestInvalidateLLMStatus:
    """Tests for invalidate_llm_status: the write-ahead revocation primitive
    _save_llm_results (llm_ops.py, S1 PR3 review hardening) calls before
    rewriting any product file, so a mid-rewrite failure can never leave a
    stale llm_status.json vouching for a torn combination of old/new
    products."""

    def test_returns_old_content_and_deletes_file(self, cm, cache_dir):
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", expected_files_loc=published["files_loc"],
            calibration_stats={"total_segments": 2},
            summary_status="generated",
        )
        status_files = list(cache_dir.rglob("llm_status.json"))
        assert len(status_files) == 1

        old = cm.invalidate_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False, expected_files_loc=published["files_loc"],
        )

        assert old["calibration_status"] == "full"
        assert old["summary_status"] == "generated"
        assert old["calibration_stats"]["total_segments"] == 2
        assert not status_files[0].exists()

    def test_no_existing_status_file_returns_empty_dict(self, cm, cache_dir):
        """Cache exists but no llm_status.json has ever been written (first
        LLM pass for this media) -- nothing to revoke, no error."""
        published = _save_sample_capswriter(cm)
        old = cm.invalidate_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False, expected_files_loc=published["files_loc"],
        )
        assert old == {}

    def test_no_cache_record_returns_empty_dict(self, cm):
        """No video_cache row at all for this platform/media_id -- treated as
        "nothing to invalidate", not an error (mirrors invalidate_speaker_mapping's
        precedent for the same situation)."""
        old = cm.invalidate_llm_status(
            platform="youtube", media_id="does-not-exist", use_speaker_recognition=False, expected_files_loc="missing-generation",
        )
        assert old == {}

    def test_deletion_failure_raises_and_leaves_file_untouched(
        self, cm, cache_dir, monkeypatch
    ):
        """A real deletion failure (e.g. permission error) must propagate so
        the caller aborts the rewrite instead of proceeding with a status
        file that could not actually be revoked."""
        published = _save_sample_capswriter(cm)
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", summary_status="generated", expected_files_loc=published["files_loc"],
        )
        status_files = list(cache_dir.rglob("llm_status.json"))
        assert len(status_files) == 1

        def _raising_unlink(self, *args, **kwargs):
            raise OSError("permission denied (simulated)")

        monkeypatch.setattr(cache_manager_module.Path, "unlink", _raising_unlink)

        with pytest.raises(OSError):
            cm.invalidate_llm_status(
                platform="youtube", media_id="vid1", use_speaker_recognition=False, expected_files_loc=published["files_loc"],
            )

        # The mocked unlink never actually removed the file.
        assert status_files[0].exists()


class TestInvalidateLLMStatusVariantTargeting:
    """V1 (PR3 review hardening): invalidate_llm_status must target the
    variant directory using the SAME filter formula as
    get_cache()/save_llm_result()/save_llm_status() (which all resolve via
    get_cache(platform, media_id, use_speaker_recognition=...)):
    use_speaker_recognition=True strictly requires a matching
    use_speaker_recognition=1 row; False has no extra filter (by design --
    see get_cache's own "不要求说话人识别时，可以使用任何缓存" precedent,
    a plain request may reuse a richer speaker-recognition cache row when
    one exists for the same platform/media_id).

    Root cause / where the divergence is actually observable: the old
    _speaker_artifact_dir() had no use_speaker_recognition parameter at
    all, so its query was unconditionally "ORDER BY use_speaker_recognition
    DESC LIMIT 1" -- identical to get_cache()'s own False-branch query, but
    critically NOT identical to its True-branch query (which adds `AND
    use_speaker_recognition = 1`). When only a plain-variant row exists
    (no speaker-recognition row has ever been created for this
    platform/media_id) and the caller asks to invalidate the
    speaker-recognition variant specifically, get_cache(True) correctly
    reports "no such cache" (None) while the old _speaker_artifact_dir
    silently fell back to the only row that existed -- the UNRELATED plain
    variant -- and both read its old status (misreporting it as the
    speaker variant's) and deleted its file, corrupting a variant that was
    never meant to be touched this round.
    """

    def test_true_intent_does_not_fall_back_to_unrelated_plain_variant(
        self, cm, cache_dir
    ):
        """RED on the unfixed code: only a plain-variant row/status file
        exists; invalidating the speaker-recognition variant (which does
        not exist yet) must report "nothing to invalidate" and leave the
        unrelated plain variant's status file untouched. The old
        _speaker_artifact_dir(), lacking any use_speaker_recognition
        filter, would instead resolve to the plain variant's directory
        (the only row that exists) and both return its content as if it
        belonged to the speaker variant AND delete it -- collateral damage
        to a variant this round never touches."""
        published = _save_sample_capswriter(cm, media_id="vid1", platform="youtube")
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", expected_files_loc=published["files_loc"],
            calibration_stats={"total_segments": 1, "variant": "plain"},
            summary_status="generated",
        )
        status_files = list(cache_dir.rglob("llm_status.json"))
        assert len(status_files) == 1

        old = cm.invalidate_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=True, expected_files_loc="missing-speaker-generation",
        )

        assert old == {}, (
            "no speaker-recognition variant exists yet -- nothing to invalidate, "
            "must not silently borrow the unrelated plain variant's status"
        )
        assert status_files[0].exists(), (
            "the unrelated plain variant's status file must survive untouched"
        )
        plain_cache = cm.get_cache("youtube", "vid1", use_speaker_recognition=False)
        assert plain_cache["llm_status"]["calibration_stats"]["variant"] == "plain"

    def test_speaker_variant_invalidated_correctly_when_it_is_the_only_row(
        self, cm, cache_dir
    ):
        """Sanity/regression lock (mirrors the plain-variant case below):
        when the speaker-recognition variant is the only row for this
        platform/media_id, asking to invalidate it must hit its own status
        file -- both before and after the V1 fix, since DESC-first already
        agreed with the strict filter whenever only one row exists."""
        published = _save_sample_funasr(cm, media_id="vid1", platform="youtube")
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=True,
            calibration_status="full", expected_files_loc=published["files_loc"],
            calibration_stats={"total_segments": 1, "variant": "speaker"},
            summary_status="generated",
        )

        old = cm.invalidate_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=True, expected_files_loc=published["files_loc"],
        )

        assert old["calibration_stats"]["variant"] == "speaker"
        assert not list(cache_dir.rglob("llm_status.json"))

    def test_plain_variant_invalidated_correctly_when_it_is_the_only_row(
        self, cm, cache_dir
    ):
        """Same sanity check for the plain variant: False's lenient (no
        extra filter) resolution must still correctly find and revoke its
        own status file when it is the only row present."""
        published = _save_sample_capswriter(cm, media_id="vid1", platform="youtube")
        cm.save_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False,
            calibration_status="full", expected_files_loc=published["files_loc"],
            calibration_stats={"total_segments": 1, "variant": "plain"},
            summary_status="generated",
        )

        old = cm.invalidate_llm_status(
            platform="youtube", media_id="vid1", use_speaker_recognition=False, expected_files_loc=published["files_loc"],
        )

        assert old["calibration_stats"]["variant"] == "plain"
        assert not list(cache_dir.rglob("llm_status.json"))


# ---------------------------------------------------------------------------
# get_view_data_by_token: summary_state (honest status model, fixes the
# "总结处理中..." permanent placeholder bug)
# ---------------------------------------------------------------------------

class TestGetViewDataSummaryState:
    """Tests for the summary_state field on get_view_data_by_token, covering
    the four honest states plus the legacy (no llm_status.json) fallback."""

    def _make_success_task(self, cm, media_id="vidX"):
        published = _save_sample_capswriter(cm, media_id=media_id)
        task = cm.create_task(
            url=f"https://example.com/{media_id}",
            platform="youtube", media_id=media_id,
        )
        cm.update_task_status(
            task["task_id"], "success", platform="youtube", media_id=media_id,
        )
        return {**task, "files_loc": published["files_loc"]}

    def test_generated_state_returns_real_summary(self, cm):
        task = self._make_success_task(cm, "vidgen")
        cm.save_llm_result(
            platform="youtube", media_id="vidgen", use_speaker_recognition=False,
            llm_type="summary", content="A real generated summary.", expected_files_loc=task["files_loc"],
        )
        cm.save_llm_status(
            platform="youtube", media_id="vidgen", use_speaker_recognition=False,
            summary_status="generated", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "generated"
        assert view_data["summary"] == "A real generated summary."

    def test_skipped_short_state_has_no_placeholder_summary(self, cm):
        task = self._make_success_task(cm, "vidskip")
        cm.save_llm_status(
            platform="youtube", media_id="vidskip", use_speaker_recognition=False,
            summary_status="skipped_short", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "skipped_short"
        assert view_data["summary"] is None

    def test_failed_state_has_no_placeholder_summary(self, cm):
        task = self._make_success_task(cm, "vidfail")
        cm.save_llm_status(
            platform="youtube", media_id="vidfail", use_speaker_recognition=False,
            summary_status="failed", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "failed"
        assert view_data["summary"] is None

    def test_pending_state_when_summary_status_pending(self, cm):
        task = self._make_success_task(cm, "vidpending")
        cm.save_llm_status(
            platform="youtube", media_id="vidpending", use_speaker_recognition=False,
            summary_status="pending", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "pending"
        assert view_data["summary"] is None

    def test_disabled_state_has_no_placeholder_summary(self, cm):
        """summary_status=disabled (user turned off processing_options.summarize)
        must surface as its own state, with no fabricated summary text -- same
        shape as failed/skipped_short, distinct value."""
        task = self._make_success_task(cm, "viddisabled")
        cm.save_llm_status(
            platform="youtube", media_id="viddisabled", use_speaker_recognition=False,
            summary_status="disabled", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "disabled"
        assert view_data["summary"] is None

    def test_legacy_no_status_file_with_summary_file_is_generated(self, cm):
        """Old cache predating llm_status.json but with a real llm_summary.txt
        must still show the summary."""
        task = self._make_success_task(cm, "vidlegacy1")
        cm.save_llm_result(
            platform="youtube", media_id="vidlegacy1", use_speaker_recognition=False,
            llm_type="summary", content="Legacy summary text.", expected_files_loc=task["files_loc"],
        )

        view_data = cm.get_view_data_by_token(task["view_token"])
        assert view_data["summary_state"] == "generated"
        assert view_data["summary"] == "Legacy summary text."

    def test_legacy_no_status_file_no_summary_file_is_not_placeholder(self, cm):
        """THE BUG THIS FIXES: an old task with no llm_status.json and no
        llm_summary.txt must NOT show the "processing..." placeholder forever.
        It must be reported as a definite non-pending state (no summary was
        ever generated), not as still-processing."""
        task = self._make_success_task(cm, "vidlegacy2")

        view_data = cm.get_view_data_by_token(task["view_token"])
        # Legacy tasks (predating this feature) can't be told apart from
        # "text was too short to summarize" vs "summary generation failed",
        # so they're conservatively bucketed as skipped_short (non-error UI).
        assert view_data["summary_state"] == "skipped_short"
        assert view_data["summary"] is None
        assert "处理中" not in (view_data.get("summary") or "")


class TestDownloadSourceCacheNamespace:
    """Cache read/write isolation and non-plaintext paths for download_url sources."""

    def test_save_and_get_cache_isolate_download_source_and_native_namespaces(self, cm):
        url = "https://www.youtube.com/watch?v=vid_cache_ns"
        marker_a = "cache_query_marker_alpha"
        marker_b = "cache_query_marker_beta"
        dl_a = f"https://cdn.example.com/stream/a.mp4?sig={marker_a}"
        dl_b = f"https://cdn.example.com/stream/b.mp4?sig={marker_b}"

        dl_a_saved = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            transcript_data="transcript from dl A",
            transcript_type="capswriter",
            title="Title A",
            download_url=dl_a,
        )
        native_saved = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            transcript_data="transcript from native",
            transcript_type="capswriter",
            title="Native Title",
        )
        dl_b_saved = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            transcript_data="transcript from dl B",
            transcript_type="capswriter",
            title="Title B",
            download_url=dl_b,
        )
        dl_a_speaker_saved = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_cache_ns",
            use_speaker_recognition=True,
            transcript_data={"segments": [{"speaker": "spk0", "text": "dl A speaker"}]},
            transcript_type="funasr",
            title="Title A Speaker",
            download_url=dl_a,
        )

        assert dl_a_saved["platform"] == "download_source"
        assert dl_b_saved["platform"] == "download_source"
        assert native_saved["platform"] == "youtube"
        assert dl_a_saved["media_id"] != dl_b_saved["media_id"]
        assert dl_a_saved["media_id"] == dl_a_speaker_saved["media_id"]
        assert marker_a not in dl_a_saved["files_loc"]
        assert "cdn.example.com" not in dl_a_saved["files_loc"]
        assert marker_b not in dl_b_saved["files_loc"]

        native_hit = cm.get_cache(
            platform="youtube",
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            exact_variant=True,
        )
        native_url_hit = cm.get_cache(url=url, use_speaker_recognition=False, exact_variant=True)
        dl_a_hit = cm.get_cache(
            platform="youtube",
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            exact_variant=True,
            download_url=dl_a,
        )
        dl_a_url_hit = cm.get_cache(
            url=url,
            use_speaker_recognition=False,
            exact_variant=True,
            download_url=dl_a,
        )
        dl_b_hit = cm.get_cache(
            platform="youtube",
            media_id="vid_cache_ns",
            use_speaker_recognition=False,
            exact_variant=True,
            download_url=dl_b,
        )
        dl_a_speaker_hit = cm.get_cache(
            platform="youtube",
            media_id="vid_cache_ns",
            use_speaker_recognition=True,
            exact_variant=True,
            download_url=dl_a,
        )

        assert native_hit["transcript_data"] == "transcript from native"
        assert native_url_hit["transcript_data"] == "transcript from native"
        assert dl_a_hit["transcript_data"] == "transcript from dl A"
        assert dl_a_url_hit["transcript_data"] == "transcript from dl A"
        assert dl_b_hit["transcript_data"] == "transcript from dl B"
        assert dl_a_speaker_hit["transcript_data"]["segments"][0]["text"] == "dl A speaker"

    def test_get_cache_by_url_does_not_hit_download_source_when_native_missing(self, cm):
        url = "https://www.youtube.com/watch?v=vid_only_dl"
        marker = "only_dl_query_marker"
        dl_url = f"https://cdn.example.com/only.mp4?sig={marker}"

        saved = cm.save_cache(
            platform="youtube",
            url=url,
            media_id="vid_only_dl",
            use_speaker_recognition=False,
            transcript_data="only download source",
            transcript_type="capswriter",
            download_url=dl_url,
        )

        assert saved["platform"] == "download_source"
        assert marker not in saved["files_loc"]
        assert cm.get_cache(url=url) is None
        assert cm.get_cache(platform="youtube", media_id="vid_only_dl") is None
        assert cm.get_cache(url=url, download_url=dl_url)["transcript_data"] == "only download source"
