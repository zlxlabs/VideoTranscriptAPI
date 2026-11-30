import os
import json
import hashlib
import sqlite3
import datetime
import uuid
import secrets
import shutil
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple, Union, Callable, Collection
from contextlib import contextmanager
import threading
import time
from ..utils.logging import setup_logger
from ..utils.task_status import TaskStatus
from ..llm.prompts.schemas.speaker_mapping import SPEAKER_MAPPING_SCHEMA_VERSION
from .variant_isolation import CacheGenerationMismatch, resolve_variant_artifact_dir

logger = setup_logger("cache_manager")


# 运行期对账宽限期（本地 codex review 第 12 轮 P1 发现 c）：进程内在途
# 任务登记表（RuntimeContext.inflight_registry）是主要保护——只要任务
# 仍在登记表里，不论运行多久都不会被 CacheManager.
# reconcile_runtime_orphaned_tasks 误杀，这是比下面的时间阈值更强的
# 保护。时间宽限只是第二道保险，专门兜住"队列拒绝后补写 failed 本身
# 也失败"这类登记表覆盖不到的缝隙（见 api/routes/tasks.py 两处 503
# 分支里 update_task_status 失败时的兜底日志）——这次清理写入本身失败
# 后，任务行会永久停留在非终态，且不属于 aclose() 关闭清算或启动孤儿
# 恢复覆盖的任一触发时机（两者只在重启/关闭时点各触发一次，服务持续
# 运行期间无人再看这行）。
#
# 取值依据：单任务全流程最坏情况下依次经过的各阶段超时之和——download
# （storage.timeout=300s）+ FunASR 说话人识别 ASR 阶段
# （funasr_spk_server.total_timeout=3600s，"跨所有 phase/retry 的硬
# 上限"，见 config/config.example.jsonc）+ LLM 校对/总结/说话人推断
# 三个阶段（各自 total_timeout=300s）≈ 4800s（80 分钟）。取整到
# 5400s（90 分钟）留出余量，宽限期取其 2 倍。
MAX_EXPECTED_TASK_DURATION_SECONDS = 5400
RUNTIME_RECONCILE_GRACE_SECONDS = 2 * MAX_EXPECTED_TASK_DURATION_SECONDS

# 清算路径 SQLite 连接的默认 busy_timeout（毫秒，本地 codex review 第
# 12 轮 P2 发现 e）：匹配 CacheManager._get_connection() 里 sqlite3.
# connect() 沿用的模块默认值 timeout=5.0（未显式传入 timeout 参数）。
# _fail_non_terminal_tasks 的清算专属 busy_timeout 收窄结束后，用这个
# 值把当前线程连接的 busy_timeout 还原，避免这个连接后续被同一线程挪
# 作他用（如该线程恰好也是某个 asyncio.to_thread 调用复用的默认执行
# 器线程）时继续沿用一份被收紧过的短 busy_timeout。
_DEFAULT_SQLITE_BUSY_TIMEOUT_MS = 5000

# 清算路径 busy_timeout 下限（毫秒，本地 codex review 第 12 轮 P2 发现
# e）：剩余预算换算成毫秒后可能只有个位数甚至 0——此时任何锁竞争都会让
# SQLite 立即返回 SQLITE_BUSY，即便真实持锁时间只需要再等几毫秒就会
# 释放。用一个小的下限换取更高的成功率，代价是最坏情况下单次调用可能
# 比"严格剩余预算"多阻塞这个下限的量——量级是毫秒，不会明显破坏
# aclose() 秒级的整体有界性承诺。
_SHUTDOWN_DRAIN_MIN_BUSY_TIMEOUT_MS = 50

# 周期清理（cleanup_old_cache）逐条抢占媒体锁的最长等待秒数（U1，PR3 review
# hardening）：写者（llm_ops._save_llm_results / CacheManager.save_llm_status）
# 持有 media_lock 的范围只覆盖磁盘 I/O 本身（判断分层缓存是否已存在 -> 写文件
# -> 合并落盘 llm_status.json），不包含耗时的 LLM API 调用（那部分发生在拿锁
# 之前）——量级是毫秒到低个位数秒。取与 _DEFAULT_SQLITE_BUSY_TIMEOUT_MS 相同
# 量级的 5 秒上限：真等满说明存在异常阻塞，跳过这一条留给下一轮周期清理重试，
# 避免单条记录卡死整个清理任务（媒体锁不可用时的降级策略见 cleanup_old_cache）。
_CLEANUP_MEDIA_LOCK_TIMEOUT_SECONDS = 5.0

# Generation layers judged by artifact_provenance.language.
# Calibration is intentionally absent: language mismatch must not rerun it.
# Values are (get_cache payload key or None, on-disk filename).
_GENERATION_LAYER_FILES = {
    "summary": ("llm_summary", "llm_summary.txt"),
    "notes": ("llm_notes", "llm_notes.txt"),
    "chapters": ("llm_chapters", "llm_chapters.json"),
}


def generation_layer_language(layer_record: Any) -> str:
    """Return the language stamped on a provenance layer record.

    A missing or empty ``language`` field is treated as ``zh-CN`` so legacy
    artifacts keep their original Chinese meaning without a migration.
    """
    if not isinstance(layer_record, dict):
        return "zh-CN"
    language = layer_record.get("language")
    if not isinstance(language, str) or not language:
        return "zh-CN"
    return language


def language_mismatched_generation_layers(
    cache_data: Optional[Dict[str, Any]],
    current_language: Optional[str] = None,
) -> List[Tuple[str, str, str]]:
    """Return ``(layer, old_language, new_language)`` for generation layers to redo.

    A layer is a candidate when its payload is in ``cache_data``, its file
    exists on disk, or it already has a provenance record. Missing language is
    treated as zh-CN. Calibration is never included. Does not mutate cache_data:
    view pages keep showing the old-language artifact until it is regenerated.
    """
    from ..i18n import get_language

    if current_language is None:
        current_language = get_language()
    if not isinstance(cache_data, dict):
        return []
    status = cache_data.get("llm_status")
    layers: Dict[str, Any] = {}
    if isinstance(status, dict):
        provenance = status.get("artifact_provenance")
        if (
            isinstance(provenance, dict)
            and provenance.get("schema_version") == "artifact-provenance-v1"
            and isinstance(provenance.get("layers"), dict)
        ):
            layers = provenance["layers"]
    cache_path = Path(cache_data["file_path"]) if cache_data.get("file_path") else None
    mismatches: List[Tuple[str, str, str]] = []
    for layer_name, (cache_key, filename) in _GENERATION_LAYER_FILES.items():
        in_payload = cache_key is not None and cache_key in cache_data
        on_disk = bool(cache_path and (cache_path / filename).exists())
        record = layers.get(layer_name)
        if not in_payload and not on_disk and not isinstance(record, dict):
            continue
        old_language = generation_layer_language(record)
        if old_language != current_language:
            mismatches.append((layer_name, old_language, current_language))
    return mismatches


class CacheManager:
    """
    管理视频转录缓存的类
    使用 SQLite 数据库存储元数据，文件系统存储实际内容
    """

    # 从多条同源 task_status 记录中挑选"最合适"一条时共用的 ORDER BY 排序表达式。
    # 排序策略分三段，不穷举具体状态值，避免状态机演进（新增状态）时腐化：
    # - success 永远最高优先级（优先返回成功完成的任务）
    # - failed 永远垫底，避免旧的失败记录掩盖同一 key（view_token / url /
    #   (platform, media_id)）下更新的、仍在处理中（queued/processing/
    #   calibrating 等）或已成功的任务
    # - 其余任何状态（不管是当前已知的还是未来新增的）统一排在中间优先级，
    #   组内按 created_at DESC 排序，返回最新的一条
    # 被 get_task_by_view_token / get_existing_task_by_url /
    # get_existing_task_by_media 三处共用：这段排序逻辑已经因为各自维护
    # 独立字面量 SQL 而漏改过两次（遗漏 calibrating 分支），提取成单一
    # 常量后，状态机再演进只需改这一处。
    _TASK_STATUS_PRIORITY_ORDER_BY = (
        "CASE WHEN status = 'success' THEN 0 "
        "WHEN status = 'failed' THEN 2 "
        "ELSE 1 END, created_at DESC"
    )

    # Z3（PR3 review hardening 本轮）：save_cache 在“建新行”场景（该
    # (platform, media_id) 当前完全没有任何存活的 video_cache 行）写入前
    # 需要清理的已知产物文件名清单——Y5 把 rmtree 失败留下的目录当无害
    # 孤儿，但目录路径由 platform/年月/media_id 确定性生成，会被后续同一
    # (platform, media_id) 的请求原样复用；若不清理，残留的旧格式转录/
    # LLM/说话人产物会被新行意外读到，新旧内容混用。与各写侧方法（
    # save_cache 自身 / save_llm_status / save_speaker_mapping）实际落盘
    # 的文件名字面量保持一致——做减法，不新增独立的命名常量模块。
    _KNOWN_ARTIFACT_FILENAMES = (
        "transcript_funasr.json",
        "transcript_capswriter.txt",
        "transcript_capswriter.json",
        "llm_calibrated.txt",
        "llm_summary.txt",
        "llm_notes.txt",
        "llm_status.json",
        "llm_processed.json",
        "llm_chapters.json",
        "speaker_mapping.json",
    )

    def __init__(self, cache_dir: str = "./data/cache", db_path: str = None):
        """
        初始化缓存管理器
        
        Args:
            cache_dir: 缓存文件目录
            db_path: SQLite 数据库路径，默认为 cache_dir/cache.db
        """
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        
        if db_path is None:
            self.db_path = self.cache_dir / "cache.db"
        else:
            self.db_path = Path(db_path)
            
        # 使用线程本地存储来管理数据库连接
        self._local = threading.local()
        self.audit_logger = None

        # 按 (platform, media_id) 粒度的进程内锁池，保护缓存产物（llm_status.json
        # 的读-改-写，以及分层缓存"层是否已存在"的判定 + 写入，见 media_lock()
        # 文档）不被跨任务并发踩踏。用 RLock 而不是 Lock：调用方（例如
        # llm_ops._save_llm_results）可能持锁写入产物后，内部再调用本类的
        # save_llm_status()，其内部也会请求同一把锁——同一线程必须能重入，
        # 否则会自锁死锁。
        # 懒创建 + 引用计数弹出，实现模式与 api/context.py 的 task_lock 池
        # 一致，但弹出判断改用引用计数而非"释放后检查 locked()"——后者存在
        # 生命周期竞态（codex-review R3 #2）：等待线程已经从字典里取出锁
        # 对象、但还未真正调用 acquire() 的窗口内，持有者释放锁后见
        # `not lock.locked()`（此时确实没人持有）就把锁从字典弹出；第三个
        # 线程随后为同一个 key 新建一把不同的锁对象，导致等待线程（仍持有
        # 旧锁对象的引用）和第三个线程（持有新锁对象）可以同时进入本应互斥
        # 的临界区。引用计数在"从字典取出锁对象"的同一个 guard 临界区内
        # +1（严格早于 acquire()，因此不存在"已取到对象但计数未体现"的
        # 窗口），释放锁之后再 -1，归零才真正弹出，从根上消除这个窗口。
        # 注：threading.RLock 在本项目所用 Python 版本上没有 locked() 方法，
        # 这也是弹出判断必须用引用计数、不能用 locked() 的另一个原因。
        self._media_locks: Dict[str, threading.RLock] = {}
        self._media_lock_refcounts: Dict[str, int] = {}
        self._media_locks_guard = threading.Lock()
        self._terminal_archive_lock = threading.RLock()

        # 初始化数据库
        self._init_database()
        
    def _get_connection(self) -> sqlite3.Connection:
        """获取当前线程的数据库连接"""
        if not hasattr(self._local, 'connection'):
            self._local.connection = sqlite3.connect(str(self.db_path))
            self._local.connection.row_factory = sqlite3.Row
            # 启用 WAL 模式提升并发读写性能
            try:
                self._local.connection.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                logger.warning("WAL mode not supported, using default journal mode")
        return self._local.connection

    def terminal_archive_lock(self):
        """Serialize audit repair with expire-and-delete cleanup transitions."""
        return self._terminal_archive_lock
        
    @contextmanager
    def _get_cursor(self):
        """获取数据库游标的上下文管理器"""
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

    def _apply_connection_busy_timeout_ms(self, timeout_ms: int) -> None:
        """在当前线程的连接上设置 busy_timeout（毫秒，本地 codex review 第
        12 轮 P2 发现 e）。

        只在清算路径（_fail_non_terminal_tasks 收到显式 deadline_seconds
        时）调用，把 SQLite 锁竞争的最大等待时间收窄到调用方实际剩余的
        关闭预算，取代连接默认继承自 sqlite3.connect() 的 timeout=5.0（见
        _DEFAULT_SQLITE_BUSY_TIMEOUT_MS 的说明）——否则单次锁竞争最坏可以
        真的等满 5s，与调用方声明的（通常小得多的）deadline_seconds 脱节。

        PRAGMA busy_timeout 不支持 sqlite3 模块的 `?` 参数绑定占位符
        （PRAGMA 语句本身的语法限制，绑定参数会报语法错误），这里直接拼
        接整数字面量——timeout_ms 永远来自内部计算（剩余关闭预算换算、
        或还原用的默认值常量），不接受外部输入，不存在注入风险。直接在
        connection 上 execute（不经过 _get_cursor()）：PRAGMA 不是需要
        commit/rollback 包裹的普通数据修改语句，没必要套用那层事务化的
        上下文管理器。
        """
        timeout_ms = max(0, int(timeout_ms))
        self._get_connection().execute(f"PRAGMA busy_timeout = {timeout_ms}")

    def _shutdown_drain_busy_timeout_ms(self, deadline: float) -> int:
        """把 deadline（monotonic 绝对时间）换算成"剩余预算，钳制到下限"
        的 busy_timeout 毫秒数，供 _apply_connection_busy_timeout_ms 使用
        （本地 codex review 第 12 轮 P2 发现 e，下限依据见
        _SHUTDOWN_DRAIN_MIN_BUSY_TIMEOUT_MS 上方的说明）。"""
        remaining_seconds = max(0.0, deadline - time.monotonic())
        return max(
            _SHUTDOWN_DRAIN_MIN_BUSY_TIMEOUT_MS, int(remaining_seconds * 1000)
        )

            
    @contextmanager
    def media_lock(self, platform: str, media_id: str, timeout: Optional[float] = None):
        """按 (platform, media_id) 粒度加锁的上下文管理器（公开 API）。

        用于保护同一媒体的缓存产物读-改-写不被并发任务踩踏——task_lock
        （api/context.py）是按 task_id 加锁的，锁不住"两个不同 task_id、
        但操作同一份媒体缓存"这种跨任务场景。两类已知场景：

        1. llm_status.json 的读-改-写（本类内部使用，见 save_llm_status）：
           例如一个任务只补校对、另一个任务只补总结，二者并发调用
           save_llm_status 时若无锁，读-改-写语义下后写者会用自己读到的
           旧快照覆盖先写者刚写入的字段。
        2. 分层缓存"层是否已存在"的判定与写入（llm_ops._save_llm_results
           使用，见该函数文档，codex-review R3 #1）：任务 A 请求的处理
           深度不含某一层，需要靠"该层此前是否已存在"决定是否抑制写入；
           这个判定 + 写入必须与另一个并发任务对同一层的真实写入互斥，
           否则 A 会拿着写入前拍下的旧快照，在写入前那一刻把已经被写入
           的真实产物覆盖掉。

        公开为 media_lock（而非内部私有方法）供 llm_ops 等上层模块直接
        使用，把"判定 -> 写入 -> 合并状态"整段纳入同一把锁的保护范围。

        用 RLock：调用方可能已经持有这把锁（例如 llm_ops._save_llm_results
        持锁写入产物后，最终会调用本类的 save_llm_status，其内部也会请求
        同一把锁）——RLock 允许同一线程重入，避免这种调用链自锁死锁。

        实现模式与 api/context.py 的 task_lock 基本一致：懒创建锁对象，
        用守护锁保护锁字典本身的读写；弹出判断用引用计数（而非释放后检查
        locked()，该写法有生命周期竞态——等待线程可能已从字典取到锁对象、
        但尚未 acquire 时，持有者释放并见"当前无人持有"就弹出，导致后续
        线程新建另一把锁对象、与仍在等待的线程各持一把锁同时进入临界区，
        codex-review R3 #2 已修复），归零才真正从字典弹出，避免锁池随
        媒体数量无限增长。

        Args:
            timeout: 拿锁的最长等待秒数（U1，PR3 review hardening 新增）。
                None（默认）沿用原有行为——无限阻塞直到拿到锁，是当前全部既有
                调用方（llm_ops._save_llm_results、save_llm_status 等）的既有
                语义，不受影响。传入非 None 值且超时未拿到锁时抛出
                TimeoutError，调用方可捕获后放弃本次操作（例如
                cleanup_old_cache 跳过这条记录，留给下一轮周期清理重试）。
        """
        key = f"{platform}:{media_id}"
        with self._media_locks_guard:
            lock = self._media_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._media_locks[key] = lock
                self._media_lock_refcounts[key] = 0
            # 计数必须在这个 guard 临界区内完成，且严格早于下面的
            # lock.acquire()：这样任何"晚到但已经拿到锁对象引用"的线程都
            # 会先把自己算进计数，持有者释放时才能看到这个意向，不会误判
            # 锁已空闲。
            self._media_lock_refcounts[key] += 1
        # acquire(timeout=None) 等价于 acquire()（无限阻塞），与原有行为完全
        # 一致；acquire(timeout=非负数) 是 threading.RLock 的标准接口，超时
        # 未拿到锁返回 False，不抛异常。
        acquired = lock.acquire(timeout=timeout if timeout is not None else -1)
        if not acquired:
            # 拿锁失败：上面已经把引用计数 +1（严格早于 acquire()，见上方
            # 计数窗口的说明），这里必须原样回退，否则这把锁永远无法从字典
            # 弹出，等价于每次超时都泄漏一个锁池条目。
            with self._media_locks_guard:
                self._media_lock_refcounts[key] -= 1
                if self._media_lock_refcounts[key] <= 0:
                    self._media_locks.pop(key, None)
                    self._media_lock_refcounts.pop(key, None)
            raise TimeoutError(
                f"media_lock timeout after {timeout}s waiting for {key}"
            )
        try:
            yield
        finally:
            lock.release()
            with self._media_locks_guard:
                self._media_lock_refcounts[key] -= 1
                if self._media_lock_refcounts[key] <= 0:
                    self._media_locks.pop(key, None)
                    self._media_lock_refcounts.pop(key, None)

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
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(platform, media_id, use_speaker_recognition)
                )
            ''')
            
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
            
        # 执行数据库迁移
        self._migrate_database()
        with self._get_cursor() as cursor:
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

                if all(c in columns for c in ('calibration_status', 'summary_status', 'error_message')):
                    logger.debug("数据库结构正常，无需迁移")

        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")
            raise

    def _rebuild_task_status_table(self, cursor):
        """重建 task_status 表（用于移除 UNIQUE 约束）"""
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
            
    _UPLOAD_IDEMPOTENCY_WINDOW = datetime.timedelta(hours=24)
    _UPLOAD_KEY_FUTURE_SKEW = datetime.timedelta(minutes=5)

    @staticmethod
    def _upload_key_timestamp(idempotency_key: str) -> datetime.datetime:
        """Parse the producer key `<UTC epoch ms>-<UUID>` without accepting aliases."""
        if not isinstance(idempotency_key, str) or "-" not in idempotency_key:
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>")
        epoch_text, uuid_text = idempotency_key.split("-", 1)
        if len(epoch_text) != 13 or not epoch_text.isascii() or not epoch_text.isdigit():
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>")
        try:
            parsed_uuid = uuid.UUID(uuid_text)
        except ValueError as exc:
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>") from exc
        if str(parsed_uuid) != uuid_text.lower():
            raise ValueError("idempotency key must use canonical UUID text")
        return datetime.datetime.fromtimestamp(
            int(epoch_text) / 1000, tz=datetime.timezone.utc
        )

    @classmethod
    def _validate_upload_key_window(
        cls, idempotency_key: str, now: datetime.datetime
    ) -> datetime.datetime:
        created_at = cls._upload_key_timestamp(idempotency_key)
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now = now.astimezone(datetime.timezone.utc)
        if created_at > now + cls._UPLOAD_KEY_FUTURE_SKEW:
            raise ValueError("idempotency key exceeds allowed clock skew")
        if now - created_at >= cls._UPLOAD_IDEMPOTENCY_WINDOW:
            raise ValueError("idempotency key is outside the 24-hour acceptance window")
        return created_at

    @staticmethod
    def _utc_sql_timestamp(value: datetime.datetime) -> str:
        if value.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware")
        return value.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def register_local_upload(
        self,
        *,
        owner_user_id: str,
        idempotency_key: str,
        retention: str,
        intent_metadata: Optional[Dict[str, Any]] = None,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Persist one owner's upload intent in cache.db; this does not receive media."""
        if not isinstance(owner_user_id, str) or not owner_user_id.strip():
            raise ValueError("owner_user_id must be non-empty")
        if retention not in {"30d", "never"}:
            raise ValueError("retention must be '30d' or 'never'")
        canonical_metadata = json.dumps(
            {"retention": retention, "metadata": intent_metadata or {}},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        metadata_fingerprint = hashlib.sha256(canonical_metadata.encode("utf-8")).hexdigest()
        now = now or datetime.datetime.now(datetime.timezone.utc)
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT * FROM local_uploads WHERE owner_user_id = ? AND idempotency_key = ?",
                (owner_user_id, idempotency_key),
            )
            existing = cursor.fetchone()
            if existing is not None:
                record = dict(existing)
                if record["metadata_fingerprint"] != metadata_fingerprint:
                    raise ValueError("idempotency key metadata conflicts with recorded intent")
                record["_created"] = False
                return record
            created_at = self._validate_upload_key_window(idempotency_key, now)
            upload_id = f"upload_{uuid.uuid4().hex}"
            cursor.execute(
                """INSERT INTO local_uploads
                   (upload_id, owner_user_id, idempotency_key, idempotency_created_at,
                    metadata_fingerprint, state, retention, created_at)
                   VALUES (?, ?, ?, ?, ?, 'receiving', ?, ?)""",
                (
                    upload_id,
                    owner_user_id,
                    idempotency_key,
                    self._utc_sql_timestamp(created_at),
                    metadata_fingerprint,
                    retention,
                    self._utc_sql_timestamp(now),
                ),
            )
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            record = dict(cursor.fetchone())
            record["_created"] = True
            return record

    def set_local_upload_receiving_path(self, upload_id: str, media_path: str) -> None:
        with self._get_cursor() as cursor:
            cursor.execute(
                """UPDATE local_uploads SET media_path = ?
                   WHERE upload_id = ? AND state = 'receiving' AND root_task_id IS NULL""",
                (media_path, upload_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("local upload is not in receiving state")

    def cleanup_expired_local_upload_receiving(
        self, temp_dir: str, *, now: Optional[datetime.datetime] = None
    ) -> int:
        """Retire receiving-only idempotency records after their key window."""
        now = now or datetime.datetime.now(datetime.timezone.utc)
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now = now.astimezone(datetime.timezone.utc)
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT upload_id, idempotency_key, media_path
                   FROM local_uploads WHERE state = 'receiving'"""
            )
            candidates = [dict(row) for row in cursor.fetchall()]

        expired = [
            row for row in candidates
            if now >= self._upload_key_timestamp(row["idempotency_key"])
            + self._UPLOAD_IDEMPOTENCY_WINDOW
        ]
        base_dir = Path(temp_dir).resolve()
        for row in expired:
            if row["media_path"]:
                media_path = Path(row["media_path"])
                resolved_path = media_path.resolve()
                if not resolved_path.is_relative_to(base_dir):
                    raise ValueError("receiving upload media path escaped configured temp directory")
                if media_path.exists() and not media_path.is_file():
                    raise ValueError("receiving upload media mapping is not a file")

        deleted = 0
        for row in expired:
            retired_path = None
            with self._get_cursor() as cursor:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    """SELECT state, idempotency_key, media_path FROM local_uploads
                       WHERE upload_id = ?""",
                    (row["upload_id"],),
                )
                current = cursor.fetchone()
                if (
                    current is not None
                    and current["state"] == "receiving"
                    and current["media_path"] == row["media_path"]
                    and now >= self._upload_key_timestamp(current["idempotency_key"])
                    + self._UPLOAD_IDEMPOTENCY_WINDOW
                ):
                    cursor.execute(
                        "DELETE FROM local_uploads WHERE upload_id = ? AND state = 'receiving'",
                        (row["upload_id"],),
                    )
                    row_deleted = cursor.rowcount
                    deleted += row_deleted
                    if row_deleted:
                        retired_path = current["media_path"]
            if retired_path:
                Path(retired_path).unlink(missing_ok=True)
        return deleted

    def accept_local_upload(
        self,
        upload_id: str,
        *,
        media_id: str,
        title: Optional[str] = None,
        processing_options: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        filename: Optional[str] = None,
        source_url: Optional[str] = None,
        request_metadata: Optional[Dict[str, Any]] = None,
        media_path: Optional[str] = None,
        byte_size: Optional[int] = None,
        sha256: Optional[str] = None,
        notification_webhooks: Optional[Dict[str, Any]] = None,
        notify_targets: Optional[Dict[str, str]] = None,
        enqueue: Optional[Callable[[Dict[str, Any]], None]] = None,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Create root/admission and optionally hand off once before SQL commit.

        The HTTP producer must supply its queue's synchronous ``put_nowait`` callback;
        it executes inside this no-await SQL transaction and the payload embeds
        ``notification_webhooks`` verbatim. If commit fails after the callback
        succeeds, the dispatcher rejects the stale item against durable state.
        """
        if not media_id:
            raise ValueError("media_id must be non-empty")
        now = now or datetime.datetime.now(datetime.timezone.utc)
        task_id = task_id or self.generate_task_id()
        view_token = f"upload_{secrets.token_urlsafe(32)}"
        options_json = json.dumps(processing_options or {}, ensure_ascii=False, sort_keys=True)
        effective_notify_targets = (
            notify_targets if notify_targets is not None
            else notification_webhooks or {}
        )
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            upload = cursor.fetchone()
            if upload is None:
                raise ValueError("local upload intent does not exist")
            if upload["state"] == "accepted":
                return dict(upload)
            if upload["revoked_at"] is not None:
                raise ValueError("revoked local upload cannot be accepted")
            self._validate_upload_key_window(upload["idempotency_key"], now)
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, platform, media_id, status, title,
                    processing_options, submitted_by, notify_targets)
                   VALUES (?, '', ?, 'local_upload', ?, 'queued', ?, ?, ?, ?)""",
                (
                    task_id, source_url or "", media_id, title, options_json,
                    upload["owner_user_id"],
                    json.dumps(effective_notify_targets, sort_keys=True),
                ),
            )
            cursor.execute(
                """UPDATE local_uploads
                   SET state = 'accepted', root_task_id = ?, media_id = ?, view_token = ?,
                       filename = ?, source_url = ?, request_metadata = ?, media_path = ?,
                       byte_size = ?, sha256 = ?
                   WHERE upload_id = ? AND state = 'receiving' AND revoked_at IS NULL""",
                (
                    task_id, media_id, view_token, filename, source_url,
                    json.dumps(request_metadata or {}, ensure_ascii=False, sort_keys=True),
                    media_path, byte_size, sha256, upload_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("local upload acceptance lost its receiving state")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            record = dict(cursor.fetchone())
            if enqueue is not None:
                enqueue({
                    "id": task_id,
                    "url": source_url or "",
                    "platform": "local_upload",
                    "processing_options": json.loads(options_json),
                    "notification_webhooks": dict(effective_notify_targets),
                })
            return record

    def get_admitted_local_upload_by_task(
        self, task_id: str
    ) -> Optional[Dict[str, Any]]:
        """Return only a queued root backed by a durable accepted upload mapping."""
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.* FROM local_uploads u
                   JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.root_task_id = ? AND u.state = 'accepted'
                     AND u.error_code IS NULL AND t.task_id = u.root_task_id
                     AND t.platform = 'local_upload' AND t.media_id = u.media_id
                     AND t.submitted_by = u.owner_user_id AND t.view_token = ''
                     AND t.status = 'queued'""",
                (task_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_for_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Resolve delivery metadata by this task's isolated upload media identity."""
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.* FROM local_uploads u
                   JOIN task_status t ON t.platform = 'local_upload'
                     AND t.media_id = u.media_id
                   WHERE t.task_id = ? AND u.state = 'accepted'""",
                (task_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_active_local_upload_for_reprocess(
        self,
        cursor,
        *,
        view_token: str,
        owner_user_id: str,
        root_task_id: str,
        media_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Authorize one upload child inside the caller's immediate transaction."""
        now_text = datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        cursor.execute(
            """SELECT u.* FROM local_uploads u
               JOIN task_status root ON root.task_id = u.root_task_id
               WHERE u.view_token = ? AND u.owner_user_id = ?
                 AND u.root_task_id = ? AND u.media_id = ?
                 AND u.state = 'accepted' AND u.revoked_at IS NULL
                 AND root.platform = 'local_upload' AND root.media_id = u.media_id
                 AND root.view_token = ''
                 AND ((u.retention = 'never' AND u.expires_at IS NULL)
                   OR (u.retention = '30d' AND (
                       u.expires_at > ? OR
                       (u.expires_at IS NULL AND root.status NOT IN ('success', 'failed'))
                   )))""",
            (view_token, owner_user_id, root_task_id, media_id, now_text),
        )
        row = cursor.fetchone()
        return dict(row) if row is not None else None

    def set_local_upload_error(self, upload_id: str, error_code: str) -> None:
        with self._get_cursor() as cursor:
            cursor.execute(
                "UPDATE local_uploads SET error_code = ? WHERE upload_id = ?",
                (error_code, upload_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("local upload does not exist")

    def get_local_upload_by_id(self, upload_id: str) -> Optional[Dict[str, Any]]:
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status FROM local_uploads u
                   LEFT JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.upload_id = ?""",
                (upload_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_by_owner_key(
        self, owner_user_id: str, idempotency_key: str
    ) -> Optional[Dict[str, Any]]:
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status FROM local_uploads u
                   LEFT JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.owner_user_id = ? AND u.idempotency_key = ?""",
                (owner_user_id, idempotency_key),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_by_view_token(
        self, view_token: str
    ) -> Optional[Dict[str, Any]]:
        if not view_token or not view_token.startswith("upload_"):
            return None
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status, t.url AS root_url,
                          t.download_url AS root_download_url, t.platform AS root_platform,
                          t.media_id AS root_media_id, t.use_speaker_recognition AS root_speaker,
                          t.title AS root_title, t.created_at AS root_created_at,
                          t.completed_at AS root_completed_at, t.error_message AS root_error,
                          t.llm_config AS root_llm_config, t.calibration_status,
                          t.summary_status, t.chapters_status
                   FROM local_uploads u
                   JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.view_token = ?""",
                (view_token,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def local_upload_share_is_active(
        upload: Dict[str, Any], now: Optional[datetime.datetime] = None
    ) -> bool:
        if upload.get("state") != "accepted" or upload.get("revoked_at") is not None:
            return False
        if upload.get("retention") == "never":
            return upload.get("expires_at") is None
        expires_at = upload.get("expires_at")
        if not expires_at:
            return upload.get("root_status") not in {"success", "failed", None}
        now_text = CacheManager._utc_sql_timestamp(
            now or datetime.datetime.now(datetime.timezone.utc)
        )
        return expires_at > now_text

    def revoke_local_upload(
        self, upload_id: str, *, now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        revoked_at = self._utc_sql_timestamp(
            now or datetime.datetime.now(datetime.timezone.utc)
        )
        with self._get_cursor() as cursor:
            cursor.execute(
                "UPDATE local_uploads SET revoked_at = COALESCE(revoked_at, ?) WHERE upload_id = ?",
                (revoked_at, upload_id),
            )
            if cursor.rowcount == 0:
                raise ValueError("local upload does not exist")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def _has_active_local_upload_for_task(cursor, task_id: str, now_text: str) -> bool:
        cursor.execute(
            """SELECT 1 FROM local_uploads
               WHERE root_task_id = ? AND state = 'accepted' AND revoked_at IS NULL
                 AND ((retention = 'never' AND expires_at IS NULL)
                      OR (retention = '30d' AND expires_at > ?))
               LIMIT 1""",
            (task_id, now_text),
        )
        return cursor.fetchone() is not None

    @staticmethod
    def _has_active_local_upload_for_media(cursor, platform: str, media_id: str, now_text: str) -> bool:
        if platform != "local_upload":
            return False
        cursor.execute(
            """SELECT 1 FROM local_uploads u
               JOIN task_status t ON t.task_id = u.root_task_id
               WHERE u.media_id = ? AND t.platform = 'local_upload'
                 AND u.state = 'accepted' AND u.revoked_at IS NULL
                 AND ((u.retention = 'never' AND u.expires_at IS NULL)
                      OR (u.retention = '30d' AND u.expires_at > ?))
               LIMIT 1""",
            (media_id, now_text),
        )
        return cursor.fetchone() is not None

    def _get_file_path(self, platform: str, media_id: str, date: datetime.datetime = None) -> Path:
        """
        获取文件存储路径
        
        Args:
            platform: 平台名称
            media_id: 媒体ID
            date: 日期，默认为当前日期
            
        Returns:
            Path: 文件存储路径
        """
        if date is None:
            date = datetime.datetime.now()
            
        year = date.strftime("%Y")
        year_month = date.strftime("%Y%m")
        
        # 构建路径：cache_dir/platform/YYYY/YYYYMM/media_id
        file_path = self.cache_dir / platform / year / year_month / media_id
        return file_path
        
    def save_cache(self,
                   platform: str,
                   url: str,
                   media_id: str,
                   use_speaker_recognition: bool,
                   transcript_data: Any,
                   transcript_type: str,
                   title: str = "",
                   author: str = "",
                   description: str = "",
                   extra_json_data: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """
        保存缓存

        Args:
            platform: 平台名称
            url: 视频URL
            media_id: 媒体ID
            use_speaker_recognition: 是否使用说话人识别
            transcript_data: 转录数据
            transcript_type: 转录类型 (funasr/capswriter)
            title: 视频标题
            author: 作者
            description: 描述
            extra_json_data: 额外的JSON数据（用于CapsWriter的FunASR兼容格式）

        Returns:
            Dict: 包含缓存信息的字典
        """
        try:
            with self.media_lock(platform, media_id):
                base_path = self._get_file_path(platform, media_id)
                with self._get_cursor() as cursor:
                    cursor.execute(
                        "SELECT use_speaker_recognition, files_loc FROM video_cache "
                        "WHERE platform = ? AND media_id = ? "
                        "ORDER BY use_speaker_recognition DESC",
                        (platform, media_id),
                    )
                    cache_rows = cursor.fetchall()
                generation_root = base_path.parent / f".{base_path.name}.generations"
                source_row = next(
                    (row for row in cache_rows
                     if bool(row["use_speaker_recognition"]) == bool(use_speaker_recognition)),
                    None,
                )
                if not cache_rows:
                    if base_path.exists():
                        failed = self._cleanup_orphaned_artifact_files(base_path)
                        overwritten = {"transcript_funasr.json" if transcript_type == "funasr"
                                       else "transcript_capswriter.txt"}
                        if transcript_type != "funasr" and extra_json_data:
                            overwritten.add("transcript_capswriter.json")
                        conflicts = failed - overwritten
                        if conflicts:
                            logger.error(
                                f"孤儿残留产物清理失败且与本轮写入冲突，放弃保存: "
                                f"{platform}/{media_id}, 冲突文件: {sorted(conflicts)}"
                            )
                            return None
                    if generation_root.exists():
                        shutil.rmtree(generation_root)
                elif generation_root.exists():
                    referenced = {row["files_loc"] for row in cache_rows}
                    for stale_generation in generation_root.iterdir():
                        if (
                            stale_generation.is_dir()
                            and not stale_generation.is_symlink()
                            and stale_generation.relative_to(self.cache_dir).as_posix()
                            not in referenced
                        ):
                            shutil.rmtree(stale_generation)

                base_path.mkdir(parents=True, exist_ok=True)
                old_file_path = (
                    self.cache_dir / Path(source_row["files_loc"])
                    if source_row is not None else None
                )
                file_path = generation_root / uuid.uuid4().hex
                file_path.parent.mkdir(parents=True, exist_ok=True)
                if source_row is None:
                    file_path.mkdir()
                else:
                    source_path = self.cache_dir / Path(source_row["files_loc"])
                    shutil.copytree(source_path, file_path)

                # Each generation is immutable after the database row points to it.
                if transcript_type == "funasr":
                    for filename in ("transcript_capswriter.txt", "transcript_capswriter.json"):
                        (file_path / filename).unlink(missing_ok=True)
                    transcript_file = file_path / "transcript_funasr.json"
                    # 原子写（G5）：json.dump 直接写进 temp 文件对象，序列化
                    # 中途抛错也不会影响 transcript_file 里已有的旧转录。
                    self._atomic_write(
                        transcript_file,
                        lambda f: json.dump(transcript_data, f, ensure_ascii=False, indent=2),
                    )
                else:
                    transcript_file = file_path / "transcript_capswriter.txt"

                    (file_path / "transcript_funasr.json").unlink(missing_ok=True)
                    if not extra_json_data:
                        (file_path / "transcript_capswriter.json").unlink(missing_ok=True)

                    self._atomic_write(transcript_file, lambda f: f.write(transcript_data))

                    # 如果提供了额外的JSON数据（CapsWriter的FunASR兼容格式），也保存
                    if extra_json_data:
                        json_file = file_path / "transcript_capswriter.json"
                        self._atomic_write(
                            json_file,
                            lambda f: json.dump(extra_json_data, f, ensure_ascii=False, indent=2),
                        )
                        logger.info(f"已保存 CapsWriter FunASR 兼容格式: {json_file}")

                # 计算相对路径（兼容 Windows 和 Linux）
                relative_path = file_path.relative_to(self.cache_dir)
                files_loc = relative_path.as_posix()  # 使用 POSIX 格式保证跨平台兼容

                # 保存到数据库
                with self._get_cursor() as cursor:
                    cursor.execute('''
                        INSERT OR REPLACE INTO video_cache
                        (platform, url, title, author, description, media_id, use_speaker_recognition, files_loc, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ''', (platform, url, title, author, description, media_id, use_speaker_recognition, files_loc))

                if old_file_path and old_file_path.parent.name == generation_root.name:
                    with self._get_cursor() as cursor:
                        cursor.execute(
                            "SELECT 1 FROM video_cache WHERE files_loc = ? LIMIT 1",
                            (source_row["files_loc"],),
                        )
                        still_referenced = cursor.fetchone() is not None
                    if not still_referenced:
                        shutil.rmtree(old_file_path)

                logger.info(f"缓存保存成功: {platform}/{media_id}, 说话人识别: {use_speaker_recognition}")

                return {
                    "platform": platform,
                    "media_id": media_id,
                    "files_loc": files_loc,
                    "transcript_file": str(transcript_file)
                }

        except Exception as e:
            logger.error(f"保存缓存失败: {e}")
            return None

    def _cleanup_orphaned_artifact_files(self, file_path: Path) -> set:
        """删除 rmtree 失败残留目录里的已知产物文件（Z3，PR3 review
        hardening 本轮；K2，CI review 第 3 轮 major 补删除失败的冲突
        判定）。

        只应在调用方已经确认该 (platform, media_id) 当前没有任何存活的
        video_cache 行时调用（见 save_cache 的调用处判断）——这是 Y5
        修复后“目录存在但无行引用”唯一可能对应的场景：cleanup_old_cache
        严格先删 DB 行、后 rmtree，若 rmtree 失败，目录连同其中的旧产物
        原样残留，但确定性路径（platform/年月/media_id）会被同一
        (platform, media_id) 的后续请求复用，不清理就会造成新旧产物混用
        （get_cache 按固定优先级 transcript_funasr.json > transcript_
        capswriter.txt 读取，旧格式文件残留会持续掩盖新格式文件）。

        逐个 unlink 已知文件名（_KNOWN_ARTIFACT_FILENAMES），不整目录
        rmtree：目录本身接下来会被 save_cache 重新写入，没必要删除后
        再 mkdir；且 unlink 只影响已知的产物文件名，不会误删目录里可能
        存在的、与这份清单无关的其它文件。

        返回值变更（K2）：此前本方法返回 None，删除失败只记 warning、
        调用方无从得知具体哪些文件没删掉，只能把这次清理当成"尽力而为、
        不影响写入结果"。save_cache 现在需要这份信息做冲突判定——残留
        文件若恰好是 get_cache 读取时优先选中、或本轮不会覆盖的产物，
        继续写入新 video_cache 行会让读取器读到新旧混合的内容（如残留的
        旧 transcript_funasr.json 优先于本轮新写入的
        transcript_capswriter.txt 被读取器选中）。改为返回删除失败的
        文件名集合，调用方据此判断是否需要如实中止本次保存，不再是纯粹
        的尽力而为。

        Args:
            file_path: 目标目录（_get_file_path 算出的确定性路径）。

        Returns:
            set[str]: 删除失败的文件名集合（相对 file_path 的 basename，
            取自 _KNOWN_ARTIFACT_FILENAMES）；全部成功（或文件本就不
            存在）时为空集合。
        """
        failed_filenames = set()
        for filename in self._KNOWN_ARTIFACT_FILENAMES:
            stale_file = file_path / filename
            try:
                stale_file.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.warning(
                    f"清理孤儿目录残留产物失败: "
                    f"{stale_file}: {unlink_exc}"
                )
                failed_filenames.add(filename)
        logger.info(
            f"孤儿目录残留产物清理完成: {file_path}，删除失败: "
            f"{failed_filenames or '无'}"
        )
        return failed_filenames

    def get_cache(self,
                  platform: str = None, 
                  media_id: str = None,
                  url: str = None,
                  use_speaker_recognition: Optional[bool] = None,
                  exact_variant: bool = False) -> Optional[Dict[str, Any]]:
        """
        获取缓存
        
        Args:
            platform: 平台名称
            media_id: 媒体ID
            url: 视频URL
            use_speaker_recognition: 是否需要说话人识别的缓存
            
        Returns:
            Dict: 缓存数据，包含数据库记录和文件内容
        """
        try:
            conditions = []
            params = []
            if platform and media_id:
                conditions.append("platform = ? AND media_id = ?")
                params.extend([platform, media_id])
            elif url:
                conditions.append("url = ?")
                params.append(url)
            else:
                logger.warning("必须提供 platform+media_id 或 url")
                return None
            if exact_variant or bool(use_speaker_recognition):
                conditions.append("use_speaker_recognition = ?")
                params.append(int(bool(use_speaker_recognition)))
            with self._get_cursor() as cursor:
                query = (
                    f"SELECT * FROM video_cache WHERE {' AND '.join(conditions)} "
                    "ORDER BY use_speaker_recognition DESC, updated_at DESC LIMIT 1"
                )
                cursor.execute(query, params)
                row = cursor.fetchone()
                if not row:
                    return None
                cache_id = row["id"]
                lock_platform, lock_media_id = row["platform"], row["media_id"]

            with self.media_lock(lock_platform, lock_media_id):
                with self._get_cursor() as cursor:
                    cursor.execute("SELECT * FROM video_cache WHERE id = ?", (cache_id,))
                    row = cursor.fetchone()
                if not row:
                    return None
                cache_data = dict(row)
                file_path = self.cache_dir / Path(cache_data["files_loc"])
                if not file_path.exists():
                    logger.warning(f"缓存文件夹不存在: {file_path}")
                    with self._get_cursor() as cursor:
                        cursor.execute("DELETE FROM video_cache WHERE id = ?", (cache_id,))
                    return None

                transcript_funasr = file_path / "transcript_funasr.json"
                transcript_capswriter = file_path / "transcript_capswriter.txt"
                if transcript_funasr.exists():
                    with open(transcript_funasr, "r", encoding="utf-8") as f:
                        cache_data["transcript_data"] = json.load(f)
                    cache_data["transcript_type"] = "funasr"
                elif transcript_capswriter.exists():
                    with open(transcript_capswriter, "r", encoding="utf-8") as f:
                        cache_data["transcript_data"] = f.read()
                    cache_data["transcript_type"] = "capswriter"
                else:
                    logger.warning(f"未找到转录文件: {file_path}")
                    with self._get_cursor() as cursor:
                        cursor.execute("DELETE FROM video_cache WHERE id = ?", (cache_id,))
                    logger.info(f"已删除无效的缓存记录: {cache_id}")
                    return None

                for key, filename in (
                    ("llm_calibrated", "llm_calibrated.txt"),
                    ("llm_summary", "llm_summary.txt"),
                    ("llm_notes", "llm_notes.txt"),
                ):
                    artifact = file_path / filename
                    if artifact.exists():
                        cache_data[key] = artifact.read_text(encoding="utf-8")
                for key, filename in (
                    ("llm_status", "llm_status.json"),
                    ("llm_processed", "llm_processed.json"),
                    ("llm_chapters", "llm_chapters.json"),
                ):
                    artifact = file_path / filename
                    if artifact.exists():
                        try:
                            with artifact.open("r", encoding="utf-8") as f:
                                cache_data[key] = json.load(f)
                        except (OSError, json.JSONDecodeError) as read_exc:
                            logger.warning(f"读取 {filename} 失败，忽略: {read_exc}")
                try:
                    from video_transcript_api.transcriber.segments import load_segments

                    segments = load_segments(file_path)
                    if segments is not None:
                        cache_data["segments"] = segments
                except Exception as segments_exc:
                    logger.warning(f"读取 timeline segments 失败，忽略: {segments_exc}")

                cache_data["file_path"] = str(file_path)
                logger.info(
                    f"缓存命中: {platform}/{media_id}, 说话人识别: "
                    f"{cache_data['use_speaker_recognition']}"
                )
                return cache_data
        except Exception as e:
            logger.error(f"获取缓存失败: {e}")
            return None

    def _speaker_artifact_dir(self, platform: str, media_id: str) -> Optional[Path]:
        """Resolve the canonical artifact directory from video_cache.files_loc."""
        with self._get_cursor() as cursor:
            cursor.execute(
                "SELECT files_loc FROM video_cache "
                "WHERE platform=? AND media_id=? "
                "ORDER BY use_speaker_recognition DESC, updated_at DESC LIMIT 1",
                (platform, media_id),
            )
            row = cursor.fetchone()
        return self.cache_dir / Path(row[0]) if row else None

    def _resolve_variant_artifact_dir(
        self, platform: str, media_id: str, use_speaker_recognition: bool,
        expected_files_loc: Optional[str] = None,
    ) -> Optional[Path]:
        """Resolve the exact write variant and, when supplied, its generation."""
        return resolve_variant_artifact_dir(
            self, platform, media_id, use_speaker_recognition, expected_files_loc,
        )

    @staticmethod
    def _speaker_mapping_result_is_valid(
        result: Dict[str, Any], speakers: List[str]
    ) -> bool:
        """校验说话人映射产物 result 的深层形状——读写两侧共用的唯一权威
        实现（R5，PR3 review hardening）。

        result 形状：{"mapping": {label: 展示名}, "meta": {label: {"name",
        "confidence", ...}}, "low_confidence": [label, ...]}（后者可选）。

        背景（本地 codex review 第 5 轮 F5，原本只内联在 get_speaker_
        mapping 读侧）：合法 JSON 但深层坏数据（meta[speaker] 不是 dict、
        缺 name/confidence、low_confidence 不可迭代）在消费点会抛异常：
        SpeakerInferencer.infer() 的缓存命中路径直接做
        meta[speaker]["name"]/["confidence"] 取值——TypeError/KeyError；
        _normalize_cached_result 对 low_confidence 做 list(...) 转换——
        TypeError。两处都没有各自的 try/except，会把"这份历史产物碰巧坏
        了"变成整个任务失败。

        R5 新增动机：save_speaker_mapping（写侧）此前完全不做这层校验，
        只验 source 字段，能把这里会拒绝的畸形内容（非 str 姓名/bool
        confidence，例如 LLM 返回的 JSON 里某个说话人的姓名字段是数字）
        写进 speaker_mapping.json——下一次请求的 get_speaker_mapping()
        读到后按缓存未命中处理，被迫重新烧一次 LLM；非字符串的展示名还会
        一路传导到 dialog_renderer，html.escape() 在非 str 输入上直接
        抛异常。现在读写两侧共用这同一个函数，写入前就拒绝，不再有"写得
        进、读不出"的产物，也不允许出现第二套校验逻辑。

        Returns:
            bool: True 表示形状合法，可以安全持久化/消费。
        """
        mapping = result.get("mapping")
        meta = result.get("meta")
        if not isinstance(mapping, dict) or not isinstance(meta, dict):
            return False
        expected_speakers = set(speakers)
        if not expected_speakers.issubset(mapping) or not expected_speakers.issubset(meta):
            return False

        for speaker in expected_speakers:
            # Y3 修复（PR3 review hardening 加固轮）：校验 mapping[speaker]
            # （展示名）本身是非空字符串。此前这个函数只查了 mapping 的 key
            # 集合覆盖 expected_speakers（上面的 issubset 检查），从未看过
            # mapping[speaker] 的值本身是什么类型——meta[speaker]["name"]
            # 是 str 不代表 mapping[speaker] 也是 str，两者是互相独立落盘的
            # 字段，畸形产物完全可能只坏了其中一个（比如 LLM 返回的展示名
            # 字段恰好是数字/None/list，但 meta.name 恰好是合法字符串）。
            # mapping[speaker] 最终会被 dialog_renderer 直接拼进 HTML
            # （html.escape() 要求 str 输入）、以及 llm_ops.py 的
            # _replace_speaker_labels_in_text 当作替换串使用——非 str 值不
            # 会在写入时被发现，而是一路存活到某次渲染/替换才炸 TypeError，
            # 把"这份历史产物碰巧坏了"变成整个任务失败，与本函数其它校验项
            # 要堵住的问题同一类。空字符串同样拒绝：空展示名不是有意义的
            # 说话人称呼，写入侧应当直接拒绝而不是留给渲染层静默显示空白。
            display_name = mapping.get(speaker)
            if not isinstance(display_name, str) or not display_name:
                return False

            entry = meta.get(speaker)
            if not isinstance(entry, dict):
                return False
            if not isinstance(entry.get("name"), str):
                return False
            confidence = entry.get("confidence")
            # bool 是 int 子类，isinstance(True, int) 为 True，但
            # True/False 不是有意义的置信度取值，显式排除。
            if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
                return False

        low_confidence = result.get("low_confidence")
        if low_confidence is not None:
            # 只接受 list/tuple/set：字符串本身也是可迭代对象（逐字符），
            # 若不排除，形如 "Speaker1" 这种被错误写成裸字符串的畸形值会
            # 被 all(isinstance(c, str) for c in "Speaker1") 误判为"合法
            # 的字符串可迭代对象"而放过。
            if not isinstance(low_confidence, (list, tuple, set)) or not all(
                isinstance(item, str) for item in low_confidence
            ):
                return False

        return True

    def get_speaker_mapping(
        self,
        platform: str,
        media_id: str,
        *,
        input_fingerprint: str,
        speakers: List[str],
    ) -> Optional[Dict[str, Any]]:
        """Load a complete, current speaker artifact from canonical media storage.

        损坏/不完整/形状不符的 artifact 一律视为 cache miss（返回 None），
        绝不让异常传播给调用方（本地 Codex review 发现的缺口）：
        SpeakerInferencer.infer() 对这个方法的调用没有包 try/except，任何
        未捕获的异常都会直接冒泡穿透 speaker-aware 处理管线，把"这份历史
        产物碰巧坏了"变成整个任务失败——而设计意图是自愈：读不到就当没有，
        让上游走通用标签或重新推断即可。

        此前只在 JSON 解析层（read_text/json.loads）兜底，下面的形状校验
        （尤其 `set(payload.get("speakers") or [])`）在 speakers 字段被存成
        非可迭代的标量（如整数/布尔，JSON 里合法但语义上是脏数据）时会直接
        抛 TypeError，未被捕获。这里把 JSON 解析之后、直到函数返回之前的
        全部校验逻辑一并纳入 try/except，捕获同一大类"形状不符"异常
        （TypeError/AttributeError），与已有的 OSError/JSONDecodeError
        （文件系统/语法层面的损坏）合并处理，行为始终是记录一条 warning
        并返回 None，不改变任何"合法但过期/不匹配"分支原有的 None 语义。

        深层形状校验（meta 每个条目的内部形状、low_confidence 可迭代性等）
        委托给 _speaker_mapping_result_is_valid——与 save_speaker_mapping
        （写侧）共用同一份实现（R5），不在这里重复维护第二份判断逻辑。
        """
        artifact_dir = self._speaker_artifact_dir(platform, media_id)
        if artifact_dir is None:
            return None
        path = artifact_dir / "speaker_mapping.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            # schema v1（confidence 门控产物）仍可读：指纹不匹配时自然 miss
            # （v1 的指纹是旧算法值），不会错误复用；schema v2（证据裁决）
            # 是当前写侧唯一版本。v1 result 的重放语义（旧 confidence 门控
            # 重判）由 SpeakerInferencer._normalize_cached_result 按形状分叉。
            if (
                payload.get("schema_version") not in (1, SPEAKER_MAPPING_SCHEMA_VERSION)
                or payload.get("input_fingerprint") != input_fingerprint
                or set(payload.get("speakers") or []) != set(speakers)
                or payload.get("source") != "llm"
            ):
                return None
            result = payload.get("result")
            if not isinstance(result, dict):
                return None
            if not self._speaker_mapping_result_is_valid(result, speakers):
                return None
            return result
        except (OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
            logger.warning(
                f"说话人映射产物损坏或格式异常，按缓存未命中处理: "
                f"{platform}/{media_id}: {exc}"
            )
            return None

    def save_speaker_mapping(
        self,
        platform: str,
        media_id: str,
        speaker_mapping: Dict[str, Any],
        *,
        input_fingerprint: str,
        speakers: List[str],
        source: str = "llm",
    ) -> None:
        """Atomically save a versioned speaker artifact under the media lock."""
        if source != "llm":
            raise ValueError("completed speaker mappings must have source='llm'")
        # R5 修复（PR3 review hardening）：写入前用读侧同一份深层形状校验
        # 把关（_speaker_mapping_result_is_valid，见该方法文档）——防止
        # 持久化一份 reader 稍后会拒绝读取的畸形产物（非 str 姓名/bool
        # confidence）。校验失败直接 raise（与上面 source 校验同一套
        # "防污染"语义），不落盘；唯一调用方 SpeakerInferencer.infer() 已
        # 有覆盖整个推断流程的 except Exception 兜底（见该方法），会据此
        # 走 identity fallback，不会让任务失败，也不会牵连既有的有效产物。
        if not self._speaker_mapping_result_is_valid(speaker_mapping, speakers):
            raise ValueError(
                f"speaker mapping result failed shape validation, refusing to "
                f"persist a payload the reader would reject: {platform}/{media_id}"
            )
        with self.media_lock(platform, media_id):
            artifact_dir = self._speaker_artifact_dir(platform, media_id)
            if artifact_dir is None:
                raise FileNotFoundError(f"video cache not found: {platform}/{media_id}")
            artifact_dir.mkdir(parents=True, exist_ok=True)
            path = artifact_dir / "speaker_mapping.json"
            temp_path = artifact_dir / f".{path.name}.{uuid.uuid4().hex}.tmp"
            payload = {
                "schema_version": SPEAKER_MAPPING_SCHEMA_VERSION,
                "input_fingerprint": input_fingerprint,
                "speakers": list(speakers),
                "source": source,
                "result": speaker_mapping,
            }
            try:
                temp_path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                os.replace(temp_path, path)
            finally:
                temp_path.unlink(missing_ok=True)

    def invalidate_speaker_mapping(self, platform: str, media_id: str) -> None:
        """删除既有的 speaker_mapping.json，让下一次推断请求视为缓存未命中。

        用于"仅补说话人姓名"场景的回滚（见 api/services/llm_ops.py::
        _refresh_speaker_names_in_existing_structured_artifact 的调用侧）：
        SpeakerInferencer.infer() 在拿到新推断结果后会立即调用
        save_speaker_mapping() 落盘（早于展示产物刷新，见该函数注释），如果
        随后刷新展示产物（llm_processed.json 里的 dialogs）失败，继续保留
        这份已经领先于展示产物的新 mapping 会造成"mapping 已存在、展示未
        更新"的静默不一致——且下一次请求会因为 input_fingerprint 命中这份
        新缓存而跳过重新推断，永远没有机会再次尝试刷新（见
        transcription.py 对 need_speaker_names 的判定：
        get_speaker_mapping(...) 非 None 即视为该层已满足）。

        删除该文件让下一次请求的 get_speaker_mapping() 自然返回 None
        （缓存未命中），从而重新触发一次完整的推断 + 刷新尝试，而不是静默
        维持不一致状态。

        找不到 artifact 目录、或文件本就不存在，都视为"没有需要清理的东西"，
        静默返回；只有真正的文件系统异常才记 warning——回滚本身失败不应该
        掩盖调用方即将抛出的、更重要的刷新失败信号。
        """
        artifact_dir = self._speaker_artifact_dir(platform, media_id)
        if artifact_dir is None:
            return
        path = artifact_dir / "speaker_mapping.json"
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"回滚说话人映射缓存失败，忽略: {platform}/{media_id}: {exc}")

    def invalidate_llm_status(
        self, platform: str, media_id: str, use_speaker_recognition: bool,
        expected_files_loc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write-ahead 撤销 llm_status.json：删除前先读出旧内容返回给调用方。

        背景（S1，PR3 review hardening）：_save_llm_results 依次重写多个产物
        文件（校对/总结/结构化），只有全部写入都成功才会走到末尾的
        save_llm_status 调用——任意一次 save_llm_result 失败都会直接
        raise，跳过那次调用。此前的问题是：中途失败后，旧的 llm_status.json
        原样留在磁盘，继续为"新校对文本 + 旧总结/旧结构化"这份此刻并不
        存在过的混合产物背书；下一次请求把它当完整缓存直接返回，静默
        不一致且跳过重试。

        修法：调用方在开始替换任何产物文件之前先调用本方法撤销状态文件——
        任何中途失败都会让产物处于"无状态标记"态，读侧判定（状态缺失=
        未确认完成，见 transcription.py 的分层缓存命中判定）自然触发重试，
        不会再返回混合产物。

        返回撤销前的旧内容，供调用方在全部产物写完后、显式回填"层未
        触碰、按合并语义保留旧值"的字段——不能继续依赖 save_llm_status
        自己读磁盘做 merge：那次读取此刻只会读到本方法刚删除的空文件。

        必须在 media_lock 持有期间调用（media_lock 是 RLock，可重入）：
        与 save_llm_status/save_speaker_mapping 同一把锁保护同一份缓存
        目录，避免撤销和另一个并发写者的重写交错。

        Args:
            platform: 平台名称
            media_id: 媒体ID
            use_speaker_recognition: 本轮实际写入的缓存变体（V1 修复，PR3
                review hardening）——必须与调用方随后 save_llm_result/
                save_llm_status 传入的值一致，否则会撤销/定位到
                不相关的变体（见 _resolve_variant_artifact_dir 文档）。

        Returns:
            Dict[str, Any]: 撤销前的状态内容；文件不存在、内容损坏、或
                找不到对应的缓存目录，均视为"没有旧内容"，返回空 dict。

        Raises:
            OSError: 状态文件确实存在但删除失败（如权限问题）——调用方
                应据此中止整段重写，避免在一个连撤销都做不干净的目录里
                继续写入更多产物，制造更难排查的混合态。
        """
        with self.media_lock(platform, media_id):
            artifact_dir = self._resolve_variant_artifact_dir(
                platform, media_id, use_speaker_recognition, expected_files_loc,
            )
            if artifact_dir is None:
                return {}
            status_file = artifact_dir / "llm_status.json"
            if not status_file.exists():
                return {}
            old_status: Dict[str, Any] = {}
            try:
                with open(status_file, 'r', encoding='utf-8') as f:
                    old_status = json.load(f)
            except (OSError, json.JSONDecodeError) as read_exc:
                logger.warning(
                    f"撤销前读取旧 llm_status.json 失败，按无旧内容处理: "
                    f"{platform}/{media_id}: {read_exc}"
                )
                old_status = {}
            try:
                status_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.error(
                    f"撤销 llm_status.json 失败，中止本轮重写: "
                    f"{platform}/{media_id}: {exc}"
                )
                raise
            return old_status if isinstance(old_status, dict) else {}

    def _atomic_write(self, path: Path, write_fn) -> None:
        """原子写入：先写同目录下的临时文件，写完整后再 os.replace 原地
        替换目标路径；写入过程中任何异常都不会影响原有目标文件——目标
        路径从未被截断/打开写入，temp 文件即便写坏也从未被 rename 上去。

        本地 codex review 第 6 轮 G5：save_cache/save_llm_result 此前直接
        `open(path, "w")` 截断写——写到一半失败（磁盘满、进程被杀、
        json.dump 序列化中途抛错）会把原本完整的旧文件截断成半截或空
        文件，永久丢失已经产出的结果。复用 save_speaker_mapping 已经在用
        的同一套 tmp+os.replace 模式，抽成共享 helper 供文本/JSON 调用方
        复用——JSON 调用方直接把 json.dump(data, f, ...) 作为 write_fn
        传入，保留对文件对象直接写入的原有调用形态，不需要额外维护一份
        "先序列化成字符串再整体写入" 的变体。

        save_llm_status（llm_status.json）与 save_speaker_mapping
        （speaker_mapping.json）此前已经各自实现了等价的 tmp+os.replace
        原子写，本身没有 bug，这里不做无谓改动——保留它们原有实现，只把
        新 helper 用在这一轮真正需要修的裸截断写点上，避免无关改动扩大
        本次修复的影响面。

        Args:
            path: 目标文件最终路径
            write_fn: 接收一个已打开的文本文件对象、把内容写进去的可
                调用对象（如 `lambda f: f.write(text)` 或
                `lambda f: json.dump(data, f, ensure_ascii=False, indent=2)`）。

        Raises:
            Exception: write_fn 或 os.replace 失败时原样向上抛出，调用方
                自行决定如何处理（save_cache/save_llm_result 都已有外层
                try/except，异常会被捕获记录并转换成失败返回值）。临时
                文件在 finally 里无条件清理，不会在缓存目录里留下残留
                .tmp 文件。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                write_fn(f)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)

    def save_llm_result(self,
                        platform: str,
                        media_id: str,
                        use_speaker_recognition: bool,
                        llm_type: str,
                        content: Union[str, Dict],
                        expected_files_loc: Optional[str] = None) -> bool:
        """
        保存 LLM 处理结果

        Args:
            platform: 平台名称
            media_id: 媒体ID
            use_speaker_recognition: 是否使用了说话人识别
            llm_type: LLM 类型 (calibrated/summary/structured/chapters)
            content: LLM 处理后的内容
                - calibrated/summary: 纯文本字符串
                - structured: 结构化数据字典（自动添加 format_version）
                - chapters: 章节产物字典（format_version / source / chapters）

        Returns:
            bool: 是否保存成功
        """
        try:
            with self.media_lock(platform, media_id):
                file_path = self._resolve_variant_artifact_dir(
                    platform, media_id, use_speaker_recognition, expected_files_loc,
                )
                if file_path is None:
                    logger.warning(f"未找到精确变体缓存记录: {platform}/{media_id}")
                    return False
                return self._save_llm_result_at(
                    file_path, platform, media_id, llm_type, content,
                )
        except CacheGenerationMismatch as e:
            logger.error(str(e))
            raise
        except Exception as e:
            logger.error(f"保存 LLM 结果失败: {e}")
            return False

    def _save_llm_result_at(
        self, file_path: Path, platform: str, media_id: str,
        llm_type: str, content: Union[str, Dict],
    ) -> bool:
        """Persist one LLM artifact while its caller holds the media lock."""
        if llm_type in {"calibrated", "summary", "notes"}:
            filename = {
                "calibrated": "llm_calibrated.txt",
                "summary": "llm_summary.txt",
                "notes": "llm_notes.txt",
            }[llm_type]
            self._atomic_write(file_path / filename, lambda f: f.write(content))
        elif llm_type == "structured":
            if not isinstance(content, dict):
                logger.error(f"structured 类型要求 content 为字典，实际类型: {type(content)}")
                return False
            payload = {"format_version": "v3", **content}
            self._atomic_write(
                file_path / "llm_processed.json",
                lambda f: json.dump(payload, f, ensure_ascii=False, indent=2),
            )
        elif llm_type == "chapters":
            if not isinstance(content, dict):
                logger.error(f"chapters 类型要求 content 为字典，实际类型: {type(content)}")
                return False
            payload = dict(content)
            payload.setdefault("format_version", "v1")
            self._atomic_write(
                file_path / "llm_chapters.json",
                lambda f: json.dump(payload, f, ensure_ascii=False, indent=2),
            )
        else:
            logger.error(f"未知的 LLM 类型: {llm_type}")
            return False
        logger.info(f"LLM 结果保存成功: {platform}/{media_id}/{llm_type}")
        return True

    def save_llm_status(
        self,
        platform: str,
        media_id: str,
        use_speaker_recognition: bool,
        calibration_status: Optional[str] = None,
        calibration_stats: Optional[Dict[str, Any]] = None,
        summary_status: Optional[str] = None,
        chapters_status: Optional[str] = None,
        notes_status: Optional[str] = None,
        artifact_provenance: Optional[Dict[str, Any]] = None,
        chapters_error: Optional[str] = None,
        expected_files_loc: Optional[str] = None,
        base_status: Optional[Dict[str, Any]] = None,
        clear_fields: Optional[Collection[str]] = None,
    ) -> Dict[str, Any]:
        """写入/合并 llm_status.json（"诚实状态模型"统一落盘文件）。

        读-改-写时优先以磁盘状态为基底；write-ahead 撤销后文件不存在时使用
        base_status。只覆盖本次传入的非 None 字段，未传入的字段保留基底中的原值，
        包括未知顶层键。clear_fields 用于显式删除依赖已失效的字段。

        Args:
            platform: 平台名称
            media_id: 媒体ID
            use_speaker_recognition: 是否使用了说话人识别（用于定位缓存目录）
            calibration_status: CalibrationStatus 取值（full/partial/none），None 表示不更新
            calibration_stats: 校对统计详情（分段/分块数据，结构随处理器而异），None 表示不更新
            summary_status: SummaryStatus 取值（generated/skipped_short/failed/pending），
                None 表示不更新（保留旧值，见上方合并语义说明）
            chapters_status: ChaptersStatus 取值（generated/skipped_short/
                skipped_no_timeline/failed/pending/disabled），None 表示不更新
            artifact_provenance: 校对/总结来源记录；None 表示不更新，空字典表示清除
                整个可选记录，非空字典在同一次原子状态写入中替换旧记录
            chapters_error: 章节层失败原因原文（ChaptersResult.error），None 表示
                不更新；此外 chapters_status 为正常终态（generated/skipped_short/
                skipped_no_timeline/disabled）时无论是否传入都会强制清空旧
                chapters_error（见下方合并逻辑注释）
            base_status: write-ahead 撤销前读取的完整状态；仅在状态文件不存在时用作基底。
            clear_fields: 本次状态写入时显式删除的顶层字段。

        Returns:
            dict: 锁内完成写入后的完整合并快照
        """
        try:
            # 全程持锁：同一媒体的读-改-写不能被另一个任务的并发调用打断，
            # 否则两个任务各自读到旧快照后先后写回，后写者会用自己那份
            # 缺字段的旧快照覆盖先写者刚合并进去的字段（见 media_lock 文档）。
            with self.media_lock(platform, media_id):
                file_path = self._resolve_variant_artifact_dir(
                    platform, media_id, use_speaker_recognition, expected_files_loc,
                )
                if file_path is None:
                    raise FileNotFoundError(
                        f"exact cache variant not found for {platform}/{media_id}"
                    )
                status_file = file_path / "llm_status.json"

                # write-ahead 撤销后文件不存在：从撤销前的完整快照恢复全部未触碰
                # 状态，包括 notes_status 与未来新增的任意顶层键。磁盘文件存在时仍以
                # 磁盘内容为准，保持普通调用的读-改-写语义。
                existing: Dict[str, Any] = {}
                if status_file.exists():
                    try:
                        with open(status_file, 'r', encoding='utf-8') as f:
                            existing = json.load(f)
                    except (OSError, json.JSONDecodeError) as read_exc:
                        logger.warning(f"读取旧 llm_status.json 失败，将整份重写: {read_exc}")
                        existing = {}
                elif base_status is not None:
                    existing = dict(base_status)

                if calibration_status is not None:
                    existing['calibration_status'] = calibration_status
                if calibration_stats is not None:
                    existing['calibration_stats'] = calibration_stats
                if summary_status is not None:
                    existing['summary_status'] = summary_status
                if chapters_status is not None:
                    existing['chapters_status'] = chapters_status
                if chapters_error is not None:
                    existing['chapters_error'] = chapters_error
                # 正常终态蕴含本轮无失败：显式清空历史失败原因。不能只靠
                # 「非 None 才更新」的合并语义——从 FAILED 补跑正常终态时
                # 本轮 error 为 None，旧失败原因会残留，制造「已生成/跳过/禁用却
                # 显示旧错误」的静默错。pending、failed 及未触碰章节保留已有合并语义。
                # 放在 error 写入之后：即使 caller 在正常终态下误传了 error 也会被清掉，
                # 不变式「正常终态 ⇒ 无 chapters_error」集中锁在这一处。
                if chapters_status in (
                    "generated",
                    "skipped_short",
                    "skipped_no_timeline",
                    "disabled",
                ):
                    existing.pop('chapters_error', None)
                if notes_status is not None:
                    existing['notes_status'] = notes_status
                if artifact_provenance is not None:
                    if artifact_provenance:
                        existing['artifact_provenance'] = artifact_provenance
                    else:
                        existing.pop('artifact_provenance', None)
                for field in clear_fields or ():
                    existing.pop(field, None)
                existing['updated_at'] = datetime.datetime.now(datetime.timezone.utc).strftime(
                    '%Y-%m-%d %H:%M:%S'
                )

                # 原子写入：先写同目录下的临时文件再 os.replace 原地替换，
                # 避免并发读者（get_cache 等）在写入过程中读到半截 JSON。
                # 临时文件名带 pid+线程 id，避免罕见的"锁已释放但旧临时文件
                # 还未清理"场景下与其他写者相互冲突。
                tmp_file = status_file.with_name(
                    f"{status_file.name}.tmp{os.getpid()}_{threading.get_ident()}"
                )
                try:
                    with open(tmp_file, 'w', encoding='utf-8') as f:
                        json.dump(existing, f, ensure_ascii=False, indent=2)
                    os.replace(tmp_file, status_file)
                except Exception:
                    # 写入/替换失败时清理残留临时文件，不让半成品文件留在缓存目录里
                    try:
                        tmp_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise

                logger.info(f"llm_status.json 已更新: {platform}/{media_id}")
                return dict(existing)

        except Exception as e:
            logger.error(f"保存 llm_status.json 失败: {e}")
            raise

    def list_cache(self,
                   platform: str = None,
                   limit: int = 100,
                   offset: int = 0) -> List[Dict[str, Any]]:
        """
        列出缓存记录
        
        Args:
            platform: 平台名称（可选）
            limit: 返回记录数限制
            offset: 偏移量
            
        Returns:
            List[Dict]: 缓存记录列表
        """
        try:
            with self._get_cursor() as cursor:
                if platform:
                    query = "SELECT * FROM video_cache WHERE platform = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?"
                    cursor.execute(query, (platform, limit, offset))
                else:
                    query = "SELECT * FROM video_cache ORDER BY updated_at DESC LIMIT ? OFFSET ?"
                    cursor.execute(query, (limit, offset))
                    
                rows = cursor.fetchall()
                return [dict(row) for row in rows]
                
        except Exception as e:
            logger.error(f"列出缓存失败: {e}")
            return []
            
    def get_cache_stats(self) -> Dict[str, Any]:
        """
        获取缓存统计信息
        
        Returns:
            Dict: 统计信息
        """
        try:
            with self._get_cursor() as cursor:
                # 总记录数
                cursor.execute("SELECT COUNT(*) as total FROM video_cache")
                total = cursor.fetchone()['total']
                
                # 按平台统计
                cursor.execute("""
                    SELECT platform, COUNT(*) as count 
                    FROM video_cache 
                    GROUP BY platform
                """)
                platform_stats = {row['platform']: row['count'] for row in cursor.fetchall()}
                
                # 按说话人识别统计
                cursor.execute("""
                    SELECT use_speaker_recognition, COUNT(*) as count 
                    FROM video_cache 
                    GROUP BY use_speaker_recognition
                """)
                speaker_stats = {bool(row['use_speaker_recognition']): row['count'] for row in cursor.fetchall()}
                
                # 计算缓存目录大小
                cache_size = sum(f.stat().st_size for f in self.cache_dir.rglob('*') if f.is_file())
                
                return {
                    "total_records": total,
                    "platform_stats": platform_stats,
                    "speaker_recognition_stats": speaker_stats,
                    "cache_size_mb": round(cache_size / 1024 / 1024, 2)
                }
                
        except Exception as e:
            logger.error(f"获取缓存统计失败: {e}")
            return {}
            
    def validate_cache_integrity(self) -> int:
        """
        验证缓存完整性，删除文件不存在的记录
        
        Returns:
            int: 删除的无效记录数
        """
        try:
            deleted_count = 0
            
            with self._get_cursor() as cursor:
                # 获取所有缓存记录
                cursor.execute("SELECT id, files_loc FROM video_cache")
                records = cursor.fetchall()
                
                invalid_records = []
                
                for record in records:
                    files_loc = Path(record['files_loc'])
                    file_path = self.cache_dir / files_loc
                    
                    # 检查文件夹是否存在
                    if not file_path.exists():
                        invalid_records.append(record['id'])
                        logger.warning(f"缓存文件夹不存在: {file_path}")
                        continue
                    
                    # 检查转录文件是否存在
                    transcript_funasr = file_path / "transcript_funasr.json"
                    transcript_capswriter = file_path / "transcript_capswriter.txt"
                    
                    if not transcript_funasr.exists() and not transcript_capswriter.exists():
                        invalid_records.append(record['id'])
                        logger.warning(f"转录文件不存在: {file_path}")
                
                # 批量删除无效记录
                if invalid_records:
                    placeholders = ','.join(['?'] * len(invalid_records))
                    cursor.execute(f"DELETE FROM video_cache WHERE id IN ({placeholders})", invalid_records)
                    deleted_count = len(invalid_records)
                    logger.info(f"批量删除了 {deleted_count} 条无效缓存记录")
                
                return deleted_count
                
        except Exception as e:
            logger.error(f"验证缓存完整性失败: {e}")
            return 0

    def cleanup_old_cache(self, days: int = 30, now: Optional[datetime.datetime] = None) -> int:
        """
        清理旧缓存

        Args:
            days: 保留最近几天的缓存
            now: 计算 cutoff 所用的 UTC 时间基准（tz-aware）。不传（None）时
                内部自行调用 `datetime.datetime.now(datetime.timezone.utc)`，
                向后兼容旧调用方/单元测试。

                codex-review R10 #1：cleanup_old_cache 遍历并删除文件可能耗
                时数秒甚至更久，若调用方随后再独立调用一次
                cleanup_task_status()（其内部再各自调用一次 now()），两次
                cutoff 会因为耗时而不一致，在其间开出一个竞态窗口——某条
                缓存记录的 updated_at 恰好落在窗口内时，缓存清理判定"未到
                cutoff、保留"，但稍晚计算的任务清理 cutoff 已经越过它，判定
                "删除"，从而打破"task_status 至少活得跟 cache 一样久"的不
                变式。调用方（_periodic_maintenance）在同一次维护周期内应
                只计算一次 now，显式传给 cleanup_old_cache 和
                cleanup_task_status 两者共用。

        Returns:
            int: 删除的记录数（不含被下方并发保护跳过、留待下一轮的记录）

        时钟基准（codex-review P2）：video_cache.updated_at 由 SQLite 的
        `CURRENT_TIMESTAMP` 写入，固定为 UTC、无时区后缀的
        "YYYY-MM-DD HH:MM:SS" 格式。cutoff 必须以同样的 UTC 基准计算，否则
        会跟 cleanup_task_status() 的 UTC cutoff 出现时钟偏差：此前这里用
        的是不带时区的本地 `datetime.datetime.now()`，运行环境若在 UTC
        以西时区，本地时间比 UTC 慢，算出的字符串形式 cutoff 会比真实 UTC
        cutoff 更"早"（变相缩短保留期）；以东时区则相反（变相延长保留
        期）。这个偏差还会破坏"task_status 保留期钳制到 cache_retention_
        days"这条不变式的前提——二者本应共用同一把时钟量出的 cutoff，否
        则会在两次清理之间开出一个窗口：task_status 行已按 UTC 基准被删
        （对应 view_token 立即失效），但底层缓存因本地时间偏移还没到这
        里算出的 cutoff、仍然存活（或反过来）。这里改为与
        cleanup_task_status()、AuditLogger.cleanup_old_logs() 一致的写
        法：取带时区的 UTC now 计算 cutoff，再格式化为不带时区后缀的字符
        串参与比较，不依赖 sqlite3 模块的隐式 datetime adapter（该
        adapter 自 Python 3.12 起已弃用）。

        并发保护（U1，PR3 review hardening）：原先按旧 updated_at 选出
        候选行后直接 shutil.rmtree + 删 DB 记录，不持该媒体的 media_lock、
        不复核、不排除在途任务——与 save_llm_status 等同媒体写并发时，会
        掀掉正在使用的目录（活跃任务失败）或删掉刚写完产物的 DB 行（数据
        丢失+孤儿文件）。现改为逐条处理，真正删除前抢占该媒体的 media_lock
        （超时 _CLEANUP_MEDIA_LOCK_TIMEOUT_SECONDS 秒放弃、留给下一轮重试），
        锁内做两次复核：
        1. 该 (platform, media_id) 是否存在非终态 task_status 行（queued/
           processing/calibrating）——覆盖"已排队但还未开始写"的窗口：
           create_task()/recalibrate 路由在真正处理开始前就已经把任务行以
           非终态 INSERT 落库，而 LLM 写路径（llm_ops._save_llm_results /
           CacheManager.save_llm_status）从不刷新 video_cache.updated_at
           （只重写 llm_status.json 等文件），单靠"锁内重查 updated_at"堵不
           住这段窗口，必须显式查 task_status。
        2. 锁内重新查询该行 updated_at 是否仍早于 cutoff——覆盖"等锁期
           间被 save_cache() 重新写入"的窗口（save_cache 是唯一会刷新
           video_cache.updated_at 的写路径，见其 INSERT OR REPLACE ...
           CURRENT_TIMESTAMP）。
        拿锁本身也是一道保护：写者（_save_llm_results/save_llm_status）持锁写入
        期间，这里的 acquire 会天然阻塞等待。
        """
        try:
            effective_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
            cutoff_date = (
                effective_now - datetime.timedelta(days=days)
            ).strftime('%Y-%m-%d %H:%M:%S')

            with self._get_cursor() as cursor:
                # 候选集合仅供参考：真正是否删除由下面锁内两次复核决定（见
                # 上方并发保护说明），这里多取 platform/media_id 供逐条加锁
                # 和查询在途任务使用。
                cursor.execute("""
                    SELECT id, platform, media_id, files_loc
                    FROM video_cache
                    WHERE updated_at < ?
                """, (cutoff_date,))
                candidates = cursor.fetchall()

            import shutil

            deleted_count = 0
            for record in candidates:
                record_id = record['id']
                platform = record['platform']
                media_id = record['media_id']

                try:
                    with self.media_lock(
                        platform, media_id,
                        timeout=_CLEANUP_MEDIA_LOCK_TIMEOUT_SECONDS,
                    ):
                        # 复核 1：该媒体是否有非终态任务排队/处理中——
                        # task_status 行在真正写入前就已落库，比 updated_at
                        # 复核更早覆盖"已排队未开始写"的窗口。
                        with self._get_cursor() as cursor:
                            cursor.execute(
                                """
                                SELECT 1 FROM task_status
                                WHERE platform = ? AND media_id = ?
                                  AND status IN (?, ?, ?)
                                LIMIT 1
                                """,
                                (
                                    platform, media_id,
                                    TaskStatus.QUEUED, TaskStatus.PROCESSING,
                                    TaskStatus.CALIBRATING,
                                ),
                            )
                            has_inflight_task = cursor.fetchone() is not None
                        if has_inflight_task:
                            logger.info(
                                f"清理跳过（存在在途任务）: {platform}/{media_id}，留待下一轮"
                            )
                            continue

                        # Upload share qualification owns a longer lifetime than
                        # the generic cache age. This remains true when the
                        # feature flag is off; disabling access is not deletion.
                        with self._get_cursor() as cursor:
                            upload_share_is_active = self._has_active_local_upload_for_media(
                                cursor,
                                platform,
                                media_id,
                                self._utc_sql_timestamp(effective_now),
                            )
                        if upload_share_is_active:
                            logger.info(
                                "Cache cleanup preserved an active local upload: {}",
                                media_id,
                            )
                            continue

                        # 复核 2：重新查询该行 updated_at 是否仍早于
                        # cutoff，防止等锁期间被 save_cache() 并发刷新。
                        with self._get_cursor() as cursor:
                            cursor.execute(
                                "SELECT updated_at, files_loc FROM video_cache WHERE id = ?",
                                (record_id,),
                            )
                            fresh_row = cursor.fetchone()
                        if fresh_row is None:
                            # 已被其他调用并发删除，跳过即可
                            continue
                        if fresh_row['updated_at'] >= cutoff_date:
                            logger.info(
                                f"清理跳过（等锁期间被刷新 updated_at）: {platform}/{media_id}"
                            )
                            continue

                        files_loc = fresh_row['files_loc']
                        file_path = self.cache_dir / Path(files_loc)

                        # 引用计数式减法（W3，PR3 review hardening 二轮）：_get_file_path 拼出的目录不含
                        # use_speaker_recognition，同一 (platform, media_id) 的两个变体行（说话人识别开/关）因此天然共享
                        # 同一个 files_loc 目录：删除目录前先查是否存在其他 video_cache 行仍引用同一
                        # files_loc（同媒体的另一个变体行且未被本轮清理命中，或任何原因下巧合
                        # 共享同一目录的行）：有则只删本行 DB 记录、保留目录（新鲜变体的文件因此
                        # 完好无损）；无其他引用才真正 rmtree 整个目录。仍在
                        # 同一把 media_lock(platform, media_id) 临界区内：另一变体
                        # 行的写路径（save_cache）用的是同一把锁，不会跟这里的判断
                        # 产生新的竞争窗口。
                        with self._get_cursor() as cursor:
                            cursor.execute(
                                "SELECT 1 FROM video_cache WHERE files_loc = ? AND id != ? LIMIT 1",
                                (files_loc, record_id),
                            )
                            files_loc_shared = cursor.fetchone() is not None

                        # Y5 修复（PR3 review hardening 加固轮）：DB 行删除提到
                        # rmtree 之前，且两者分属独立的失败域。旧顺序先 rmtree
                        # 后独立事务删 DB 行——DELETE 失败（例如磁盘 I/O 异常、
                        # 数据库被短暂锁住）时目录已经被真删了，DB 行却还留着
                        # 指向一个已经不存在的目录：这行缓存记录从此"查得到、
                        # 读不到"，是确定性的数据丢失；外层 `except Exception:
                        # return 0` 还会把这次失败伪装成"什么都没清理"，掩盖
                        # 实际已经发生的文件删除，连事后追查都做不到。
                        #
                        # 新顺序里 DB DELETE（走 _get_cursor()，提交/回滚都是
                        # 显式事务）先执行——如果它失败，行还在、目录也还没删，
                        # 异常沿 for 循环向上传播、被外层 except 捕获，天然留给
                        # 下一轮 cleanup_old_cache 重试，不会有任何数据丢失。
                        #
                        # rmtree 挪到 DB 行已确认删除之后：此时再失败，只是留下
                        # 一个不再被任何 video_cache 行引用的目录——无害孤儿。
                        # 失败只记 warning，不阻断本轮清理；同媒体下一次
                        # save_cache 会在 media_lock 内回收无引用 generation，
                        # 若后续没有写入则目录保留，但不影响有效缓存读取。
                        with self._get_cursor() as cursor:
                            cursor.execute("DELETE FROM video_cache WHERE id = ?", (record_id,))

                        if files_loc_shared:
                            logger.info(
                                f"清理仅删 DB 行、保留目录（files_loc 仍被其它变体"
                                f"引用）: {platform}/{media_id}, files_loc={files_loc}"
                            )
                        generation_root = file_path.parent
                        if generation_root.name.endswith(".generations"):
                            with self._get_cursor() as cursor:
                                cursor.execute(
                                    "SELECT files_loc FROM video_cache "
                                    "WHERE platform = ? AND media_id = ?",
                                    (platform, media_id),
                                )
                                referenced = {row["files_loc"] for row in cursor.fetchall()}
                            for generation in generation_root.iterdir():
                                generation_loc = generation.relative_to(self.cache_dir).as_posix()
                                if (
                                    generation.is_dir()
                                    and not generation.is_symlink()
                                    and generation_loc not in referenced
                                ):
                                    try:
                                        shutil.rmtree(generation)
                                    except OSError as rmtree_exc:
                                        logger.warning(
                                            f"DB 行已删除，孤儿 generation 删除失败: "
                                            f"{generation}: {rmtree_exc}"
                                        )
                            if generation_root.is_dir() and not any(generation_root.iterdir()):
                                try:
                                    generation_root.rmdir()
                                except OSError as rmdir_exc:
                                    logger.warning(
                                        f"空 generation 根目录删除失败: "
                                        f"{generation_root}: {rmdir_exc}"
                                    )
                        elif not files_loc_shared and file_path.exists():
                            try:
                                shutil.rmtree(file_path)
                            except OSError as rmtree_exc:
                                logger.warning(
                                    f"DB 行已删除，目录删除失败: {file_path}: {rmtree_exc}"
                                )
                        deleted_count += 1
                except TimeoutError:
                    logger.warning(
                        f"清理跳过（等媒体锁超时，可能正被写入）: {platform}/{media_id}"
                    )
                    continue

            logger.info(f"清理了 {deleted_count} 条旧缓存记录")
            return deleted_count

        except Exception as e:
            logger.error(f"清理缓存失败: {e}")
            return 0

    def cleanup_task_status(
        self,
        retention_days: int,
        cache_retention_days: Optional[int] = None,
        now: Optional[datetime.datetime] = None,
    ) -> int:
        """
        清理过期的终态任务状态记录（task_status 表）

        仅删除已进入终态（success/failed）且完成时间早于保留期的记录；
        非终态任务（queued/processing/calibrating）一律保留，避免误删仍在
        处理中、或崩溃后等待启动恢复扫描（recover_orphaned_tasks）的任务。

        下游消费方保护：task_status 行被 /view/{view_token} 的解析链路依赖；
        审计历史已由 audit.db 自有快照承载。删除前严格完成快照归档与 capability
        过期标记，因此审计保留期不再延长正文访问期。调用方传入
        cache_retention_days 时：
        - 传入值 > 0 且 retention_days 短于它：把生效保留期钳制到该值
          （取二者较大值），并记 warning；
        - 传入值 <= 0（对应下游消费方之一永久保留）：直接跳过清理并记
          warning——只要有一个下游消费方永不过期，task_status 也必须永久
          有效；
        - 不传（None，向后兼容旧调用方/测试）：维持原有行为，不做钳制。

        时间比较基准优先取 completed_at，若为历史遗留的 NULL（理论上
        update_task_status/recover_orphaned_tasks 在把状态写为终态的同一
        条 UPDATE 里必定同步写 completed_at = CURRENT_TIMESTAMP，此处仅作
        防御性兜底）则回退 created_at，避免这类边缘记录永远无法被回收。
        task_status 的 created_at/completed_at 均由 SQLite 的
        `CURRENT_TIMESTAMP` 写入，固定为 UTC、无时区后缀的
        "YYYY-MM-DD HH:MM:SS" 格式；这里用同样格式生成 cutoff 字符串参与
        比较，避免依赖 sqlite3 模块的隐式 datetime adapter（该 adapter 从
        Python 3.12 起已弃用），做法与 AuditLogger.cleanup_old_logs 一致。

        Args:
            retention_days: 保留天数，早于 (当前 UTC 时间 - retention_days) 的
                终态记录会被删除
            cache_retention_days: 缓存（转录产物）保留天数配置，用于上述
                view_token 保护钳制；None 表示调用方未提供、不钳制，
                0 或负数表示缓存永久保留、跳过清理。调用方也可能传入它与
                其他下游消费方（如 audit_log_retention_days）保留期配置的
                较大值，以确保 task_status 不早于任何一个消费方过期
                （codex-review R10 #2，见 _periodic_maintenance 的钳制目标
                计算）
            now: 计算 cutoff 所用的 UTC 时间基准（tz-aware）。不传（None）
                时内部自行调用 `datetime.datetime.now(datetime.timezone.utc)`，
                向后兼容旧调用方/单元测试；调用方需要与 cleanup_old_cache()
                共用同一个 cutoff 时显式传入（见 cleanup_old_cache 的 now
                参数说明，codex-review R10 #1）

        Returns:
            int: 实际删除的记录数
        """
        try:
            if cache_retention_days is not None:
                if cache_retention_days <= 0:
                    logger.warning(
                        "task_status 清理已跳过：调用方传入的保留期下限<=0，表示对应下游"
                        "消费方 cache 永久保留，而 /view/{view_token} 依赖 "
                        "task_status 行解析，提前删除会造成数据尚在、分享链接已断"
                    )
                    return 0
                if retention_days < cache_retention_days:
                    logger.warning(
                        f"task_status_retention_days({retention_days}) 短于调用方传入的"
                        f"缓存保留期下限({cache_retention_days})，已钳制为该下限："
                        "/view/{view_token} 依赖 task_status 行解析，提前删除会造成"
                        "数据尚在、分享链接已断"
                    )
                    retention_days = cache_retention_days

            effective_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
            cutoff = (
                effective_now - datetime.timedelta(days=retention_days)
            ).strftime('%Y-%m-%d %H:%M:%S')

            deleted_count = 0
            abandoned_notification_count = 0
            # Keyset pagination advances past protected rows too; otherwise a
            # full batch of valid never-expiring uploads would be selected forever.
            last_task_id = ""
            while True:
                with self._get_cursor() as cursor:
                    cursor.execute('''
                        SELECT task_id FROM task_status
                        WHERE status IN (?, ?)
                          AND COALESCE(completed_at, created_at) < ?
                          AND task_id > ?
                        ORDER BY task_id
                        LIMIT 500
                    ''', (TaskStatus.SUCCESS, TaskStatus.FAILED, cutoff, last_task_id))
                    task_ids = [row[0] for row in cursor.fetchall()]
                if not task_ids:
                    break

                for task_id in task_ids:
                    with self._terminal_archive_lock:
                        if self.audit_logger is None:
                            raise RuntimeError(
                                "audit logger is required before deleting terminal tasks"
                            )
                        connection = self._get_connection()
                        cursor = connection.cursor()
                        task = None
                        expired_this_attempt = False
                        pending_notifications = []
                        try:
                            # Lock cache.db before reading or archiving. A
                            # second process must not retain a stale task dict
                            # and revive its snapshot after this process has
                            # revoked the capability and deleted the task.
                            cursor.execute("BEGIN IMMEDIATE")
                            cursor.execute(
                                "SELECT * FROM task_status WHERE task_id=? "
                                "AND status IN (?, ?) "
                                "AND COALESCE(completed_at, created_at) < ?",
                                (
                                    task_id,
                                    TaskStatus.SUCCESS,
                                    TaskStatus.FAILED,
                                    cutoff,
                                ),
                            )
                            row = cursor.fetchone()
                            if row is None:
                                connection.rollback()
                                continue
                            if self._has_active_local_upload_for_task(
                                cursor, task_id, self._utc_sql_timestamp(effective_now)
                            ):
                                connection.rollback()
                                continue
                            cursor.execute(
                                "SELECT attempts, channel_sent "
                                "FROM task_terminal_notifications "
                                "WHERE task_id=? AND notified_at IS NULL",
                                (task_id,),
                            )
                            pending_notifications = [
                                dict(notification) for notification in cursor.fetchall()
                            ]
                            task = dict(row)
                            for field in ("processing_options", "terminal_snapshot"):
                                if task.get(field):
                                    try:
                                        task[field] = json.loads(task[field])
                                    except (TypeError, json.JSONDecodeError):
                                        task[field] = None
                            # archive -> clear live capability -> delete. The
                            # cache write lock covers the cross-DB sequence;
                            # failures keep the task available for retry.
                            self.audit_logger.archive_task_snapshot(task)
                            # Z2 (PR3 review hardening, this round): capture
                            # expire_task_snapshot's return value instead of
                            # assuming a real transition happened. A retried
                            # cleanup attempt on a task whose snapshot was
                            # already expired by an earlier, crash-interrupted
                            # run (task_status row still present,
                            # content_expired already 1) makes this call a
                            # no-op -- it must NOT be treated as "this attempt
                            # revoked the capability", or a later failure
                            # below would trigger compensation that resurrects
                            # an already-dead capability (see expire_task_
                            # snapshot's own docstring for the full story).
                            expired_this_attempt = self.audit_logger.expire_task_snapshot(task_id)
                            cursor.execute(
                                "DELETE FROM task_status WHERE task_id=? "
                                "AND status IN (?, ?) "
                                "AND COALESCE(completed_at, created_at) < ?",
                                (task_id, TaskStatus.SUCCESS, TaskStatus.FAILED, cutoff),
                            )
                            deleted_count += cursor.rowcount
                            cursor.execute(
                                "DELETE FROM task_terminal_notifications "
                                "WHERE task_id=? AND notified_at IS NULL",
                                (task_id,),
                            )
                            abandoned_notification_count += cursor.rowcount
                            connection.commit()
                            for notification in pending_notifications:
                                logger.error(
                                    "NOTIFY-ABANDONED-RETENTION task_id={} attempts={} channel_sent={}",
                                    task_id,
                                    notification["attempts"],
                                    notification["channel_sent"],
                                )
                        except Exception:
                            connection.rollback()
                            # audit.db commits independently. If capability
                            # expiry succeeded but cache deletion failed, the
                            # still-live task remains authoritative and its
                            # snapshot must be compensated back to live. A
                            # normal retry never revives an expired snapshot --
                            # expired_this_attempt (Z2) is now True only when
                            # *this* call performed the live -> expired
                            # transition, so an already-expired-before-this-
                            # attempt snapshot is correctly left alone here.
                            if expired_this_attempt:
                                try:
                                    # Reacquire the cross-process write lock
                                    # before checking and restoring. Otherwise
                                    # another cleaner can delete the task
                                    # between the check and compensation.
                                    cursor.execute("BEGIN IMMEDIATE")
                                    cursor.execute(
                                        "SELECT 1 FROM task_status WHERE task_id=?",
                                        (task_id,),
                                    )
                                    if cursor.fetchone() is not None and task is not None:
                                        self.audit_logger.restore_live_task_snapshot(task)
                                    connection.commit()
                                except Exception:
                                    connection.rollback()
                                    logger.exception(
                                        "Failed to restore audit snapshot for retained task {}",
                                        task_id,
                                    )
                            raise
                        finally:
                            cursor.close()
                last_task_id = task_ids[-1]
                if len(task_ids) < 500:
                    break

            logger.info(
                f"清理了 {deleted_count} 条超过 {retention_days} 天的终态任务状态记录；"
                f"作废 {abandoned_notification_count} 条待投递终态通知记录"
            )
            return deleted_count

        except Exception as e:
            logger.error(f"清理任务状态记录失败: {e}")
            raise

    def close(self):
        """关闭数据库连接"""
        if hasattr(self._local, 'connection'):
            self._local.connection.close()

    def list_terminal_tasks(
        self,
        *,
        limit: int = 500,
        after: Optional[Tuple[Optional[str], str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return at most 500 terminal tasks for audit repair/archive.

        Keyset（seek）分页，取代此前的持久 OFFSET（codex review 第 4 轮 T3，
        见 AuditLogger.repair_task_snapshots 调用侧的详细动机说明）。

        根治动机：OFFSET 是"数第几行"，其含义依赖于查询时集合的当前顺序；
        `cleanup_task_status` 会按 `COALESCE(completed_at, created_at)` 从旧
        到新删除终态任务——与本方法的排序完全同向。若 repair 上一轮停在
        OFFSET=500，下一轮维护周期开始前 cleanup 恰好删掉了最旧的一批行，
        剩余集合会整体左移：原本排在第 500~999 位的任务现在变成排在第
        300~799 位（差值等于被删的行数），resume 时用的还是旧 OFFSET=500，
        实际会从"新顺序下的第 500 位"续扫——把第 300~499 位这一整段任务
        （在被删除之前，它们原本排在第 500~699 位，此前从未被扫到过）
        永久跳过，直到游标绕回 0 重新整轮扫描（若真的会绕回的话）。

        Keyset 分页把"续扫位置"表达成一个具体的值（上一页最后一条记录的
        排序键、task_id），而不是行号：`WHERE (排序键, task_id) > (?, ?)`
        天然只依赖"排在这个值之后"这一关系，与集合中排在这个值*之前*的行
        是否被删除完全无关——cleanup 删掉的行永远只会让"已经在游标之前"
        的这一段变短，绝不会导致游标之后的行被跳过。

        SQLite 行值（row value）比较自 3.15.0（2016）起支持；本项目部署
        目标 `python:3.11-slim`（Debian bookworm）自带 SQLite 3.40+，本地
        开发环境验证为 3.50.4（`sqlite3.sqlite_version_info`），均远高于
        该门槛，故直接使用行值比较写法，不需要展开成
        `排序键 > ? OR (排序键 = ? AND task_id > ?)` 的等价形式。

        排序键为什么是 COALESCE(completed_at, created_at, '') 而不是原始
        completed_at（本地 codex review 第 5 轮 F1 修复）：completed_at
        列本身允许 NULL（历史遗留行/迁移边缘场景），而 SQLite 行值比较
        一旦遇到 NULL 就恒为 unknown（WHERE 中视为 false）。若排序键仍是
        原始 completed_at：(a) 某一页最后一行恰好 completed_at IS NULL
        时，调用方按约定取该行的排序键作为下一页游标，得到 (NULL,
        task_id)——下一页 `(completed_at, task_id) > (NULL, ?)` 对任何行
        都不成立，返回空集，被误判为"整轮扫描完成"；(b) 即便游标本身非
        NULL，只要集合中还有别的 completed_at IS NULL 的行，它们与非
        NULL 游标比较同样恒为 unknown，会被永久排除在所有后续页面之外。
        与 `cleanup_task_status` 同口径改用 COALESCE 后，NULL 行会有一个
        确定、可比较的排序键（回退到 created_at，理论上不应为空的
        NOT-NULL-by-convention 列；用 '' 再兜底一层防御性极端情形），彻底
        消除这两类"NULL 打断 keyset 游标"的场景。

        Args:
            limit: 期望返回的最大行数，仍钳制到 [1, 500]（与此前的 500 上限
                语义保持一致）。
            after: 上一页最后一条记录的 (排序键, task_id)；排序键即
                COALESCE(completed_at, created_at, '') 的值，不是原始
                completed_at。为 None 时从头开始扫描（游标归零后的首轮）。

        Returns:
            按 COALESCE(completed_at, created_at, ''), task_id 升序排列的
            任务字典列表。
        """
        # 排序键/比较键统一用 COALESCE(completed_at, created_at, '') ——
        # 与 cleanup_task_status 同口径（见其 SQL），既处理历史遗留的
        # completed_at IS NULL 终态行，也兜底 created_at 本身异常为空的
        # 极端情形。SQLite 行值比较遇 NULL 时结果恒为 unknown（WHERE 中
        # 视为 false）：若仅在 ORDER BY 侧兜底、WHERE 侧仍用原始
        # completed_at 比较，NULL 行依然会在游标非 NULL 后被永久排除；
        # 若仅在 WHERE 侧兜底、ORDER BY 侧不兜底，则返回顺序与比较基准
        # 不一致，keyset 语义整体失效。两处必须同一个表达式（本地 codex
        # review 第 5 轮 F1）。
        sort_key = "COALESCE(completed_at, created_at, '')"
        bounded = min(max(int(limit), 1), 500)
        with self._get_cursor() as cursor:
            if after is not None:
                after_completed_at, after_task_id = after
                cursor.execute(
                    "SELECT task_id FROM task_status WHERE status IN (?, ?) "
                    f"AND ({sort_key}, task_id) > (?, ?) "
                    f"ORDER BY {sort_key}, task_id LIMIT ?",
                    (
                        TaskStatus.SUCCESS,
                        TaskStatus.FAILED,
                        after_completed_at,
                        after_task_id,
                        bounded,
                    ),
                )
            else:
                cursor.execute(
                    "SELECT task_id FROM task_status WHERE status IN (?, ?) "
                    f"ORDER BY {sort_key}, task_id LIMIT ?",
                    (TaskStatus.SUCCESS, TaskStatus.FAILED, bounded),
                )
            task_ids = [row[0] for row in cursor.fetchall()]
        return [task for task_id in task_ids if (task := self.get_task_by_id(task_id))]
    
    # ========== 任务状态管理方法 ==========
    
    def generate_task_id(self) -> str:
        """生成全局唯一任务ID"""
        return f"task_{uuid.uuid4().hex}"
    
    def generate_view_token(self) -> str:
        """生成查看token"""
        return f"view_{secrets.token_urlsafe(32)}"
    
    def create_task(self, url: str, use_speaker_recognition: bool = False,
                    download_url: str = None, platform: str = None,
                    media_id: str = None, processing_options: Optional[dict] = None,
                    submitted_by: Optional[str] = None,
                    task_id: Optional[str] = None,
                    notify_targets: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """
        创建新任务，相同URL或相同(platform, media_id)会复用view_token

        查重策略（按优先级）：
        1. 精确 URL 匹配（现有行为）
        2. (platform, media_id) 语义匹配（新增，解决同一视频不同 URL 格式的问题）

        Args:
            url: 视频URL（平台链接，用于 view_token 和缓存）
            use_speaker_recognition: 是否使用说话人识别
            download_url: 实际下载地址（可选，如果提供则优先使用）
            platform: 平台名称（可选，由 URLParser 提取）
            media_id: 媒体ID（可选，由 URLParser 提取）

        Returns:
            Dict: 包含task_id和view_token的字典
        """
        # task_id 可由调用方预先生成传入（本地 codex review 第 12 轮 P1）：
        # HTTP 路由需要在真正落库之前先拿到 task_id 去注册在进程内在途任务登记表
        # 里（证实有容量才落库、满载拒绝时根本不落库），详见
        # api/routes/tasks.py 的 /api/transcribe 路由。未提供（None，旧调用方的既有行为）时
        # 仍由本方法内部生成。
        task_id = task_id if task_id is not None else self.generate_task_id()
        # chapters defaults follow summarize when omitted (same contract as
        # api.processing_options.normalize_processing_options / R2). Do not
        # seed chapters=True before merge — that would ignore summarize=false.
        normalized_options = {
            "calibrate": True,
            "summarize": True,
            "infer_speaker_names": True,
        }
        allowed_option_keys = set(normalized_options) | {
            "chapters",
            "contradiction_scan",
        }
        if processing_options:
            unexpected = set(processing_options) - allowed_option_keys
            if unexpected:
                raise ValueError(f"unknown processing option: {sorted(unexpected)[0]}")
            for key, value in processing_options.items():
                if key == "chapters":
                    continue
                normalized_options[key] = value
            if "chapters" in processing_options and processing_options["chapters"] is not None:
                normalized_options["chapters"] = processing_options["chapters"]
            else:
                normalized_options["chapters"] = bool(
                    normalized_options.get("summarize", True)
                )
        else:
            normalized_options["chapters"] = True
        if any(not isinstance(value, bool) for value in normalized_options.values()):
            raise ValueError("processing_options values must be booleans")

        # 将空字符串转换为 None，避免存储无意义的空字符串
        if download_url is not None and not download_url.strip():
            download_url = None

        from ..api.services.task_dedup import TaskDedup

        task_dedup = TaskDedup(self)
        # 策略1: 精确 URL 匹配（现有行为）
        existing_task = task_dedup.get_existing_task_by_url(
            url, use_speaker_recognition
        )
        if existing_task:
            view_token = existing_task['view_token']
            logger.debug(f"通过URL精确匹配复用view_token: {view_token} (状态: {existing_task['status']}) for URL: {url}")
        else:
            # 策略2: (platform, media_id) 语义匹配（解决同源视频不同URL格式的问题）
            media_task = task_dedup.get_existing_task_by_media(
                platform, media_id, use_speaker_recognition
            )
            if media_task:
                view_token = media_task['view_token']
                logger.info(
                    f"通过平台+媒体ID语义匹配复用view_token: {view_token} "
                    f"(platform={platform}, media_id={media_id})"
                )
            else:
                view_token = self.generate_view_token()
                logger.info(f"生成新view_token: {view_token} for URL: {url}")

        try:
            with self._get_cursor() as cursor:
                cursor.execute('''
                    INSERT INTO task_status
                    (task_id, view_token, url, download_url, use_speaker_recognition,
                     status, platform, media_id, processing_options, submitted_by, notify_targets)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                ''', (
                    task_id, view_token, url, download_url, use_speaker_recognition,
                    platform, media_id, json.dumps(normalized_options, sort_keys=True),
                    submitted_by,
                    json.dumps(
                        notify_targets if notify_targets is not None else {},
                        sort_keys=True,
                    ),
                ))

            logger.info(f"任务创建成功: {task_id}, view_token: {view_token}, download_url: {download_url}")
            return {
                "task_id": task_id,
                "view_token": view_token
            }
        except Exception as e:
            logger.error(f"创建任务失败: {e}")
            raise
    
    def update_task_status(self, task_id: str, status: str, platform: str = None,
                          media_id: str = None, title: str = None, author: str = None,
                          cache_id: int = None, download_url: str = None,
                          force: bool = False, error_message: str = None,
                          calibration_status: str = None, summary_status: str = None,
                          chapters_status: str = None,
                          terminal_snapshot: Optional[dict] = None,
                          skip_archive: bool = False,
                          suppress_terminal_notification: bool = False,
                          progress: Optional[dict] = None) -> bool:
        """
        更新任务状态

        终态黏性:一旦任务写入终态(success/failed),该行永远不会被后续调用覆写——
        下方 WHERE 子句无条件为 status NOT IN ('success','failed')，不读取
        force 的值，防止慢半拍的旧 worker、重复任务或异常重试把已完成的任务
        覆回处理中。force 无法绕过这层保护，见
        test_terminal_snapshot_is_write_once_even_with_force 锁死此行为。

        Args:
            task_id: 任务ID
            status: 状态 (queued/processing/calibrating/success/failed)
            platform: 平台名称
            media_id: 媒体ID
            title: 视频标题
            author: 作者
            cache_id: 关联的缓存ID
            download_url: 实际下载地址
            force: [deprecated，无调用方实际传 True] 当前实现中完全不生效——
                无论传 True 还是 False，终态(success/failed)永远不可覆写，
                非终态之间的转换走的也是同一句无条件 compare-and-set，行为
                完全相同。保留该参数仅为不破坏现有调用签名，不建议新代码
                依赖它；本次仅修正文档，未改动签名/删除参数。
            calibration_status: CalibrationStatus 取值(full/partial/none)，
                "诚实状态模型"落盘到 task_status 表，供 /api/audit/history 等查询消费。
                None 表示不更新该列。
            summary_status: SummaryStatus 取值(generated/skipped_short/failed/pending)，
                None 表示不更新该列。
            chapters_status: ChaptersStatus 取值，None 表示不更新该列。
            progress: 详细笔记生成进度对象，按 JSON 文本写入；None 表示不更新该列。
            suppress_terminal_notification: 为 True 时，本次终态写入**不产生**
                task_terminal_notifications 行（I6：抑制在写入期决定）。调用方
                （HTTP 建行后清理路径）据此表达「这个终态不该通知用户」；
                写完之后 DB 里没有任何可投递的行，不存在「先插 pending 再标
                sent」那个自找的崩溃窗口。
            skip_archive: 为 True 时跳过终态写入附带的同步审计快照归档
                （archive_task_snapshot）。默认 False 与原有行为一致：正常终态写入
                仍同步归档，保证 /api/audit/history 等查询可以立即看到
                新完成的任务。仅关闭清算（drain_non_terminal_tasks_on_
                shutdown）传 True：关闭路径与仍在跑的维护线程（如
                repair_task_snapshots）共享 _terminal_archive_lock，同步归档可能
                被它阻塞，从根上避开这个锁竞争窗口；跳过的
                归档由下次启动的 repair_task_snapshots 补录（它对已存在
                快照的任务直接跳过，天然幂等）。（本地 codex review
                第 7 轮 H3）
        """
        try:
            # 将空字符串转换为 None，避免存储无意义的空字符串
            if download_url is not None and isinstance(download_url, str) and not download_url.strip():
                download_url = None

            with self._get_cursor() as cursor:
                # 构建更新语句
                update_fields = ["status = ?"]
                params = [status]

                if platform:
                    update_fields.append("platform = ?")
                    params.append(platform)
                if media_id:
                    update_fields.append("media_id = ?")
                    params.append(media_id)
                if title:
                    update_fields.append("title = ?")
                    params.append(title)
                if author:
                    update_fields.append("author = ?")
                    params.append(author)
                if cache_id:
                    update_fields.append("cache_id = ?")
                    params.append(cache_id)
                if download_url is not None:  # 只有非空的 download_url 才更新
                    update_fields.append("download_url = ?")
                    params.append(download_url)
                if error_message is not None:
                    update_fields.append("error_message = ?")
                    params.append(error_message)
                if calibration_status is not None:
                    update_fields.append("calibration_status = ?")
                    params.append(calibration_status)
                if summary_status is not None:
                    update_fields.append("summary_status = ?")
                    params.append(summary_status)
                if chapters_status is not None:
                    update_fields.append("chapters_status = ?")
                    params.append(chapters_status)
                if progress is not None:
                    update_fields.append("progress = ?")
                    params.append(
                        json.dumps(progress, ensure_ascii=False, sort_keys=True)
                    )

                if status in ['success', 'failed']:
                    update_fields.append("completed_at = CURRENT_TIMESTAMP")
                    snapshot = dict(terminal_snapshot or {})
                    snapshot["status"] = status
                    if platform is not None:
                        snapshot["platform"] = platform
                    if media_id is not None:
                        snapshot["media_id"] = media_id
                    if title is not None:
                        snapshot["title"] = title
                    if author is not None:
                        snapshot["author"] = author
                    if calibration_status is not None:
                        snapshot["calibration_status"] = calibration_status
                    if summary_status is not None:
                        snapshot["summary_status"] = summary_status
                    if chapters_status is not None:
                        snapshot["chapters_status"] = chapters_status
                    if error_message is not None:
                        snapshot["error_message"] = error_message
                    update_fields.append("terminal_snapshot = ?")
                    params.append(
                        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
                    )

                params.append(task_id)

                # 所有转换都使用 compare-and-set。force 只保留为兼容参数，
                # 可用于非终态恢复，但永远不能覆盖已写入的终态快照。
                where = "task_id = ? AND status NOT IN (?, ?)"
                params.extend([TaskStatus.SUCCESS, TaskStatus.FAILED])

                query = f"UPDATE task_status SET {', '.join(update_fields)} WHERE {where}"
                cursor.execute(query, params)

                updated = cursor.rowcount == 1
                if updated and status in ['success', 'failed']:
                    cursor.execute(
                        """UPDATE local_uploads
                           SET terminal_at = (
                                   SELECT completed_at FROM task_status WHERE task_id = ?
                               ),
                               expires_at = CASE WHEN retention = '30d' THEN (
                                   SELECT datetime(completed_at, '+30 days')
                                   FROM task_status WHERE task_id = ?
                               ) ELSE NULL END
                           WHERE root_task_id = ? AND terminal_at IS NULL""",
                        (task_id, task_id, task_id),
                    )
                if not updated:
                    logger.info(
                        f"任务状态更新被终态黏性拦截(已是终态,跳过): {task_id} -> {status}"
                    )
                else:
                    logger.info(f"任务状态更新: {task_id} -> {status}")
                    if status in (TaskStatus.SUCCESS, TaskStatus.FAILED) and not suppress_terminal_notification:
                        cursor.execute(
                            '''INSERT INTO task_terminal_notifications
                               (task_id, status, error_message, completed_at)
                               SELECT task_id, status, error_message, completed_at
                               FROM task_status WHERE task_id = ?''',
                            (task_id,),
                        )

            # Cross-database writes cannot be atomic. Persist the task terminal
            # state first, then best-effort its audit-owned snapshot. A failed
            # snapshot never deletes the task row; startup/maintenance repair
            # can safely retry this idempotent upsert. skip_archive=True (shutdown
            # drain, see the Args docstring above) deliberately skips this
            # synchronous archive step to avoid contending on
            # _terminal_archive_lock with an in-flight maintenance call.
            if (
                updated
                and status in (TaskStatus.SUCCESS, TaskStatus.FAILED)
                and not skip_archive
            ):
                with self._terminal_archive_lock:
                    task = self.get_task_by_id(task_id)
                    if task is not None and self.audit_logger is not None:
                        try:
                            self.audit_logger.archive_task_snapshot(task)
                        except Exception:
                            logger.exception("终态任务审计快照归档失败，将由修复任务重试: {}", task_id)
            return updated

        except Exception as e:
            logger.error(f"更新任务状态失败: {e}")
            raise

    def list_unattempted_terminal_notifications(
        self, limit: int = 20, min_age_seconds: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """List eligible not-yet-sent rows, least-attempted first (I4).

        Ordering by `attempts` first means a permanently failing head cannot
        starve fresh rows: rows are never removed from this list, but a stuck
        row sinks to the tail instead of blocking everyone behind it. A
        positive age gate only delays freshly-created rows; their age grows
        monotonically, so every row becomes eligible and I4 still holds.
        """
        with self._get_cursor() as cursor:
            cursor.execute(
                '''SELECT task_id, status, error_message, created_at, completed_at,
                          notified_at, attempts
                   FROM task_terminal_notifications
                   WHERE notified_at IS NULL
                     AND (
                         ? <= 0
                         OR created_at <= datetime(
                             'now', printf('-%f seconds', ?)
                         )
                     )
                   ORDER BY attempts ASC, created_at ASC
                   LIMIT ?''',
                (float(min_age_seconds), float(min_age_seconds), int(limit)),
            )
            return [dict(row) for row in cursor.fetchall()]

    def count_attempted_terminal_notifications(self, threshold: int) -> int:
        """Count still-unsent rows whose attempts already reached threshold.

        Observation only: used to log a warning (I4 forbids hiding them).
        """
        with self._get_cursor() as cursor:
            cursor.execute(
                '''SELECT COUNT(*) FROM task_terminal_notifications
                   WHERE notified_at IS NULL AND attempts >= ?''',
                (int(threshold),),
            )
            return int(cursor.fetchone()[0])

    def mark_terminal_notification_attempted(self, task_id: str) -> None:
        """Increment attempts before a delivery attempt (observation counter)."""
        with self._get_cursor() as cursor:
            cursor.execute(
                '''UPDATE task_terminal_notifications
                   SET attempts = attempts + 1
                   WHERE task_id = ? AND notified_at IS NULL''',
                (task_id,),
            )

    def is_terminal_notification_pending(self, task_id: str) -> bool:
        """True when this row has not been marked sent yet.

        In-process mutual exclusion: two deliverers (the inline helper and the
        dispatcher) both re-check this under the process lock before sending.
        """
        with self._get_cursor() as cursor:
            cursor.execute(
                '''SELECT 1 FROM task_terminal_notifications
                   WHERE task_id = ? AND notified_at IS NULL''',
                (task_id,),
            )
            return cursor.fetchone() is not None

    def mark_terminal_notification_sent(self, task_id: str) -> None:
        """Set notified_at after the notifier accepted the send (I5)."""
        with self._get_cursor() as cursor:
            cursor.execute(
                '''UPDATE task_terminal_notifications
                   SET notified_at = CURRENT_TIMESTAMP
                   WHERE task_id = ? AND notified_at IS NULL''',
                (task_id,),
            )

    def get_terminal_channel_sent(self, task_id: str) -> Dict[str, bool]:
        """Return channels already recorded True for this outbox row."""
        with self._get_cursor() as cursor:
            cursor.execute(
                '''SELECT channel_sent FROM task_terminal_notifications
                   WHERE task_id = ?''',
                (task_id,),
            )
            row = cursor.fetchone()
        if row is None or not row["channel_sent"]:
            return {}
        payload = json.loads(row["channel_sent"])
        if not isinstance(payload, dict):
            raise ValueError(f"channel_sent must be a JSON object for task {task_id}")
        return {name: True for name, ok in payload.items() if ok is True}

    def record_terminal_channel_sent(
        self, task_id: str, channel_sent: Dict[str, bool],
    ) -> None:
        """Replace persisted True-channel map for a still-pending outbox row."""
        payload = json.dumps(
            {name: True for name, ok in channel_sent.items() if ok is True},
            sort_keys=True,
        )
        with self._get_cursor() as cursor:
            cursor.execute(
                '''UPDATE task_terminal_notifications
                   SET channel_sent = ?
                   WHERE task_id = ? AND notified_at IS NULL''',
                (payload, task_id),
            )

    def update_task_progress(self, task_id: str, progress: dict) -> bool:
        """仅更新非终态任务的 progress 元数据，不改变生命周期字段。"""
        try:
            progress_json = json.dumps(progress, ensure_ascii=False, sort_keys=True)
            with self._get_cursor() as cursor:
                cursor.execute(
                    "UPDATE task_status SET progress = ? WHERE task_id = ? "
                    "AND status NOT IN ('success', 'failed')",
                    (progress_json, task_id),
                )
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(f"更新任务进度失败: {e}")
            raise

    def stage_progress_sink(self, task_id: str) -> Callable[[dict], bool]:
        return lambda progress: self.update_task_progress(task_id, progress)

    def get_non_terminal_task_ids(self) -> frozenset:
        """返回 task_status 表当前处于非终态（queued/processing/calibrating）
        的 task_id 集合快照。

        用途：RuntimeContext.start() 在进程启动时刻记录这份快照
        （startup_recovery_task_ids），供 _periodic_maintenance 的启动
        恢复重试（recovery_pending 置位时）传给 recover_orphaned_tasks(
        restrict_to_task_ids=...)，精确圈定"本进程启动之前就已存在、且
        启动时仍处于非终态"的这批任务。

        L2 修复（CI review 第 5 轮 P1）：取代此前的 rowid 水位线方案
        （本地 codex review 第 7 轮 H4 引入）——那个方案的前提是 SQLite
        隐式 rowid 严格单调递增，但 task_status 表用 TEXT 主键
        （task_id），没有声明 INTEGER PRIMARY KEY 来接管/别名 rowid，也
        没有 AUTOINCREMENT 关键字防止复用：删除当前持有表内最大 rowid
        的那一行后，下一次插入会复用那个 rowid（SQLite 的默认分配规则是
        "比表内当前最大 rowid 大 1"；曾经的最大值所在行一旦被删除，
        "当前最大"就会回落，新插入行的 rowid 也就跟着回落，可能落回启动
        时记录的水位线以下）。recovery_pending 长期悬而不决、且服务持续
        运行期间任务不断创建/终态化/被 cleanup_task_status 按保留期删除
        的场景下，这足以让一个启动之后才创建的全新任务复用到 <= 水位线
        的 rowid，被下一次恢复重试误判成启动前的僵尸任务、误杀写成
        failed——而这个误判一旦发生，真正在跑的 worker 之后想把它写成
        success 时，会被终态 CAS 挡回去。

        改用显式 task_id 集合从根上消除这整类问题：这份集合在调用的这一
        刻一次性拍下，此后永远不会再增长（不会有新 task_id 被加进来），
        后续任何新创建的任务，无论它的 rowid 如何变化、是否发生过复用，
        只要它的 task_id 不在这份集合里，就不可能被恢复重试误杀。

        Returns:
            frozenset: 当前处于 QUEUED/PROCESSING/CALIBRATING 的
                task_id 集合；空表或全部终态时返回空集合。
        """
        with self._get_cursor() as cursor:
            cursor.execute(
                "SELECT task_id FROM task_status WHERE status IN (?, ?, ?)",
                (TaskStatus.QUEUED, TaskStatus.PROCESSING, TaskStatus.CALIBRATING),
            )
            return frozenset(row[0] for row in cursor.fetchall())

    def _fail_non_terminal_tasks(
        self, *, reason: str, error_message: str, restrict_to_task_ids: Optional[frozenset] = None,
        deadline_seconds: Optional[float] = None, skip_archive: bool = False,
        created_before: Optional[str] = None, exclude_task_ids: Optional[set] = None,
    ) -> int:
        """共享的逐任务终态写入循环，供 recover_orphaned_tasks()（启动恢复）与
        drain_non_terminal_tasks_on_shutdown()（优雅关闭清算）复用。

        两者都要把仍处于 queued/processing/calibrating 的任务经
        update_task_status 的既有 CAS 终态路径写成 failed，附带结构一致的
        terminal_snapshot（只有 reason/error_message 不同）——独立抽出这段
        循环是为了不让"终态必须带不可变快照"这条不变式被两处调用方各自
        实现一遍、其中一处将来悄悄漏掉快照组装或退化成裸 UPDATE。

        逐任务调用 update_task_status（而非一条 UPDATE 覆盖所有行），复用它
        既有的终态快照组装与 CAS 保护。两个场景下待处理任务量通常都很小
        （正常运行时非终态任务不会持续积压），逐条处理的开销可以接受。CAS
        语义因此也保持：update_task_status 自身的
        `WHERE status NOT IN (success, failed)` 保护仍然生效，即使在下面
        SELECT 之后、逐条 UPDATE 之前的窗口期里某个任务被并发地转成了
        终态，也不会被这里覆盖。

        Args:
            reason: 写入 terminal_snapshot["reason"] 的标记
                （"orphaned_on_startup" / "shutdown_drain"）。
            error_message: 写入 task_status.error_message 的说明文本。
            restrict_to_task_ids: 可选的 task_id 白名单（见
                get_non_terminal_task_ids 的详细说明，CI review 第 5 轮
                P1，取代此前基于 rowid 单调性假设、被 rowid 复用打破的
                水位线参数）。传入时只处理 task_id 落在这个集合里的行——
                集合在调用方那一侧一次性拍下、此后不会再增长，天然免疫
                后续任何 rowid 复用。None（默认）保留原有行为：不加限制，
                处理全部非终态行，这是 drain_non_terminal_tasks_on_shutdown
                与启动时首次调用 recover_orphaned_tasks() 的既有用法，
                两者都不需要这层限制。
            deadline_seconds: 可选的总预算（秒），逐任务处理前检查经过的墙钟
                时间，超出预算立即停止并返回已完成的计数（本地 codex review
                第 7 轮 H3）：关闭清算此前无界执行——非终态任务量大、或单个
                任务的终态写入被拖慢（如磁盘 IO 抖动），都可能长时间阻塞
                aclose()，违反"aclose 有界返回"的既定约束。None（默认）保留
                原有行为：不设预算，这是 recover_orphaned_tasks() 的既有
                用法——启动期阻塞是可接受的既有特性，不在本次改动范围内。
                预算耗尽时尚未处理的任务保持非终态，由下一次启动的孤儿恢复
                兜底（语义闭环已经存在，见 recover_orphaned_tasks 的文档）。
            skip_archive: 透传给 update_task_status 的同名参数（见其文档）。
                关闭清算传 True，避开与仍在跑的维护线程共享的
                _terminal_archive_lock 竞争；跳过的归档由下次启动的
                repair_task_snapshots 补录。
            created_before: 可选的 created_at 上界（字符串，格式与
                cleanup_task_status 的 cutoff 相同：SQLite
                CURRENT_TIMESTAMP 的 "YYYY-MM-DD HH:MM:SS" UTC 文本，
                直接做字符串比较）。传入时只扫描 created_at 严格早于
                该值的行——供 reconcile_runtime_orphaned_tasks（本地
                codex review 第 12 轮 P1 发现 c）的运行期对账使用，
                只处理明显超出预期时长的任务，避免误判仍在合理处理
                时间窗口内的任务。None（默认）不限制，保留原有行为。
            exclude_task_ids: 可选的 task_id 排除集合——命中的行即使
                满足上面所有条件也不会被这次调用处理。供
                reconcile_runtime_orphaned_tasks 传入进程内在途任务
                登记表（RuntimeContext.inflight_registry）当前登记的
                task_id，防止把仍在正常处理中的任务误判为孤儿——见
                该方法的详细说明。None（默认）不排除任何行，这是
                recover_orphaned_tasks() 与 drain_non_terminal_tasks_
                on_shutdown() 的既有用法，两者都不需要这层排除。

        Returns:
            int: 被标记为 failed 的任务数。
        """
        # deadline 提前到 SELECT 之前计算 + 连接级 busy_timeout 收窄
        # （本地 codex review 第 12 轮 P2 发现 e）：deadline_seconds 此前
        # 只在下面的 Python 循环里被"尊重"——SELECT 和逐条 UPDATE 各自
        # 底层的 SQLite 调用完全不知道还剩多少预算，连接的 busy_timeout
        # 默认继承 sqlite3.connect() 的 timeout=5.0（~5000ms），单次锁
        # 竞争最坏可以真的等满 5s，即使 deadline_seconds 传入的是远小于
        # 5s 的值（如关闭链路其它阶段已经消耗大半预算后剩下的零头）。
        # 这里只在 deadline_seconds 有值时（即调用方真的要一份有界预算
        # ——目前只有 drain_non_terminal_tasks_on_shutdown 会传）才收紧
        # busy_timeout；recover_orphaned_tasks 的既有无界用法（deadline_
        # seconds=None）不受影响，busy_timeout_bounded 保持 False，跳过
        # 下面所有收紧/复位逻辑，与旧行为完全一致。
        deadline = (
            time.monotonic() + deadline_seconds if deadline_seconds is not None else None
        )
        busy_timeout_bounded = deadline is not None
        if deadline is not None and time.monotonic() >= deadline:
            # 预算在发起任何查询前就已经耗尽（本地 codex review 第 12 轮
            # P2 发现 e：此前初始 SELECT 完全不受 deadline 保护，总在
            # deadline 计算好之前就已经执行）——连第一步 SELECT 都不发起，
            # 未处理的任务留给下一次触发时机兜底（recover_orphaned_tasks
            # 的启动恢复，或 reconcile_runtime_orphaned_tasks 的运行期
            # 对账）。
            logger.warning(
                f"{reason}: 清算预算({deadline_seconds}s)在发起查询前已耗尽，"
                f"整体跳过，未清算的任务留给下一次触发时机兜底"
            )
            return 0

        try:
            if busy_timeout_bounded:
                self._apply_connection_busy_timeout_ms(
                    self._shutdown_drain_busy_timeout_ms(deadline)
                )
            # WHERE 子句只按 status 过滤非终态行——restrict_to_task_ids（L2 修复，CI
            # review 第 5 轮 P1）改在下面 Python 侧按 task_id 白名单过滤（不再拼进 SQL，
            # 详见下方注释），与 created_before 各自独立生效、可以自由组合。
            with self._get_cursor() as cursor:
                where_clauses = ["status IN (?, ?, ?)"]
                params: List[Any] = [
                    TaskStatus.QUEUED, TaskStatus.PROCESSING, TaskStatus.CALIBRATING,
                ]
                if created_before is not None:
                    where_clauses.append("created_at < ?")
                    params.append(created_before)
                cursor.execute(
                    f"SELECT task_id FROM task_status WHERE {' AND '.join(where_clauses)}",
                    params,
                )
                stuck_task_ids = [row[0] for row in cursor.fetchall()]

            # 白名单收紧（L2 修复，CI review 第 5 轮 P1）：同样在 Python 侧过滤而不拼
            # 动态 SQL IN 子句——启动恢复重试场景待处理任务量通常很小，且这份集合本身
            # 就是调用方一次性拍下的快照，没有必要为了省一次 Python 过滤而在 SQL 里
            # 拼接 N 个占位符。restrict_to_task_ids=None（默认）不加这层限制。
            if restrict_to_task_ids is not None:
                stuck_task_ids = [
                    task_id for task_id in stuck_task_ids
                    if task_id in restrict_to_task_ids
                ]

            # 登记表排除（本地 codex review 第 12 轮 P1 发现 c）：在 Python 侧过滤而不拼
            # 动态 SQL IN 子句——两个场景（启动恢复/关闭清算）待处理任务量通常很小，运行期对账
            # 场景在移除上面登记表应关注的任务后剩余量也不大，简单可读
            # 优先于拼接 N 个占位符的 SQL。
            if exclude_task_ids:
                stuck_task_ids = [
                    task_id for task_id in stuck_task_ids
                    if task_id not in exclude_task_ids
                ]

            recovered_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            count = 0
            for index, task_id in enumerate(stuck_task_ids):
                if deadline is not None and time.monotonic() >= deadline:
                    remaining = len(stuck_task_ids) - index
                    logger.warning(
                        f"{reason}: 清算预算({deadline_seconds}s)耗尽，停止处理，"
                        f"剩余 {remaining} 个非终态任务未清算，将由下次启动的孤儿恢复兜底"
                    )
                    break
                if busy_timeout_bounded:
                    # 每条任务前刷新 busy_timeout（本地 codex review 第 12 轮
                    # P2 发现 e）：剩余预算随循环推进不断缩小，固定在循环外
                    # 设一次会让后面几条任务的单次 UPDATE 仍然拿着一份过大的
                    # busy_timeout，同样可能超出这次调用真实剩余的预算。
                    self._apply_connection_busy_timeout_ms(
                        self._shutdown_drain_busy_timeout_ms(deadline)
                    )
                updated = self.update_task_status(
                    task_id,
                    TaskStatus.FAILED,
                    error_message=error_message,
                    terminal_snapshot={
                        "recovered": True,
                        "reason": reason,
                        "recovered_at": recovered_at,
                    },
                    skip_archive=skip_archive,
                )
                if updated:
                    count += 1
            return count
        finally:
            if busy_timeout_bounded:
                self._apply_connection_busy_timeout_ms(_DEFAULT_SQLITE_BUSY_TIMEOUT_MS)

    def recover_orphaned_tasks(self, restrict_to_task_ids: Optional[frozenset] = None) -> int:
        """启动恢复:将中断的非终态任务标记为 failed，并写入终态快照.

        任务队列存在内存中,进程崩溃/重启时正在处理的任务会随队列丢失,
        DB 里会永远停在 queued/processing/calibrating。启动时调用一次,
        把这些僵尸任务统一标为 failed,避免客户端白白轮询到超时。标 failed
        而非重新入队,避免重复下载/扣费。

        逐任务终态写入循环见 _fail_non_terminal_tasks（与关闭清算共用）。

        restrict_to_task_ids 参数（本地 codex review 第 6 轮 G3 引入
        cutoff，第 7 轮 H4 改为 rowid 水位线语义，CI review 第 5 轮 P1
        发现 rowid 水位线在非 AUTOINCREMENT 表上会被 rowid 复用打破、
        改为显式 task_id 快照）：启动时这一次性调用（app.py::
        startup_event）不需要它——此刻进程刚起、内存队列必然为空，DB
        里任何非终态行都保证是上一个进程崩溃遗留的僵尸，全部扫描安全。
        但如果这次调用本身抛异常（如 audit.db/cache.db 锁争用），
        startup_event 只会记日志、置位 RuntimeContext.recovery_pending
        后继续启动——遗留的非终态任务在服务正常运行期间会永久悬挂，
        除非有后续机制重试。app.py::_periodic_maintenance 提供了这个
        重试：仅当 recovery_pending 置位时才在周期维护里再调用一次本
        方法，但绝不能重新扫描全表——这时进程已经跑了一段时间，自己刚
        受理的新任务也可能正巧处于 queued/processing/calibrating，把
        它们也标 failed 就是"误杀活任务"。因此重试时会带上
        restrict_to_task_ids=RuntimeContext.startup_recovery_task_ids
        （进程启动时刻拍下的 task_status 表非终态 task_id 快照，见
        get_non_terminal_task_ids），只处理这个固定集合里的行——集合
        本身不会再增长，本进程后来创建的新任务，无论其 rowid 是否复用
        了旧行释放出来的编号，task_id 都不可能出现在这份启动前快照里，
        不会被波及。

        Args:
            restrict_to_task_ids: 见上，透传给 _fail_non_terminal_tasks；
                None 表示不限制（启动时首次调用的既有行为）。

        Returns:
            int: 被恢复(标记为 failed)的任务数
        """
        try:
            count = self._fail_non_terminal_tasks(
                reason="orphaned_on_startup",
                error_message="Task interrupted by service restart",
                restrict_to_task_ids=restrict_to_task_ids,
            )
            if count:
                logger.warning(
                    f"启动恢复:将 {count} 个中断任务"
                    f"(queued/processing/calibrating)标记为 failed"
                )
            else:
                logger.info("启动恢复:无中断任务需要处理")
            return count
        except Exception as e:
            logger.error(f"启动恢复扫描失败: {e}")
            raise

    def drain_non_terminal_tasks_on_shutdown(
        self, *, deadline_seconds: Optional[float] = None,
    ) -> int:
        """优雅关闭清算:进程退出前将仍处于非终态的任务标记为 failed.

        与 recover_orphaned_tasks 是同一类问题的两个触发时机：aclose()/
        close() 取消队列消费者、停掉线程池后，仍停在 queued/processing/
        calibrating 的任务此前会被静默丢弃，只能等下一次启动的孤儿恢复
        才被发现，期间客户端会一直轮询到超时。

        调用方 RuntimeContext._finish_close（见 api/context.py）不再要求
        resources_safe=True 才调用这里（本地 codex review 第 6 轮 G2 修复）
        ——resources_safe=False 的超时路径（尤其是 LLM 排队积压导致
        llm_drained 等待超时，llm_executor.shutdown(cancel_futures=True)
        直接取消掉尚未开始跑的 LLM future，那些任务永远不会走到
        llm_ops._handle_llm_task 里的终态写入）恰恰是最需要这里兜底清算的
        场景。与仍在真实运行的 worker 竞争的取舍：update_task_status 的
        CAS（一旦终态即不可覆盖）保证原子性——若某个仍在运行的 worker
        稍后才真正完成并尝试写 success，而这里已经先把同一任务写成了
        failed，那次真实的 success 会被 CAS 挡回去，等同于把一次本该成功
        的任务误判为失败；但进程本就在退出，任务的产物（若已生成）仍留在
        缓存里，下次同样的请求会直接命中缓存，不会真的丢失工作成果——这
        比"任务永久卡在非终态、客户端轮询到超时"的默认结果更好，因此接受
        这个取舍（详见 _finish_close 的说明）。

        总预算与跳过同步归档（本地 codex review 第 7 轮 H3）：此前本方法
        无期限地逐任务处理——非终态任务量大、或单个任务的终态写入被拖慢
        （如磁盘 IO 抖动），都可能长时间阻塞 aclose()，违反"aclose 有界
        返回"的既定约束；且终态写入默认会同步归档审计快照
        （update_task_status 内部持有 _terminal_archive_lock），若此刻
        恰好有一次维护调用（如 repair_task_snapshots）正持有同一把锁，
        关闭清算会被它阻塞。两个问题的修复：deadline_seconds 给整个清算
        循环设置总预算，逐任务处理前检查剩余预算，超时立即停止（未清算的
        任务保持非终态，由下一次启动的孤儿恢复兜底，语义闭环已经存在）；
        终态写入固定跳过同步归档（_fail_non_terminal_tasks 内部
        skip_archive=True），从根上避开 _terminal_archive_lock 的竞争——
        跳过的归档同样由下次启动的 repair_task_snapshots 补录（它对已存在
        快照的任务直接跳过，天然幂等）。

        本方法自身只做同步阻塞查询，不接触网络/线程；调用方决定是否需要
        兜底捕获异常（关闭路径应当兜底以保证进程能退出，其他调用方——
        目前没有——可以按各自需要处理异常）。

        Args:
            deadline_seconds: 清算循环的总预算（秒），透传给
                _fail_non_terminal_tasks 的同名参数。None（默认）表示不设
                预算，保留原有的无界行为，供直接调用本方法的测试/脚本使用；
                真实关闭路径由 RuntimeContext._drain_non_terminal_tasks_on_
                shutdown 显式传入 WORKER_STOP_TIMEOUT_SECONDS，与
                _stop_workers 的三段有界等待同一量级。

        Returns:
            int: 被清算(标记为 failed)的任务数
        """
        try:
            count = self._fail_non_terminal_tasks(
                reason="shutdown_drain",
                error_message="Task interrupted by service shutdown",
                deadline_seconds=deadline_seconds,
                # 关闭路径固定跳过同步审计快照归档，避开与仍在跑的维护
                # 线程共享的 _terminal_archive_lock 竞争——归档交给下次
                # 启动的 repair_task_snapshots 补录（见上方类文档说明）。
                skip_archive=True,
            )
            if count:
                logger.warning(
                    f"关闭清算:将 {count} 个仍处于非终态"
                    f"(queued/processing/calibrating)的任务标记为 failed"
                )
            else:
                logger.info("关闭清算:无非终态任务需要处理")
            return count
        except Exception as e:
            logger.error(f"关闭清算扫描失败: {e}")
            raise

    def reconcile_runtime_orphaned_tasks(
        self, *, exclude_task_ids: Optional[set] = None,
        grace_period_seconds: float = RUNTIME_RECONCILE_GRACE_SECONDS,
        now: Optional[datetime.datetime] = None,
    ) -> int:
        """运行期对账（本地 codex review 第 12 轮 P1 发现 c）：周期维护
        （app.py::_periodic_maintenance）每轮调用，把"非终态 + 不在进程内
        在途任务登记表 + created_at 早于宽限期"的任务行经既有 CAS 终态
        循环收敛为 failed。

        动机：队列拒绝（task_queue/llm_queue 满）时的清理路径会尝试把已
        落库为 queued/processing 的任务行 CAS 成 failed（见
        api/routes/tasks.py 两处 503 分支），但这次清理写入本身也可能
        失败（如 DB 瞬时锁争用）——此时任务行永久停留在非终态，且不属于
        aclose() 关闭清算或启动孤儿恢复覆盖的任一触发时机（两者只在
        重启/关闭时点各触发一次，服务持续运行期间无人再看这行）。这里
        补上运行期的第三个触发时机，闭合这道此前不存在的运行期收敛缺口。

        双重保护，登记表优先：调用方（_periodic_maintenance）传入
        RuntimeContext.inflight_registry.all_task_ids()（两个 kind 的
        并集）作为 exclude_task_ids——只要任务仍在登记表里，不论运行多久
        都不会被这里判定为孤儿，这是比 created_at 时间阈值更强的保护
        （登记表是进程内实时状态，时间阈值只是它覆盖不到时的第二道保险，
        见 RUNTIME_RECONCILE_GRACE_SECONDS 上方的取值依据）。

        与 recover_orphaned_tasks/drain_non_terminal_tasks_on_shutdown
        共用同一套逐任务 CAS 终态写入循环（_fail_non_terminal_tasks），
        reason 换成 "runtime_reconcile" 以便与另外两个触发时机在
        terminal_snapshot 里区分。

        Args:
            exclude_task_ids: 当前登记表里仍处于受理中/执行中的 task_id
                集合，这些行即使非终态也绝不能被本方法收敛。None 等价于
                空集合（不排除任何行）——调用方原则上总应显式传入登记表
                快照，None 只用作防御性默认值。
            grace_period_seconds: 宽限期（秒），只处理 created_at 早于
                (now - grace_period_seconds) 的行，见上方
                MAX_EXPECTED_TASK_DURATION_SECONDS/
                RUNTIME_RECONCILE_GRACE_SECONDS 的取值依据。
            now: 计算 cutoff 的 UTC 时间基准（tz-aware），None 时内部自取
                datetime.datetime.now(datetime.timezone.utc)（供测试注入，
                与 cleanup_task_status 的 now 参数同一约定）。

        Returns:
            int: 被收敛为 failed 的任务数。
        """
        effective_now = (
            now if now is not None else datetime.datetime.now(datetime.timezone.utc)
        )
        # 与 cleanup_task_status 同款 cutoff 格式（见其文档）：task_status
        # 的 created_at 由 SQLite CURRENT_TIMESTAMP 写入，固定为 UTC、无
        # 时区后缀的 "YYYY-MM-DD HH:MM:SS"，这里用同样格式生成 cutoff 参与
        # 字符串比较，避免依赖 sqlite3 模块的隐式 datetime adapter。
        created_before = (
            effective_now - datetime.timedelta(seconds=grace_period_seconds)
        ).strftime('%Y-%m-%d %H:%M:%S')
        try:
            count = self._fail_non_terminal_tasks(
                reason="runtime_reconcile",
                error_message=(
                    "Task exceeded expected runtime without being tracked as "
                    "in-flight; reconciled by periodic maintenance"
                ),
                created_before=created_before,
                exclude_task_ids=exclude_task_ids or set(),
            )
            if count:
                logger.warning(f"运行期对账：将 {count} 个疑似孤儿任务标记为 failed")
            else:
                logger.info("运行期对账：无需要收敛的任务")
            return count
        except Exception as e:
            logger.error(f"运行期对账失败: {e}")
            raise

    def get_task_by_id(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        根据任务ID获取任务信息
        
        Args:
            task_id: 任务ID
            
        Returns:
            Dict: 任务信息
        """
        try:
            with self._get_cursor() as cursor:
                cursor.execute("SELECT * FROM task_status WHERE task_id = ?", (task_id,))
                row = cursor.fetchone()
        except Exception as e:
            logger.error(f"获取任务信息失败: {e}")
            return None

        if row is None:
            return None
        task = dict(row)
        for field in ("processing_options", "terminal_snapshot"):
            if task.get(field):
                try:
                    task[field] = json.loads(task[field])
                except (TypeError, json.JSONDecodeError):
                    logger.warning("Invalid {} JSON for task {}", field, task_id)
                    task[field] = None
        if task.get("notify_targets") is not None:
            task["notify_targets"] = json.loads(task["notify_targets"])
            if not isinstance(task["notify_targets"], dict):
                raise ValueError(
                    f"notify_targets must be a JSON object for task {task_id}"
                )
        if task.get("progress") is not None:
            try:
                progress = json.loads(task["progress"])
            except (TypeError, json.JSONDecodeError):
                logger.warning("Invalid progress JSON for task {}", task_id)
                progress = None
            if not isinstance(progress, dict):
                logger.warning(
                    "Progress JSON is not an object for task {}", task_id
                )
                progress = None
            task["progress"] = progress
        return task
    
    def get_task_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        """
        根据view_token获取任务信息

        排序策略分三段，不穷举具体状态值，避免状态机演进（新增状态）时腐化：
        - success 永远最高优先级（优先返回成功状态的任务）
        - failed 永远垫底，避免旧的失败记录掩盖同一 view_token 下更新的、
          仍在处理中（queued/processing/calibrating 等）或已成功的任务
        - 其余任何状态（不管是当前已知的还是未来新增的）统一排在中间优先级，
          组内按 created_at DESC 排序，返回最新的一条
        （具体排序表达式见类级常量 _TASK_STATUS_PRIORITY_ORDER_BY）

        K4 修复（本地 codex review 第 8 轮）：此前只取排序后的第一条候选，
        若它的审计快照标记 content_expired 就直接整体返回 None——但同一个
        view_token 下可能存在排序更靠后、仍然有效（未过期）的兄弟任务
        （例如清理流程在"标记过期"与"物理删除"之间崩溃残留、或新任务复用了
        同一 view_token），这条过期候选会把它们一并遮蔽，本该可见的有效
        任务因此查不到。现在改为按排序依次遍历候选，过期的跳过继续看下一
        条，全部过期（或压根没有候选）才返回 None——既保持既有排序语义，
        又不再让单条过期兄弟行拖垮整个 view_token 的可见性。

        Args:
            view_token: 查看token

        Returns:
            Dict: 任务信息
        """
        if not view_token or view_token.startswith("upload_"):
            return None
        try:
            with self._get_cursor() as cursor:
                # success 最高优先级；failed 垫底；其余状态居中按最新排序。
                # 不加 LIMIT 1：需要在过期候选上跳过继续看下一条，见上方
                # K4 修复说明。
                cursor.execute(f"""
                    SELECT * FROM task_status
                    WHERE view_token = ?
                    ORDER BY
                        {self._TASK_STATUS_PRIORITY_ORDER_BY}
                """, (view_token,))
                for row in cursor.fetchall():
                    task = dict(row)
                    if self.audit_logger is not None:
                        snapshot = self.audit_logger.get_task_snapshot(task["task_id"])
                        if snapshot and snapshot.get("content_expired"):
                            logger.warning(
                                "跳过已撤销的候选任务，继续查找同 view_token 下的有效任务: "
                                "task_id={}", task["task_id"]
                            )
                            continue
                    return task
                return None

        except Exception as e:
            logger.error(f"根据view_token获取任务信息失败: {e}")
            return None

    def list_tasks_by_view_token(self, view_token: str) -> List[Dict[str, Any]]:
        """按 view_token 枚举 cache.db task_status 里的全部任务行（任意状态，
        含尚未终态的 queued/processing/calibrating 等），只投影归属判定需要
        的最小字段。

        用途：routes/audit.py::get_task_summary 的 view_token 归属校验
        （本地 codex review 第 5 轮 F2）。此前该校验只兜底
        `task_audit_snapshots` 里同一 view_token 下的其它任务——但那张表
        只有任务终态归档后才有对应行（见 AuditLogger.archive_task_snapshot
        的调用时机：任务完成时/repair_task_snapshots 补录）。同一
        view_token 下，若当前用户自己提交的任务尚未终态（还在排队/处理
        中），它在 task_audit_snapshots 里完全没有行，仅存在于这里
        （cache.db 的 task_status），旧的两级归属检查会漏掉它，导致合法
        提交者查询自己尚在处理中的任务摘要时被误判为 403。

        R1（PR3 review hardening）：跳过已撤销（content_expired）的候选行，
        与 get_task_by_view_token 对同一份 task_status 结果集的处理方式
        （上方方法的 K4 修复）保持同一语义——撤销时 AuditLogger.expire_
        task_snapshot 会把 task_audit_snapshots 里对应行的 view_token 置
        NULL、content_expired 置 1，但 cache.db 这张 task_status 表不受
        影响，撤销后残留的行仍然带着原 submitted_by。若不过滤，这行残留
        证据会被 routes/audit.py::check_view_token_ownership 当作"正面
        归属证据"采信，让已撤销任务的提交者继续凭共享 view_token 读取
        （甚至触发 recalibate）该 view_token 下其他人仍然有效的任务。

        轻量性：`view_token` 列已有索引 `idx_view_token`（见
        `_init_database`），且一个 view_token 下的任务行数通常是个位数
        （同 URL/同 platform+media_id 重复提交才会复用同一个 view_token，
        见 create_task 的查重策略），不会是全表扫描或大结果集；逐行查一次
        审计快照的开销可忽略。

        Args:
            view_token: 查看token

        Returns:
            List[Dict]: 每条为 {"task_id": str, "submitted_by": Optional[str]}，
            已跳过 content_expired 的行，按 task_status 表的自然顺序返回，
            不保证排序（调用方只需要做成员归属判定，不关心顺序）。查询异常
            时返回空列表并记录日志，与本类其它只读查询方法（如
            get_task_by_id）的 fail-safe 约定一致——调用方（归属校验）在
            拿不到数据时会退回既有的两级检查，不会因为这里异常而整体失败。
        """
        try:
            with self._get_cursor() as cursor:
                cursor.execute(
                    "SELECT task_id, submitted_by FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                rows = cursor.fetchall()

            results = []
            for row in rows:
                task_id, submitted_by = row[0], row[1]
                if self.audit_logger is not None:
                    snapshot = self.audit_logger.get_task_snapshot(task_id)
                    if snapshot and snapshot.get("content_expired"):
                        logger.warning(
                            "跳过已撤销的候选任务，不作为 view_token 归属证据: "
                            "task_id={}", task_id
                        )
                        continue
                results.append({"task_id": task_id, "submitted_by": submitted_by})
            return results
        except Exception as e:
            logger.error(f"按view_token枚举任务失败: {e}")
            return []

    def task_exists(self, task_id: str) -> bool:
        """Check task existence for cross-database cleanup; database errors propagate."""
        with self._get_cursor() as cursor:
            cursor.execute("SELECT 1 FROM task_status WHERE task_id=?", (task_id,))
            return cursor.fetchone() is not None
    
    def _resolve_summary_state(
        self, task_info: Dict[str, Any], cache_data: Dict[str, Any]
    ) -> tuple:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self)._resolve_summary_state(task_info, cache_data)

    def get_view_data_by_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self).get_view_data_by_token(view_token)
    
    def get_cache_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self).get_cache_by_view_token(view_token)

    def get_existing_task_by_url(self, url: str, use_speaker_recognition: bool = False) -> Optional[Dict[str, Any]]:
        # Deprecated: use TaskDedup
        from ..api.services.task_dedup import TaskDedup

        return TaskDedup(self).get_existing_task_by_url(url, use_speaker_recognition)

    def get_existing_task_by_media(self, platform: str, media_id: str,
                                   use_speaker_recognition: bool = False) -> Optional[Dict[str, Any]]:
        # Deprecated: use TaskDedup
        from ..api.services.task_dedup import TaskDedup

        return TaskDedup(self).get_existing_task_by_media(
            platform, media_id, use_speaker_recognition
        )

    def update_task_llm_config(self, task_id: str, llm_config: Dict[str, Any]) -> bool:
        """
        更新任务的 LLM 模型配置信息

        Args:
            task_id: 任务ID
            llm_config: LLM 模型配置字典，包含:
                - calibrate_model: 校对模型
                - calibrate_reasoning_effort: 校对模型推理强度
                - summary_model: 总结模型
                - summary_reasoning_effort: 总结模型推理强度
                - validator_model: 校验模型
                - validator_reasoning_effort: 校验模型推理强度
                - risk_detected: 是否检测到风险内容
                - recorded_at: 记录时间

        Returns:
            bool: 是否更新成功
        """
        try:
            # 添加记录时间
            if 'recorded_at' not in llm_config:
                llm_config['recorded_at'] = datetime.datetime.now().isoformat()

            llm_config_json = json.dumps(llm_config, ensure_ascii=False)

            with self._get_cursor() as cursor:
                cursor.execute(
                    "UPDATE task_status SET llm_config = ? WHERE task_id = ?",
                    (llm_config_json, task_id)
                )

                if cursor.rowcount > 0:
                    logger.info(f"LLM配置已保存: task_id={task_id}, risk_detected={llm_config.get('risk_detected', False)}")
                    return True
                else:
                    logger.warning(f"未找到任务: {task_id}")
                    return False

        except Exception as e:
            logger.error(f"更新LLM配置失败: {e}")
            return False

    def get_task_llm_config(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取任务的 LLM 模型配置信息

        Args:
            task_id: 任务ID

        Returns:
            Dict: LLM 模型配置字典，如果不存在则返回 None
        """
        try:
            with self._get_cursor() as cursor:
                cursor.execute(
                    "SELECT llm_config FROM task_status WHERE task_id = ?",
                    (task_id,)
                )
                row = cursor.fetchone()

                if row and row['llm_config']:
                    return json.loads(row['llm_config'])
                return None

        except Exception as e:
            logger.error(f"获取LLM配置失败: {e}")
            return None

    def _get_llm_config_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self)._get_llm_config_by_view_token(view_token)
