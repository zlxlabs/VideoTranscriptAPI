import hashlib
import importlib.util
import sqlite3
import subprocess
import sys
from contextlib import closing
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
    assert list(output.glob("*.sqlite3")) == []
    assert list(output.glob("*.tmp")) == []
    assert [p for p in output.iterdir() if not p.name.endswith(".lock")] == []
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
    assert result.returncode == 0, result.stderr
    [backup] = output.glob("*.sqlite3")
    assert backup.name.startswith("cache-")
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT * FROM cache_data").fetchall() == []
    assert not audit.exists()
    cache.unlink()
    result = run("--data-dir", data, "--output-dir", output)
    assert result.returncode != 0 and "cache.db" in result.stderr
    with sqlite3.connect(cache) as conn:
        conn.execute("CREATE TABLE cache_data (value TEXT)")
    with sqlite3.connect(audit) as conn:
        conn.execute("CREATE TABLE audit_data (value TEXT)")
    result = run("--data-dir", data, "--output-dir", output)
    assert result.returncode == 0, result.stderr
    assert len(list(output.glob("cache-*.sqlite3"))) == 2
    assert len(list(output.glob("audit-*.sqlite3"))) == 1


@pytest.mark.parametrize("explicit_cache", [False, True])
def test_configured_legacy_audit_backup_uses_explicit_source(tmp_path, explicit_cache):
    data = tmp_path / "data"
    cache = (tmp_path / "custom-cache" if explicit_cache else data / "cache") / "cache.db"
    custom_audit = tmp_path / "legacy" / "custom-audit.sqlite3"
    for path, value in ((cache, "tasks"), (data / "audit.db", "stale"), (custom_audit, "migration-source")):
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE items (value TEXT)")
            conn.execute("INSERT INTO items VALUES (?)", (value,))
    output = tmp_path / "out"
    cache_args = ("--db", cache) if explicit_cache else ("--data-dir", data)
    result = run(*cache_args, "--legacy-audit-db", custom_audit, "--output-dir", output)
    assert result.returncode == 0, result.stderr
    backed_up = set()
    for path in output.glob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as conn:
            backed_up.add(tuple(conn.execute("SELECT value FROM items").fetchall()))
    assert len(list(output.glob("*.sqlite3"))) == 2
    assert backed_up == {(("tasks",),), (("migration-source",),)}

    missing = custom_audit.with_name("missing-audit.sqlite3")
    result = run(*cache_args, "--legacy-audit-db", missing, "--output-dir", output)
    assert result.returncode != 0
    assert "Database not found:" in result.stderr and str(missing) in result.stderr
    assert len(list(output.glob("*.sqlite3"))) == 2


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
    assert {path.name.rsplit("-", 2)[0] + "-" for path in backups} == expected_prefixes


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
    destination = next(output.glob('*.sqlite3'))
    with sqlite3.connect(source) as conn:
        conn.execute("INSERT INTO items VALUES ('second')")

    module.backup(source, output, None, prefix)
    assert len(list(output.glob('*.sqlite3'))) == 2

    with sqlite3.connect(destination) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("original",)]
    assert len(list(output.glob('*.sqlite3'))) == 2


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
    assert digest in next(output.glob('*.sqlite3')).name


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

    monkeypatch.setattr(module, "datetime", FixedDatetime)
    monkeypatch.setattr(module.os, "link", unsupported)
    module.backup(source, output, None, "test-")
    destination = next(output.glob('*.sqlite3'))
    with sqlite3.connect(destination) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT value FROM items").fetchall() == [("ok",)]
    before = destination.read_bytes()
    module.backup(source, output, None, "test-")
    assert destination.read_bytes() == before
    assert len(list(output.glob('*.sqlite3'))) == 2

    class LaterDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, 1, tzinfo=timezone.utc)

    def fail_replace(*_args):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(module, "datetime", LaterDatetime)
    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        module.backup(source, output, None, "test-")
    assert len(list(output.glob('*.sqlite3'))) == 2
    assert not list(output.glob('*.tmp'))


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
    future_backup = output / f"{prefix}00000001-20261225T120000000000Z.sqlite3"
    os.utime(future_backup, (future_backup.stat().st_atime, 2_000_000_000))

    with sqlite3.connect(source) as conn:
        conn.execute("DELETE FROM items")
        conn.execute("INSERT INTO items VALUES ('rolled-back-new')")
    current[0] = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, 1, prefix)
    new_backup = output / f"{prefix}00000002-20261225T100000000000Z.sqlite3"

    assert list(output.glob('*.sqlite3')) == [new_backup]
    with sqlite3.connect(new_backup) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("rolled-back-new",)]

    # Retention follows sequence even when earlier backups have later mtimes.
    older_backup = output / f"{prefix}00000003-20261225T110000000000Z.sqlite3"
    newer_backup = output / f"{prefix}00000004-20261225T113000000000Z.sqlite3"
    current[0] = datetime(2026, 12, 25, 11, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, None, prefix)
    current[0] = datetime(2026, 12, 25, 11, 30, 0, tzinfo=timezone.utc)
    module.backup(source, output, None, prefix)
    os.utime(older_backup, (older_backup.stat().st_atime, 2_000_000_300))
    os.utime(newer_backup, (newer_backup.stat().st_atime, 2_000_000_200))
    os.utime(new_backup, (new_backup.stat().st_atime, 2_000_000_050))

    current[0] = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
    module.backup(source, output, 2, prefix)
    earliest_backup = output / f"{prefix}00000005-20261225T090000000000Z.sqlite3"
    assert sorted(output.glob('*.sqlite3')) == sorted([earliest_backup, newer_backup])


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

    backups = list(output.glob('*.sqlite3'))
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
    ascii_backup = next(output.glob('*.sqlite3'))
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
    utf8_backup = next(p for p in output.glob('*.sqlite3') if utf8_digest in p.name)
    assert len(os.fsencode(utf8_backup.name)) <= 255
    assert run("--verify-only", utf8_backup).returncode == 0


def test_lock_serializes_snapshot_through_retention(tmp_path, monkeypatch):
    import fcntl
    import os
    import threading

    source = tmp_path / "cache.db"
    output = tmp_path / "out"
    output.mkdir()
    with sqlite3.connect(source) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('v1')")
        conn.commit()

    spec = importlib.util.spec_from_file_location("backup_lock_scope_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    real_open_readonly = module.open_readonly
    real_flock = fcntl.flock
    resolved_source = source.resolve()
    prefix = "cache-" + hashlib.sha256(os.fsencode(resolved_source)).hexdigest() + "-"
    lock_path = output / f".{prefix}.lock"

    entered_event = threading.Event()
    release_event = threading.Event()
    t2_reached_lock = threading.Event()
    t1_left_backup = threading.Event()
    t2_started_backup = threading.Event()
    role = threading.local()
    errors = []

    class HookedBackupConnection:
        def __init__(self, conn, name):
            self._conn = conn
            self._name = name

        def backup(self, dst):
            if self._name == "t1":
                entered_event.set()
                if not release_event.wait(timeout=10):
                    raise TimeoutError("timed out waiting to release first backup")
                self._conn.backup(dst)
                t1_left_backup.set()
                return
            if not release_event.is_set() or not t1_left_backup.is_set():
                raise RuntimeError("t2 entered src.backup before t1 released the backup")
            t2_started_backup.set()
            self._conn.backup(dst)

        def close(self):
            self._conn.close()

    def wrapped_open_readonly(path):
        conn = real_open_readonly(path)
        if Path(path).resolve() == resolved_source:
            current = getattr(role, "name", None)
            if current in ("t1", "t2"):
                return HookedBackupConnection(conn, current)
        return conn

    def wrapped_flock(fd, operation):
        if getattr(role, "name", None) == "t2" and operation == fcntl.LOCK_EX:
            t2_reached_lock.set()
        return real_flock(fd, operation)

    monkeypatch.setattr(module, "open_readonly", wrapped_open_readonly)
    monkeypatch.setattr(fcntl, "flock", wrapped_flock)

    def run_backup(name):
        role.name = name
        try:
            module.backup(resolved_source, output, 1, prefix)
        except Exception as exc:
            errors.append((name, type(exc).__name__, str(exc)))

    t1 = threading.Thread(target=run_backup, args=("t1",), daemon=True)
    t2 = threading.Thread(target=run_backup, args=("t2",), daemon=True)
    t1.start()
    try:
        assert entered_event.wait(timeout=10), "t1 did not enter src.backup"
        probe_fd = os.open(lock_path, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                real_flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)

        with sqlite3.connect(source) as conn:
            conn.execute("DELETE FROM items")
            conn.execute("INSERT INTO items VALUES ('v2')")
            conn.commit()

        t2.start()
        assert t2_reached_lock.wait(timeout=10), "t2 did not reach the publish lock"
        release_event.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
    finally:
        release_event.set()

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert errors == []
    assert t1_left_backup.is_set()
    assert t2_started_backup.is_set()

    backups = list(output.glob("*.sqlite3"))
    assert len(backups) == 1
    assert f"{prefix}00000002-" in backups[0].name
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == [("v2",)]


def test_verify_only_and_import_work_without_fcntl(tmp_path):
    source = tmp_path / "cache.db"
    output = tmp_path / "out"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE items (value TEXT)")
        conn.execute("INSERT INTO items VALUES ('ok')")

    verify_code = (
        "import importlib.util, sys; "
        "sys.modules['fcntl'] = None; "
        f"spec = importlib.util.spec_from_file_location('backup_no_fcntl', {str(SCRIPT)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        f"sys.argv = [{str(SCRIPT)!r}, '--verify-only', {str(source)!r}]; "
        "mod.main()"
    )
    verify_result = subprocess.run([sys.executable, "-c", verify_code], capture_output=True, text=True)
    assert verify_result.returncode == 0, verify_result.stderr
    assert "Integrity check passed:" in verify_result.stdout

    backup_code = (
        "import runpy, sys; "
        "sys.modules['fcntl'] = None; "
        f"sys.argv = [{str(SCRIPT)!r}, '--db', {str(source)!r}, '--output-dir', {str(output)!r}]; "
        f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')"
    )
    backup_result = subprocess.run([sys.executable, "-c", backup_code], capture_output=True, text=True)
    assert backup_result.returncode != 0
    assert "POSIX flock" in backup_result.stderr
    assert "ModuleNotFoundError" not in backup_result.stderr
    assert list(output.glob("*.sqlite3")) == []
    assert list(output.glob("*.tmp")) == []
    assert list(output.glob("*.lock")) == []

    direct_code = (
        "import importlib.util, sys; "
        "from pathlib import Path; "
        "sys.modules['fcntl'] = None; "
        f"spec = importlib.util.spec_from_file_location('backup_no_fcntl_direct', {str(SCRIPT)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        f"mod.backup(Path({str(source)!r}), Path({str(output)!r}), None, 'test-')"
    )
    direct_result = subprocess.run([sys.executable, "-c", direct_code], capture_output=True, text=True)
    assert direct_result.returncode != 0
    assert "RuntimeError" in direct_result.stderr
    assert "POSIX flock" in direct_result.stderr
