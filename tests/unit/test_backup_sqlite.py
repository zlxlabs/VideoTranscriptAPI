import sqlite3
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ops/backup_sqlite.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)


def test_wal_backup_and_retention(tmp_path):
    source = tmp_path / "cache.db"
    output = tmp_path / "backups"
    conn = sqlite3.connect(source)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('uncheckpointed')")
        conn.commit()
        assert Path(str(source) + "-wal").stat().st_size > 0
        assert run("--db", source, "--output-dir", output, "--keep", 2).returncode == 0
        first = next(output.glob("*.sqlite3"))
        with sqlite3.connect(first) as copy:
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copy.execute("SELECT value FROM items").fetchall() == [("uncheckpointed",)]
        unrelated = output / "other.sqlite3"
        unrelated.write_text("preserve")
        for _ in range(2):
            assert run("--db", source, "--output-dir", output, "--keep", 2).returncode == 0
        assert len(list(output.glob("cache.db.backup-*.sqlite3"))) == 2
        assert not first.exists()
        assert unrelated.read_text() == "preserve"
        assert run("--verify-only", next(output.glob("cache.db.backup-*.sqlite3"))).returncode == 0
    finally:
        conn.close()


def test_missing_and_corrupt_sources_fail_without_partial_backup(tmp_path):
    output = tmp_path / "out"
    result = run("--db", tmp_path / "missing.db", "--output-dir", output)
    assert result.returncode != 0 and result.stderr
    assert not output.exists()
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    result = run("--db", corrupt, "--output-dir", output)
    assert result.returncode != 0 and result.stderr
    assert list(output.iterdir()) == []
    assert run("--verify-only", corrupt).returncode != 0
