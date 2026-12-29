"""Read-only report contract tests; console output stays ASCII-only."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils.logging.audit_logger import AuditLogger


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "task_observability_report.py"
SPEC = importlib.util.spec_from_file_location("task_observability_report", SCRIPT)
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
SINCE = "2026-09-01T00:00:00Z"
UNTIL = "2026-09-02T00:00:00Z"


def _create_databases(tmp_path, *, old_audit=False):
    cache_path = tmp_path / "cache.db"
    audit_path = tmp_path / "audit.db"
    with sqlite3.connect(cache_path) as connection:
        connection.execute(
            """CREATE TABLE task_status (
                task_id TEXT PRIMARY KEY, status TEXT, platform TEXT,
                created_at TEXT, completed_at TEXT, calibration_status TEXT,
                summary_status TEXT, chapters_status TEXT, terminal_snapshot TEXT
            )"""
        )
    with sqlite3.connect(audit_path) as connection:
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version VALUES (?)", (5 if old_audit else 6,))
        if old_audit:
            connection.execute(
                """CREATE TABLE task_audit_snapshots (
                    task_id TEXT PRIMARY KEY, status TEXT, platform TEXT,
                    calibration_status TEXT, summary_status TEXT,
                    chapters_status TEXT, completed_at TEXT
                )"""
            )
        else:
            connection.execute(
                """CREATE TABLE task_audit_snapshots (
                    task_id TEXT PRIMARY KEY, status TEXT, platform TEXT,
                    calibration_status TEXT, summary_status TEXT,
                    chapters_status TEXT, created_at TEXT, completed_at TEXT,
                    observability_json TEXT
                )"""
            )
        connection.execute(
            """CREATE TABLE llm_usage (
                id INTEGER PRIMARY KEY, task_id TEXT, stage TEXT, model TEXT,
                prompt_tokens INTEGER, completion_tokens INTEGER,
                total_tokens INTEGER, duration_ms INTEGER, usage_missing INTEGER,
                created_at TEXT
            )"""
        )
    return cache_path, audit_path


@pytest.mark.parametrize(
    ("mutation", "version_rows", "schema_column", "task_column"),
    [
        ("DROP TABLE schema_version", None, "missing_table", None),
        ("DELETE FROM schema_version", [], None, None),
        ("INSERT INTO schema_version VALUES (5)", [(6,), (5,)], None, None),
        (
            "DROP TABLE schema_version; CREATE TABLE schema_version (version INTEGER); "
            "INSERT INTO schema_version VALUES (NULL)",
            [(None,)],
            None,
            None,
        ),
        ("UPDATE schema_version SET version = 5.5", [(5.5,)], None, None),
        ("UPDATE schema_version SET version = 7", [(7,)], None, None),
        (
            "DROP TABLE schema_version; CREATE TABLE schema_version (other INTEGER)",
            None,
            "other",
            None,
        ),
        (
            "ALTER TABLE task_audit_snapshots DROP COLUMN created_at",
            [(6,)],
            None,
            "created_at",
        ),
        (
            "ALTER TABLE task_audit_snapshots DROP COLUMN observability_json",
            [(6,)],
            None,
            "observability_json",
        ),
        (
            "UPDATE schema_version SET version = 5; "
            "ALTER TABLE task_audit_snapshots DROP COLUMN chapters_status",
            [(5,)],
            None,
            "chapters_status",
        ),
    ],
)
def test_cli_rejects_invalid_audit_schema_without_report(
    tmp_path, mutation, version_rows, schema_column, task_column
):
    cache_path, audit_path = _create_databases(tmp_path)
    with sqlite3.connect(audit_path) as connection:
        connection.executescript(mutation)
        if schema_column == "missing_table":
            assert connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
            ).fetchone() is None
        elif schema_column:
            columns = [
                row[1]
                for row in connection.execute("PRAGMA table_info(schema_version)")
            ]
            assert columns == [schema_column]
        else:
            stored_versions = connection.execute(
                "SELECT version FROM schema_version"
            ).fetchall()
            assert sorted(stored_versions) == sorted(version_rows)
        if task_column:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(task_audit_snapshots)"
                )
            }
            assert task_column not in columns

    result = _run(cache_path, audit_path)
    assert result.returncode != 0 and result.stdout == ""


def test_task_status_and_cache_hit_counters(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path)
    statuses = {
        "success": "success", "failed": "failed", "processing": "processing",
        "queued": "queued", "calibrating": "calibrating", "null": None,
        "empty": "", "unknown": "waiting",
    }
    counters = {
        "success": None,
        "failed": {"cache_hit": 0},
        "processing": {"cache_hit": 1},
        "queued": {"cache_hit_partial": 1},
        "calibrating": {"cache_hit": 1, "cache_hit_partial": 1},
        "null": None,
        "empty": None,
        "unknown": None,
    }
    with sqlite3.connect(cache_path) as connection:
        connection.executemany(
            "INSERT INTO task_status (task_id, status, created_at, terminal_snapshot) "
            "VALUES (:task_id, :status, :created_at, :terminal_snapshot)",
            [
                {
                    "task_id": task_id,
                    "status": status,
                    "created_at": "2026-09-01T00:00:00Z",
                    "terminal_snapshot": (
                        json.dumps({"observability": {"counters": counters[task_id]}})
                        if counters[task_id] is not None
                        else None
                    ),
                }
                for task_id, status in statuses.items()
            ],
        )
        assert connection.execute(
            "SELECT task_id, status FROM task_status ORDER BY task_id"
        ).fetchall() == sorted(statuses.items())

    result = _run(cache_path, audit_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    unknown = report["tasks"]["status_counts"]["unknown"]
    assert unknown == 3
    assert report["fields_missing"]["task_status"] == unknown
    assert report["tasks"]["cache_hits"] == {"full": 2, "partial": 2, "unknown": 5}


def _insert_task(path, table, values):
    with sqlite3.connect(path) as connection:
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )


def _run(cache_path, audit_path=None, *, since=SINCE, until=UNTIL):
    drop_privileges = os.geteuid() == 0 and cache_path.exists() and not cache_path.stat().st_mode & 0o444
    audit_args = [] if audit_path is None else ["--audit-db", str(audit_path)]
    return subprocess.run(
        [
            "/usr/bin/python3" if drop_privileges else sys.executable,
            str(SCRIPT),
            "--cache-db",
            str(cache_path),
            *audit_args,
            "--since",
            since,
            "--until",
            until,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
        preexec_fn=(lambda: os.setuid(65534)) if drop_privileges else None,
    )


def test_cli_reads_audit_from_cache_db_when_not_given_separately(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_path = cache_dir / "cache.db"
    missing = _run(cache_path)
    assert missing.returncode != 0
    assert missing.stdout == ""
    assert f"database file does not exist: {cache_path}" in missing.stderr
    assert not cache_path.exists()

    cache = CacheManager(str(cache_dir))
    cache.close()
    _insert_task(cache_path, "task_audit_snapshots", {
        "task_id": "main-only", "status": "success", "created_at": "2026-09-01 00:00:00",
    })
    _insert_task(cache_path, "llm_usage", {
        "task_id": "main-only", "stage": "summary", "model": "model", "total_tokens": 101,
        "created_at": "2026-09-01 00:00:00",
    })
    result = _run(cache_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"]["count"] == 1
    assert report["tasks"]["status_counts"]["success"] == 1
    assert report["llm_usage"]["calls"] == 1
    assert report["llm_usage"]["total_tokens"] == 101


def test_report_deduplicates_tasks_and_separates_wall_and_llm_durations(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path)
    _insert_task(
        audit_path,
        "task_audit_snapshots",
        {
            "task_id": "task-a",
            "status": "success",
            "platform": "youtube",
            "calibration_status": "full",
            "summary_status": "generated",
            "chapters_status": "generated",
            "created_at": "2026-09-01 00:00:00",
            "completed_at": "2026-09-01 00:00:10",
            "observability_json": json.dumps(
                {
                    "notes_status": "generated",
                    "counters": {"cache_hit": 1},
                    "stages": {
                        "transcription": {
                            "elapsed_ms": 4000,
                            "count": 1,
                            "successes": 1,
                            "failures": 0,
                        }
                    },
                }
            ),
        },
    )
    _insert_task(
        cache_path,
        "task_status",
        {
            "task_id": "task-a",
            "status": "success",
            "platform": "youtube",
            "created_at": "2026-09-01 00:00:00",
            "completed_at": "2026-09-01 00:00:10",
            "calibration_status": "full",
            "summary_status": "generated",
            "chapters_status": "generated",
            "terminal_snapshot": json.dumps(
                {"result": {"notes_status": "failed"}}
            ),
        },
    )
    _insert_task(
        cache_path,
        "task_status",
        {
            "task_id": "task-b",
            "status": "failed",
            "platform": "bilibili",
            "created_at": "2026-09-01 23:59:55",
            "completed_at": "2026-09-01 23:59:59",
            "calibration_status": None,
            "summary_status": None,
            "chapters_status": None,
            "terminal_snapshot": json.dumps(
                {
                    "url": "https://private.example/?token=secret",
                    "error_message": "RAW-FAILURE-DETAIL",
                    "result": {"notes_status": "failed"},
                        "observability": {
                            "counters": {"cache_hit_partial": 1},
                            "stages": {
                                "metadata": {
                                    "elapsed_ms": 0,
                                    "count": 1,
                                    "successes": 1,
                                    "failures": 0,
                                },
                                "download": {
                                "elapsed_ms": 3000,
                                "count": 1,
                                "successes": 0,
                                "failures": 1,
                            }
                        }
                    },
                }
            ),
        },
    )
    _insert_task(
        cache_path,
        "task_status",
        {
            "task_id": "at-until",
            "status": "success",
            "platform": "youtube",
            "created_at": "2026-09-02 00:00:00",
            "completed_at": "2026-09-02 00:00:01",
            "calibration_status": None,
            "summary_status": None,
            "chapters_status": None,
            "terminal_snapshot": None,
        },
    )
    _insert_task(
        cache_path,
        "task_status",
        {
            "task_id": "in-progress",
            "status": "processing",
            "platform": "youtube",
            "created_at": "2026-09-01 23:59:50",
            "completed_at": None,
            "calibration_status": None,
            "summary_status": None,
            "chapters_status": None,
            "terminal_snapshot": None,
        },
    )
    with sqlite3.connect(audit_path) as connection:
        connection.executemany(
            """INSERT INTO llm_usage
                (task_id, stage, model, prompt_tokens, completion_tokens,
                 total_tokens, duration_ms, usage_missing, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("task-a", "summary", "model-a", 10, 5, 15, 1200, 0, "2026-09-01T00:00:01Z"),
                ("task-a", "summary", "model-a", 8, 7, 15, 1400, 1, "2026-09-01T00:00:02Z"),
                ("task-b", "notes", "model-b", 2, 3, 5, 8000, 0, "2026-09-01T23:59:56Z"),
                ("task-b", "notes", "model-b", 2, 3, 5, 8000, 0, "2026-09-01T23:59:57Z"),
            ],
        )

    result = _run(cache_path, audit_path)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["window"] == {
        "since": SINCE,
        "until": UNTIL,
        "semantics": "UTC [since, until)",
        "selected_by": "created_at",
    }
    assert report["tasks"]["count"] == 3
    assert report["tasks"]["status_counts"] == {
        "success": 1,
        "failed": 1,
        "in_progress": 1,
        "unknown": 0,
    }
    assert report["tasks"]["platform_counts"] == {"bilibili": 1, "youtube": 2}
    assert report["tasks"]["cache_hits"] == {
        "full": 1,
        "partial": 1,
        "unknown": 1,
    }
    assert report["tasks"]["notes_status"] == {
        "states": {"failed": 1, "generated": 1},
        "unknown_count": 1,
    }
    assert report["tasks"]["summary_status"]["unknown_count"] == 2
    assert report["tasks"]["chapters_status"] == {
        "states": {"generated": 1},
        "unknown_count": 2,
    }
    assert report["duration_ms"]["end_to_end"] == {
        "samples": 2,
        "p50": 4000,
        "p95": 10000,
    }
    assert report["duration_ms"]["stages"]["download"] == {
        "successes": 0,
        "failures": 1,
        "duration_ms": {"samples": 1, "p50": 3000, "p95": 3000},
    }
    assert report["duration_ms"]["stages"]["metadata"]["duration_ms"] == {
        "samples": 1,
        "p50": 0,
        "p95": 0,
    }
    assert report["llm_usage"] == {
        "calls": 4,
        "prompt_tokens": 22,
        "completion_tokens": 18,
        "total_tokens": 40,
        "usage_missing_count": 1,
        "duration_sum_ms": 18600,
        "tasks_without_usage_rows": 1,
    }
    assert "secret" not in result.stdout
    assert "RAW-FAILURE-DETAIL" not in result.stdout


def test_audit_only_report_aggregates_asr_wait_without_backfilling_history(tmp_path):
    cache_path = tmp_path / "cache.db"
    audit_path = tmp_path / "audit.db"
    with closing(CacheManager(str(tmp_path / "cache"), db_path=str(cache_path))):
        with closing(sqlite3.connect(cache_path)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM task_status").fetchone() == (0,)

    asr_wait = {"elapsed_ms": 125.5, "count": 1, "successes": 1, "failures": 0}
    transcription = {"elapsed_ms": 4000, "count": 1, "successes": 1, "failures": 0}
    with closing(AuditLogger(str(audit_path))) as audit:
        for task_id, created_at, stages in (
            ("history", SINCE, {"transcription": transcription}),
            (
                "capswriter", "2026-09-01T01:00:00Z",
                {"asr_wait": asr_wait, "transcription": transcription},
            ),
        ):
            audit.archive_task_snapshot({
                "task_id": task_id,
                "status": "success",
                "platform": "youtube",
                "created_at": created_at,
                "terminal_snapshot": {"observability": {"stages": stages}},
            })
            snapshot = audit.get_task_snapshot(task_id)
            assert json.loads(snapshot["observability_json"]) == {"stages": stages}

    result = _run(cache_path, audit_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"]["count"] == 2
    assert report["duration_ms"]["stages"]["asr_wait"] == {
        "successes": 1,
        "failures": 0,
        "duration_ms": {"samples": 1, "p50": 125.5, "p95": 125.5},
    }

    history_result = _run(cache_path, audit_path, until="2026-09-01T01:00:00Z")
    assert history_result.returncode == 0, history_result.stderr
    history = json.loads(history_result.stdout)
    assert history["tasks"]["count"] == 1
    assert set(history["duration_ms"]["stages"]) == {"transcription"}


def test_old_audit_schema_is_read_without_migration_or_cache_status_backfill(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path, old_audit=True)
    _insert_task(
        audit_path,
        "task_audit_snapshots",
        {
            "task_id": "old-task",
            "status": "success",
            "platform": "youtube",
            "calibration_status": "full",
            "summary_status": "generated",
            "chapters_status": "generated",
            "completed_at": "2026-09-01 00:00:10",
        },
    )
    _insert_task(
        cache_path,
        "task_status",
        {
            "task_id": "old-task",
            "status": "success",
            "platform": "youtube",
            "created_at": "2026-09-01 00:00:00",
            "completed_at": "2026-09-01 00:00:10",
            "calibration_status": "full",
            "summary_status": "generated",
            "chapters_status": "generated",
            "terminal_snapshot": None,
        },
    )

    result = _run(cache_path, audit_path)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"]["count"] == 1
    assert report["tasks"]["notes_status"]["unknown_count"] == 1
    assert report["fields_missing"]["observability_snapshot"] == 1
    with sqlite3.connect(audit_path) as connection:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(task_audit_snapshots)")
        }
    assert "created_at" not in columns
    assert "observability_json" not in columns


@pytest.mark.parametrize(
    ("old_audit", "audit_created_at", "cache_created_at", "count", "unassigned"),
    [
        (True, None, "2026-08-31T23:59:59Z", 0, 0),
        (False, SINCE, "2026-08-31T23:59:59Z", 1, 0),
        (False, "2026-08-31T23:59:59Z", SINCE, 0, 0),
        (False, None, SINCE, 1, 0),
        (False, "not-a-date", SINCE, 1, 0),
        (False, "not-a-date", "also-not-a-date", 0, 1),
    ],
    ids=("v5-cache-out", "v6-audit-in", "v6-audit-out", "audit-null",
         "audit-invalid", "both-invalid"),
)
def test_cli_merges_creation_times_before_window_filter(
    tmp_path, old_audit, audit_created_at, cache_created_at, count, unassigned
):
    cache_path, audit_path = _create_databases(tmp_path, old_audit=old_audit)
    audit_row = {"task_id": "window-task", "status": "success", "platform": "youtube"}
    if not old_audit:
        audit_row["created_at"] = audit_created_at
    audit_columns = ", ".join(audit_row)
    audit_values = ", ".join(f":{column}" for column in audit_row)
    with sqlite3.connect(audit_path) as connection:
        connection.execute(
            f"INSERT INTO task_audit_snapshots ({audit_columns}) VALUES ({audit_values})",
            audit_row,
        )
    with sqlite3.connect(cache_path) as connection:
        connection.execute(
            "INSERT INTO task_status (task_id, status, platform, created_at) "
            "VALUES (:task_id, :status, :platform, :created_at)",
            {
                "task_id": "window-task",
                "status": "success",
                "platform": "youtube",
                "created_at": cache_created_at,
            },
        )
    with sqlite3.connect(cache_path) as connection:
        assert connection.execute(
            "SELECT task_id, created_at FROM task_status"
        ).fetchall() == [("window-task", cache_created_at)]

    result = _run(cache_path, audit_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"]["count"] == count
    assert report["unassigned_created_at_tasks"] == unassigned


def test_empty_window_reports_zero_samples_and_excludes_unassigned_history(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path)
    _insert_task(
        audit_path,
        "task_audit_snapshots",
        {"task_id": "unassigned-history", "status": "failed", "platform": "youtube"},
    )

    result = _run(cache_path, audit_path)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["tasks"]["count"] == 0
    assert report["duration_ms"]["end_to_end"] == {
        "samples": 0,
        "p50": None,
        "p95": None,
    }
    assert report["llm_usage"]["calls"] == 0
    assert report["llm_usage"]["duration_sum_ms"] == 0
    assert report["unassigned_created_at_tasks"] == 1
    other_window = json.loads(_run(
        cache_path, audit_path, since="2026-09-03T00:00:00Z",
        until="2026-09-04T00:00:00Z",
    ).stdout)
    assert other_window["tasks"]["count"] == 0
    assert other_window["unassigned_created_at_tasks"] == 1
    assert "created_at" not in report["fields_missing"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod-based permission checks")
def test_unreadable_database_is_rejected_by_os(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path)
    cache_path.chmod(0)
    try:
        result = _run(cache_path, audit_path)
    finally:
        cache_path.chmod(0o600)
    assert result.returncode != 0


def test_cli_rejects_missing_bad_permission_and_invalid_inputs_without_files(
    tmp_path, monkeypatch, capsys
):
    cache_path, audit_path = _create_databases(tmp_path)
    missing_cache = tmp_path / "does-not-exist.db"

    missing = _run(missing_cache, audit_path)
    malformed = tmp_path / "malformed.db"
    malformed.write_text("not a sqlite database", encoding="ascii")
    bad_database = _run(cache_path, malformed)
    invalid_window = _run(
        cache_path,
        audit_path,
        since="2026-09-01T00:00:00Z' OR 1=1--",
    )
    unknown_cache = tmp_path / "unknown-cache.db"
    unknown_audit = tmp_path / "unknown-audit.db"
    with sqlite3.connect(unknown_cache) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
    with sqlite3.connect(unknown_audit) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
    unknown_schema = _run(unknown_cache, unknown_audit)

    assert missing.returncode != 0
    assert not missing_cache.exists()
    assert bad_database.returncode != 0
    assert "tasks\": {\"count\": 0" not in bad_database.stdout
    assert invalid_window.returncode != 0
    assert unknown_schema.returncode != 0
    assert "tasks\": {\"count\": 0" not in unknown_schema.stdout
    with sqlite3.connect(audit_path) as connection:
        connection.execute("UPDATE schema_version SET version = 4")
        assert connection.execute("SELECT version FROM schema_version").fetchall() == [(4,)]
    unsupported_v4 = _run(cache_path, audit_path)
    assert unsupported_v4.returncode != 0
    assert "unknown audit schema version" in unsupported_v4.stderr

    def denied(_path):
        raise PermissionError("database denied")

    monkeypatch.setattr(REPORT, "_open_readonly", denied)
    result = REPORT.main(
        ["--cache-db", str(cache_path), "--audit-db", str(audit_path),
         "--since", SINCE, "--until", UNTIL]
    )
    output = capsys.readouterr()
    assert result != 0 and output.out == "" and "database denied" in output.err


def test_report_aggregates_null_token_usage_rows_safely(tmp_path):
    cache_path, audit_path = _create_databases(tmp_path)
    _insert_task(
        audit_path,
        "task_audit_snapshots",
        {
            "task_id": "null-usage-task",
            "status": "success",
            "platform": "youtube",
            "created_at": "2026-09-01 01:00:00",
            "completed_at": "2026-09-01 01:00:05",
        },
    )
    with sqlite3.connect(audit_path) as connection:
        connection.executemany(
            """INSERT INTO llm_usage
                (task_id, stage, model, prompt_tokens, completion_tokens,
                 total_tokens, duration_ms, usage_missing, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("null-usage-task", "summary", "m1", None, None, None, 300, 1, "2026-09-01 01:00:01"),
                ("null-usage-task", "summary", "m1", 0, 0, 0, 200, 0, "2026-09-01 01:00:02"),
            ],
        )

    result = _run(cache_path, audit_path)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["llm_usage"] == {
        "calls": 2,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "usage_missing_count": 1,
        "duration_sum_ms": 500,
        "tasks_without_usage_rows": 0,
    }
