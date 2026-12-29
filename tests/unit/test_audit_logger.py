"""
AuditLogger unit tests.

Covers:
- SQL parameterization (no format string injection)
- Connection reuse via threading.local
- Schema migration system (version check, upgrade flow)
- Core CRUD operations (log, query, stats, cleanup)

All console output must be in English only (no emoji, no Chinese).
"""

import json
import os
import sys
import sqlite3


def test_nullable_migration_preserves_generated_constraints_trigger_and_sequence():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE llm_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, created_at TEXT,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            doubled INTEGER GENERATED ALWAYS AS (total_tokens * 2) STORED,
            CONSTRAINT nonnegative CHECK (total_tokens >= 0)
        );
        CREATE TABLE events (usage_id INTEGER);
        CREATE TRIGGER usage_insert AFTER INSERT ON llm_usage BEGIN
            INSERT INTO events VALUES (NEW.id);
        END;
        INSERT INTO llm_usage(id, total_tokens) VALUES (100, 2);
        DELETE FROM llm_usage WHERE id = 100;
    """)
    AuditLogger.__new__(AuditLogger)._ensure_llm_usage_nullable_tokens(conn.cursor())
    conn.execute("INSERT INTO llm_usage(total_tokens) VALUES (3)")
    assert conn.execute("SELECT id, doubled FROM llm_usage").fetchone() == (101, 6)
    assert conn.execute("SELECT usage_id FROM events ORDER BY usage_id").fetchall() == [(100,), (101,)]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO llm_usage(total_tokens) VALUES (-1)")
    conn.close()
import tempfile
import threading

import pytest


from video_transcript_api.utils.logging.audit_logger import AuditLogger, CURRENT_SCHEMA_VERSION


@pytest.fixture
def tmp_db(tmp_path):
    """Provide a temporary database path for each test."""
    return str(tmp_path / "test_audit.db")


@pytest.fixture
def audit_logger(tmp_db):
    """Create a fresh AuditLogger instance with a temp database."""
    return AuditLogger(db_path=tmp_db)


@pytest.mark.parametrize("upgrade", [False, True])
def test_usage_record_persists_optional_user_id(tmp_path, upgrade):
    from video_transcript_api.utils.logging.usage_recorder import UsageRecorder

    db = tmp_path / "audit.db"
    audit = AuditLogger(db)
    if upgrade:
        with audit._get_cursor() as cursor:
            cursor.execute("DROP INDEX idx_llm_usage_user_time")
            cursor.execute("ALTER TABLE llm_usage DROP COLUMN user_id")
            cursor.execute(
                "INSERT INTO llm_usage(task_id, stage, model, created_at) VALUES ('old', 'summary', 'm', '2020-01-01')"
            )
        audit.close()
        audit = AuditLogger(db)
    recorder = UsageRecorder(audit)
    assert recorder.record(
        task_id="new", user_id="user-1", stage="summary", model="m",
        prompt_tokens=1, completion_tokens=2, total_tokens=3,
        duration_ms=10, usage_missing=False,
    )
    with audit._get_cursor() as cursor:
        assert cursor.execute("SELECT task_id, user_id FROM llm_usage ORDER BY id").fetchall() == (
            [("old", None), ("new", "user-1")] if upgrade else [("new", "user-1")]
        )
    audit.close()


def test_legacy_audit_import_logs_and_rolls_back_on_sql_error(tmp_path, audit_logger):
    from loguru import logger

    legacy_path = tmp_path / "legacy.db"
    legacy = AuditLogger(legacy_path)
    assert legacy.log_api_call("test-key", "user", "/api/transcribe", task_id="legacy-task")
    legacy.archive_task_snapshot({"task_id": "legacy-task", "title": "Historical", "status": "success"})
    with legacy._get_cursor() as cursor:
        cursor.execute(
            "INSERT INTO llm_usage(task_id, stage, model, created_at) VALUES ('legacy-task', 'summary', 'm', '2020-01-01')"
        )
    legacy.close()
    original_bytes = legacy_path.read_bytes()

    with audit_logger._get_cursor() as cursor:
        cursor.execute("""CREATE TRIGGER reject_import BEFORE INSERT ON llm_usage
                        BEGIN SELECT RAISE(ABORT, 'import denied'); END""")
    messages = []
    sink = logger.add(messages.append, level="ERROR")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="import denied"):
            audit_logger.import_legacy_db(legacy_path)
    finally:
        logger.remove(sink)
    failures = [msg.record for msg in messages if "legacy-audit-db-migration-failed" in msg]
    assert len(failures) == 1
    assert str(legacy_path) in failures[0]["message"]
    assert isinstance(failures[0]["exception"].value, sqlite3.IntegrityError)
    with audit_logger._get_cursor() as cursor:
        for table in ("api_audit_logs", "task_audit_snapshots", "llm_usage"):
            assert cursor.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert cursor.execute("SELECT 1 FROM sqlite_schema WHERE name='migration_meta'").fetchone() is None
        cursor.execute("DROP TRIGGER reject_import")
    audit_logger.import_legacy_db(legacy_path)
    with audit_logger._get_cursor() as cursor:
        for table in ("api_audit_logs", "task_audit_snapshots", "llm_usage"):
            assert cursor.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (1,)
    assert legacy_path.read_bytes() == original_bytes


# ============================================================
# SQL Parameterization Tests
# ============================================================


class TestSQLParameterization:
    """Verify that days parameters are not interpolated via format strings."""

    def test_get_user_stats_with_malicious_days(self, audit_logger):
        """days parameter should not allow SQL injection."""
        # If format() were used, this would cause a SQL syntax error or injection
        # With parameterized queries, it should safely handle any integer
        result = audit_logger.get_user_stats("test_user", days=1)
        assert "error" not in result
        assert result["total_calls"] == 0

    def test_get_all_users_stats_with_large_days(self, audit_logger):
        """Large days value should work without format string issues."""
        result = audit_logger.get_all_users_stats(days=99999)
        assert isinstance(result, list)

    def test_cleanup_old_logs_parameterized(self, audit_logger):
        """cleanup_old_logs should use parameterized queries."""
        deleted = audit_logger.cleanup_old_logs(days=1)
        assert deleted == 0


# ============================================================
# Connection Reuse Tests
# ============================================================


class TestConnectionReuse:
    """Verify threading.local connection reuse pattern."""

    def test_same_thread_reuses_connection(self, audit_logger):
        """Multiple calls on the same thread should reuse the connection."""
        conn1 = audit_logger._get_connection()
        conn2 = audit_logger._get_connection()
        assert conn1 is conn2

    def test_different_threads_get_different_connections(self, audit_logger):
        """Each thread should get its own independent connection."""
        connections = {}
        barrier = threading.Barrier(2)

        def get_conn(name):
            connections[name] = audit_logger._get_connection()
            barrier.wait()

        t1 = threading.Thread(target=get_conn, args=("t1",))
        t2 = threading.Thread(target=get_conn, args=("t2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert connections["t1"] is not connections["t2"]

    def test_context_manager_commits_on_success(self, audit_logger):
        """_get_cursor should auto-commit on successful operations."""
        with audit_logger._get_cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM api_audit_logs")
            count = cursor.fetchone()[0]
        assert count == 0

    def test_context_manager_rolls_back_on_error(self, audit_logger):
        """_get_cursor should rollback on exception."""
        # Insert a record first
        audit_logger.log_api_call(
            api_key="test1234test",
            user_id="user1",
            endpoint="/test"
        )

        # Attempt a failing operation
        try:
            with audit_logger._get_cursor() as cursor:
                cursor.execute("DELETE FROM api_audit_logs")
                raise ValueError("simulated error")
        except ValueError:
            pass

        # Record should still exist due to rollback
        calls = audit_logger.get_recent_calls(limit=10)
        assert len(calls) == 1


# ============================================================
# Schema Migration Tests
# ============================================================


class TestSchemaMigration:
    """Verify the schema version check and migration system."""

    def test_fresh_database_gets_current_version(self, tmp_db):
        """A new database should be at CURRENT_SCHEMA_VERSION."""
        logger_instance = AuditLogger(db_path=tmp_db)
        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

    def test_schema_version_table_exists(self, tmp_db):
        """schema_version table should be created on init."""
        logger_instance = AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_migration_creates_audit_logs_table(self, tmp_db):
        """v1 migration should create api_audit_logs with correct columns."""
        logger_instance = AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(api_audit_logs)")
        columns = {col[1] for col in cursor.fetchall()}
        conn.close()

        expected_columns = {
            "id", "api_key_masked", "user_id", "endpoint", "video_url",
            "request_time", "processing_time_ms", "status_code",
            "task_id", "user_agent", "remote_ip", "wechat_webhook"
        }
        assert expected_columns == columns

    def test_migration_creates_indexes(self, tmp_db):
        """v1 migration should create performance indexes."""
        logger_instance = AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
        )
        indexes = {row[0] for row in cursor.fetchall()}
        conn.close()

        expected = {"idx_api_key", "idx_user_id", "idx_request_time", "idx_endpoint"}
        assert expected.issubset(indexes)

    def test_reinit_does_not_duplicate(self, tmp_db):
        """Calling _init_database twice should not fail or duplicate data."""
        logger_instance = AuditLogger(db_path=tmp_db)
        # Reinitialize - should be idempotent
        logger_instance._init_database()
        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

    def test_existing_db_without_version_table_migrates(self, tmp_db):
        """A pre-existing database without schema_version should be migrated."""
        # Create a database with only the audit logs table (simulating old version)
        conn = sqlite3.connect(tmp_db)
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT
            )
        ''')
        # Insert a test record to verify data preservation
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint) VALUES (?, ?)",
            ("test****test", "/old-endpoint")
        )
        conn.commit()
        conn.close()

        # Init AuditLogger on existing db - should add schema_version
        logger_instance = AuditLogger(db_path=tmp_db)
        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

        # Old data should be preserved
        calls = logger_instance.get_recent_calls(limit=10)
        assert len(calls) == 1
        assert calls[0]["endpoint"] == "/old-endpoint"


# ============================================================
# Core CRUD Operations Tests
# ============================================================


class TestCRUDOperations:
    """Verify basic log, query, stats, and cleanup operations."""

    def test_log_api_call_success(self, audit_logger):
        """log_api_call should insert a record and return True."""
        result = audit_logger.log_api_call(
            api_key="abcd1234efgh5678",
            user_id="user1",
            endpoint="/api/transcribe",
            video_url="https://example.com/video",
            processing_time_ms=1500,
            status_code=200,
            task_id="task-001"
        )
        assert result is True

        calls = audit_logger.get_recent_calls(limit=1)
        assert len(calls) == 1
        assert calls[0]["endpoint"] == "/api/transcribe"
        assert calls[0]["api_key_masked"] == "abcd********5678"

    def test_mask_api_key_short_key(self, audit_logger):
        """Short API keys should be fully masked."""
        assert audit_logger._mask_api_key("abc") == "****"
        assert audit_logger._mask_api_key("") == "****"
        assert audit_logger._mask_api_key(None) == "****"

    def test_mask_api_key_normal_key(self, audit_logger):
        """Normal API keys should show first 4 and last 4 chars."""
        result = audit_logger._mask_api_key("abcdefghijklmnop")
        assert result == "abcd********mnop"

    def test_get_user_stats_with_data(self, audit_logger):
        """get_user_stats should return correct statistics."""
        for i in range(5):
            audit_logger.log_api_call(
                api_key="testkey12345678",
                user_id="statsuser",
                endpoint="/api/transcribe" if i < 3 else "/api/status",
                processing_time_ms=100 * (i + 1),
                status_code=200
            )

        stats = audit_logger.get_user_stats("statsuser", days=1)
        assert stats["total_calls"] == 5
        assert stats["avg_processing_time_ms"] == 300.0
        assert len(stats["endpoint_stats"]) == 2

    def test_get_recent_calls_with_user_filter(self, audit_logger):
        """get_recent_calls should filter by user_id when provided."""
        audit_logger.log_api_call(api_key="key12345678", user_id="alice", endpoint="/a")
        audit_logger.log_api_call(api_key="key12345678", user_id="bob", endpoint="/b")
        audit_logger.log_api_call(api_key="key12345678", user_id="alice", endpoint="/c")

        alice_calls = audit_logger.get_recent_calls(user_id="alice")
        assert len(alice_calls) == 2
        assert all(c["user_id"] == "alice" for c in alice_calls)

    def test_get_recent_calls_respects_limit(self, audit_logger):
        """get_recent_calls should respect the limit parameter."""
        for i in range(10):
            audit_logger.log_api_call(
                api_key="key12345678", user_id="user1", endpoint=f"/ep{i}"
            )

        calls = audit_logger.get_recent_calls(limit=3)
        assert len(calls) == 3

    def test_cleanup_old_logs(self, audit_logger):
        """cleanup_old_logs should delete records older than specified days."""
        # Insert records with old timestamps
        conn = sqlite3.connect(audit_logger.db_path)
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint, request_time) VALUES (?, ?, ?)",
            ("test****test", "/old", "2020-01-01 00:00:00")
        )
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint, request_time) VALUES (?, ?, ?)",
            ("test****test", "/new", "2099-01-01 00:00:00")
        )
        conn.commit()
        conn.close()

        deleted = audit_logger.cleanup_old_logs(days=1)
        assert deleted == 1

        calls = audit_logger.get_recent_calls(limit=10)
        assert len(calls) == 1
        assert calls[0]["endpoint"] == "/new"

    def test_cleanup_old_logs_also_cleans_llm_usage(self, audit_logger):
        """codex-review R4 #3: cleanup_old_logs must also purge llm_usage rows
        older than the same cutoff -- otherwise configuring
        audit_log_retention_days still leaves llm_usage (one row per LLM
        call) growing forever, since it's only ever inserted into, never
        cleaned by the periodic maintenance job (app.py's
        _periodic_maintenance -> AuditLogger.cleanup_old_logs)."""
        conn = sqlite3.connect(audit_logger.db_path)
        conn.execute(
            """
            INSERT INTO llm_usage
            (task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("old-task", "calibration", "gpt-x", 10, 20, 30, 100, 0, "2020-01-01 00:00:00"),
        )
        conn.execute(
            """
            INSERT INTO llm_usage
            (task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("new-task", "summary", "gpt-x", 10, 20, 30, 100, 0, "2099-01-01 00:00:00"),
        )
        conn.commit()
        conn.close()

        deleted = audit_logger.cleanup_old_logs(days=1)
        assert deleted == 1

        conn = sqlite3.connect(audit_logger.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT task_id FROM llm_usage")
        remaining = [row[0] for row in cursor.fetchall()]
        conn.close()

        assert remaining == ["new-task"]

    def test_cleanup_old_logs_uses_same_cutoff_for_both_tables(self, audit_logger):
        """Old rows in BOTH api_audit_logs and llm_usage (same cutoff) must be
        deleted together in a single cleanup_old_logs call, and the returned
        count must reflect both tables combined."""
        conn = sqlite3.connect(audit_logger.db_path)
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint, request_time) VALUES (?, ?, ?)",
            ("test****test", "/old", "2020-01-01 00:00:00"),
        )
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint, request_time) VALUES (?, ?, ?)",
            ("test****test", "/new", "2099-01-01 00:00:00"),
        )
        conn.execute(
            """
            INSERT INTO llm_usage
            (task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("old-task", "calibration", "gpt-x", 10, 20, 30, 100, 0, "2020-01-01 00:00:00"),
        )
        conn.execute(
            """
            INSERT INTO llm_usage
            (task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("new-task", "summary", "gpt-x", 10, 20, 30, 100, 0, "2099-01-01 00:00:00"),
        )
        conn.commit()
        conn.close()

        deleted = audit_logger.cleanup_old_logs(days=1)
        assert deleted == 2  # 1 old api_audit_logs row + 1 old llm_usage row

        calls = audit_logger.get_recent_calls(limit=10)
        assert len(calls) == 1
        assert calls[0]["endpoint"] == "/new"

        conn = sqlite3.connect(audit_logger.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT task_id FROM llm_usage")
        remaining = [row[0] for row in cursor.fetchall()]
        conn.close()
        assert remaining == ["new-task"]

    def test_get_all_users_stats(self, audit_logger):
        """get_all_users_stats should return stats for all active users."""
        audit_logger.log_api_call(api_key="key12345678", user_id="user_a", endpoint="/a")
        audit_logger.log_api_call(api_key="key12345678", user_id="user_b", endpoint="/b")
        audit_logger.log_api_call(api_key="key12345678", user_id="user_a", endpoint="/c")

        all_stats = audit_logger.get_all_users_stats(days=1)
        assert len(all_stats) == 2
        user_ids = {s["user_id"] for s in all_stats}
        assert user_ids == {"user_a", "user_b"}


# ============================================================
# WAL Mode Tests
# ============================================================


class TestWALMode:
    """Verify WAL mode is enabled on connections."""

    def test_wal_mode_enabled(self, audit_logger):
        """Connection should use WAL journal mode."""
        conn = audit_logger._get_connection()
        cursor = conn.execute("PRAGMA journal_mode")
        mode = cursor.fetchone()[0]
        assert mode == "wal"


# ============================================================
# Migration V2 Tests
# ============================================================


class TestMigrateV2:
    """Verify that _migrate_v2 adds wechat_webhook column and index."""

    def test_fresh_db_has_wechat_webhook_column(self, tmp_db):
        """A freshly created DB should include wechat_webhook column."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(api_audit_logs)")
        columns = {col[1] for col in cursor.fetchall()}
        conn.close()
        assert "wechat_webhook" in columns

    def test_fresh_db_has_wechat_webhook_index(self, tmp_db):
        """A freshly created DB should have idx_wechat_webhook index."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_wechat_webhook'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_v1_db_migrates_to_v2(self, tmp_db):
        """An existing v1 DB (without wechat_webhook) should gain the column after migration."""
        # Manually create a v1-style database
        conn = sqlite3.connect(tmp_db)
        conn.execute('''CREATE TABLE schema_version (version INTEGER NOT NULL)''')
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT
            )
        ''')
        conn.execute(
            "INSERT INTO api_audit_logs (api_key_masked, endpoint) VALUES (?, ?)",
            ("test****test", "/v1-record")
        )
        conn.commit()
        conn.close()

        # Init should detect v1 and run _migrate_v2
        logger_instance = AuditLogger(db_path=tmp_db)

        # Column should now exist
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(api_audit_logs)")
        columns = {col[1] for col in cursor.fetchall()}
        conn.close()
        assert "wechat_webhook" in columns

        # Schema version should be updated
        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

        # Old records should be preserved
        calls = logger_instance.get_recent_calls(limit=10)
        assert len(calls) == 1
        assert calls[0]["endpoint"] == "/v1-record"

    def test_v2_migration_is_idempotent(self, tmp_db):
        """Running _init_database twice on a v2 DB must not raise errors."""
        logger_instance = AuditLogger(db_path=tmp_db)
        logger_instance._init_database()  # should not raise
        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION


# ============================================================
# Webhook Logging Tests
# ============================================================


class TestWebhookLogging:
    """Verify that wechat_webhook is stored and retrievable via log_api_call."""

    def test_log_api_call_stores_webhook(self, audit_logger):
        """wechat_webhook passed to log_api_call should be persisted in DB."""
        webhook_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc-123"
        audit_logger.log_api_call(
            api_key="testkey12345678",
            user_id="user1",
            endpoint="/api/transcribe",
            task_id="task-001",
            wechat_webhook=webhook_url,
        )

        conn = sqlite3.connect(audit_logger.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT wechat_webhook FROM api_audit_logs WHERE task_id = ?", ("task-001",))
        row = cursor.fetchone()
        conn.close()

        assert row is not None
        assert row[0] == webhook_url

    def test_log_api_call_without_webhook_stores_null(self, audit_logger):
        """Omitting wechat_webhook should store NULL (backward compat)."""
        audit_logger.log_api_call(
            api_key="testkey12345678",
            user_id="user1",
            endpoint="/api/transcribe",
            task_id="task-002",
        )

        conn = sqlite3.connect(audit_logger.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT wechat_webhook FROM api_audit_logs WHERE task_id = ?", ("task-002",))
        row = cursor.fetchone()
        conn.close()

        assert row is not None
        assert row[0] is None

    def test_multiple_webhooks_stored_independently(self, audit_logger):
        """Different tasks can have different webhook addresses."""
        audit_logger.log_api_call(
            api_key="testkey12345678", user_id="u1", endpoint="/api/transcribe",
            task_id="t1", wechat_webhook="https://hook.example.com/key=aaa",
        )
        audit_logger.log_api_call(
            api_key="testkey12345678", user_id="u1", endpoint="/api/transcribe",
            task_id="t2", wechat_webhook="https://hook.example.com/key=bbb",
        )

        conn = sqlite3.connect(audit_logger.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT task_id, wechat_webhook FROM api_audit_logs ORDER BY task_id"
        )
        rows = {row[0]: row[1] for row in cursor.fetchall()}
        conn.close()

        assert rows["t1"] == "https://hook.example.com/key=aaa"
        assert rows["t2"] == "https://hook.example.com/key=bbb"


# ============================================================
# Migration V3 Tests (llm_usage table)
# ============================================================


class TestMigrateV3:
    """Verify that _migrate_v3 creates the llm_usage table and indexes."""

    def test_fresh_db_has_llm_usage_table(self, tmp_db):
        """A freshly created DB should include the llm_usage table."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage'"
        )
        assert cursor.fetchone() is not None
        conn.close()

    def test_fresh_db_llm_usage_columns(self, tmp_db):
        """llm_usage table should have the expected columns."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(llm_usage)")
        columns = {col[1] for col in cursor.fetchall()}
        conn.close()

        expected_columns = {
            "id", "task_id", "stage", "model", "prompt_tokens",
            "completion_tokens", "total_tokens", "duration_ms",
            "usage_missing", "created_at", "user_id",
        }
        assert expected_columns == columns

    def test_fresh_db_llm_usage_token_columns_nullable(self, tmp_db):
        """Fresh DB token columns must accept NULL for missing usage."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(llm_usage)")
        notnull_by_col = {col[1]: col[3] for col in cursor.fetchall()}
        conn.close()

        for col in ("prompt_tokens", "completion_tokens", "total_tokens"):
            assert notnull_by_col[col] == 0

    def test_fresh_db_has_llm_usage_indexes(self, tmp_db):
        """A freshly created DB should have llm_usage indexes on task_id/created_at."""
        AuditLogger(db_path=tmp_db)
        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_llm_usage_%'"
        )
        indexes = {row[0] for row in cursor.fetchall()}
        conn.close()
        assert {"idx_llm_usage_task_id", "idx_llm_usage_created_at"}.issubset(indexes)

    def test_v2_db_migrates_to_v3(self, tmp_db):
        """An existing v2 DB (without llm_usage table) should gain it after migration."""
        # Manually create a v2-style database (schema_version=2, no llm_usage table)
        conn = sqlite3.connect(tmp_db)
        conn.execute('''CREATE TABLE schema_version (version INTEGER NOT NULL)''')
        conn.execute("INSERT INTO schema_version (version) VALUES (2)")
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT,
                wechat_webhook TEXT
            )
        ''')
        conn.commit()
        conn.close()

        logger_instance = AuditLogger(db_path=tmp_db)

        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage'"
        )
        assert cursor.fetchone() is not None
        conn.close()

        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

    def test_v3_migration_is_idempotent(self, tmp_db):
        """Running the v2->v3 migration twice on the same DB must not raise errors."""
        # Build a v2 DB first
        conn = sqlite3.connect(tmp_db)
        conn.execute('''CREATE TABLE schema_version (version INTEGER NOT NULL)''')
        conn.execute("INSERT INTO schema_version (version) VALUES (2)")
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT,
                wechat_webhook TEXT
            )
        ''')
        conn.commit()
        conn.close()

        # First migration run (v2 -> v3)
        logger_instance = AuditLogger(db_path=tmp_db)
        # Second run against the now-v3 database must be a no-op, not an error
        logger_instance._init_database()

        with logger_instance._get_cursor() as cursor:
            version = logger_instance._get_schema_version(cursor)
        assert version == CURRENT_SCHEMA_VERSION

        conn = sqlite3.connect(tmp_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(llm_usage)")
        columns = {col[1] for col in cursor.fetchall()}
        conn.close()
        assert "task_id" in columns
        assert "usage_missing" in columns

    def test_v6_db_migrates_llm_usage_token_columns_to_nullable_in_place(self, tmp_db):
        """Existing v6 DB with NOT NULL token columns keeps rows/indexes and accepts NULL."""
        conn = sqlite3.connect(tmp_db)
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (6)")
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT,
                wechat_webhook TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE task_audit_snapshots (
                task_id TEXT PRIMARY KEY,
                view_token TEXT,
                title TEXT,
                author TEXT,
                platform TEXT,
                status TEXT NOT NULL,
                calibration_status TEXT,
                summary_status TEXT,
                chapters_status TEXT,
                submitted_by TEXT,
                processing_options TEXT,
                created_at TEXT,
                completed_at TEXT,
                observability_json TEXT,
                content_expired INTEGER NOT NULL DEFAULT 0,
                archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                usage_missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        ''')
        conn.execute(
            "CREATE INDEX idx_llm_usage_task_id ON llm_usage(task_id)"
        )
        conn.execute(
            "CREATE INDEX idx_llm_usage_created_at ON llm_usage(created_at)"
        )
        conn.executemany(
            """
            INSERT INTO llm_usage
            (id, task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (10, "t-nonzero", "calibration", "m1", 100, 50, 150, 400, 0, "2026-01-01 00:00:00"),
                (11, "t-zero", "summary", "m1", 0, 0, 0, 100, 0, "2026-01-01 00:01:00"),
                (12, "t-legacy-missing", "summary", "m1", 0, 0, 0, 50, 1, "2026-01-01 00:02:00"),
            ],
        )
        conn.commit()
        conn.close()

        logger_instance = AuditLogger(db_path=tmp_db)
        # Re-running init must be an idempotent no-op.
        logger_instance._init_database()

        with logger_instance._get_cursor() as cursor:
            assert logger_instance._get_schema_version(cursor) == CURRENT_SCHEMA_VERSION
            cursor.execute("PRAGMA table_info(llm_usage)")
            notnull_by_col = {col[1]: col[3] for col in cursor.fetchall()}
            for col in ("prompt_tokens", "completion_tokens", "total_tokens"):
                assert notnull_by_col[col] == 0

            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_llm_usage_%'"
            )
            indexes = {row[0] for row in cursor.fetchall()}
            assert {"idx_llm_usage_task_id", "idx_llm_usage_created_at"}.issubset(indexes)

            cursor.execute(
                "SELECT id, task_id, stage, model, prompt_tokens, completion_tokens, "
                "total_tokens, duration_ms, usage_missing, created_at "
                "FROM llm_usage ORDER BY id"
            )
            rows = cursor.fetchall()
            assert rows == [
                (10, "t-nonzero", "calibration", "m1", 100, 50, 150, 400, 0, "2026-01-01 00:00:00"),
                (11, "t-zero", "summary", "m1", 0, 0, 0, 100, 0, "2026-01-01 00:01:00"),
                (12, "t-legacy-missing", "summary", "m1", 0, 0, 0, 50, 1, "2026-01-01 00:02:00"),
            ]

            cursor.execute(
                """
                INSERT INTO llm_usage
                (task_id, stage, model, prompt_tokens, completion_tokens,
                 total_tokens, duration_ms, usage_missing, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("t-new-null", "summary", "m2", None, None, None, 25, 1, "2026-01-02 00:00:00"),
            )
            cursor.execute(
                "SELECT id, prompt_tokens, completion_tokens, total_tokens, usage_missing "
                "FROM llm_usage WHERE task_id = ?",
                ("t-new-null",),
            )
            inserted = cursor.fetchone()
            assert inserted[0] > 12
            assert inserted[1:] == (None, None, None, 1)

    def test_v6_llm_usage_migration_clears_stale_staging_and_preserves_extras(self, tmp_db):
        """Stale llm_usage_new, extra columns, and extra indexes must survive rebuild."""
        conn = sqlite3.connect(tmp_db)
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (6)")
        conn.execute('''
            CREATE TABLE api_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_masked TEXT NOT NULL,
                user_id TEXT,
                endpoint TEXT NOT NULL,
                video_url TEXT,
                request_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                processing_time_ms INTEGER,
                status_code INTEGER,
                task_id TEXT,
                user_agent TEXT,
                remote_ip TEXT,
                wechat_webhook TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE task_audit_snapshots (
                task_id TEXT PRIMARY KEY,
                view_token TEXT,
                title TEXT,
                author TEXT,
                platform TEXT,
                status TEXT NOT NULL,
                calibration_status TEXT,
                summary_status TEXT,
                chapters_status TEXT,
                submitted_by TEXT,
                processing_options TEXT,
                created_at TEXT,
                completed_at TEXT,
                observability_json TEXT,
                content_expired INTEGER NOT NULL DEFAULT 0,
                archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                usage_missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                extra_note TEXT DEFAULT 'keep'
            )
        ''')
        conn.execute("CREATE TABLE llm_usage_new (stale INTEGER)")
        conn.execute("CREATE INDEX idx_llm_usage_task_id ON llm_usage(task_id)")
        conn.execute("CREATE INDEX idx_llm_usage_created_at ON llm_usage(created_at)")
        conn.execute("CREATE INDEX idx_llm_usage_model ON llm_usage(model)")
        conn.execute(
            """
            INSERT INTO llm_usage
            (id, task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at, extra_note)
            VALUES (5, 't-extra', 'summary', 'm-extra', 10, 5, 15, 200, 0, '2026-01-01 00:00:00', 'preserved')
            """
        )
        conn.commit()
        conn.close()

        logger_instance = AuditLogger(db_path=tmp_db)
        with logger_instance._get_cursor() as cursor:
            cursor.execute("SELECT extra_note FROM llm_usage WHERE id = 5")
            assert cursor.fetchone() == ("preserved",)
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='llm_usage'"
            )
            indexes = {row[0] for row in cursor.fetchall()}
            assert {
                "idx_llm_usage_task_id",
                "idx_llm_usage_created_at",
                "idx_llm_usage_model",
            }.issubset(indexes)
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage_new'"
            )
            assert cursor.fetchone() is None

    def test_v6_llm_usage_migration_rolls_back_atomically_on_failure(self, tmp_db):
        """A failure during rebuild must leave original llm_usage rows untouched."""
        conn = sqlite3.connect(tmp_db)
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version (version) VALUES (6)")
        conn.execute('''
            CREATE TABLE llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                usage_missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        ''')
        conn.execute(
            """
            INSERT INTO llm_usage
            (id, task_id, stage, model, prompt_tokens, completion_tokens,
             total_tokens, duration_ms, usage_missing, created_at)
            VALUES (1, 't-safe', 'summary', 'm1', 12, 8, 20, 100, 0, '2026-01-01 00:00:00')
            """
        )
        conn.commit()
        conn.close()

        class _FailingCursor:
            def __init__(self, real_cursor):
                self._real = real_cursor

            def execute(self, sql, *args):
                if sql.startswith("ALTER TABLE llm_usage_new RENAME TO llm_usage"):
                    raise sqlite3.OperationalError("simulated rename failure")
                return self._real.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._real, name)

        conn = sqlite3.connect(tmp_db, isolation_level=None)
        helper = AuditLogger.__new__(AuditLogger)
        with pytest.raises(sqlite3.OperationalError, match="simulated rename failure"):
            helper._ensure_llm_usage_nullable_tokens(_FailingCursor(conn.cursor()))

        row = conn.execute(
            "SELECT id, task_id, prompt_tokens, completion_tokens, total_tokens FROM llm_usage"
        ).fetchone()
        assert row == (1, "t-safe", 12, 8, 20)
        staging = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage_new'"
        ).fetchone()
        assert staging is None
        conn.close()

    def test_task_snapshot_preserves_asr_wait_stage_observability(self, tmp_db):
        """#601: asr_wait must survive the terminal audit snapshot allowlist."""
        logger_instance = AuditLogger(db_path=tmp_db)
        logger_instance.archive_task_snapshot(
            {
                "task_id": "t-asr-wait",
                "status": "success",
                "terminal_snapshot": {
                    "observability": {
                        "stages": {
                            "asr_wait": {
                                "elapsed_ms": 1234.567,
                                "count": 1,
                                "successes": 1,
                                "failures": 0,
                            },
                            "transcription": {
                                "elapsed_ms": 4567.89,
                                "count": 1,
                                "successes": 1,
                                "failures": 0,
                            },
                            "unknown_stage": {
                                "elapsed_ms": 10.0,
                                "count": 1,
                                "successes": 1,
                                "failures": 0,
                            },
                        }
                    }
                },
            }
        )

        with logger_instance._get_cursor() as cursor:
            row = cursor.execute(
                "SELECT observability_json FROM task_audit_snapshots WHERE task_id = ?",
                ("t-asr-wait",),
            ).fetchone()
        assert row is not None
        observation = json.loads(row[0])
        assert observation["stages"]["asr_wait"] == {
            "elapsed_ms": 1234.57,
            "count": 1,
            "successes": 1,
            "failures": 0,
        }
        assert observation["stages"]["transcription"]["count"] == 1
        assert "unknown_stage" not in observation["stages"]
        logger_instance.close()
