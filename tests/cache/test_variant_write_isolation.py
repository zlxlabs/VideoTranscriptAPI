"""Byte-level regressions for cache-variant and generation write isolation."""
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.video_transcript_api.api.services import llm_ops
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.cache.variant_isolation import CacheGenerationMismatch
from src.video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
from src.video_transcript_api.utils.llm_status import NotesStatus


@pytest.fixture
def cm(tmp_path, monkeypatch):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    monkeypatch.setattr(llm_ops, "cache_manager", manager)
    yield manager
    manager.close()


def _save_variant(cm, speaker, transcript):
    return cm.save_cache(
        platform="generic",
        url="https://example.com/same-generic-media",
        media_id="same-generic-media",
        use_speaker_recognition=speaker,
        transcript_data=transcript,
        transcript_type="capswriter",
    )


def test_lineage_migration_is_idempotent_across_publication_and_restart(cm):
    source = _save_variant(cm, False, "legacy original")["files_loc"]
    with cm._get_cursor() as cursor:
        cursor.execute("ALTER TABLE video_cache DROP COLUMN lineage")
        assert "lineage" not in {row[1] for row in cursor.execute("PRAGMA table_info(video_cache)")}
    variant = dict(platform="generic", media_id="same-generic-media", use_speaker_recognition=False)
    restarted = CacheManager(str(cm.cache_dir))
    try:
        snapshot = restarted.get_cache(**variant, exact_variant=True)
        assert snapshot["lineage"] == snapshot["files_loc"] == source
        restarted.save_llm_status(**variant, expected_files_loc=source, summary_status="generated")
        latest = restarted.get_cache(**variant, exact_variant=True)
        assert latest["files_loc"] != source
    finally:
        restarted.close()
    restarted = CacheManager(str(cm.cache_dir))
    try:
        current = restarted.get_cache(**variant, exact_variant=True)
        assert current["lineage"] == source
        assert current["files_loc"] == latest["files_loc"]
        assert current["llm_status"]["summary_status"] == "generated"
    finally:
        restarted.close()


def _save_llm_round(cm, *, speaker, files_loc, suffix):
    return llm_ops._save_llm_results(
        task_id=f"task-{suffix}",
        platform="generic",
        media_id="same-generic-media",
        use_speaker_recognition=speaker,
        result_dict={
            "校对文本": f"calibrated-{suffix}",
            "内容总结": f"summary-{suffix}",
            "stats": {
                "calibration_status": "full",
                "calibration_stats": {"round": suffix},
                "summary_status": "generated",
            },
            "models_used": {},
            "share_card": {"title": f"card-{suffix}"},
            "artifact_sources": {
                "calibration": {
                    "source_fingerprint": "a" * 64,
                    "recipe_version": "calibration-v1",
                    "generation_kind": "test",
                },
                "summary": {
                    "source_fingerprint": "b" * 64,
                    "recipe_version": "summary-v1",
                    "generation_kind": "test",
                },
            },
            "expected_files_loc": files_loc,
        },
        calibrate_only=False,
        processing_options={"calibrate": True, "summarize": True},
    )


def _rows(cm):
    with cm._get_cursor() as cursor:
        cursor.execute(
            "SELECT use_speaker_recognition, files_loc FROM video_cache "
            "WHERE platform = ? AND media_id = ? ORDER BY use_speaker_recognition",
            ("generic", "same-generic-media"),
        )
        return {bool(row["use_speaker_recognition"]): row["files_loc"] for row in cursor.fetchall()}


def test_true_then_false_generic_runs_keep_independent_artifact_bytes(cm):
    """Assert actual SQLite publication and independent raw directory bytes."""
    true_cache = _save_variant(cm, True, "speaker transcript")
    assert true_cache is not None
    _save_llm_round(cm, speaker=True, files_loc=true_cache["files_loc"], suffix="true")
    true_published = _rows(cm)[True]
    assert true_published != true_cache["files_loc"]
    true_dir = cm.cache_dir / true_published
    protected_names = (
        "llm_calibrated.txt",
        "llm_summary.txt",
        "llm_status.json",
        "llm_share_card.json",
    )
    true_bytes_before = {name: (true_dir / name).read_bytes() for name in protected_names}

    false_cache = _save_variant(cm, False, "plain transcript")
    assert false_cache is not None
    false_dir = cm.cache_dir / false_cache["files_loc"]
    assert false_cache["files_loc"] != true_cache["files_loc"]
    assert not any((false_dir / name).exists() for name in protected_names), (
        "the first save of a sibling variant must start without copied LLM products"
    )
    _save_llm_round(cm, speaker=False, files_loc=false_cache["files_loc"], suffix="false")

    rows = _rows(cm)
    assert set(rows) == {False, True}
    assert rows[True] == true_published
    assert rows[False] != false_cache["files_loc"]
    false_dir = cm.cache_dir / rows[False]
    assert rows[False] != rows[True]
    assert {name: (true_dir / name).read_bytes() for name in protected_names} == true_bytes_before

    false_bytes = {name: (false_dir / name).read_bytes() for name in protected_names}
    assert false_bytes["llm_calibrated.txt"] == b"calibrated-false"
    assert false_bytes["llm_summary.txt"] == b"summary-false"
    assert json.loads(false_bytes["llm_status.json"])["summary_status"] == "generated"
    assert json.loads(false_bytes["llm_share_card.json"]) == {"title": "card-false"}
    status = json.loads(false_bytes["llm_status.json"])
    provenance = status["artifact_provenance"]["layers"]
    expected_hash = hashlib.sha256(false_bytes["llm_summary.txt"]).hexdigest()
    assert provenance["summary"]["output_sha256"] == expected_hash


def test_false_read_fallback_and_exact_integer_variant_writes(cm):
    saved = _save_variant(cm, True, "speaker transcript")
    assert saved is not None

    # Read-side False->True reuse remains a deliberate business behavior.
    assert cm.get_cache(
        "generic", "same-generic-media", use_speaker_recognition=False
    )["use_speaker_recognition"] == 1
    assert cm.get_cache(
        "generic", "same-generic-media", use_speaker_recognition=1
    )["use_speaker_recognition"] == 1

    assert cm.save_llm_result(
        "generic", "same-generic-media", 1, "summary", "integer true",
        expected_files_loc=saved["files_loc"],
    )
    status = cm.save_llm_status(
        "generic", "same-generic-media", 1, summary_status="generated",
        expected_files_loc=saved["files_loc"],
    )
    exact = cm.get_cache(
        "generic", "same-generic-media", use_speaker_recognition=1,
        exact_variant=True,
    )
    assert exact["files_loc"] != saved["files_loc"]
    assert exact["lineage"] == saved["files_loc"]
    assert exact["llm_summary"] == "integer true"
    assert status["summary_status"] == "generated"


def test_integer_one_does_not_fall_back_to_false_variant_write(cm):
    false_cache = cm.save_cache(
        platform="generic",
        url="https://example.com/false-only",
        media_id="false-only",
        use_speaker_recognition=False,
        transcript_data="plain transcript",
        transcript_type="capswriter",
    )
    assert false_cache is not None
    assert cm.get_cache(
        "generic", "false-only", use_speaker_recognition=1
    ) is None
    assert cm._resolve_variant_artifact_dir(
        "generic", "false-only", use_speaker_recognition=1, expected_files_loc=false_cache["files_loc"],
    ) is None
    assert not cm.save_llm_result(
        "generic", "false-only", 1, "summary", "must not land in false variant",
        expected_files_loc=false_cache["files_loc"],
    )
    assert not (
        cm.cache_dir / false_cache["files_loc"] / "llm_summary.txt"
    ).exists()


def test_old_generation_handoff_is_rejected_after_same_variant_republish(cm):
    old = _save_variant(cm, False, "old transcript")
    assert old is not None
    new = _save_variant(cm, False, "new transcript")
    assert new is not None and new["files_loc"] != old["files_loc"]
    new_dir = cm.cache_dir / new["files_loc"]

    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH"):
        cm.save_llm_result(
            "generic", "same-generic-media", False, "summary", "stale summary",
            expected_files_loc=old["files_loc"],
        )
    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH"):
        cm.save_llm_status(
            "generic", "same-generic-media", False, summary_status="generated",
            expected_files_loc=old["files_loc"],
        )
    assert not (new_dir / "llm_summary.txt").exists()
    assert (new_dir / "transcript_capswriter.txt").read_text(encoding="utf-8") == "new transcript"


def test_notes_handoff_pins_cache_generation_before_concurrent_republish(
    cm, monkeypatch
):
    old = _save_variant(cm, False, "old transcript")
    assert old is not None
    result = SimpleNamespace(
        status=NotesStatus.GENERATED,
        text="notes generated from the old cache generation",
        error=None,
        fingerprint="old-generation-anchor",
        chapter_count=0,
    )

    def republish_before_notes_write(**_kwargs):
        new = _save_variant(cm, False, "new transcript")
        assert new is not None and new["files_loc"] != old["files_loc"]
        return result

    processor = SimpleNamespace(process=republish_before_notes_write)
    monkeypatch.setattr(llm_ops, "NotesProcessor", lambda **_kwargs: processor)
    monkeypatch.setattr(
        llm_ops,
        "llm_coordinator",
        SimpleNamespace(llm_client=MagicMock(), config=SimpleNamespace(get_models=lambda: {})),
    )
    monkeypatch.setattr(
        llm_ops, "_validate_notes_commit_fingerprint", lambda **_kwargs: None
    )

    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH"):
        llm_ops._handle_notes_generation(
            llm_task={
                "task_id": "notes-handoff-generation",
                "platform": "generic",
                "media_id": "same-generic-media",
                "use_speaker_recognition": False,
            },
            expected_files_loc=old["files_loc"],
            tracker=MagicMock(),
            processing_options={"notes": True},
            notes_outcome={},
        )

    new_snapshot = cm.get_cache(
        "generic", "same-generic-media", use_speaker_recognition=False, exact_variant=True
    )
    new_dir = cm.cache_dir / new_snapshot["files_loc"]
    assert new_snapshot["files_loc"] != old["files_loc"]
    assert not (new_dir / "llm_notes.txt").exists()


def test_notes_supplied_old_generation_is_pinned_after_republish(cm, monkeypatch):
    old = _save_variant(cm, False, "old transcript")
    assert old is not None
    new = _save_variant(cm, False, "new transcript")
    assert new is not None and new["files_loc"] != old["files_loc"]
    new_dir = cm.cache_dir / new["files_loc"]
    result = SimpleNamespace(
        status=NotesStatus.GENERATED,
        text="notes generated from the old cache generation",
        error=None,
        fingerprint="old-generation-anchor",
        chapter_count=0,
    )
    monkeypatch.setattr(
        llm_ops, "NotesProcessor",
        lambda **_kwargs: SimpleNamespace(process=lambda **_args: result),
    )
    monkeypatch.setattr(
        llm_ops,
        "llm_coordinator",
        SimpleNamespace(llm_client=MagicMock(), config=SimpleNamespace(get_models=lambda: {})),
    )
    monkeypatch.setattr(
        llm_ops, "_validate_notes_commit_fingerprint", lambda **_kwargs: None
    )
    monkeypatch.setattr(llm_ops, "finalize_terminal_status_and_notify", lambda *_a, **_k: True)
    monkeypatch.setattr(llm_ops, "get_notification_router", MagicMock())

    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH"):
        llm_ops._handle_notes_generation(
            llm_task={
                "task_id": "notes-supplied-old-generation",
                "platform": "generic",
                "media_id": "same-generic-media",
                "use_speaker_recognition": False,
            },
            expected_files_loc=old["files_loc"],
            tracker=MagicMock(),
            processing_options={"notes": True},
            notes_outcome={},
        )

    current = cm.get_cache(
        "generic", "same-generic-media", use_speaker_recognition=False,
        exact_variant=True,
    )
    assert current["files_loc"] == new["files_loc"]
    assert not (new_dir / "llm_notes.txt").exists()


def test_notes_rejects_cache_dir_outside_cache_root_without_writing(
    cm, tmp_path, monkeypatch
):
    saved = _save_variant(cm, False, "current transcript")
    assert saved is not None
    current_dir = cm.cache_dir / saved["files_loc"]
    outside_cache_dir = tmp_path / "external-cache"
    outside_cache_dir.mkdir()
    with cm._get_cursor() as cursor:
        cursor.execute("UPDATE video_cache SET files_loc = ?", (str(outside_cache_dir),))
    result = SimpleNamespace(
        status=NotesStatus.GENERATED,
        text="notes from an untrusted cache directory",
        error=None,
        fingerprint="external-cache-anchor",
        chapter_count=0,
    )
    monkeypatch.setattr(
        llm_ops, "NotesProcessor",
        lambda **_kwargs: SimpleNamespace(process=lambda **_args: result),
    )
    monkeypatch.setattr(
        llm_ops,
        "llm_coordinator",
        SimpleNamespace(llm_client=MagicMock(), config=SimpleNamespace(get_models=lambda: {})),
    )
    monkeypatch.setattr(
        llm_ops, "_validate_notes_commit_fingerprint", lambda **_kwargs: None
    )
    monkeypatch.setattr(llm_ops, "finalize_terminal_status_and_notify", lambda *_a, **_k: True)
    monkeypatch.setattr(llm_ops, "get_notification_router", MagicMock())

    with pytest.raises(
        CacheGenerationMismatch,
        match="CACHE-GENERATION-MISMATCH: cache_dir outside cache root",
    ):
        llm_ops._handle_notes_generation(
            llm_task={
                "task_id": "notes-outside-cache-root",
                "platform": "generic",
                "media_id": "same-generic-media",
                "use_speaker_recognition": False,
            },
            expected_files_loc=saved["files_loc"],
            tracker=MagicMock(),
            processing_options={"notes": True},
            notes_outcome={},
        )

    assert _rows(cm)[False] == str(outside_cache_dir)
    assert not (current_dir / "llm_notes.txt").exists()
    assert not (outside_cache_dir / "llm_notes.txt").exists()


def test_save_llm_status_rejects_stale_expected_generation(cm):
    old = _save_variant(cm, False, "old transcript")
    assert old is not None
    new = _save_variant(cm, False, "new transcript")
    assert new is not None
    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH"):
        cm.save_llm_status(
            "generic", "same-generic-media", False,
            summary_status="generated", expected_files_loc=old["files_loc"],
        )
    assert not (cm.cache_dir / new["files_loc"] / "llm_status.json").exists()


def test_notes_commit_uses_latest_publication_of_same_lineage(cm, monkeypatch):
    source = _save_variant(cm, False, "original")["files_loc"]
    variant = dict(platform="generic", media_id="same-generic-media", use_speaker_recognition=False)
    dialogs = [{"text": "anchor text", "start_time": "00:00:00", "end_time": "00:00:10"}]
    fingerprint = compute_notes_anchor_fingerprint(dialogs)
    # Historical source can itself already include a chapter publication at migration time.
    initial = cm.cache_dir / source
    (initial / "llm_processed.json").write_text(json.dumps({"dialogs": dialogs}), encoding="utf-8")
    (initial / "llm_chapters.json").write_text(json.dumps({
        "source": {"kind": "dialogs", "fingerprint": fingerprint},
        "chapters": [{"title": "Chapter", "start_seg": 0, "end_seg": 0}],
    }), encoding="utf-8")
    task_id = cm.create_task(url="https://example.com/notes", **variant)["task_id"]
    advanced = []

    def generate_notes(cache_dir, **_kwargs):
        assert cache_dir == initial.resolve()
        assert _rows(cm)[False] == source
        assert cm.save_llm_result(**variant, llm_type="summary", content="new summary", expected_files_loc=source)
        advanced.append(_rows(cm)[False])
        assert advanced[0] != source
        assert initial.is_dir()
        return SimpleNamespace(status=NotesStatus.GENERATED, text="fresh notes", fingerprint=fingerprint, chapter_count=1)

    monkeypatch.setattr(llm_ops, "NotesProcessor", lambda **_: SimpleNamespace(process=generate_notes))
    monkeypatch.setattr(llm_ops, "llm_coordinator", SimpleNamespace(
        llm_client=MagicMock(), config=SimpleNamespace(get_models=lambda: {}),
    ))
    monkeypatch.setattr(llm_ops, "get_notification_router", MagicMock())
    llm_ops._handle_notes_generation(
        llm_task={**variant, "task_id": task_id}, expected_files_loc=source,
        tracker=MagicMock(), processing_options={"notes": True}, notes_outcome={},
    )
    snap = cm.get_cache(**variant, exact_variant=True)
    assert snap["lineage"] == source
    assert snap["files_loc"] not in (source, advanced[0])
    assert snap["llm_summary"] == "new summary"
    assert snap["llm_notes"] == "fresh notes"
    assert snap["llm_status"]["notes_status"] == NotesStatus.GENERATED
    assert cm.get_task_by_id(task_id)["status"] == "success"
    assert not (cm.cache_dir / advanced[0] / "llm_notes.txt").exists()


def test_new_transcript_has_no_llm_artifacts_and_replaces_lineage(cm):
    old = _save_variant(cm, False, "old transcript")["files_loc"]
    _save_llm_round(cm, speaker=False, files_loc=old, suffix="old")
    old_published = cm.cache_dir / _rows(cm)[False]
    assert {p.name for p in old_published.glob("llm_*")} >= {
        "llm_calibrated.txt", "llm_status.json", "llm_share_card.json",
    }
    new = _save_variant(cm, False, "new transcript")["files_loc"]
    snap = cm.get_cache("generic", "same-generic-media", exact_variant=True)
    assert snap["files_loc"] == snap["lineage"] == new
    assert not list(Path(snap["file_path"]).glob("llm_*"))
    assert old_published.is_dir()  # A reader pinned to the previous publication still has its files.


def test_orphan_reclamation_respects_retirement_clock_and_references(cm):
    original = _save_variant(cm, False, "first transcript")["files_loc"]
    old = cm.cache_dir / original
    ancient = (datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()
    os.utime(old, (ancient, ancient))
    _save_llm_round(cm, speaker=False, files_loc=original, suffix="active")
    active = cm.cache_dir / _rows(cm)[False]
    quarantine = active.parent / ".corrupt-legacy"
    quarantine.mkdir()
    protected = active.parent / "failed-quarantine"
    protected.mkdir()
    (protected / ".corrupt-preserved").touch()
    for directory in (active, quarantine, protected):
        os.utime(directory, (ancient, ancient))
    now = datetime.now(timezone.utc)
    assert active != old
    assert old.is_dir()
    assert cm.cleanup_old_cache(now=now) == 0
    assert old.is_dir()
    assert cm.cleanup_old_cache(now=now + timedelta(seconds=1801)) == 0
    assert not old.exists()
    assert active.is_dir() and quarantine.is_dir() and protected.is_dir()
    assert (active / "llm_summary.txt").read_text() == "summary-active"
