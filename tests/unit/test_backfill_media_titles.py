"""Regression for the standalone title backfill command."""
import hashlib
import sqlite3
import subprocess
import sys

from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.logging.audit_logger import AuditLogger


def test_backfill_preview_apply_and_idempotence(tmp_path):
    cache_dir = tmp_path / "cache"
    cache = CacheManager(str(cache_dir))
    cache.close()
    db = cache_dir / "cache.db"
    audit = tmp_path / "audit.db"
    AuditLogger(db_path=str(audit))
    original = "First line\nFull caption"
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO video_cache (platform,url,media_id,files_loc,title,author) VALUES (?,?,?,?,?,?)", ("channels", "url", "id", "files", original, "author"))
        conn.execute("INSERT INTO task_status (task_id,view_token,url,platform,media_id,title,author) VALUES (?,?,?,?,?,?,?)", ("task", "token", "url", "channels", "id", original, "author"))
        conn.execute("INSERT INTO task_status (task_id,view_token,url,platform,media_id,title,author) VALUES (?,?,?,?,?,?,?)", ("orphan", "token2", "url", "channels", "missing", original, "author"))
        conn.execute("INSERT INTO video_cache (platform,url,media_id,files_loc,title,author) VALUES (?,?,?,?,?,?)", ("local_upload", "url", "local", "files", original, "author"))
    with sqlite3.connect(audit) as conn:
        conn.execute("INSERT INTO task_audit_snapshots (task_id,title,author,platform,status) VALUES (?,?,?,?,?)", ("task", original, "author", "channels", "success"))
    cmd = [sys.executable, "-m", "video_transcript_api.maintenance.backfill_media_titles", "--cache-db", str(db), "--audit-db", str(audit)]
    before = [hashlib.sha256(p.read_bytes()).digest() for p in (db, audit)]
    preview = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert "First line" in preview.stdout and "orphan" in preview.stdout
    assert before == [hashlib.sha256(p.read_bytes()).digest() for p in (db, audit)]
    assert subprocess.run(cmd + ["--apply"], capture_output=True).returncode != 0
    assert before == [hashlib.sha256(p.read_bytes()).digest() for p in (db, audit)]
    backup = tmp_path / "backup"
    backup.mkdir()
    subprocess.run(cmd + ["--apply", "--backup-dir", str(backup)], check=True)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT title,description FROM video_cache WHERE media_id='id'").fetchone() == ("First line", original)
        assert conn.execute("SELECT title FROM task_status WHERE task_id='task'").fetchone()[0] == "First line"
        assert conn.execute("SELECT title FROM task_status WHERE task_id='orphan'").fetchone()[0] == original
        assert conn.execute("SELECT title FROM video_cache WHERE media_id='local'").fetchone()[0] == original
    with sqlite3.connect(audit) as conn:
        assert conn.execute("SELECT title FROM task_audit_snapshots WHERE task_id='task'").fetchone()[0] == "First line"
    with sqlite3.connect(backup / "cache.db") as conn:
        assert conn.execute("SELECT title FROM video_cache WHERE media_id='id'").fetchone()[0] == original
    with sqlite3.connect(backup / "audit.db") as conn:
        assert conn.execute("SELECT title FROM task_audit_snapshots WHERE task_id='task'").fetchone()[0] == original
    again = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert '"changed": 0' in again.stdout
