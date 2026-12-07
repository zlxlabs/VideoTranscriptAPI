"""Terminal-notification outbox and task recovery persistence."""

import datetime
import json
import time
from typing import Any, Dict, List, Optional

from ..utils.logging import setup_logger
from ..utils.task_status import TaskStatus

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


class _TaskRecoveryMixin:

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
        # 门面是既有测试与调用方的 monkeypatch 兼容入口；局部导入避免
        # cache_manager -> task_recovery -> cache_manager 的顶层循环导入。
        from . import cache_manager as cache_manager_module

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
                self._apply_connection_busy_timeout_ms(
                    cache_manager_module._DEFAULT_SQLITE_BUSY_TIMEOUT_MS
                )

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
        grace_period_seconds: Optional[float] = None,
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
                (now - grace_period_seconds) 的行；None 时在调用时读取
                cache_manager.RUNTIME_RECONCILE_GRACE_SECONDS，保留既有
                monkeypatch 兼容语义。默认值见上方
                MAX_EXPECTED_TASK_DURATION_SECONDS/
                RUNTIME_RECONCILE_GRACE_SECONDS 的取值依据。
            now: 计算 cutoff 的 UTC 时间基准（tz-aware），None 时内部自取
                datetime.datetime.now(datetime.timezone.utc)（供测试注入，
                与 cleanup_task_status 的 now 参数同一约定）。

        Returns:
            int: 被收敛为 failed 的任务数。
        """
        from . import cache_manager as cache_manager_module

        if grace_period_seconds is None:
            grace_period_seconds = (
                cache_manager_module.RUNTIME_RECONCILE_GRACE_SECONDS
            )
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
