"""Bounded graceful-shutdown machinery for RuntimeContext (mixin) plus the
terminal-write compensation retry.

Split verbatim out of api/context.py; re-exported there for backward
compatibility. Shutdown-budget constants stay defined in api/context.py
(tests monkeypatch them on that module) and are read dynamically at call time.
"""

import asyncio
import concurrent.futures
import queue
import time
from typing import Any, Callable

from ..i18n import t
from ..utils.logging import shutdown_logger
from ..utils.task_status import TaskStatus

_worker_stop_timeout_getter: Callable[[], float] | None = None
_terminal_status_finalizer: Callable[..., Any] | None = None


def bind_shutdown_hooks(
    *,
    worker_stop_timeout_getter: Callable[[], float] | None = None,
    terminal_status_finalizer: Callable[..., Any] | None = None,
) -> None:
    """Register dynamic hooks from higher layers without reverse imports."""
    global _worker_stop_timeout_getter, _terminal_status_finalizer
    if worker_stop_timeout_getter is not None:
        _worker_stop_timeout_getter = worker_stop_timeout_getter
    if terminal_status_finalizer is not None:
        _terminal_status_finalizer = terminal_status_finalizer


def _get_worker_stop_timeout() -> float:
    if _worker_stop_timeout_getter is None:
        raise RuntimeError(
            "runtime_shutdown timeout hook is not bound; import video_transcript_api.api.context first"
        )
    return _worker_stop_timeout_getter()


class _RuntimeShutdownMixin:
    """Graceful-shutdown half of RuntimeContext: bounded shutdown budget,
    worker/LLM-owner teardown, and non-terminal-task draining."""

    def _new_shutdown_deadline(self) -> float:
        """本次关闭调用的绝对预算截止点（monotonic 时钟，本地 codex
        review 第 11 轮 N1）。aclose()/close() 各自在入口只调用一次，作为
        整条关闭链路（_stop_workers 的三段 wait_for、_shutdown_llm_owner
        的 join、_drain_non_terminal_tasks_on_shutdown 的清算循环）共用的
        同一份预算基准——预算因此在这些阶段之间累计消耗，不会每进入一个
        阶段就重新充满。详见 WORKER_STOP_TIMEOUT_SECONDS 上方的说明。
        """
        return time.monotonic() + _get_worker_stop_timeout()

    def _remaining_shutdown_budget(self, deadline: float) -> float:
        """deadline 相对当前 monotonic 时间的剩余可用秒数，钳制到 >= 0。

        各阶段直接把这个值当 timeout 传给 wait_for/join：预算耗尽时传 0，
        Condition.wait_for/Thread.join 在 timeout=0 时会立即检查一次真实
        状态并返回、不做无谓阻塞——不需要在每个调用点重复写
        `if remaining <= 0: skip` 分支就能实现"预算耗尽后续阶段快速
        跳过"，且返回值仍然反映真实状态（不是硬编码为失败/未确认）。
        """
        return max(0.0, deadline - time.monotonic())

    def new_shutdown_deadline(self) -> float:
        """_new_shutdown_deadline 的公开入口（本地 codex review 第 16 轮
        Q4）。

        lifespan 的关闭起点（app.py::_close_runtime_in_order）需要在调用
        aclose() 之前，先用同一份 deadline 给 shutdown_event() 里原本
        无界的临时目录清扫计时——预算必须从 lifespan 的关闭入口统一起算，
        而不是等到 aclose() 内部才第一次创建，否则清扫这一段仍然不受
        WORKER_STOP_TIMEOUT_SECONDS 约束。内部逻辑与 _new_shutdown_deadline
        完全一致，只是作为公开方法暴露给 context.py 之外的调用方；按照
        该方法与 WORKER_STOP_TIMEOUT_SECONDS 上方注释描述的"预算跨阶段
        累计、不重新充满"原则，调用方应在每一次真实关闭序列的最开头只
        调用一次，并把结果一路透传下去（包括传给 aclose(deadline=...)），
        不要重复调用。
        """
        return self._new_shutdown_deadline()

    async def aclose(self, deadline: float | None = None) -> bool:
        """Cancel and await async owners, then perform bounded blocking cleanup.

        Args:
            deadline: 外部传入的统一关闭预算截止点（本地 codex review 第
                16 轮 Q4）。lifespan 的关闭入口
                （app.py::_close_runtime_in_order）会在调用这里之前，先用
                同一个 deadline（由 new_shutdown_deadline() 算出）给
                shutdown_event() 里的临时目录清扫计时——预算必须贯穿到
                aclose()，不能让 aclose() 自己另起一份全新预算，否则总
                关闭耗时会变成"清扫预算 + aclose 自己的
                WORKER_STOP_TIMEOUT_SECONDS"两段相加，重新踩中下方
                WORKER_STOP_TIMEOUT_SECONDS 说明里"各阶段独立预算累加"
                那类问题，只是换了个发生位置。None（默认）时退化为旧
                行为——自己现算一份新 deadline，等价于把整份预算单独给
                这次调用，供不经 _close_runtime_in_order 直接调用
                aclose() 的场景（如既有单测）使用，不改变它们的既有
                行为。

        对 background_tasks 的 cancel+gather 只保证 asyncio 层面的任务对象
        进入完成状态，不保证它们通过 run_maintenance 提交给
        maintenance_executor 的阻塞调用已经真正跑完（两者是有意分开的两层
        保证）——真实的"已跑完"由 `_stop_workers` 对 worker_futures 的
        wait_for 提供，严格发生在 `_finish_close` 的关闭清算之前。见
        run_maintenance 与 _stop_workers 的说明。

        deadline 只在这里计算一次（本地 codex review 第 11 轮 N1），随后
        贯穿传给 _stop_workers 与 _finish_close，让二者共用同一份关闭
        预算——见 WORKER_STOP_TIMEOUT_SECONDS 上方的详细说明。

        deadline 的创建时机移到取消动作之前、且改用有界的 asyncio.wait
        （而非 gather 包 wait_for，本地 codex review 第 12 轮 P2 发现
        d）：此前 deadline 在 cancel+gather 完全跑完之后才计算——gather
        本身对 background_tasks 的完成没有任何超时保护，一个迟迟不响应
        取消的后台任务会让这一步无界悬挂，"aclose 在单份预算内有界返回"
        这条对外承诺在这一步就已经失效，deadline 甚至还没来得及存在。

        用 asyncio.wait(tasks, timeout=...) 而不是
        asyncio.wait_for(gather(...), timeout=...)：本地实测验证过
        （构造一个"取消后需要比预算更久才能真正停下"的任务）两者行为并不
        等价——wait_for 包 gather 在超时触发后，其内部清理逻辑会继续
        await 被取消的 gather() 直到它真正解决，等待时长等于任务实际响应
        取消所需的时间，而不是传入的 timeout；等价于沿用了 gather 本身
        "等到所有子任务真正完成"的语义，只是把 TimeoutError 的抛出时机
        错误地推迟到了那一刻，并没有真正提供有界保证。asyncio.wait 则会
        在 timeout 到达时如实返回 (done, pending) 两个集合，不等待
        pending 里的任务真正完成——这才是这里需要的"最多等这么久，之后
        无论如何都继续走后续步骤"语义。

        超时（即返回时 pending 非空）不重新抛出，而是继续走后续的
        _stop_workers/_finish_close（用此刻已经耗尽大半的剩余预算，两者
        各自的 wait_for(timeout=0) 语义已经能安全处理"预算耗尽"这一
        情况，见 _remaining_shutdown_budget 的说明），并把这次超时如实
        计入 resources_safe——一个未确认完成取消的后台任务（可能仍在
        运行、仍在访问即将被关闭的资源）本身就构成不安全条件，
        _stop_workers 的 worker_futures 检查覆盖不到这类 asyncio 层面
        （而非线程池 future 层面）的残留。
        """
        if self.closed:
            return self.resources_safe is not False
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        for task in self.background_tasks:
            task.cancel()
        background_tasks_settled = True
        if self.background_tasks:
            _done, pending = await asyncio.wait(
                self.background_tasks,
                timeout=self._remaining_shutdown_budget(deadline),
            )
            if pending:
                background_tasks_settled = False
                self.logger.error(
                    "{} 个后台任务未能在关闭预算内响应取消，继续走后续关闭"
                    "步骤，本次关闭结果如实标记为不安全",
                    len(pending),
                )
        resources_safe = await self._stop_workers_off_shared_pool(deadline)
        if not background_tasks_settled:
            resources_safe = False
        self._finish_close(resources_safe, deadline)
        return resources_safe

    async def _stop_workers_off_shared_pool(self, deadline: float) -> bool:
        """在专用、即用即弃的单线程执行器里运行 _stop_workers，不借道进程
        级共享默认线程池（本地 codex review 第 16 轮 Q5）。

        此前用 `asyncio.to_thread(self._stop_workers, deadline)` 提交——
        `asyncio.to_thread`/`loop.run_in_executor(None, ...)` 都提交给
        同一个进程级共享的默认线程池。一旦业务侧其他阻塞调用（例如
        views.py::_prepare_success_view 的同步文件读取 + Markdown 渲染）
        恰好把这个共享池占满，_stop_workers 的提交会在池的内部队列里排队
        等待空闲线程——deadline 只在 _stop_workers 真正开始执行之后才
        生效，排队等待期完全不受这份预算约束，形同虚设。

        改为每次调用现建一个 max_workers=1 的专用 ThreadPoolExecutor：
        提交是立即的（这个专用池只服务这一个任务，不可能被业务侧其它
        提交占满），再用同一份 deadline 的剩余预算有界等待结果——排队与
        执行都由同一预算约束。超时（asyncio.wait 返回 pending）不重新
        抛出、也不强行中断底层线程（_stop_workers 是同步阻塞函数，无法
        从外部安全地中途取消），只是不再等待它、如实按既有语义把结果
        标记为不安全——与上面 aclose() 对 background_tasks 超时"不重新
        抛出、只标记不安全"的既有处理方式保持一致。用后即弃：
        shutdown(wait=False) 不阻塞当前协程，专用池对象在函数返回后即被
        丢弃，不留存、不复用、不影响任何其它调用；被放弃等待的
        _stop_workers 仍会在这个专用线程里自然运行完（它自身的三段
        wait_for 同样受 deadline 约束，很快就会跟着耗尽预算返回），只是
        没有协程再等它。
        """
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(self._stop_workers, deadline)
            wrapped = asyncio.wrap_future(future)
            _done, pending = await asyncio.wait(
                {wrapped}, timeout=self._remaining_shutdown_budget(deadline)
            )
            if pending:
                self.logger.error(
                    "_stop_workers 未能在关闭预算内确认完成（专用线程可能"
                    "仍在后台运行，不再等待），本次关闭结果如实标记为不安全"
                )
                # L4 修复（CI review 第 5 轮 P1）：显式把 _maintenance_
                # confirmed_stopped 置 False，不能依赖后台线程里仍在跑的
                # _stop_workers 自己稍后去设置这个标志——它会（_stop_workers
                # 内部无条件设置），但时机不确定，很可能晚于下面
                # _finish_close 的调用。不显式置 False 的话，_finish_close
                # 会读到 __init__ 里预置的默认值 True（getattr(self,
                # "_maintenance_confirmed_stopped", True)），误判维护线程
                # 已确认停止，对着仍在后台线程里真实执行的维护调用（如
                # cleanup_task_status）并发跑关闭清算
                # （_drain_non_terminal_tasks_on_shutdown），与其共享同一份
                # DB 连接——K2/G2 两轮修复要堵的正是这个竞态，这条"外层放弃
                # 等待"的路径此前恰好被漏掉。置为 False 后，_finish_close
                # 会整体跳过清算，未清算的任务留给下一次启动的孤儿恢复兜底
                # （语义已存在，见 CacheManager.recover_orphaned_tasks）。
                self._maintenance_confirmed_stopped = False
                return False
            return wrapped.result()
        finally:
            executor.shutdown(wait=False)

    def close(self) -> bool:
        """close() 是 aclose() 的同步对应版本（无 background_tasks 的
        cancel+gather 前置步骤），deadline 计算与传递方式相同（本地 codex
        review 第 11 轮 N1）。"""
        if self.closed:
            return self.resources_safe is not False
        for task in self.background_tasks:
            task.cancel()
        deadline = self._new_shutdown_deadline()
        resources_safe = self._stop_workers(deadline)
        self._finish_close(resources_safe, deadline)
        return resources_safe

    def _stop_workers(self, deadline: float | None = None) -> bool:
        """Stop thread owners within a bounded wait; return resource safety.

        Args:
            deadline: 本次关闭调用的统一预算截止点（本地 codex review
                第 11 轮 N1，见 WORKER_STOP_TIMEOUT_SECONDS 的说明）。
                aclose()/close() 总是显式传入，三段 wait_for 各自只消费
                _remaining_shutdown_budget(deadline) 算出的剩余预算，跨
                阶段累计消耗、不重新充满。None（默认）只服务于绕开
                aclose()/close() 直接调用本方法的单测，退化为"这一次调用
                现算一个新 deadline"，等价于把整份预算单独给这一次调用。
        """
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        try:
            return self._stop_workers_body(deadline)
        finally:
            self._shutdown_terminal_notify_owner(deadline)

    def _stop_workers_body(self, deadline: float) -> bool:
        transcription_executor = getattr(self, "executor", None)
        if transcription_executor is not None:
            transcription_executor.shutdown(wait=False, cancel_futures=True)
        with self._worker_futures_condition:
            producers_finished = self._worker_futures_condition.wait_for(
                lambda: not any(
                    kind == "transcription" for kind, _ in self.worker_futures
                ),
                timeout=self._remaining_shutdown_budget(deadline),
            )

        # K2 修复（本地 codex review 第 8 轮）：maintenance executor 的
        # shutdown + 有界等待此前只在 producers_finished=True 时才执行——
        # producer 超时的分支会在这里直接 return False，跳过下面这一步。
        # 但 _finish_close 的关闭清算（_drain_non_terminal_tasks_on_shutdown）
        # 是无条件调用的（G2 修复），于是"清算必须等维护调用真正跑完再动手"
        # 这条不变式在 producer 超时路径上完全失效——清算可能与仍在线程里
        # 真实执行的维护调用（如 cleanup_task_status）并发，重新踩中
        # run_maintenance 文档描述的那个竞态，只是触发条件换成了"producer
        # 也同时超时"。
        #
        # 新增的维护提交只会来自 _periodic_maintenance 这个 background
        # task，而 aclose()/close() 在调用 _stop_workers 之前已经
        # cancel + gather 过全部 background_tasks，此刻不会再有新的维护
        # 提交——无论 producer 是否超时，下面这段 shutdown + 有界等待都可以
        # 安全执行，不需要以 producers_finished 为前提。cancel_futures=True
        # 只丢弃尚未开始跑的排队任务；若此刻正好有一次维护调用已经在线程里
        # 真实执行，下面的 wait_for 会等它借由 track_future 的
        # add_done_callback 真正跑完再继续——这是堵住"关闭清算与仍在写 DB
        # 的维护调用并发"竞态的关键一步，不能省略（见 run_maintenance 的
        # 说明）。
        maintenance_executor = getattr(self, "maintenance_executor", None)
        if maintenance_executor is not None:
            maintenance_executor.shutdown(wait=False, cancel_futures=True)
        with self._worker_futures_condition:
            maintenance_finished = self._worker_futures_condition.wait_for(
                lambda: not any(
                    kind == "maintenance" for kind, _ in self.worker_futures
                ),
                timeout=self._remaining_shutdown_budget(deadline),
            )
        # _finish_close 用这个信号判断关闭清算是否能安全执行——维护调用
        # 未确认停止时，清算必须跳过，留给下次启动的孤儿恢复兜底（语义见
        # _drain_non_terminal_tasks_on_shutdown），不能只看整体
        # resources_safe：producer 超时时 resources_safe 也会是 False，但
        # maintenance 阶段现在无论 producer 是否超时都会跑完，这个信号比
        # resources_safe 更精确。上面的 wait_for 在剩余预算已耗尽
        # （timeout=0）时会立即检查一次真实状态后返回，这个信号如实反映
        # 那一次即时检查的结果，不会被硬编码为"未确认"（本地 codex review
        # 第 11 轮 N1，见 WORKER_STOP_TIMEOUT_SECONDS 的说明）。
        self._maintenance_confirmed_stopped = maintenance_finished

        if not producers_finished:
            # A timed-out producer may still enqueue its final LLM work. Keep
            # the daemon consumer and notification clients available until
            # process exit instead of creating an unconsumed blocking queue.
            return False

        if not maintenance_finished:
            self._shutdown_llm_owner(deadline)
            return False

        with self._worker_futures_condition:
            llm_drained = self._worker_futures_condition.wait_for(
                lambda: not any(kind == "llm" for kind, _ in self.worker_futures)
                and getattr(getattr(self, "llm_queue", None), "unfinished_tasks", 0) == 0,
                timeout=self._remaining_shutdown_budget(deadline),
            )
        if not llm_drained:
            self._shutdown_llm_owner(deadline)
            return False

        return self._shutdown_llm_owner(deadline)

    def _shutdown_llm_owner(self, deadline: float | None = None) -> bool:
        """Bounded final stop for the LLM consumer and its executor.

        Args:
            deadline: 见 _stop_workers 同名参数说明（本地 codex review
                第 11 轮 N1）。None 时现算一个新的，供不经 _stop_workers
                直接调用本方法的场景使用。
        """
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        llm_thread = self.llm_thread
        llm_thread_was_alive = bool(llm_thread and llm_thread.is_alive())
        self.llm_stop_event.set()
        if hasattr(self, "llm_queue"):
            try:
                self.llm_queue.put_nowait(None)
            except queue.Full:
                pass
        if llm_thread_was_alive:
            llm_thread.join(timeout=self._remaining_shutdown_budget(deadline))
        llm_executor = getattr(self, "llm_executor", None)
        if llm_executor is not None:
            llm_executor.shutdown(wait=False, cancel_futures=True)
        return not (llm_thread and llm_thread.is_alive())

    def _shutdown_terminal_notify_owner(self, deadline: float | None = None) -> None:
        """Bounded stop for the terminal-notification dispatcher thread."""
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        self.terminal_notify_stop_event.set()
        thread = self.terminal_notify_thread
        if thread and thread.is_alive():
            thread.join(timeout=self._remaining_shutdown_budget(deadline))
        if thread and thread.is_alive():
            self.logger.warning(
                "terminal notification dispatcher still alive after bounded join"
            )

    def _finish_close(self, resources_safe: bool, deadline: float | None = None) -> None:
        """Drain unconditionally, then close owner-thread resources only
        once workers are confirmed stopped.

        Args:
            deadline: 见 _stop_workers 同名参数说明（本地 codex review
                第 11 轮 N1）。透传给 _drain_non_terminal_tasks_on_shutdown，
                让清算阶段的预算并入 aclose()/close() 入口计算的同一个
                deadline，而不是重新给满一份独立预算——取代此前"清算预算
                与其余阶段同一量级、但各自独立计满"的语义。None 时现算
                一个新的，供不经 aclose()/close() 直接调用本方法的场景
                使用。

        本地 codex review 第 6 轮 G2：此前"关闭清算"
        （_drain_non_terminal_tasks_on_shutdown）只在 resources_safe=True
        时才跑——但 resources_safe=False 恰恰意味着 _stop_workers 里某个
        有界等待（producers/maintenance/llm）超时了，这条路径上极可能
        存在一个刚被 llm_executor.shutdown(cancel_futures=True) 取消掉的
        排队中 LLM future：它从未真正执行 llm_ops._handle_llm_task，因此
        既不会走到它自己的 `finally: llm_task_queue.task_done()`，也不会
        调用 cache_manager.update_task_status 把任务写成 failed——任务
        永久停在 queued/processing/calibrating，而恰恰是这条最需要清算的
        超时路径把清算跳过了（见 _drain_non_terminal_tasks_on_shutdown
        的详细说明与其取舍）。

        修复：清算不再以 resources_safe=True 为前提，只要 cache_manager
        存在就执行（该方法内部已有 None 判断）；DB 连接的关闭仍然只在
        resources_safe=True 时执行——worker 未确认停止时连接必须留着，
        避免仍在跑的线程操作已经关闭的连接。

        K2 修复（本地 codex review 第 8 轮）：上面这条"清算不再以
        resources_safe=True 为前提"仍然不够精确——resources_safe=False
        可能是因为 producer 超时（与维护调用是否已经真正跑完无关），此时
        maintenance executor 可能仍在线程里执行一次阻塞 DB 调用，清算若照样
        无条件跑，会重新与它并发，回到 G2 修复之前要堵住的那个竞态。改为
        用 _stop_workers 设置的 _maintenance_confirmed_stopped 作为清算的
        唯一前提——它比 resources_safe 更精确地回答"维护调用是否已确认
        停止"这一个问题；未确认停止时清算整体跳过，留给下次启动的孤儿恢复
        兜底（该兜底语义已存在，见 CacheManager.recover_orphaned_tasks）。
        """
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        self.resources_safe = resources_safe
        maintenance_confirmed_stopped = getattr(
            self, "_maintenance_confirmed_stopped", True
        )
        if maintenance_confirmed_stopped:
            self._drain_non_terminal_tasks_on_shutdown(deadline)
        else:
            self.logger.error(
                "Maintenance executor shutdown timed out; skipping shutdown "
                "drain, leaving non-terminal tasks for next startup's orphan "
                "recovery"
            )
        if resources_safe:
            for name in ("cache_manager", "audit_logger"):
                resource = getattr(self, name, None)
                close = getattr(resource, "close", None)
                if close:
                    close()
        else:
            self.logger.error(
                "Worker shutdown timed out; shared resources remain open until process exit"
            )
        self.closed = True
        if resources_safe:
            shutdown_logger()

    def _drain_non_terminal_tasks_on_shutdown(self, deadline: float | None = None) -> None:
        """关闭清算：把仍处于 queued/processing/calibrating 的任务经 CAS
        终态路径写成 failed。

        Args:
            deadline: 见 _stop_workers 同名参数说明（本地 codex review
                第 11 轮 N1）。剩余预算为 0 时整体跳过——连
                CacheManager.drain_non_terminal_tasks_on_shutdown 内部
                第一步的 SELECT 查询都不发起：这一步此前总是无条件拿满
                一份独立的 WORKER_STOP_TIMEOUT_SECONDS 预算，现在并入
                aclose()/close() 入口计算的同一个 deadline，预算耗尽时
                不再重新充满。未清算的任务留给下一次启动的孤儿恢复兜底
                （该兜底语义已存在，非本次改动新增）。None 时现算一个
                新的，供不经 aclose()/close() 直接调用本方法的场景使用。

        此前 aclose()/close() 取消队列消费者、停掉线程池后，已受理但没跑完
        的任务会静默停在非终态，只能等下一次启动的孤儿恢复
        （CacheManager.recover_orphaned_tasks）才被发现，期间客户端一直
        轮询到超时（本地 codex review 追加发现）。这里复用同一套逐任务 CAS
        终态写入循环（CacheManager._fail_non_terminal_tasks，reason 换成
        "shutdown_drain"），在关闭路径上也做一次同样的清算。

        由 _finish_close 无条件调用（只要 cache_manager 存在），不再要求
        resources_safe=True（本地 codex review 第 6 轮 G2 修复）：
        resources_safe=False 的超时路径——尤其是 LLM 排队积压导致
        llm_drained 等待超时、进而 llm_executor.shutdown(cancel_futures=
        True) 直接取消掉尚未开始跑的 LLM future——恰恰是最需要清算的场景。
        被取消的 future 从未真正执行 llm_ops._handle_llm_task，任务会永久
        停留在非终态，只能靠下一次启动的孤儿恢复才被发现，期间客户端一直
        轮询到超时。

        与仍在真实运行的 worker 竞争的取舍：update_task_status 的 CAS
        （终态一旦写入不可覆盖）保证原子性——若某个仍在跑的 worker 稍后
        才真正完成并尝试写 success，会被这里已经写入的 failed 挡回去，
        等同于把一次本该成功的任务误判为失败；但进程本就在退出，任务的
        产物（若已生成）仍留在缓存里，下次同样的请求会直接命中缓存，不会
        真的丢失工作成果——这比此前"任务永久卡在非终态、客户端轮询到
        超时"的默认结果更好，因此接受这个取舍。

        清算自身的异常不得阻断关闭：这里只记录并继续，不重新抛出——关闭
        路径必须保证进程能退出，这与 CacheManager 方法本身对普通调用方
        "失败即抛错"的语义并不冲突（那是给启动恢复等场景的默认行为，是否
        兜底由各自调用方决定）。
        """
        cache_manager = getattr(self, "cache_manager", None)
        if cache_manager is None:
            return
        if deadline is None:
            deadline = self._new_shutdown_deadline()
        remaining_budget = self._remaining_shutdown_budget(deadline)
        if remaining_budget <= 0:
            # 本地 codex review 第 11 轮 N1：预算已被前面几个阶段（producers/
            # maintenance/llm 的有界等待）耗尽，清算并入的是同一份 deadline，
            # 不重新充满——整体跳过，不发起任何查询，留给下一次启动的孤儿
            # 恢复兜底。
            self.logger.error(
                "关闭预算已耗尽，跳过关闭清算，留给下次启动的孤儿恢复兜底"
            )
            return
        try:
            # 清算预算与 _stop_workers 的三段有界等待并入同一个 deadline
            # （本地 codex review 第 7 轮 H3 引入独立预算，第 11 轮 N1 改为
            # 与其余阶段共用同一份总预算）：任务量大、或单任务写入被拖慢时，
            # 清算必须能在剩余预算内提前停止返回，不能无界阻塞
            # aclose()/close()。
            cache_manager.drain_non_terminal_tasks_on_shutdown(
                deadline_seconds=remaining_budget,
            )
        except Exception:
            self.logger.exception("关闭清算失败，已忽略并继续关闭流程")

        # PR3 review hardening（major reliability）：此前这里还无条件 drain
        # terminal_write_pending 并同步调用 _retry_terminal_write_pending
        # 做"最后一次补偿"，现已删除——论证冗余且危险：
        #
        # 冗余：能进入 terminal_write_pending 的 task_id，唯一登记点是
        # llm_ops.process_llm_queue 提交失败分支里"写 FAILED 终态本身也
        # 抛异常"的那一刻（见 register_terminal_write_pending 调用处）。
        # update_task_status 内部的 UPDATE 经由 _get_cursor 事务包裹，抛异常
        # 即触发 conn.rollback()，不会有部分提交——所以这批 task_id 对应的
        # DB 行此刻必然仍停在 queued/processing/calibrating 非终态。而上面
        # 几行刚执行完的 drain_non_terminal_tasks_on_shutdown 正是"枚举全部
        # 非终态任务、在预算内逐个 CAS 写 failed"，天然已经覆盖这批 id，
        # 不需要再单独处理一遍。
        #
        # 危险：这里调用的是 cache_manager.update_task_status 直调，不经过
        # _fail_non_terminal_tasks，因此不接受 deadline、也不会收紧
        # SQLite busy_timeout——而上面 drain_non_terminal_tasks_on_shutdown
        # 结束时的 finally 恰好把 busy_timeout 复位回默认的 5000ms（见
        # CacheManager._fail_non_terminal_tasks）。一旦此刻真的撞上锁竞争，
        # 单个任务就可能额外阻塞近 5s，多个任务串行累加，直接击穿
        # WORKER_STOP_TIMEOUT_SECONDS 预算，破坏"整条 aclose()/close() 在
        # 单一预算内返回"的不变式（见
        # tests/unit/test_runtime_lifecycle.py::
        # test_aclose_bounded_despite_held_sqlite_lock_and_pending_terminal_write）。
        #
        # 删除后 terminal_write_pending 不再是"进程即将退出前才清空一次"，
        # 而是保持它原本的主补偿通道：_periodic_maintenance 每轮维护里的
        # drain + _retry_terminal_write_pending（正常运行期、无预算约束，
        # 见 app.py）——集合仍有消费者，不会变成只进不出的泄漏。关闭前那一刻
        # 若集合里还挂着 id，DB 行已经被上面的 drain_non_terminal_tasks_on_
        # shutdown 处理过（写成 failed）或因预算耗尽仍留在非终态；后者与其它
        # 未被清算的非终态任务一样，交给下次启动的孤儿恢复兜底
        # （CacheManager.recover_orphaned_tasks，语义已存在，非本次改动
        # 新增）。集合本身留下的过期 id 随进程退出一并释放，无需专门清理。


def _retry_terminal_write_pending(cache_manager, task_ids: set[str], logger) -> set[str]:
    """对 terminal_write_pending 快照里的 task_id 逐个重试 CAS 写 FAILED
    终态（K1 桶 b 的有界补偿，CI review 第 3 轮 major）。

    唯一调用方是 app.py::_periodic_maintenance：每轮维护 drain 一次
    RuntimeContext.terminal_write_pending，调用本函数重试，仍失败的
    id 重新登记回去，留给下一轮——正常运行期、无预算约束，是这个集合的
    主补偿通道。

    RuntimeContext._drain_non_terminal_tasks_on_shutdown 此前也调用过
    本函数（关闭前最后尝试一次），PR3 review hardening 已删除该调用：
    进入 terminal_write_pending 的 task_id 对应的 DB 行必然仍是非终态，
    已被同一次关闭清算前段的 drain_non_terminal_tasks_on_shutdown（枚举
    全部非终态任务、有界预算内逐个 CAS 写 failed）覆盖处理；而这里的
    update_task_status 直调不经过有界预算、也不收紧 SQLite busy_timeout，
    关闭路径单独再跑一遍纯属冗余且可能顶着默认 ~5s busy_timeout 拖慢
    aclose()/close()（详见 _drain_non_terminal_tasks_on_shutdown 内联
    注释）。

    error_message 是通用文案，不还原触发这次补偿的原始异常文本——
    RuntimeContext.terminal_write_pending 按设计只登记 task_id（"极小"
    的补偿登记，见其字段注释），不携带原始错误详情；真正的原始异常已经
    在 process_llm_queue 的提交失败分支里以 ERROR 级别记过日志一次，这
    里的职责只是"确保它最终落成终态"，不是重现原始错误文案。

    Args:
        cache_manager: 拥有 update_task_status 的缓存管理器实例。
        task_ids: 待重试的 task_id 集合（调用方一次 drain 的快照）。
        logger: 调用方的 logger 实例（周期维护与关闭路径各自持有不同的
            logger，不在这里写死成模块级单例）。

    Returns:
        set: 仍未成功确认终态的 task_id 子集。写入抛异常的才计入这里；
        CAS 返回 False（任务已被其它路径先一步写成终态，成功或失败都
        算"已确认"）不算需要重试的失败。
    """
    if not task_ids:
        return set()
    if _terminal_status_finalizer is None:
        raise RuntimeError(
            "runtime_shutdown terminal status hook is not bound; "
            "import video_transcript_api.api.services.terminal_status first"
        )
    finalize_terminal_status_and_notify = _terminal_status_finalizer
    still_pending = set()
    for task_id in task_ids:
        try:
            finalize_terminal_status_and_notify(
                task_id, TaskStatus.FAILED,
                error_message=t("error.task_failure.llm_submit_status_recovered"),
                cache_manager=cache_manager,
            )
        except Exception:
            logger.exception(
                f"终态写入补偿重试仍然失败，保留到下一次触达此路径时重试: {task_id}"
            )
            still_pending.add(task_id)
    return still_pending
