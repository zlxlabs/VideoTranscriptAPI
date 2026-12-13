"""Cache statistics and retention cleanup for :class:`CacheManager`."""

import datetime
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..utils.logging import setup_logger
from ..utils.task_status import TaskStatus

logger = setup_logger("cache_manager")

# Grep-able marker for cleanup candidates whose recorded path lives outside the
# storage root the sweep is currently configured with (#415). Such a candidate
# is never deleted physically, only retired from the database.
CLEANUP_OUT_OF_ROOT_SKIPPED = "cleanup-out-of-root-skipped"


def resolve_cleanup_owned_path(root, candidate, *, relative_to_root=True):
    """Return the path a cleanup sweep may delete, or None when it escapes root.

    Both cleanup entry points resolve their candidates through this one rule:
    ``cleanup_old_cache`` for ``video_cache.files_loc`` (``relative_to_root``
    True: the writer stored a path relative to ``cache_dir``) and
    ``cleanup_expired_local_upload_receiving`` for ``local_uploads.media_path``
    (``relative_to_root`` False: the writer stored the path as recorded,
    absolute or already relative to the process cwd, including a relative
    temp-dir prefix). A candidate is owned only when that recorded form stays
    strictly inside ``root``. The root itself, an empty path, ``.``, an
    absolute path outside ``root``, or a path containing ``..`` that lands
    outside ``root`` is ``None``; the caller must not touch the filesystem.

    The returned path is the recorded location, not a symlink target, so
    callers delete exactly what the database row names. Joining a media_path
    that already contains the temp-dir prefix onto ``root`` again would look
    at a doubled path and miss the file the row names.
    """
    if candidate is None or candidate == "":
        return None
    root_path = Path(root)
    location = Path(candidate)
    if relative_to_root and not location.is_absolute():
        location = root_path / location
    resolved = location.resolve()
    resolved_root = root_path.resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        return None
    return location


class _CleanupMixin:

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
        # Read through the facade at call time: existing tests monkeypatch this
        # public module constant to shorten lock waits.
        from . import cache_manager as cache_manager_module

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
                        timeout=cache_manager_module._CLEANUP_MEDIA_LOCK_TIMEOUT_SECONDS,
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
                        # #415: files_loc is produced by _get_file_path and is
                        # normally relative to cache_dir, but a historical row
                        # may hold an absolute path or one containing '..'.
                        # Joining it blindly onto cache_dir and feeding the
                        # result to shutil.rmtree deleted files outside the
                        # configured cache root. Containment is decided once,
                        # here, before any filesystem operation.
                        file_path = resolve_cleanup_owned_path(
                            self.cache_dir, files_loc, relative_to_root=True
                        )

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

                        if file_path is None:
                            # Out-of-root files_loc: retire the row so the sweep
                            # converges, but never delete anything outside the
                            # configured cache root.
                            logger.warning(
                                f"{CLEANUP_OUT_OF_ROOT_SKIPPED}: {platform}/{media_id} "
                                f"files_loc={files_loc} resolves outside "
                                f"{self.cache_dir}; DB row retired, files left in place"
                            )
                            deleted_count += 1
                            continue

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

        删除与快照的先后是一条不变式，不依赖 repair_task_snapshots 的批次
        进度：每行的归档、capability 作废、删行都在同一个
        `_terminal_archive_lock` + `BEGIN IMMEDIATE` 临界区里依次完成，
        `archive_task_snapshot()` 抛错就让 cache.db 回滚、行原样保留。因此
        "这一行被删掉"必然蕴含"audit.db 里已经有该任务的快照"，无论修复步骤
        是否运行过、每轮只补了几批（每轮 500 行上限）。快照存在 audit.db、
        删行发生在 cache.db，跨库无法在一条 DELETE 里表达"快照已存在"谓词；
        先查 audit.db 再决定删不删反而把退休正确性重新绑回修复批次的推进。
        没有 audit_logger 时这里直接抛 RuntimeError，不静默删行。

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
            with self._get_cursor() as cursor:
                cursor.execute("DELETE FROM view_token_issued_source WHERE NOT EXISTS "
                               "(SELECT 1 FROM task_status WHERE task_status.view_token = "
                               "view_token_issued_source.view_token)")
            return deleted_count

        except Exception as e:
            logger.error(f"清理任务状态记录失败: {e}")
            raise
