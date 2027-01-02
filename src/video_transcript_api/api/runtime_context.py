"""RuntimeContext: owns every resource of one FastAPI lifespan.

Split verbatim out of api/context.py; re-exported there for backward
compatibility. The bounded graceful-shutdown machinery lives in
runtime_shutdown._RuntimeShutdownMixin (this class inherits it);
WORKER_STOP_TIMEOUT_SECONDS / LLM_QUEUE_MAXSIZE remain defined in
api/context.py (tests monkeypatch them on that module) and are read
dynamically at call time -- see RuntimeContext.__init__.
"""

import asyncio
import concurrent.futures
import datetime
import queue
import threading
from contextlib import contextmanager, nullcontext
from typing import Any, Callable

from ..utils.logging import setup_logger

from .config_validation import validate_config
from .inflight_registry import _InflightTaskRegistry
from .runtime_shutdown import _RuntimeShutdownMixin

DEFAULT_CAPSWRITER_MAX_CONCURRENCY = 2

_llm_queue_maxsize_getter: Callable[[], int] | None = None
_default_runtime_state_getter: Callable[[], tuple[Callable[[], Any], Any]] | None = None


def bind_runtime_context_hooks(
    *,
    llm_queue_maxsize_getter: Callable[[], int] | None = None,
    default_runtime_state_getter: Callable[[], tuple[Callable[[], Any], Any]] | None = None,
) -> None:
    """Register dynamic accessors owned by api.context without reverse imports."""
    global _llm_queue_maxsize_getter, _default_runtime_state_getter
    if llm_queue_maxsize_getter is not None:
        _llm_queue_maxsize_getter = llm_queue_maxsize_getter
    if default_runtime_state_getter is not None:
        _default_runtime_state_getter = default_runtime_state_getter


def _get_llm_queue_maxsize() -> int:
    if _llm_queue_maxsize_getter is None:
        raise RuntimeError(
            "runtime_context LLM queue size hook is not bound; "
            "import video_transcript_api.api.context first"
        )
    return _llm_queue_maxsize_getter()


def acquire_capswriter_slot(facade, tracker=None):
    """Return the active runtime's CapsWriter concurrency slot context manager.

    Both CapsWriter transcription paths (standard and YouTube API fallback)
    share this entry so monkeypatches on ``facade.get_runtime`` stay intact.
    When no RuntimeContext is bound (standalone direct service calls in tests)
    and ``facade.get_runtime`` is the unmodified default accessor, returns a
    no-op context instead of failing unrelated tests.
    """
    if _default_runtime_state_getter is None:
        raise RuntimeError(
            "runtime_context runtime state hook is not bound; "
            "import video_transcript_api.api.context first"
        )
    default_get_runtime, runtime_var = _default_runtime_state_getter()
    get_runtime = facade.get_runtime
    if (
        get_runtime is default_get_runtime
        and runtime_var.get() is None
    ):
        return nullcontext(lambda: None)
    return get_runtime().capswriter_slot(tracker)


class RuntimeContext(_RuntimeShutdownMixin):
    """Resources owned by one FastAPI lifespan."""

    def __init__(self, config: dict):
        # WORKER_STOP_TIMEOUT_SECONDS / LLM_QUEUE_MAXSIZE remain owned by
        # context.py so test monkeypatches there are read dynamically via the
        # bound accessor hooks without importing context back into this module.
        llm_queue_maxsize = _get_llm_queue_maxsize()

        self.config = validate_config(config)
        self.logger = setup_logger("api_server", config=config, bootstrap=False)
        self.started = False
        self.closed = False
        self.resources_safe: bool | None = None
        # _stop_workers 在每次调用时都会重新赋值；默认 True 只覆盖
        # "_stop_workers 从未被调用过就直接调 _finish_close" 这类边缘路径
        # （目前没有真实调用方这样做，纯防御，见 K2 修复）。
        self._maintenance_confirmed_stopped: bool = True
        self.background_tasks: list[asyncio.Task] = []
        self.llm_thread: threading.Thread | None = None
        self.llm_stop_event = threading.Event()
        self.terminal_notify_thread: threading.Thread | None = None
        self.terminal_notify_stop_event = threading.Event()
        self.worker_futures: set[tuple[str, concurrent.futures.Future]] = set()
        self._worker_futures_condition = threading.Condition()
        # 进程内在途任务登记表（本地 codex review 第 12 轮 P1）：容量取自
        # 本次已校验通过的 config，与 worker_futures/track_future 同属
        # "受理中+执行中"追踪机制的一部分，紧邻声明。详见
        # _InflightTaskRegistry 类文档。
        self.inflight_registry = _InflightTaskRegistry(
            {
                "transcription": self.config["concurrent"]["queue_size"],
                "llm": llm_queue_maxsize,
            }
        )
        # LLM 消费泵容量闸门（本地 codex review 第 14 轮，补第 12 轮验收
        # 标准的遗漏项——见 llm_ops.process_llm_queue 的 docstring 与
        # register_internal 文档"数学上界"一节的订正）：process_llm_queue
        # 出队后、submit 给 llm_executor 前必须先 acquire 这个信号量，
        # future 完成时（track_future 的完成回调）release 归还——只统计
        # "已经 submit、尚未完成"这一类工作，容量取 LLM_QUEUE_MAXSIZE
        # （与 inflight_registry 的 "llm" 桶同一个数字，呼应审查原文
        # "计入同一个明确容量限制"的措辞，不引入第二个需要手动保持同步的
        # 容量数字）。
        #
        # 刻意不用 inflight_registry.size("llm") 与配置容量比较来做这件
        # 事：那张登记表统计的是"受理中+执行中"总量，同时包含"还在排队、
        # 消费者还没出队处理过"和"已经 submit、还没完成"两类条目，语义
        # 上比这里需要的"已提交未完成"更宽。第 14 轮实测证明拿它做闸门
        # 会死锁——持续到达的 register_internal 交接可以在消费者提交出
        # 第一个 future 之前就把登记总量推过容量，此时没有任何 future
        # 存在，谁都无法完成、无法释放名额，闸门永久打不开。信号量从
        # "空载"状态起步，只在真正调用 submit() 前后 acquire/release，
        # 不看登记表当前积压了多少，因此第一次 submit 永远能立刻成功，
        # 不存在这个死锁窗口。
        self.llm_submit_semaphore = threading.BoundedSemaphore(
            llm_queue_maxsize
        )
        # Process-level CapsWriter concurrency gate (issue #601): bounds how
        # many requests enter Transcriber.transcribe concurrently without
        # holding slots during download, ffprobe admission, cache saves, or LLM.
        capswriter_config = self.config.get("capswriter") or {}
        self.capswriter_max_concurrency = capswriter_config.get(
            "max_concurrency", DEFAULT_CAPSWRITER_MAX_CONCURRENCY
        )
        self._capswriter_semaphore = threading.BoundedSemaphore(
            self.capswriter_max_concurrency
        )
        self.asr_monitor = None
        self.maintenance_executor: concurrent.futures.ThreadPoolExecutor | None = None
        # 启动恢复失败重试标志（本地 codex review 第 6 轮 G3）：app.py::
        # startup_event() 里 recover_orphaned_tasks() 若异常，只记日志继续
        # 启动，不再重试——遗留的非终态任务会在服务正常运行期永久悬挂。这里
        # 置位后，_periodic_maintenance 每轮维护会检查该标志，仅当置位时才
        # 重试一次恢复，成功后清除；不能把 recover_orphaned_tasks 直接无条件
        # 加进周期维护——那样会把本进程当前正在处理的 queued/processing/
        # calibrating 任务也标记 failed，误杀活任务（见 recover_orphaned_
        # tasks 的 cutoff 参数说明）。
        self.recovery_pending: bool = False
        # 进程启动时刻（UTC）——仅作为通用的进程元信息保留（如未来的运行
        # 时长上报），本身不再驱动任何恢复判定。在 start() 里赋值（而不是
        # __init__），与"进程真正接入请求处理"的时刻对齐。
        self.started_at: datetime.datetime | None = None
        # 启动恢复重试的判定边界（本地 codex review 第 7 轮 H4 曾改为 rowid
        # 水位线语义；CI review 第 5 轮 P1 发现该方案在非 AUTOINCREMENT 的
        # task_status 表上会被 rowid 复用打破——删除当前持有最大 rowid 的
        # 行后，下一次插入会复用那个 rowid，可能让启动之后才创建的新任务
        # 落回水位线以下、被恢复重试误杀写成 failed）：改为进程启动时刻
        # 拍下的 task_id 快照（当时仍处于 queued/processing/calibrating 的
        # 全部任务），供 recovery_pending 置位后的周期维护重试传给
        # recover_orphaned_tasks(restrict_to_task_ids=...)。这份集合只在
        # 这一刻拍一次、此后永远不会再增长，本进程后来受理的新任务无论
        # rowid 如何变化都不可能出现在里面，天然免疫 rowid 复用（见
        # CacheManager.get_non_terminal_task_ids 的详细说明）。在 start()
        # 里赋值——拍摄快照需要 cache_manager 已经建好、DB 可查询。
        self.startup_recovery_task_ids: frozenset[str] | None = None
        # 终态写入待补偿登记（K1 桶 b，CI review 第 3 轮 major）：
        # llm_ops.process_llm_queue 的提交失败分支写 FAILED 终态时，如果
        # 这次写入本身也抛异常（如 DB 瞬时不可用），此前只记 ERROR 日志，
        # 任务永久卡在非终态、无人再碰——运行期对账
        # （reconcile_runtime_orphaned_tasks）虽然最终能兜底，但那是按
        # created_at 宽限期猜测出来的，不是针对这次已知失败的显式补偿。
        # 这里改为显式登记 task_id，_periodic_maintenance 每轮维护
        # （app.py，见 context._retry_terminal_write_pending）drain 这个
        # 集合，对每个 id 重试写 FAILED，成功则移除、失败保留到下一轮——
        # 有界、可观察，不依赖宽限期猜测。这是本集合唯一的主动补偿通道；
        # 关闭清算路径（_drain_non_terminal_tasks_on_shutdown）不再单独
        # drain 它——能进入这个集合的 task_id，DB 行必然仍是非终态（写入
        # 本身失败才会走到登记这一步），已经被同一次关闭清算前段的
        # drain_non_terminal_tasks_on_shutdown 覆盖处理，重复 drain 纯属
        # 冗余且会绕开该阶段的有界预算（PR3 review hardening，详见
        # _drain_non_terminal_tasks_on_shutdown 内联注释）。
        #
        # 集合本身很小（预期只在"提交失败 + 终态写入也失败"这种双重
        # 故障下才会有条目），register/drain 两个方法足够，不需要更复杂
        # 的数据结构或独立模块。
        self.terminal_write_pending: set[str] = set()
        self._terminal_write_pending_guard = threading.Lock()
        upload_limits = self.config["storage"].get("upload_limits") or {}
        self.upload_receiver_slots = threading.BoundedSemaphore(
            upload_limits.get("receive_concurrency") or 1
        )
        self._upload_budget_guard = threading.Lock()
        self._upload_reserved_bytes: dict[str, int] = {}

    def start(self) -> None:
        if self.started:
            return
        self.started_at = datetime.datetime.now(datetime.timezone.utc)
        # Imports stay here so importing routes never creates databases, queues,
        # executors, or LLM clients.
        from ..cache import CacheManager
        from ..llm import LLMCoordinator
        from ..utils.accounts.user_manager import UserManager
        from ..utils.logging.audit_logger import AuditLogger, DEFAULT_LEGACY_AUDIT_DB
        from ..utils.logging.usage_recorder import UsageRecorder
        from ..utils.tempfile_manager import get_shared_temp_manager

        storage = self.config["storage"]
        concurrency_config = self.config["concurrent"]
        self.user_manager = UserManager(fallback_config=self.config)
        self.cache_manager = CacheManager(storage["cache_dir"])
        self.startup_recovery_task_ids = (
            self.cache_manager.get_non_terminal_task_ids()
        )
        self.audit_logger = AuditLogger(self.cache_manager.db_path)
        self.audit_logger.import_legacy_db(storage.get("audit_db") or DEFAULT_LEGACY_AUDIT_DB)
        self.audit_logger.backfill_legacy_terminal_snapshots()
        self.usage_recorder = UsageRecorder(self.audit_logger)
        self.temp_manager = get_shared_temp_manager()
        self.workspace_dir = storage["workspace_dir"]
        self.llm_coordinator = LLMCoordinator(
            config_dict=self.config,
            cache_dir=storage["cache_dir"],
            media_cache_manager=self.cache_manager,
            usage_recorder=self.usage_recorder,
        )
        self.task_queue = asyncio.Queue(concurrency_config["queue_size"])
        self.executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=concurrency_config["max_workers"], thread_name_prefix="transcription"
        )
        self.llm_queue = queue.Queue(maxsize=_get_llm_queue_maxsize())
        self.llm_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=concurrency_config["llm_max_workers"], thread_name_prefix="llm"
        )
        # 单线程即可：_periodic_maintenance 的每轮维护调用都是顺序 await，同一
        # 时刻只会有一个阻塞调用在跑。见 run_maintenance 的说明。
        self.maintenance_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="maintenance"
        )
        self.started = True

    def reserve_upload_temp(
        self, task_id: str, byte_count: int, budget_bytes: int, temp_dir: str
    ) -> bool:
        import shutil

        with self._upload_budget_guard:
            previous = self._upload_reserved_bytes.get(task_id, 0)
            current = sum(self._upload_reserved_bytes.values()) - previous
            if current + byte_count > budget_bytes:
                return False
            free_bytes = shutil.disk_usage(temp_dir).free
            safety_margin = max(1024 * 1024, budget_bytes // 20)
            additional_bytes = max(0, byte_count - previous)
            if free_bytes < additional_bytes + safety_margin:
                return False
            self._upload_reserved_bytes[task_id] = byte_count
            return True

    def release_upload_temp(self, task_id: str) -> None:
        with self._upload_budget_guard:
            self._upload_reserved_bytes.pop(task_id, None)

    @contextmanager
    def capswriter_slot(self, tracker=None):
        """Acquire one process-wide CapsWriter transcription slot.

        When ``tracker`` is supplied, queue wait time is recorded in the
        ``asr_wait`` stage before entering the caller's ``transcription``
        stage so waiting never consumes transcription timeout/progress budget.
        Yields an idempotent ``release()`` callback so callers can free the
        slot immediately after ``Transcriber.transcribe`` finishes while
        keeping cache persistence inside ``tracker.track("transcription")``.
        """
        acquired = False

        def release() -> None:
            nonlocal acquired
            if acquired:
                acquired = False
                self._capswriter_semaphore.release()

        try:
            if tracker is None:
                acquired = self._capswriter_semaphore.acquire()
            else:
                with tracker.track("asr_wait"):
                    acquired = self._capswriter_semaphore.acquire()
            yield release
        finally:
            release()

    def track_future(
        self, future: concurrent.futures.Future, *, kind: str = "transcription",
        task_id: str | None = None,
    ) -> None:
        """Track a worker so shutdown does not close resources underneath it.

        task_id（可选，本地 codex review 第 12 轮 P1）：提供时，future 完成
        （成功/异常/取消，add_done_callback 的三种触发条件都算）会额外从
        inflight_registry 里注销这个 task_id——"终态即注销"的主挂点：
        future 完成即代表这个任务已经离开"受理中+执行中"窗口，不论它
        最终把 task_status 行写成 success 还是 failed，配额都应立即归还
        给下一个请求，不需要等终态写入本身成功。task_id 为 None（如
        kind="maintenance" 的调用方）时不触发 release 调用——
        inflight_registry.release 本身也是幂等的，这里提前判断只是避免
        无意义调用。

        kind="llm" 时，future 完成还会额外 release 一次
        llm_submit_semaphore（本地 codex review 第 14 轮）：这是
        process_llm_queue 在 submit() 之前 acquire 的同一个信号量，见
        __init__ 里 llm_submit_semaphore 的注释与 process_llm_queue 的
        docstring。当前整个代码库里唯一以 kind="llm" 调用 track_future
        的地方就是 process_llm_queue 自己的 submit 调用（每次成功 submit
        都对应恰好一次 acquire），所以这里按 kind 分支释放不会误伤其他
        调用方——不像 inflight_registry.release 是无条件幂等 no-op，
        BoundedSemaphore.release() 超过 acquire 次数会抛 ValueError，
        因此没有采用"顺手对所有 kind 都 release"这种防御性写法。

        H1（增量复核）：完成回调此前只做"移除 worker_futures + 释放配额/
        信号量"，从不消费 done_future.exception()——worker 内部某个终态写库
        失败重新抛出（例如 llm_ops._handle_llm_task 的 FAILED 收口，见其
        docstring）后，异常确实到达了这个 future，但从这里往上没有任何
        调用方在 await/result() 它（worker 提交给线程池后即"发射后不管"），
        异常因此被静默滞留，可观察性没有真正闭环。现在显式调用
        exception() 并在非 None 时记一条 ERROR 日志（含 kind/task_id/异常
        repr），把它变成日志系统里可检索的信号，不再依赖运行期对账兜底
        发现。cancelled 的 future 需要先用 cancelled() 排除掉——
        Future.exception() 在 CANCELLED 状态下会抛 CancelledError 而不是
        返回 None，属于取消语义的正常表现，不是"未消费的真实异常"，不应
        当成错误记录。这里只记日志、不重新抛出：done callback 在
        Future 的内部回调线程里同步执行，从这里抛出的异常不会传播到任何
        调用方，只会被 concurrent.futures 自己 log 一条"exception calling
        callback"噪音，对可观察性没有增益。

        J3（本地增量复核第 3 轮）：H1 加上的异常消费+记日志，落地顺序却
        排在"移除 worker_futures + notify_all"之后——aclose() 的关闭清算
        （_stop_workers）正是靠 wait_for(...) 在 _worker_futures_condition
        上等这个 notify_all 才继续往下走到 shutdown_logger()（关闭日志
        sink）。如果这条 worker future 恰好带着异常在关闭窗口完成，旧顺序
        会先唤醒关闭流程、日志系统随时可能已经被关掉，H1 刚加的 ERROR 才
        姗姗来迟地尝试写入——日志有丢失窗口，可观察性又出现新缺口。现在
        重排为 try/finally：try 块里先消费异常并记 ERROR 日志（cancelled
        判断不变）；finally 块里再释放 inflight 配额/llm_submit_semaphore、
        从 worker_futures 移除、notify_all——保证任何等待关闭完成的调用方
        在被唤醒之前，这条 future 的异常已经确实记完日志；用 finally 而不
        是顺序 try 之后再写，是为了防止 logger.error 本身抛出异常时反而
        漏掉释放配额/漏掉唤醒等待者，造成新的资源泄漏或关闭流程卡死。
        """
        with self._worker_futures_condition:
            self.worker_futures.add((kind, future))

        def discard(done_future):
            try:
                if not done_future.cancelled():
                    exc = done_future.exception()
                    if exc is not None:
                        self.logger.error(
                            f"worker future 异常终止且未被上层消费: kind={kind} "
                            f"task_id={task_id} exc={exc!r}"
                        )
            finally:
                if task_id is not None:
                    self.inflight_registry.release(kind, task_id)
                    self.release_upload_temp(task_id)
                if kind == "llm":
                    self.llm_submit_semaphore.release()
                with self._worker_futures_condition:
                    self.worker_futures.discard((kind, done_future))
                    self._worker_futures_condition.notify_all()

        future.add_done_callback(discard)

    def register_terminal_write_pending(self, task_id: str) -> None:
        """登记一个终态写入待补偿的 task_id（线程安全，K1 桶 b）。

        唯一调用方是 llm_ops.process_llm_queue 的提交失败分支：出队后
        submit() 失败、随即尝试写 FAILED 终态本身也失败时，在
        llm_task_queue.task_done() 之后调用（见该函数 docstring）——
        task_done() 影响的是队列自身的记账（unfinished_tasks），与这里
        的终态补偿登记是两件独立的事，不应该互相牵连。幂等：重复登记
        同一个 task_id 只是 set 的 no-op。
        """
        with self._terminal_write_pending_guard:
            self.terminal_write_pending.add(task_id)

    def drain_terminal_write_pending(self) -> set[str]:
        """取出并清空当前登记的全部 task_id（线程安全），供
        app.py::_periodic_maintenance 每轮维护重试——这是本集合唯一的
        主动消费方（关闭清算路径不再调用，PR3 review hardening：见
        RuntimeContext._drain_non_terminal_tasks_on_shutdown 内联注释的
        冗余性论证）。

        Returns:
            set[str]: 本次取出的 task_id 快照；调用方对其中重试仍失败的
            id，应重新调用 register_terminal_write_pending 登记回去，
            留给下一次触达此方法的时机继续重试。
        """
        with self._terminal_write_pending_guard:
            drained = set(self.terminal_write_pending)
            self.terminal_write_pending.clear()
        return drained

    async def run_maintenance(self, func, *args, **kwargs):
        """在专属单线程池提交一次阻塞维护调用（如 cleanup_task_status /
        cleanup_old_cache），并像 transcription/llm worker 一样纳入
        worker_futures 追踪，供 aclose() 的关闭清算在真正安全时才继续。

        根治动机（本地 Codex review，核实为真的竞态）：_periodic_maintenance
        此前直接用裸 `asyncio.to_thread(...)` 跑这类阻塞调用。裸
        to_thread/run_in_executor 返回的是包了一层的 asyncio.Future：取消
        这层包装 Future 会立刻把它标记为 CANCELLED——asyncio.Future.cancel()
        对处于 PENDING 状态的 Future 总是成功，并不检查"底层真实工作是否
        还在跑"，这与 concurrent.futures.Future.cancel()"运行中返回 False"
        的语义完全不同。于是 aclose() 取消 background_tasks 后
        `await asyncio.gather(...)` 几乎立刻返回，即使
        cleanup_task_status 之类的阻塞 DB 调用仍在其执行器线程里真实运行
        ——随后 `_stop_workers`/`_finish_close` 的"关闭清算"
        （_drain_non_terminal_tasks_on_shutdown）会与它并发，可能踩中同一批
        任务行（用一段可复现实验证实：见
        test_aclose_waits_for_in_flight_maintenance_work_before_draining）。

        修复：不再依赖"取消 async 包装层"来判断阻塞调用是否结束，而是复用
        transcription/llm 两个 worker 已经在用的同一套机制——把真正执行阻塞
        调用的 concurrent.futures.Future 交给 track_future 追踪。
        _stop_workers 通过 wait_for 等待 worker_futures 里对应 kind 的条目被
        它自己的 add_done_callback 摘除，这个回调只在底层线程真正跑完时才
        触发，不受 asyncio 取消语义影响，因此能在关闭清算之前提供真实的
        "已经跑完"保证。

        Args:
            func: 阻塞可调用对象（如 CacheManager.cleanup_old_cache）。
            *args/**kwargs: 透传给 func。

        Returns:
            func 的返回值。
        """
        executor = self.maintenance_executor
        if executor is None:
            # start() 未运行的场景兜底（如直接构造 RuntimeContext 的单测）：
            # 没有专属线程池可提交，直接同步跑——这类场景本就不构成真实的
            # 并发关闭窗口。
            return func(*args, **kwargs)
        future = executor.submit(func, *args, **kwargs)
        self.track_future(future, kind="maintenance")
        return await asyncio.wrap_future(future)
