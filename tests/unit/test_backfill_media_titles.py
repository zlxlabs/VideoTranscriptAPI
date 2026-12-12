"""Regression tests for the standalone title backfill command."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.logging.audit_logger import AuditLogger


ROOT = Path(__file__).resolve().parents[2]
ORIGINAL = "First line\nFull caption"
EXTERNAL = "External first\nExternal caption"


def _seed_databases(tmp_path, *, use_cache_id=False):
    cache_dir = tmp_path / "cache"
    cache = CacheManager(str(cache_dir))
    cache.close()
    cache_db = cache_dir / "cache.db"
    audit_db = tmp_path / "audit.db"
    audit_logger = AuditLogger(db_path=str(audit_db))
    audit_logger.close()

    with sqlite3.connect(cache_db) as conn:
        conn.execute(
            "INSERT INTO video_cache "
            "(platform,url,media_id,files_loc,title,author) VALUES (?,?,?,?,?,?)",
            ("channels", "url", "id", "files", ORIGINAL, "author\nname"),
        )
        cache_id = conn.execute(
            "SELECT id FROM video_cache WHERE media_id='id'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO video_cache "
            "(platform,url,media_id,files_loc,title,author,description) "
            "VALUES (?,?,?,?,?,?,?)",
            ("channels", "short-url", "short", "files", "Short", "author", "Short"),
        )
        conn.execute(
            "INSERT INTO video_cache "
            "(platform,url,media_id,files_loc,title,author) VALUES (?,?,?,?,?,?)",
            ("local_upload", "local-url", "local", "files", ORIGINAL, "author"),
        )
        tasks = (
            ("task", "token", "channels", "id", cache_id if use_cache_id else None),
            ("orphan", "token2", "channels", "missing", None),
            ("unpreserved", "token3", "channels", "short", None),
            ("local-task", "token4", "local_upload", "local", None),
        )
        for task_id, token, platform, media_id, task_cache_id in tasks:
            conn.execute(
                "INSERT INTO task_status "
                "(task_id,view_token,url,platform,media_id,cache_id,title,author) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    token,
                    "url",
                    platform,
                    media_id,
                    task_cache_id,
                    ORIGINAL,
                    "author\nname",
                ),
            )
    with sqlite3.connect(audit_db) as conn:
        for task_id, platform in (
            ("task", "channels"),
            ("unpreserved", "channels"),
            ("local-task", "local_upload"),
        ):
            conn.execute(
                "INSERT INTO task_audit_snapshots "
                "(task_id,title,author,platform,status) VALUES (?,?,?,?,?)",
                (task_id, ORIGINAL, "author\nname", platform, "success"),
            )
    return cache_db, audit_db


def _command(cache_db, audit_db):
    return [
        sys.executable,
        "-m",
        "video_transcript_api.maintenance.backfill_media_titles",
        "--cache-db",
        str(cache_db),
        "--audit-db",
        str(audit_db),
    ]


def _run(cache_db, audit_db, *args, check=True):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        _command(cache_db, audit_db) + list(args),
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


def _digests(cache_db, audit_db):
    return [hashlib.sha256(path.read_bytes()).digest() for path in (cache_db, audit_db)]


def _report(result):
    return json.loads(result.stdout[result.stdout.index("{\n") :])


def test_preview_is_read_only_and_reports_all_tables(tmp_path):
    cache_db, audit_db = _seed_databases(tmp_path)
    before = _digests(cache_db, audit_db)

    result = _run(cache_db, audit_db)
    report = _report(result)

    assert report["changed"] == 3
    assert report["skipped_unpreserved"] == 3
    assert report["tables"]["video_cache"]["changed"] == 1
    assert report["tables"]["video_cache"]["by_platform"] == {"channels": 1}
    assert report["tables"]["task_status"]["changed"] == 1
    assert report["tables"]["task_audit_snapshots"]["changed"] == 1
    change = report["tables"]["video_cache"]["changes"][0]
    assert change["before_title"] == ORIGINAL
    assert change["after_title"] == "First line"
    assert change["before_author"] == "author\nname"
    assert change["after_author"] == "author name"
    skipped = report["tables"]["task_status"]["skipped"]
    assert {item["task_id"] for item in skipped} == {"orphan", "unpreserved"}
    assert all(
        item["reason"] == "BACKFILL-SKIPPED-UNPRESERVED" for item in skipped
    )
    assert _digests(cache_db, audit_db) == before


def test_apply_requires_an_existing_backup_directory(tmp_path):
    cache_db, audit_db = _seed_databases(tmp_path)
    before = _digests(cache_db, audit_db)

    missing_argument = _run(cache_db, audit_db, "--apply", check=False)
    missing_directory = _run(
        cache_db,
        audit_db,
        "--apply",
        "--backup-dir",
        str(tmp_path / "missing"),
        check=False,
    )

    assert missing_argument.returncode != 0
    assert "--backup-dir is required with --apply" in missing_argument.stderr
    assert missing_directory.returncode != 0
    assert "Backup directory does not exist" in missing_directory.stderr
    assert _digests(cache_db, audit_db) == before


def test_apply_backs_up_updates_and_is_idempotent(tmp_path):
    cache_db, audit_db = _seed_databases(tmp_path, use_cache_id=True)
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    applied = _report(
        _run(cache_db, audit_db, "--apply", "--backup-dir", str(backup_dir))
    )

    assert applied["changed"] == 3
    with sqlite3.connect(cache_db) as conn:
        assert conn.execute(
            "SELECT title,description,author FROM video_cache WHERE media_id='id'"
        ).fetchone() == ("First line", ORIGINAL, "author name")
        assert conn.execute(
            "SELECT title,author FROM task_status WHERE task_id='task'"
        ).fetchone() == ("First line", "author name")
        for task_id in ("orphan", "unpreserved"):
            assert conn.execute(
                "SELECT title FROM task_status WHERE task_id=?", (task_id,)
            ).fetchone()[0] == ORIGINAL
        assert conn.execute(
            "SELECT title FROM task_status WHERE task_id='local-task'"
        ).fetchone()[0] == ORIGINAL
        assert conn.execute(
            "SELECT title FROM video_cache WHERE media_id='local'"
        ).fetchone()[0] == ORIGINAL
    with sqlite3.connect(audit_db) as conn:
        assert conn.execute(
            "SELECT title,author FROM task_audit_snapshots WHERE task_id='task'"
        ).fetchone() == ("First line", "author name")
        assert conn.execute(
            "SELECT title FROM task_audit_snapshots WHERE task_id='unpreserved'"
        ).fetchone()[0] == ORIGINAL
        assert conn.execute(
            "SELECT title FROM task_audit_snapshots WHERE task_id='local-task'"
        ).fetchone()[0] == ORIGINAL
    with sqlite3.connect(backup_dir / "cache.db") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT title FROM video_cache WHERE media_id='id'"
        ).fetchone()[0] == ORIGINAL
    with sqlite3.connect(backup_dir / "audit.db") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT title FROM task_audit_snapshots WHERE task_id='task'"
        ).fetchone()[0] == ORIGINAL

    again = _report(_run(cache_db, audit_db))
    assert again["changed"] == 0


def test_apply_refuses_existing_backup_targets_before_writing(tmp_path):
    cache_db, audit_db = _seed_databases(tmp_path)
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    _run(cache_db, audit_db, "--apply", "--backup-dir", str(backup_dir))
    first_backups = _digests(backup_dir / "cache.db", backup_dir / "audit.db")
    sources_after_first_apply = _digests(cache_db, audit_db)

    repeated = _run(
        cache_db,
        audit_db,
        "--apply",
        "--backup-dir",
        str(backup_dir),
        check=False,
    )

    assert repeated.returncode != 0
    assert "Backup destination already exists" in repeated.stderr
    assert _digests(backup_dir / "cache.db", backup_dir / "audit.db") == first_backups
    assert _digests(cache_db, audit_db) == sources_after_first_apply

    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    existing_audit = partial_dir / "audit.db"
    existing_audit.write_bytes(b"existing recovery point")
    partial = _run(
        cache_db,
        audit_db,
        "--apply",
        "--backup-dir",
        str(partial_dir),
        check=False,
    )

    assert partial.returncode != 0
    assert not (partial_dir / "cache.db").exists()
    assert existing_audit.read_bytes() == b"existing recovery point"
    assert _digests(cache_db, audit_db) == sources_after_first_apply


def test_apply_recomputes_updates_after_backup(tmp_path):
    cache_db, audit_db = _seed_databases(tmp_path)
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    def external_update():
        with sqlite3.connect(cache_db) as conn:
            conn.execute(
                "UPDATE video_cache SET title=?,description='keep me' WHERE media_id='id'",
                (EXTERNAL,),
            )
            conn.execute(
                "UPDATE task_status SET title=? WHERE task_id='task'", (EXTERNAL,)
            )
        with sqlite3.connect(audit_db) as conn:
            conn.execute(
                "UPDATE task_audit_snapshots SET title=? WHERE task_id='task'",
                (EXTERNAL,),
            )

    from video_transcript_api.maintenance.backfill_media_titles import apply_backfill

    apply_backfill(cache_db, audit_db, backup_dir, after_backup=external_update)

    with sqlite3.connect(cache_db) as conn:
        title, description = conn.execute(
            "SELECT title,description FROM video_cache WHERE media_id='id'"
        ).fetchone()
        assert title == "External first"
        assert EXTERNAL in description
        assert "keep me" in description
        assert ORIGINAL not in description
        assert conn.execute(
            "SELECT title FROM task_status WHERE task_id='task'"
        ).fetchone()[0] == "External first"
    with sqlite3.connect(audit_db) as conn:
        assert conn.execute(
            "SELECT title FROM task_audit_snapshots WHERE task_id='task'"
        ).fetchone()[0] == "External first"
    with sqlite3.connect(backup_dir / "cache.db") as conn:
        assert conn.execute(
            "SELECT title FROM video_cache WHERE media_id='id'"
        ).fetchone()[0] == ORIGINAL
