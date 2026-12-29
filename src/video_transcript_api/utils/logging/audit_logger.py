"""
API调用审计日志模块

提供API调用统计和审计功能，支持多用户监控。
使用线程本地存储复用数据库连接，内置 schema 版本迁移系统。
"""

import sqlite3
import re
import threading
import json
import math
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Dict, Any, List
from .logger import setup_logger

logger = setup_logger("audit_logger")

# Schema 版本号，每次表结构变更时递增
CURRENT_SCHEMA_VERSION = 6
_DATA_DIR = Path(__file__).resolve().parents[4] / "data"
DEFAULT_LEGACY_AUDIT_DB = _DATA_DIR / "audit.db"
LEGACY_AUDIT_IMPORT = "legacy_audit_db"
LEGACY_TERMINAL_SNAPSHOT_BACKFILL = "legacy_terminal_snapshots"


class AuditLogger:
    """API调用审计日志记录器

    使用 threading.local() 管理每线程独立的 SQLite 连接，
    避免每次请求新建/关闭连接的开销。
    """

    def __init__(self, db_path: str = None):
        """
        初始化审计日志记录器

        Args:
            db_path: SQLite database path, defaulting to data/cache/cache.db.
        """
        if db_path is None:
            db_path = _DATA_DIR / "cache" / "cache.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)

        self.db_path = str(db_path)
        self._local = threading.local()
        self._init_database()
        logger.info(f"审计日志记录器初始化完成，数据库路径: {self.db_path}")

    def _get_connection(self) -> sqlite3.Connection:
        """获取当前线程的数据库连接（复用已有连接）"""
        if not hasattr(self._local, 'connection'):
            self._local.connection = sqlite3.connect(self.db_path)
            # 启用 WAL 模式提升并发读写性能
            try:
                self._local.connection.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                logger.warning("WAL mode not supported, using default journal mode")
        return self._local.connection

    def close(self) -> None:
        """Close the connection owned by the current runtime thread."""
        connection = getattr(self._local, "connection", None)
        if connection is not None:
            connection.close()
            del self._local.connection

    @contextmanager
    def _get_cursor(self):
        """获取数据库游标的上下文管理器，自动 commit/rollback"""
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            yield cursor
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(f"数据库操作失败: {e}")
            raise
        finally:
            cursor.close()

    def _init_database(self):
        """初始化数据库表结构并执行必要的 schema 迁移"""
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            self.init_schema(cursor)

    @classmethod
    def init_schema(cls, cursor):
        """Upgrade the audit tables on the caller's transaction."""
        cursor.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        version = cls._get_schema_version(cursor)
        cls._migrate_v1(cursor)
        cls._migrate_v2(cursor)
        cls._migrate_v3(cursor)
        cls._migrate_v4(cursor)
        cls._migrate_v5(cursor)
        cls._migrate_v6(cursor)
        cls._ensure_llm_usage_nullable_tokens(cursor)

        # Keep the snapshot schema version readable by offline reporters.
        if "user_id" not in {row[1] for row in cursor.execute("PRAGMA table_info(llm_usage)")}:
            cursor.execute("ALTER TABLE llm_usage ADD COLUMN user_id TEXT")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_user_time ON llm_usage(user_id, created_at)")
        if version < CURRENT_SCHEMA_VERSION:
            cls._set_schema_version(cursor, CURRENT_SCHEMA_VERSION)

    def import_legacy_db(self, legacy_path: str | Path) -> None:
        """Copy one read-only legacy database; commit its receipt with the data."""
        source = Path(legacy_path)
        try:
            with closing(sqlite3.connect(self.db_path, uri=True)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS migration_meta (name TEXT PRIMARY KEY)")
                if conn.execute(
                    "SELECT 1 FROM migration_meta WHERE name = ?", (LEGACY_AUDIT_IMPORT,)
                ).fetchone():
                    return
                if not source.exists() or source.samefile(self.db_path):
                    return

                conn.execute("ATTACH DATABASE ? AS legacy", (source.resolve().as_uri() + "?mode=ro",))
                tables = {
                    row[0] for row in conn.execute("SELECT name FROM legacy.sqlite_schema WHERE type = 'table'")
                }
                version = 0
                if "schema_version" in tables:
                    row = conn.execute("SELECT version FROM legacy.schema_version").fetchone()
                    if row is not None:
                        version = row[0]
                for table, introduced, added_columns in (
                    ("api_audit_logs", 1, {"wechat_webhook"}),
                    ("task_audit_snapshots", 4, {"chapters_status", "created_at", "observability_json"}),
                    ("llm_usage", 3, {"user_id"}),
                ):
                    if table not in tables and version < introduced and table != "api_audit_logs":
                        continue
                    source_columns = {row[1] for row in conn.execute(f"PRAGMA legacy.table_info({table})")}
                    columns = [
                        row[1] for row in conn.execute(f"PRAGMA main.table_info({table})")
                        if row[1] not in added_columns or row[1] in source_columns
                    ]
                    # Keep legacy IDs on a fresh target; in a populated target
                    # allocate new IDs for append-only events to avoid collisions.
                    if "id" in columns and conn.execute(
                        "SELECT 1 FROM main.sqlite_sequence WHERE name = ?", (table,)
                    ).fetchone():
                        columns.remove("id")
                    names = ", ".join(f'"{name}"' for name in columns)
                    projection = ", ".join(f'l."{name}"' for name in columns)
                    conflict = ""
                    if table == "task_audit_snapshots":
                        # A legacy tombstone must still revoke access if the
                        # same task already has a snapshot in the main DB.
                        conflict = (
                            "ON CONFLICT(task_id) DO UPDATE SET view_token=NULL, content_expired=1 "
                            "WHERE excluded.content_expired=1"
                        )
                    conn.execute(
                        f"INSERT INTO main.{table} ({names}) "
                        f"SELECT {projection} FROM legacy.{table} l WHERE 1 {conflict}"
                    )
                conn.execute("INSERT INTO migration_meta (name) VALUES (?)", (LEGACY_AUDIT_IMPORT,))
        except (OSError, sqlite3.Error, TypeError):
            logger.exception("legacy-audit-db-migration-failed source={}", source)
            raise

    def backfill_legacy_terminal_snapshots(self) -> None:
        """Archive pre-upgrade terminal tasks not covered by the legacy import."""
        try:
            with self._get_cursor() as cursor:
                cursor.execute("BEGIN IMMEDIATE")
                if cursor.execute(
                    "SELECT 1 FROM migration_meta WHERE name = ?", (LEGACY_TERMINAL_SNAPSHOT_BACKFILL,)
                ).fetchone():
                    return
                rows = cursor.execute("""
                    SELECT t.task_id, t.view_token, t.title, t.author, t.platform, t.status,
                           t.calibration_status, t.summary_status, t.chapters_status, t.submitted_by,
                           t.processing_options, t.created_at, t.completed_at, t.terminal_snapshot
                    FROM task_status t
                    WHERE t.status IN ('success', 'failed') AND NOT EXISTS (
                        SELECT 1 FROM task_audit_snapshots s WHERE s.task_id = t.task_id
                    )
                """).fetchall()
                columns = [column[0] for column in cursor.description]
                for row in rows:
                    self.write_task_snapshot(cursor, dict(zip(columns, row)))
                cursor.execute("INSERT INTO migration_meta (name) VALUES (?)", (LEGACY_TERMINAL_SNAPSHOT_BACKFILL,))
        except Exception:
            logger.exception("legacy-terminal-snapshot-backfill-failed db={}", self.db_path)
            raise

    @staticmethod
    def _get_schema_version(cursor) -> int:
        """获取当前 schema 版本号

        Args:
            cursor: 数据库游标

        Returns:
            int: 当前版本号，无记录则返回 0
        """
        cursor.execute("SELECT version FROM schema_version LIMIT 1")
        row = cursor.fetchone()
        return row[0] if row else 0

    @staticmethod
    def _set_schema_version(cursor, version: int):
        """设置 schema 版本号

        Args:
            cursor: 数据库游标
            version: 要设置的版本号
        """
        cursor.execute("DELETE FROM schema_version")
        cursor.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))

    @staticmethod
    def _migrate_v1(cursor):
        """Create API call history and its indexes."""

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS api_audit_logs (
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

        cursor.execute('CREATE INDEX IF NOT EXISTS idx_api_key ON api_audit_logs(api_key_masked)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_user_id ON api_audit_logs(user_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_request_time ON api_audit_logs(request_time)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_endpoint ON api_audit_logs(endpoint)')

    @staticmethod
    def _migrate_v2(cursor):
        if "wechat_webhook" not in {row[1] for row in cursor.execute("PRAGMA table_info(api_audit_logs)")}:
            cursor.execute("ALTER TABLE api_audit_logs ADD COLUMN wechat_webhook TEXT")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_wechat_webhook ON api_audit_logs(wechat_webhook)"
        )

    @staticmethod
    def _migrate_v3(cursor):
        """v3 迁移：新增 llm_usage 表，记录 LLM 调用 token 用量（按任务/阶段审计）

        每行对应一次 LLMClient.call() 调用，记录 prompt/completion/total token
        用量、耗时、所属任务 task_id 与处理阶段 stage。provider 未回报 usage 时
        仍写入一行（token 列记 NULL），并通过 usage_missing 标记，避免与确切
        0 token 混淆或静默丢弃。
        """
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                usage_missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_llm_usage_task_id ON llm_usage(task_id)'
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_llm_usage_created_at ON llm_usage(created_at)'
        )

    @staticmethod
    def _migrate_v4(cursor):
        """Create audit-owned immutable task metadata snapshots."""
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS task_audit_snapshots (
                task_id TEXT PRIMARY KEY,
                view_token TEXT,
                title TEXT,
                author TEXT,
                platform TEXT,
                status TEXT NOT NULL,
                calibration_status TEXT,
                summary_status TEXT,
                submitted_by TEXT,
                processing_options TEXT,
                completed_at TEXT,
                content_expired INTEGER NOT NULL DEFAULT 0,
                archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_task_id ON api_audit_logs(task_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_user_time "
            "ON api_audit_logs(user_id, request_time DESC)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_snapshot_platform ON task_audit_snapshots(platform)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_snapshot_author ON task_audit_snapshots(author)"
        )

    @staticmethod
    def _migrate_v5(cursor):
        """v5: task_audit_snapshots.chapters_status for chapter outline honesty model."""
        cursor.execute("PRAGMA table_info(task_audit_snapshots)")
        columns = [col[1] for col in cursor.fetchall()]
        if "chapters_status" not in columns:
            cursor.execute(
                "ALTER TABLE task_audit_snapshots ADD COLUMN chapters_status TEXT"
            )

    @staticmethod
    def _migrate_v6(cursor):
        """Persist task start time and allowlisted terminal observations."""
        cursor.execute("PRAGMA table_info(task_audit_snapshots)")
        columns = {row[1] for row in cursor.fetchall()}
        for column in ("created_at", "observability_json"):
            if column not in columns:
                cursor.execute(
                    f"ALTER TABLE task_audit_snapshots ADD COLUMN {column} TEXT"
                )

    @staticmethod
    def _ensure_llm_usage_nullable_tokens(cursor):
        """Relax NOT NULL on llm_usage token columns in place, keeping schema v6.

        Keeping schema_version at 6 avoids breaking external read-only reporters
        (scripts/task_observability_report.py accepts only versions 5 and 6 and
        already wraps SUM() in COALESCE(..., 0)) while letting existing
        databases store NULL for missing usage instead of folding it into 0.
        """
        token_columns = {"prompt_tokens", "completion_tokens", "total_tokens"}
        cursor.execute("PRAGMA table_xinfo(llm_usage)")
        columns = cursor.fetchall()
        if not any(col[1] in token_columns and col[3] != 0 for col in columns):
            return

        cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'llm_usage'"
        )
        table_sql_row = cursor.fetchone()
        table_sql = table_sql_row[0]
        create_sql, count = re.subn(
            r'^(CREATE\s+TABLE\s+)(?:"llm_usage"|`llm_usage`|\[llm_usage\]|llm_usage)',
            r'\1llm_usage_new', table_sql, count=1, flags=re.IGNORECASE,
        )
        if count != 1:
            raise ValueError("Unsupported llm_usage CREATE TABLE statement")
        for col in columns:
            if col[1] in token_columns and col[3]:
                pattern = rf'((?:"{col[1]}"|`{col[1]}`|\[{col[1]}\]|\b{col[1]}\b)\s+INTEGER\s+)NOT\s+NULL\b'
                create_sql, count = re.subn(pattern, r'\1', create_sql, count=1, flags=re.IGNORECASE)
                if count != 1:
                    raise ValueError(f"Unsupported token column definition: {col[1]}")
        cursor.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = 'llm_usage' AND sql IS NOT NULL"
        )
        existing_index_sqls = [row[0] for row in cursor.fetchall()]

        cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
            "AND tbl_name = 'llm_usage' AND sql IS NOT NULL"
        )
        trigger_sqls = [row[0] for row in cursor.fetchall()]
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'")
        old_seq = None
        if cursor.fetchone():
            cursor.execute("SELECT seq FROM sqlite_sequence WHERE name='llm_usage'")
            row = cursor.fetchone()
            old_seq = row[0] if row else None
        col_list = ", ".join('"' + col[1].replace('"', '""') + '"' for col in columns if col[6] == 0)
        copy_sql = f"INSERT INTO llm_usage_new ({col_list}) SELECT {col_list} FROM llm_usage"

        logger.info("执行 llm_usage 原地迁移: 将 token 列改为允许 NULL")
        savepoint = "llm_usage_nullable_migration"
        cursor.execute(f"SAVEPOINT {savepoint}")
        try:
            cursor.execute("DROP TABLE IF EXISTS llm_usage_new")
            cursor.execute(create_sql)
            cursor.execute(copy_sql)
            cursor.execute("DROP TABLE llm_usage")
            cursor.execute("ALTER TABLE llm_usage_new RENAME TO llm_usage")
            if old_seq is not None:
                cursor.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'llm_usage'", (old_seq,))
                if cursor.rowcount == 0:
                    cursor.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('llm_usage', ?)", (old_seq,))
            for trigger_sql in trigger_sqls:
                cursor.execute(trigger_sql)
            for index_sql in existing_index_sqls:
                cursor.execute(index_sql)
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_llm_usage_task_id ON llm_usage(task_id)'
            )
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_llm_usage_created_at ON llm_usage(created_at)'
            )
            cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise

    def archive_task_snapshot(self, task: Dict[str, Any]) -> None:
        """Idempotently copy task metadata without reviving revoked capabilities."""
        with self._get_cursor() as cursor:
            self.write_task_snapshot(cursor, task)

    @staticmethod
    def write_task_snapshot(
        cursor, task: Dict[str, Any], *, content_expired: bool = False
    ) -> None:
        """Archive on the caller's transaction without reviving revoked capabilities."""
        task_id = task.get("task_id")
        if not task_id:
            raise ValueError("task snapshot requires task_id")
        options = task.get("processing_options")
        if isinstance(options, str) and options:
            try:
                json.loads(options)
            except json.JSONDecodeError:
                logger.warning("Invalid processing_options JSON for task {}", task_id)
                options = None
        if options is not None and not isinstance(options, str):
            options = json.dumps(options, ensure_ascii=False, sort_keys=True)
        terminal = task.get("terminal_snapshot")
        if isinstance(terminal, str):
            try:
                terminal = json.loads(terminal)
            except json.JSONDecodeError:
                logger.warning("Invalid terminal_snapshot JSON for task {}", task_id)
                terminal = None
        if not isinstance(terminal, dict):
            terminal = {}
        result = terminal.get("result")
        if not isinstance(result, dict):
            result = {}
        observation = terminal.get("observability")
        if not isinstance(observation, dict):
            observation = {}
        allowed_stages = {
            "url_parse", "cache_check", "metadata", "download",
            "asr_wait", "transcription", "llm_processing",
        }
        observed_stages = {}
        raw_stages = observation.get("stages")
        if isinstance(raw_stages, dict):
            for stage, values in raw_stages.items():
                if stage not in allowed_stages or not isinstance(values, dict):
                    continue
                elapsed = values.get("elapsed_ms")
                count = values.get("count")
                successes = values.get("successes")
                failures = values.get("failures")
                if (
                    isinstance(elapsed, bool)
                    or not isinstance(elapsed, (int, float))
                    or not math.isfinite(elapsed)
                    or elapsed < 0
                    or not isinstance(count, int)
                    or isinstance(count, bool)
                    or count < 1
                    or not isinstance(successes, int)
                    or isinstance(successes, bool)
                    or not isinstance(failures, int)
                    or isinstance(failures, bool)
                    or successes < 0
                    or failures < 0
                    or successes + failures != count
                ):
                    continue
                observed_stages[stage] = {
                    "elapsed_ms": round(elapsed, 2),
                    "count": count,
                    "successes": successes,
                    "failures": failures,
                }
        allowlisted_observation = {}
        notes_status = result.get("notes_status")
        if isinstance(notes_status, str) and notes_status in {"generated", "failed"}:
            allowlisted_observation["notes_status"] = notes_status
        if observed_stages:
            allowlisted_observation["stages"] = observed_stages
        raw_counters = observation.get("counters")
        if isinstance(raw_counters, dict):
            observed_counters = {
                name: value
                for name, value in raw_counters.items()
                if name in {"cache_hit", "cache_hit_partial"}
                and isinstance(value, int)
                and not isinstance(value, bool)
                and value >= 0
            }
            if observed_counters:
                allowlisted_observation["counters"] = observed_counters
        observation_json = (
            json.dumps(allowlisted_observation, sort_keys=True)
            if allowlisted_observation
            else None
        )
        cursor.execute('''
            INSERT INTO task_audit_snapshots
            (task_id, view_token, title, author, platform, status,
             calibration_status, summary_status, chapters_status, submitted_by,
             processing_options, created_at, completed_at, observability_json,
             content_expired, archived_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(task_id) DO UPDATE SET
                view_token=CASE WHEN task_audit_snapshots.content_expired=1
                                THEN NULL ELSE excluded.view_token END,
                title=excluded.title,
                author=excluded.author,
                platform=excluded.platform,
                status=excluded.status,
                calibration_status=excluded.calibration_status,
                summary_status=excluded.summary_status,
                chapters_status=excluded.chapters_status,
                submitted_by=excluded.submitted_by,
                processing_options=excluded.processing_options,
                created_at=COALESCE(excluded.created_at, task_audit_snapshots.created_at),
                completed_at=excluded.completed_at,
                observability_json=COALESCE(excluded.observability_json, task_audit_snapshots.observability_json),
                content_expired=MAX(excluded.content_expired, task_audit_snapshots.content_expired),
                archived_at=CURRENT_TIMESTAMP
        ''', (
            task_id, None if content_expired else task.get("view_token"),
            task.get("title"), task.get("author"),
            task.get("platform"), task.get("status") or "unknown",
            task.get("calibration_status"), task.get("summary_status"),
            task.get("chapters_status"),
            task.get("submitted_by"), options, task.get("created_at"),
            task.get("completed_at"), observation_json, int(content_expired),
        ))

    def expire_task_snapshot(self, task_id: str) -> bool:
        """Revoke a snapshot's capability and report whether it was live."""
        with self._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_audit_snapshots "
                "SET view_token=NULL, content_expired=1 "
                "WHERE task_id=? AND COALESCE(content_expired, 0) = 0",
                (task_id,),
            )
            return cursor.rowcount > 0

    def get_task_snapshot(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._get_cursor() as cursor:
            cursor.execute(
                "SELECT * FROM task_audit_snapshots WHERE task_id=?", (task_id,)
            )
            row = cursor.fetchone()
            if row is None:
                return None
            columns = [description[0] for description in cursor.description]
        result = dict(zip(columns, row))
        if result.get("processing_options"):
            result["processing_options"] = json.loads(result["processing_options"])
        result["content_expired"] = bool(result["content_expired"])
        return result

    def _mask_api_key(self, api_key: str) -> str:
        """
        对API密钥进行脱敏处理

        Args:
            api_key: 原始API密钥

        Returns:
            str: 脱敏后的API密钥（保留前4位和后4位）
        """
        if not api_key or len(api_key) < 8:
            return "****"

        return f"{api_key[:4]}{'*' * (len(api_key) - 8)}{api_key[-4:]}"

    def log_api_call(self,
                     api_key: str,
                     user_id: Optional[str],
                     endpoint: str,
                     video_url: Optional[str] = None,
                     processing_time_ms: Optional[int] = None,
                     status_code: Optional[int] = None,
                     task_id: Optional[str] = None,
                     user_agent: Optional[str] = None,
                     remote_ip: Optional[str] = None,
                     wechat_webhook: Optional[str] = None) -> bool:
        """
        记录API调用日志

        Args:
            api_key: API密钥
            user_id: 用户ID
            endpoint: 请求端点
            video_url: 视频URL（可选）
            processing_time_ms: 处理耗时（毫秒）
            status_code: HTTP状态码
            task_id: 任务ID
            user_agent: 用户代理
            remote_ip: 客户端IP
            wechat_webhook: 任务提交时使用的通知 webhook 地址（可选）

        Returns:
            bool: 记录是否成功
        """
        try:
            api_key_masked = self._mask_api_key(api_key)

            with self._get_cursor() as cursor:
                cursor.execute('''
                    INSERT INTO api_audit_logs
                    (api_key_masked, user_id, endpoint, video_url, processing_time_ms,
                     status_code, task_id, user_agent, remote_ip, wechat_webhook)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    api_key_masked, user_id, endpoint, video_url, processing_time_ms,
                    status_code, task_id, user_agent, remote_ip, wechat_webhook
                ))

            logger.debug(f"API调用日志记录成功: {endpoint}, 用户: {user_id}")
            return True

        except Exception as e:
            logger.error(f"记录API调用日志失败: {str(e)}")
            return False

    def get_user_stats(self, user_id: str, days: int = 30) -> Dict[str, Any]:
        """
        获取指定用户的使用统计

        Args:
            user_id: 用户ID
            days: 统计天数，默认30天

        Returns:
            dict: 用户使用统计信息
        """
        try:
            # 使用 Python 计算截止日期，避免 SQL 格式化注入
            cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')

            with self._get_cursor() as cursor:
                # 查询指定天数内的统计数据
                cursor.execute('''
                    SELECT
                        COUNT(*) as total_calls,
                        COUNT(DISTINCT DATE(request_time)) as active_days,
                        AVG(processing_time_ms) as avg_processing_time,
                        MAX(request_time) as last_call_time,
                        MIN(request_time) as first_call_time
                    FROM api_audit_logs
                    WHERE user_id = ?
                    AND request_time >= ?
                ''', (user_id, cutoff_date))

                stats = cursor.fetchone()

                # 查询端点使用统计
                cursor.execute('''
                    SELECT endpoint, COUNT(*) as count
                    FROM api_audit_logs
                    WHERE user_id = ?
                    AND request_time >= ?
                    GROUP BY endpoint
                    ORDER BY count DESC
                ''', (user_id, cutoff_date))

                endpoint_stats = cursor.fetchall()

                # 查询状态码统计
                cursor.execute('''
                    SELECT status_code, COUNT(*) as count
                    FROM api_audit_logs
                    WHERE user_id = ?
                    AND request_time >= ?
                    AND status_code IS NOT NULL
                    GROUP BY status_code
                    ORDER BY count DESC
                ''', (user_id, cutoff_date))

                status_stats = cursor.fetchall()

            return {
                "user_id": user_id,
                "days": days,
                "total_calls": stats[0] if stats[0] else 0,
                "active_days": stats[1] if stats[1] else 0,
                "avg_processing_time_ms": round(stats[2], 2) if stats[2] else 0,
                "last_call_time": stats[3],
                "first_call_time": stats[4],
                "endpoint_stats": [{"endpoint": ep[0], "count": ep[1]} for ep in endpoint_stats],
                "status_stats": [{"status_code": st[0], "count": st[1]} for st in status_stats]
            }

        except Exception as e:
            logger.error(f"获取用户统计失败: {str(e)}")
            return {"error": str(e)}

    def get_all_users_stats(self, days: int = 30) -> List[Dict[str, Any]]:
        """
        获取所有用户的使用统计

        Args:
            days: 统计天数，默认30天

        Returns:
            list: 所有用户的使用统计列表
        """
        try:
            # 使用 Python 计算截止日期，避免 SQL 格式化注入
            cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')

            with self._get_cursor() as cursor:
                cursor.execute('''
                    SELECT DISTINCT user_id
                    FROM api_audit_logs
                    WHERE user_id IS NOT NULL
                    AND request_time >= ?
                ''', (cutoff_date,))

                user_ids = [row[0] for row in cursor.fetchall()]

            # 获取每个用户的统计（在锁外调用，避免死锁）
            all_stats = []
            for uid in user_ids:
                user_stats = self.get_user_stats(uid, days)
                if "error" not in user_stats:
                    all_stats.append(user_stats)

            return all_stats

        except Exception as e:
            logger.error(f"获取所有用户统计失败: {str(e)}")
            return []

    def get_recent_calls(self, user_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取最近的API调用记录

        Args:
            user_id: 用户ID，为空则获取所有用户的记录
            limit: 返回记录数量限制

        Returns:
            list: API调用记录列表
        """
        try:
            with self._get_cursor() as cursor:
                if user_id:
                    cursor.execute('''
                        SELECT api_key_masked, user_id, endpoint, video_url,
                               request_time, processing_time_ms, status_code,
                               task_id, user_agent, remote_ip
                        FROM api_audit_logs
                        WHERE user_id = ?
                        ORDER BY request_time DESC
                        LIMIT ?
                    ''', (user_id, limit))
                else:
                    cursor.execute('''
                        SELECT api_key_masked, user_id, endpoint, video_url,
                               request_time, processing_time_ms, status_code,
                               task_id, user_agent, remote_ip
                        FROM api_audit_logs
                        ORDER BY request_time DESC
                        LIMIT ?
                    ''', (limit,))

                rows = cursor.fetchall()

            calls = []
            for row in rows:
                calls.append({
                    "api_key_masked": row[0],
                    "user_id": row[1],
                    "endpoint": row[2],
                    "video_url": row[3],
                    "request_time": row[4],
                    "processing_time_ms": row[5],
                    "status_code": row[6],
                    "task_id": row[7],
                    "user_agent": row[8],
                    "remote_ip": row[9]
                })

            return calls

        except Exception as e:
            logger.error(f"获取最近API调用记录失败: {str(e)}")
            return []

    def cleanup_old_logs(self, days: int = 90) -> int:
        """
        清理指定天数之前的日志记录（api_audit_logs + llm_usage，同一 cutoff）

        llm_usage（schema v3 新增的 LLM token 用量审计表，见 usage_recorder.py）
        此前从未被任何清理逻辑覆盖——每次 LLM 调用都会插一行，配置了
        audit_log_retention_days 也拦不住它无限增长（codex-review R4 #3）。
        两张表的时间列都用同一个 `%Y-%m-%d %H:%M:%S` strftime 格式落库
        （见 log_api_call 的 request_time 与 usage_recorder.record 的
        created_at），因此直接复用同一个 cutoff_date，保持清理口径一致。

        Args:
            days: 保留天数，默认90天

        Returns:
            int: 删除的记录数量（两张表合计）
        """
        try:
            cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
            audit_deleted = 0
            usage_deleted = 0
            snapshots_deleted = 0

            # Bound every transaction to leave room for other main database writers.
            for table, time_column in (
                ("api_audit_logs", "request_time"),
                ("llm_usage", "created_at"),
            ):
                while True:
                    with self._get_cursor() as cursor:
                        cursor.execute(
                            f"DELETE FROM {table} WHERE id IN ("
                            f"SELECT id FROM {table} WHERE {time_column} < ? LIMIT 500)",
                            (cutoff_date,),
                        )
                        count = cursor.rowcount
                    if table == "api_audit_logs":
                        audit_deleted += count
                    else:
                        usage_deleted += count
                    if count < 500:
                        break

            # Standalone audit fixtures have no task table to establish that
            # an old snapshot is safe to remove.
            with self._get_cursor() as cursor:
                has_tasks = cursor.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_status'"
                ).fetchone() is not None
            while has_tasks:
                with self._get_cursor() as cursor:
                    cursor.execute('''
                        DELETE FROM task_audit_snapshots WHERE task_id IN (
                            SELECT s.task_id FROM task_audit_snapshots s
                            WHERE s.archived_at < ?
                              AND NOT EXISTS (SELECT 1 FROM task_status t WHERE t.task_id = s.task_id)
                            LIMIT 500
                        )
                    ''', (cutoff_date,))
                    count = cursor.rowcount
                snapshots_deleted += count
                if count < 500:
                    break

            deleted_count = audit_deleted + usage_deleted + snapshots_deleted
            logger.info(
                f"清理了 {audit_deleted} 条超过 {days} 天的审计日志记录、"
                f"{usage_deleted} 条超过 {days} 天的 LLM 用量记录、"
                f"{snapshots_deleted} 条无引用任务快照"
            )
            return deleted_count

        except Exception as e:
            logger.error(f"清理审计日志失败: {str(e)}")
            raise


# 全局审计日志记录器实例
_audit_logger = None
_audit_logger_lock = threading.Lock()


def get_audit_logger() -> AuditLogger:
    """
    获取全局审计日志记录器实例（单例模式）

    Returns:
        AuditLogger: 审计日志记录器实例
    """
    global _audit_logger

    if _audit_logger is None:
        with _audit_logger_lock:
            if _audit_logger is None:
                _audit_logger = AuditLogger()

    return _audit_logger
