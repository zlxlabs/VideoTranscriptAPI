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
from contextlib import closing, contextmanager
import threading
import time
from ..utils.logging import setup_logger
from ..utils.task_status import TaskStatus
from ..llm.prompts.schemas.speaker_mapping import SPEAKER_MAPPING_SCHEMA_VERSION
from .variant_isolation import CacheGenerationMismatch, require_cache_generation, resolve_variant_artifact_dir
from .schema import _SchemaMixin
from .local_upload_store import _LocalUploadStoreMixin
from .artifact_store import _ArtifactStoreMixin
from .speaker_mapping_store import _SpeakerMappingStoreMixin
from .cleanup import _CleanupMixin
from .task_store import _TaskStoreMixin
from .task_recovery import (
    MAX_EXPECTED_TASK_DURATION_SECONDS,
    RUNTIME_RECONCILE_GRACE_SECONDS,
    _DEFAULT_SQLITE_BUSY_TIMEOUT_MS,
    _TaskRecoveryMixin,
)

logger = setup_logger("cache_manager")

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


class CacheManager(
    _SchemaMixin,
    _LocalUploadStoreMixin,
    _ArtifactStoreMixin,
    _SpeakerMappingStoreMixin,
    _CleanupMixin,
    _TaskStoreMixin,
    _TaskRecoveryMixin,
):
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
    def _get_cursor(self, *, task_id: Optional[str] = None):
        """获取数据库游标的上下文管理器"""
        try:
            conn = self._get_connection()
            with closing(conn.cursor()) as cursor, conn:
                yield cursor
        except Exception as e:
            if task_id is None:
                logger.error(f"数据库操作失败: {e}")
            else:
                logger.error("TASK-READ-FAILED task_id={}: {}", task_id, e)
            raise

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

    def close(self):
        """关闭数据库连接"""
        if hasattr(self._local, 'connection'):
            self._local.connection.close()
