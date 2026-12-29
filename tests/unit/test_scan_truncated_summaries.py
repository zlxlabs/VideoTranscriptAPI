"""Exercise the scanner's CLI with real unified and historical SQLite files."""

import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from video_transcript_api.cache.cache_manager import CacheManager


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scan_truncated_summaries.py"


@pytest.mark.parametrize("use_main_repo", [False, True])
def test_default_scan_reads_cache_db(tmp_path, use_main_repo):
    checkout = tmp_path / "VideoTranscriptAPI-worktrees" / "card-checkout"
    script = checkout / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    repo = tmp_path / "VideoTranscriptAPI" if use_main_repo else checkout
    cache = CacheManager(str(repo / "data" / "cache"))
    cache.close()
    cache_db = Path(cache.db_path)
    with closing(sqlite3.connect(cache_db)) as conn, conn:
        conn.execute("""
            INSERT INTO task_audit_snapshots (task_id, status, title)
            VALUES ('live-task', 'success', 'Live task')
        """)
        conn.execute("""
            INSERT INTO llm_usage (task_id, stage, model, completion_tokens, created_at)
            VALUES ('live-task', 'summary', 'model', 2400, '2026-09-01')
        """)
    args = [sys.executable, str(script), "--since", "2026-08-31"]
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout.splitlines()[0])
    assert (row["task_id"], row["title"], row["completion_tokens"]) == ("live-task", "Live task", 2400)
    assert result.stderr == "Total rows: 1\n"

    audit_db = repo / "data" / "audit.db"
    cache_db.rename(audit_db)
    missing = subprocess.run(args, capture_output=True, text=True)
    assert missing.returncode != 0
    assert missing.stdout == ""
    assert "SQLite database file not found:" in missing.stderr and "cache.db" in missing.stderr
    assert not cache_db.exists()
    explicit = subprocess.run([*args, "--db", str(audit_db)], capture_output=True, text=True)
    assert explicit.returncode == 0, explicit.stderr
    assert explicit.stdout == result.stdout
