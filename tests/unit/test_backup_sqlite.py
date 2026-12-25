import hashlib
import importlib.util
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
import pytest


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
        assert len(list(output.glob("cache-*.sqlite3"))) == 2
        assert not first.exists()
        assert unrelated.read_text() == "preserve"
        assert run("--verify-only", next(output.glob("cache-*.sqlite3"))).returncode == 0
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


def test_default_paths_and_missing_database(tmp_path):
    data = tmp_path / "data"
    (data / "cache").mkdir(parents=True)
    cache = data / "cache" / "cache.db"
    audit = data / "audit.db"
    with sqlite3.connect(cache) as conn:
        conn.execute("CREATE TABLE cache_data (value TEXT)")
    output = tmp_path / "out"
    result = run("--data-dir", data, "--output-dir", output)
    assert result.returncode != 0 and "audit.db" in result.stderr
    assert not output.exists()
    with sqlite3.connect(audit) as conn:
        conn.execute("CREATE TABLE audit_data (value TEXT)")
    result = run("--data-dir", data, "--output-dir", output)
    assert result.returncode == 0, result.stderr
    assert len(list(output.glob("cache-*.sqlite3"))) == 1
    assert len(list(output.glob("audit-*.sqlite3"))) == 1


def test_verify_rejects_empty_databases(tmp_path):
    empty = tmp_path / "empty.db"
    empty.touch()
    result = run("--verify-only", empty)
    assert result.returncode != 0 and result.stderr
    with sqlite3.connect(empty) as conn:
        conn.execute("CREATE TABLE temporary_table (id INTEGER)")
        conn.execute("DROP TABLE temporary_table")
    assert empty.stat().st_size > 0
    result = run("--verify-only", empty)
    assert result.returncode != 0 and result.stderr


def test_retention_isolated_by_resolved_source_path(tmp_path):
    output = tmp_path / "out"
    sources = [tmp_path / name / "cache.db" for name in ("a", "b")]
    for index, source in enumerate(sources):
        source.parent.mkdir()
        with sqlite3.connect(source) as conn:
            conn.execute("CREATE TABLE items (value INTEGER)")
            conn.execute("INSERT INTO items VALUES (?)", (index,))
        assert run("--db", source, "--output-dir", output, "--keep", 1).returncode == 0
    assert run("--db", sources[0], "--output-dir", output, "--keep", 1).returncode == 0
    backups = list(output.glob("*.sqlite3"))
    assert len(backups) == 2
    values = []
    for path in backups:
        with sqlite3.connect(path) as conn:
            values.append(conn.execute("SELECT value FROM items").fetchone()[0])
    assert sorted(values) == [0, 1]
    expected_prefixes = {
        f"cache-{hashlib.sha256(str(source.resolve()).encode('utf-8')).hexdigest()}-"
        for source in sources
    }
    assert {path.name.rsplit("-", 1)[0] + "-" for path in backups} == expected_prefixes


def test_verify_accepts_user_table_named_sqlitefoo(tmp_path):
    db = tmp_path / "sqlitefoo.db"
    output = tmp_path / "out"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sqlitefoo (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO sqlitefoo VALUES (1)")
    verify_result = run("--verify-only", db)
    assert verify_result.returncode == 0, verify_result.stderr
    backup_result = run("--db", db, "--output-dir", output)
    assert backup_result.returncode == 0, backup_result.stderr
    assert len(list(output.glob("sqlitefoo-*.sqlite3"))) == 1


def test_prefix_collision_fails_before_backup(tmp_path, monkeypatch):
    sources = [tmp_path / name / "cache.db" for name in ("a", "b")]
    for source in sources:
        source.parent.mkdir()
        with sqlite3.connect(source) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
    output = tmp_path / "out"
    spec = importlib.util.spec_from_file_location("backup_sqlite_collision_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FixedDigest:
        def hexdigest(self):
            return "a" * 64

    monkeypatch.setattr(module.hashlib, "sha256", lambda _data: FixedDigest())
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--db", str(sources[0]), "--db", str(sources[1]), "--output-dir", str(output)],
    )
    with pytest.raises(ValueError, match="collision"):
        module.main()
    assert not output.exists()


def test_same_timestamp_publish_fails_without_overwriting(tmp_path, monkeypatch):
    source = tmp_path / "cache.db"
    output = tmp_path / "out"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('original')")
    output.mkdir()

    spec = importlib.util.spec_from_file_location("backup_sqlite_publish_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, 10, 0, 0, 123456, tzinfo=timezone.utc)

    monkeypatch.setattr(module, "datetime", FixedDatetime)
    prefix = "cache-" + hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest() + "-"
    module.backup(source, output, None, prefix)
    destination = output / f"{prefix}20261225T100000123456Z.sqlite3"
    with sqlite3.connect(source) as conn:
        conn.execute("INSERT INTO items VALUES ('second')")

    with pytest.raises(FileExistsError):
        module.backup(source, output, None, prefix)

    with sqlite3.connect(destination) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("original",)]
    assert [p for p in output.iterdir()] == [destination]


def test_non_utf8_path_digest(tmp_path):
    import os

    if os.name != "posix":
        return
    source = Path(os.fsdecode(os.fsencode(tmp_path) + b"/db-\xff.sqlite"))
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE items (id INTEGER)")
    output = tmp_path / "out"
    result = run("--db", source, "--output-dir", output)
    assert result.returncode == 0, result.stderr
    digest = hashlib.sha256(os.fsencode(source.resolve())).hexdigest()
    assert digest in next(output.iterdir()).name


def test_unsupported_link_publish_and_existing_destination(tmp_path, monkeypatch):
    import errno

    source = tmp_path / "db.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('ok')")
    output = tmp_path / "out"
    output.mkdir()
    spec = importlib.util.spec_from_file_location("backup_unsupported_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, tzinfo=timezone.utc)

    def unsupported(*args):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    def forbid_replace(*args):
        raise AssertionError("os.replace must not be used for fallback publication")

    monkeypatch.setattr(module, "datetime", FixedDatetime)
    monkeypatch.setattr(module.os, "link", unsupported)
    monkeypatch.setattr(module.os, "replace", forbid_replace)
    module.backup(source, output, None, "test-")
    destination = next(output.iterdir())
    with sqlite3.connect(destination) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT value FROM items").fetchall() == [("ok",)]
    before = destination.read_bytes()
    with pytest.raises(FileExistsError):
        module.backup(source, output, None, "test-")
    assert destination.read_bytes() == before
    assert list(output.iterdir()) == [destination]

    class LaterDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, 1, tzinfo=timezone.utc)

    def fail_fsync(_fd):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(module, "datetime", LaterDatetime)
    monkeypatch.setattr(module.os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="simulated fsync failure"):
        module.backup(source, output, None, "test-")
    assert list(output.iterdir()) == [destination]


def test_clock_rollback_keeps_new_backup(tmp_path, monkeypatch):
    import os

    source = tmp_path / "cache.db"
    output = tmp_path / "out"
    output.mkdir()
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('older-run')")

    spec = importlib.util.spec_from_file_location("backup_clock_rollback_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    current = [datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)]

    class AdjustableDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0]

    monkeypatch.setattr(module, "datetime", AdjustableDatetime)
    prefix = "cache-" + hashlib.sha256(os.fsencode(source.resolve())).hexdigest() + "-"
    module.backup(source, output, 1, prefix)
    future_backup = output / f"{prefix}20261225T120000000000Z.sqlite3"
    os.utime(future_backup, (future_backup.stat().st_atime, 2_000_000_000))

    with sqlite3.connect(source) as conn:
        conn.execute("DELETE FROM items")
        conn.execute("INSERT INTO items VALUES ('rolled-back-new')")
    current[0] = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, 1, prefix)
    new_backup = output / f"{prefix}20261225T100000000000Z.sqlite3"

    assert list(output.iterdir()) == [new_backup]
    with sqlite3.connect(new_backup) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("rolled-back-new",)]

    # With keep=2, keep the newly published backup plus the newest remaining backup by mtime.
    older_backup = output / f"{prefix}20261225T110000000000Z.sqlite3"
    newer_backup = output / f"{prefix}20261225T113000000000Z.sqlite3"
    current[0] = datetime(2026, 12, 25, 11, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, None, prefix)
    current[0] = datetime(2026, 12, 25, 11, 30, 0, tzinfo=timezone.utc)
    module.backup(source, output, None, prefix)
    os.utime(older_backup, (older_backup.stat().st_atime, 2_000_000_100))
    os.utime(newer_backup, (newer_backup.stat().st_atime, 2_000_000_200))
    os.utime(new_backup, (new_backup.stat().st_atime, 2_000_000_050))

    current[0] = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, 2, prefix)
    earliest_backup = output / f"{prefix}20261225T090000000000Z.sqlite3"
    assert sorted(output.iterdir()) == sorted([earliest_backup, newer_backup])


def test_symlink_alias_shares_retention_set(tmp_path):
    import os

    real_dir = tmp_path / "real"
    alias_dir = tmp_path / "alias"
    real_dir.mkdir()
    alias_dir.mkdir()
    real_db = real_dir / "cache.db"
    alias_db = alias_dir / "alias.db"
    try:
        alias_db.symlink_to(real_db)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported in this environment")

    with sqlite3.connect(real_db) as conn:
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('from-real')")

    output = tmp_path / "out"
    assert run("--db", real_db, "--output-dir", output, "--keep", 1).returncode == 0
    with sqlite3.connect(real_db) as conn:
        conn.execute("DELETE FROM items")
        conn.execute("INSERT INTO items VALUES ('from-alias')")
    result = run("--db", alias_db, "--output-dir", output, "--keep", 1)
    assert result.returncode == 0, result.stderr

    backups = list(output.iterdir())
    assert len(backups) == 1
    expected_prefix = f"cache-{hashlib.sha256(os.fsencode(real_db.resolve())).hexdigest()}-"
    assert backups[0].name.startswith(expected_prefix)
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("from-alias",)]


def test_long_source_name_stays_within_filename_limit(tmp_path):
    import os

    output = tmp_path / "out"
    long_ascii = tmp_path / ("a" * 200 + ".db")
    with sqlite3.connect(long_ascii) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO items VALUES (1)")
    result = run("--db", long_ascii, "--output-dir", output, "--keep", 1)
    assert result.returncode == 0, result.stderr
    ascii_backup = next(output.iterdir())
    expected_digest = hashlib.sha256(os.fsencode(long_ascii.resolve())).hexdigest()
    assert len(os.fsencode(ascii_backup.name)) <= 255
    assert ascii_backup.name.startswith(f"{'a' * 64}-{expected_digest}-")
    assert run("--verify-only", ascii_backup).returncode == 0

    # Multi-byte UTF-8 name whose character count is under 255 but byte length exceeds 255.
    long_utf8 = tmp_path / ("中" * 70 + ".db")
    with sqlite3.connect(long_utf8) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO items VALUES (2)")
    result = run("--db", long_utf8, "--output-dir", output, "--keep", 1)
    assert result.returncode == 0, result.stderr
    utf8_digest = hashlib.sha256(os.fsencode(long_utf8.resolve())).hexdigest()
    utf8_backup = next(p for p in output.iterdir() if utf8_digest in p.name)
    assert len(os.fsencode(utf8_backup.name)) <= 255
    assert run("--verify-only", utf8_backup).returncode == 0
