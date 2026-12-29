"""SQLite schema creation and migration for :class:`CacheManager`."""

from ..utils.logging import AuditLogger, setup_logger

logger = setup_logger("cache_manager")


class _SchemaMixin:

    def _init_database(self):
        """初始化数据库表结构"""
        with self._get_cursor() as cursor:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS video_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT,
                    author TEXT,
                    description TEXT,
                    media_id TEXT NOT NULL,
                    use_speaker_recognition BOOLEAN NOT NULL DEFAULT 0,
                    files_loc TEXT NOT NULL,
                    lineage TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(platform, media_id, use_speaker_recognition)
                )
            ''')
            
            video_columns = {
                row[1] for row in cursor.execute("PRAGMA table_info(video_cache)")
            }
            if "lineage" not in video_columns:
                cursor.execute("ALTER TABLE video_cache ADD COLUMN lineage TEXT")
            cursor.execute("UPDATE video_cache SET lineage = files_loc WHERE lineage IS NULL")

            # 新增任务状态表
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS task_status (
                    task_id TEXT PRIMARY KEY,
                    view_token TEXT NOT NULL,
                    url TEXT NOT NULL,
                    download_url TEXT,
                    platform TEXT,
                    media_id TEXT,
                    use_speaker_recognition BOOLEAN DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress TEXT,
                    title TEXT,
                    author TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    cache_id INTEGER,
                    llm_config TEXT,
                    error_message TEXT,
                    processing_options TEXT,
                    submitted_by TEXT,
                    terminal_snapshot TEXT,
                    notify_targets TEXT,
                    FOREIGN KEY (cache_id) REFERENCES video_cache(id)
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS local_uploads (
                    upload_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    idempotency_created_at TEXT NOT NULL,
                    metadata_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('receiving', 'accepted')),
                    retention TEXT NOT NULL CHECK(retention IN ('30d', 'never')),
                    root_task_id TEXT UNIQUE,
                    media_id TEXT UNIQUE,
                    view_token TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    terminal_at TEXT,
                    expires_at TEXT,
                    revoked_at TEXT,
                    error_code TEXT,
                    filename TEXT,
                    source_url TEXT,
                    request_metadata TEXT NOT NULL DEFAULT '{}',
                    media_path TEXT,
                    byte_size INTEGER,
                    sha256 TEXT,
                    UNIQUE(owner_user_id, idempotency_key),
                    FOREIGN KEY(root_task_id) REFERENCES task_status(task_id)
                )
            ''')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_local_upload_view_token '
                'ON local_uploads(view_token)'
            )
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_local_upload_expiry '
                'ON local_uploads(retention, expires_at, revoked_at)'
            )
            upload_columns = {
                row[1] for row in cursor.execute("PRAGMA table_info(local_uploads)").fetchall()
            }
            for column, declaration in (
                ("filename", "TEXT"),
                ("source_url", "TEXT"),
                ("request_metadata", "TEXT NOT NULL DEFAULT '{}'"),
                ("media_path", "TEXT"),
                ("byte_size", "INTEGER"),
                ("sha256", "TEXT"),
                ("terminal_at", "TEXT"),
            ):
                if column not in upload_columns:
                    cursor.execute(
                        f"ALTER TABLE local_uploads ADD COLUMN {column} {declaration}"
                    )

            cursor.execute('''
                CREATE TRIGGER IF NOT EXISTS local_upload_revocation_write_once
                BEFORE UPDATE OF revoked_at ON local_uploads
                WHEN OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at
                BEGIN
                    SELECT RAISE(ABORT, 'local upload revocation is write-once');
                END
            ''')
            cursor.execute('''
                CREATE TRIGGER IF NOT EXISTS local_upload_terminal_clock_write_once
                BEFORE UPDATE OF terminal_at, expires_at ON local_uploads
                WHEN OLD.terminal_at IS NOT NULL AND (
                    NEW.terminal_at IS NOT OLD.terminal_at OR
                    NEW.expires_at IS NOT OLD.expires_at
                )
                BEGIN
                    SELECT RAISE(ABORT, 'local upload terminal clock is write-once');
                END
            ''')
            # 创建索引以提高查询性能
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_platform_media_id ON video_cache(platform, media_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_url ON video_cache(url)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_view_token ON task_status(view_token)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_status ON task_status(status)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_platform_media ON task_status(platform, media_id)')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS task_terminal_notifications (
                    task_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    error_message TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    notified_at TIMESTAMP,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    channel_sent TEXT
                )
            ''')
            cursor.execute(
                'CREATE INDEX IF NOT EXISTS idx_terminal_notifications_pending '
                'ON task_terminal_notifications(notified_at, attempts)'
            )

            # 一令牌一行的签发来源。写入只发生在 create_task 首次签发该
            # 令牌的那一刻（复用同一令牌的后续任务行不覆盖），读取只走
            # 这一行——分享页的来源因此不再依赖"事后从 task_status 反推
            # 签发行"，也就不再随兄弟行的增删而漂移。
            #
            # 来源保留至最后一个引用该令牌的任务行被清理。
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS view_token_issued_source (
                    view_token TEXT PRIMARY KEY,
                    issued_url TEXT NOT NULL,
                    issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
        # 执行数据库迁移
        self._migrate_database()
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            AuditLogger.init_schema(cursor)
            task_columns = {
                row[1] for row in cursor.execute("PRAGMA table_info(task_status)").fetchall()
            }
            if "completed_at" in task_columns:
                cursor.execute(
                    """UPDATE local_uploads
                   SET terminal_at = (
                           SELECT completed_at FROM task_status
                           WHERE task_id = local_uploads.root_task_id
                       ),
                       expires_at = CASE WHEN retention = '30d' THEN (
                           SELECT datetime(completed_at, '+30 days') FROM task_status
                           WHERE task_id = local_uploads.root_task_id
                       ) ELSE NULL END
                   WHERE terminal_at IS NULL AND root_task_id IN (
                       SELECT task_id FROM task_status
                       WHERE status IN ('success', 'failed') AND completed_at IS NOT NULL
                   )"""
                )

    def _migrate_database(self):
        """执行数据库迁移"""
        try:
            with self._get_cursor() as cursor:
                # 获取表的创建SQL语句
                cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='task_status'")
                result = cursor.fetchone()

                if not result:
                    logger.debug("task_status 表不存在，跳过迁移")
                    return

                table_sql = result[0]

                # 迁移1: 移除view_token UNIQUE约束
                # 注意：重建后的表结构里已经内联了当前全部已知列（见
                # _rebuild_task_status_table），但这里刻意不再 return——
                # 后续迁移2-5 的 PRAGMA 存在性检查本身是幂等的（列已存在则
                # 跳过 ALTER TABLE），让它们继续跑一遍是双重保险：即使未来
                # 有人往表里加新列却忘了同步更新重建逻辑，旧库升级也不会
                # 再次丢列。历史 bug：这里曾经 return，导致重建表跳过了
                # 之后新增的 calibration_status/summary_status 字段，老库
                # 升级后 LLM 完成时 UPDATE 报 "no such column"。
                if 'UNIQUE' in table_sql and 'view_token' in table_sql:
                    logger.info("检测到view_token UNIQUE约束，开始数据库迁移...")
                    self._rebuild_task_status_table(cursor)

                # 迁移2: 添加 llm_config 字段
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]

                if 'llm_config' not in columns:
                    logger.info("添加 llm_config 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN llm_config TEXT")
                    logger.info("llm_config 字段添加成功")

                # 迁移3: 添加 download_url 字段
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]

                if 'download_url' not in columns:
                    logger.info("添加 download_url 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN download_url TEXT")
                    logger.info("download_url 字段添加成功")

                # 迁移4: 添加 error_message 字段（失败原因持久化）
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]

                if 'error_message' not in columns:
                    logger.info("添加 error_message 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN error_message TEXT")
                    logger.info("error_message 字段添加成功")

                # 迁移5: 添加 calibration_status / summary_status 字段（诚实状态模型）
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]

                if 'calibration_status' not in columns:
                    logger.info("添加 calibration_status 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN calibration_status TEXT")
                    logger.info("calibration_status 字段添加成功")

                if 'summary_status' not in columns:
                    logger.info("添加 summary_status 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN summary_status TEXT")
                    logger.info("summary_status 字段添加成功")

                # 迁移5.5: 详细笔记生成进度（nullable JSON object）。
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]
                if 'progress' not in columns:
                    logger.info("Adding progress field to task_status table...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN progress TEXT")
                    logger.info("progress field added successfully")

                # 迁移6: 每次请求自己的规范化选项、提交者与不可变终态快照。
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]
                for column in ("processing_options", "submitted_by", "terminal_snapshot"):
                    if column not in columns:
                        cursor.execute(f"ALTER TABLE task_status ADD COLUMN {column} TEXT")

                # 迁移7: 章节梗概诚实状态（ChaptersStatus）镜像列，供 history 透出。
                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]
                if 'chapters_status' not in columns:
                    logger.info("添加 chapters_status 字段到 task_status 表...")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN chapters_status TEXT")
                    logger.info("chapters_status 字段添加成功")

                cursor.execute("PRAGMA table_info(task_status)")
                columns = [col[1] for col in cursor.fetchall()]
                if 'notify_targets' not in columns:
                    logger.info("Adding notify_targets field to task_status table")
                    cursor.execute("ALTER TABLE task_status ADD COLUMN notify_targets TEXT")

                cursor.execute("PRAGMA table_info(task_terminal_notifications)")
                tn_columns = [col[1] for col in cursor.fetchall()]
                if "channel_sent" not in tn_columns:
                    cursor.execute(
                        "ALTER TABLE task_terminal_notifications ADD COLUMN channel_sent TEXT"
                    )

                # Run the legacy source backfill once, in the same transaction as its marker.
                cursor.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
                cursor.execute("SELECT 1 FROM schema_migrations WHERE name = 'issued_source_backfill'")
                if cursor.fetchone() is None:
                    cursor.execute(
                        """INSERT OR IGNORE INTO view_token_issued_source (view_token, issued_url)
                           SELECT token_row.view_token, COALESCE(token_row.url, '')
                           FROM task_status AS token_row
                           JOIN (SELECT view_token, MIN(rowid) AS first_rowid FROM task_status
                                 WHERE view_token IS NOT NULL AND view_token != ''
                                 GROUP BY view_token) AS first_row
                           ON first_row.view_token = token_row.view_token
                           AND first_row.first_rowid = token_row.rowid"""
                    )
                    cursor.execute("INSERT INTO schema_migrations VALUES ('issued_source_backfill')")

                if all(c in columns for c in ('calibration_status', 'summary_status', 'error_message')):
                    logger.debug("数据库结构正常，无需迁移")

        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")
            raise

    def _rebuild_task_status_table(self, cursor):
        """重建 task_status 表（用于移除 UNIQUE 约束）"""
        foreign_keys_enabled = bool(
            cursor.execute("PRAGMA foreign_keys").fetchone()[0]
        )
        if foreign_keys_enabled:
            # _migrate_database() 在调用这里之前只执行 SELECT，连接尚未开启
            # 事务，因此可以在 DROP TABLE 前真正关闭外键约束。
            cursor.execute("PRAGMA foreign_keys = OFF")

        try:
            # 备份现有数据
            cursor.execute("SELECT * FROM task_status")
            existing_data = cursor.fetchall()

            # 获取原表列数
            cursor.execute("PRAGMA table_info(task_status)")
            old_columns = cursor.fetchall()
            old_column_count = len(old_columns)

            # 删除旧表
            cursor.execute("DROP TABLE task_status")

            # 重新创建表：直接内联当前全部已知列（llm_config/download_url/
            # error_message/calibration_status/summary_status），而不是只建出
            # 迁移1当时存在的那几列再指望后续迁移补齐——见 _migrate_database()
            # 里放弃提前 return 的注释，这里是同一个修复的另一半：两处任何一处
            # 单独修都不足以根治"旧库升级丢新列"的问题。
            cursor.execute('''
                CREATE TABLE task_status (
                    task_id TEXT PRIMARY KEY,
                    view_token TEXT NOT NULL,
                    url TEXT NOT NULL,
                    download_url TEXT,
                    platform TEXT,
                    media_id TEXT,
                    use_speaker_recognition BOOLEAN DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress TEXT,
                    title TEXT,
                    author TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    cache_id INTEGER,
                    llm_config TEXT,
                    error_message TEXT,
                    calibration_status TEXT,
                    summary_status TEXT,
                    chapters_status TEXT,
                    processing_options TEXT,
                    submitted_by TEXT,
                    terminal_snapshot TEXT,
                    notify_targets TEXT,
                    FOREIGN KEY (cache_id) REFERENCES video_cache(id)
                )
            ''')

            # 重新创建索引
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_view_token ON task_status(view_token)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_status ON task_status(status)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_task_platform_media ON task_status(platform, media_id)')

            # 恢复数据（处理列数差异）
            old_column_names = [col[1] for col in old_columns]
            for row in existing_data:
                row_data = list(row)
                row_map = {name: row_data[idx] for idx, name in enumerate(old_column_names)}

                new_row_data = [
                    row_map.get("task_id"),
                    row_map.get("view_token"),
                    row_map.get("url"),
                    row_map.get("download_url"),
                    row_map.get("platform"),
                    row_map.get("media_id"),
                    row_map.get("use_speaker_recognition"),
                    row_map.get("status"),
                    row_map.get("progress"),
                    row_map.get("title"),
                    row_map.get("author"),
                    row_map.get("created_at"),
                    row_map.get("completed_at"),
                    row_map.get("cache_id"),
                    row_map.get("llm_config"),
                    row_map.get("error_message"),
                    row_map.get("calibration_status"),
                    row_map.get("summary_status"),
                    row_map.get("chapters_status"),
                    row_map.get("processing_options"),
                    row_map.get("submitted_by"),
                    row_map.get("terminal_snapshot"),
                    row_map.get("notify_targets"),
                ]

                cursor.execute('''
                    INSERT INTO task_status
                    (task_id, view_token, url, download_url, platform, media_id, use_speaker_recognition,
                     status, progress, title, author, created_at, completed_at, cache_id, llm_config,
                     error_message, calibration_status, summary_status, chapters_status,
                     processing_options, submitted_by, terminal_snapshot, notify_targets)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', new_row_data)

            logger.info(f"数据库迁移完成，恢复了 {len(existing_data)} 条记录")
            if foreign_keys_enabled:
                # INSERT 会开启隐式事务；先提交，下面的 PRAGMA=ON 才能在
                # 事务外生效。后续迁移仍由外层 _get_cursor() 单独管理事务。
                cursor.connection.commit()
        except Exception:
            if foreign_keys_enabled:
                # 与成功路径对称，先结束事务，确保 finally 能恢复 PRAGMA。
                cursor.connection.rollback()
            raise
        finally:
            if foreign_keys_enabled:
                cursor.execute("PRAGMA foreign_keys = ON")
