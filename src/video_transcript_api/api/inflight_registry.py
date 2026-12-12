"""Process-local in-flight task registry backing the admission backpressure
loop (per-kind capacity accounting between acceptance and completion).

Split verbatim out of api/context.py; re-exported there for backward
compatibility.
"""

import threading
import time
from typing import Dict

from ..utils.busy_lock import acquire_for_task, release_for_task


class _InflightTaskRegistry:
    """进程内在途任务登记表：按 kind 分桶记录 task_id -> 实际开工时间
    (time.monotonic())，是背压闭环的核心（本地 codex review 第 12 轮 P1，
    统一修复发现 a/b/c）。

    背景：transcription/llm 两条流水线此前只在"排队位"设容量上限
    （asyncio.Queue(maxsize=queue_size) / queue.Queue(maxsize=
    LLM_QUEUE_MAXSIZE)）——消费者（process_task_queue / process_llm_queue）
    把任务从队列取出后立即 submit 给各自的 ThreadPoolExecutor（内部是无界
    的 SimpleQueue）并归还队列名额，此时任务的实际工作往往还没开始跑。
    持续的请求流量下，"排队中+执行中"的任务总量可以无限增长，503 几乎不可
    达；消费者取出即归还名额，队列自身的 maxsize 起不到真正的背压作用。

    修复思路：把容量上限从"排队位"挪到"受理位"——调用方（HTTP 路由）在
    真正接受一个任务时先 try_register 占一个名额，占满即拒绝（503）；
    任务的 worker future 完成时才 release 归还名额（见 RuntimeContext.
    track_future 的 task_id 参数）。register 到 release 之间横跨排队、
    执行两个阶段，是"受理中+执行中总量"的真实上限，不会被消费者的及时
    出队绕过。"transcription" 流水线的消费者本身（出队→submit）不需要
    改：它唯一的准入来源就是 try_register，已经严格钳制在 capacities
    里，出队→submit 不引入新的准入点，执行器积压自然 ≤ 容量上限。"llm"
    流水线不满足这个前提——见下面 "llm" 分支末尾与 register_internal
    文档"数学上界"一节（第 14 轮订正）。

    两条流水线容量语义不同、互不影响，按 kind 分桶各自独立计数：
    - "transcription"：容量取 concurrent.queue_size（与 asyncio.Queue 的
      既有容量语义保持一致，只是把它从"排队位"重新解释为"受理位"）。
      /api/transcribe admits 到这个桶，track_future(kind="transcription")
      的完成回调 release。
    - "llm"：容量取 LLM_QUEUE_MAXSIZE（与 queue.Queue(maxsize=...) 的既有
      容量语义同理延伸）。/api/recalibrate 经 try_register 准入到这个桶。
      transcription worker 内部把已完成转录的任务交给 llm_task_queue 时
      用的是阻塞 put()（transcription.py 五处 llm_task_queue.put 调用），
      经 register_internal（而非 try_register）无条件登记进同一个桶——
      此前（本地 codex review 第 12 轮 P1 时）的取舍认为这类内部交接
      "天然被 transcription 桶的容量钳制住、不需要单独登记"，第 13 轮
      发现这个假设不成立：transcription worker 的 future 在 put() 成功
      后很快就完成（"transcription" 桶名额随之释放），但 llm_task_queue.
      put() 到 llm future 真正完成之间的窗口（排队+执行）远长于此——
      release 前一直不注册进任何桶的话，运行期对账
      （CacheManager.reconcile_runtime_orphaned_tasks）会把这类任务误判
      为孤儿、CAS 成 failed，而任务其实仍在合法排队/执行（calibrating）
      中，之后真正完成的 success 写入会被终态 CAS 拒绝——见
      register_internal 的方法文档。

      register_internal 登记本身不检查容量（见其方法文档"数学上界"
      一节），两个准入点因此管不到"进桶之后消费者敢不敢立刻转交给
      执行器"——第 14 轮发现：process_llm_queue（消费侧）出队后立即
      submit 给无界的 llm_executor，"已提交未完成"的这部分工作完全
      绕开两个准入点的容量检查，会随 "transcription" 桶的高频周转
      持续累积、没有上限（llm_task_queue 自身的 maxsize 起不到背压
      作用——消费者出队即提交，队列几乎永远填不满，也就永远不会真正
      阻塞上游 put()）。

      修复没有落在这张登记表上：直觉的做法是在 process_llm_queue
      出队后、submit 前比较 size("llm") 与这个桶的配置容量，超限就
      等待——第 14 轮实测证明这条路径有真实的死锁风险：size("llm")
      同时统计"已经在排队、还没被消费者出队"和"已经 submit、还没
      完成"两类条目，二者语义不同却混在一个数字里。一旦持续到达的
      register_internal 交接在消费者提交出第一个 future 之前就把
      size 推过容量（多个 transcription worker 几乎同时完成、集中
      交接是完全正常的场景），消费者会在从未成功 submit 过任何一项
      的状态下卡在这道比较上——没有任何 future 存在，谁都无法完成、
      无法释放名额，闸门永久打不开，整条 LLM 流水线彻底停摆，只能
      重启进程。真正的修复必须只统计"已经 submit、尚未完成"这一类，
      与"还没被消费者碰过"的排队条目彻底分开计数，才能保证从零
      开始时第一次 submit 总能立刻成功、不依赖任何已有的 future 先
      完成——这正是 RuntimeContext.llm_submit_semaphore（下方新增）
      要解决的问题：它只在 process_llm_queue 真正调用 llm_executor.
      submit() 前后 acquire/release，从空载状态开始，不看 registry
      当前积压了多少。详见 llm_ops.process_llm_queue 的 docstring 与
      register_internal 文档"数学上界"一节的订正。

    释放挂点（"终态即注销"，见各调用方的详细注释）：
    - 正常路径：RuntimeContext.track_future 的 future 完成回调（覆盖
      成功/异常/取消三种完成方式）——future 完成即代表这个任务已经离开
      "受理中+执行中"窗口，不依赖 task_status 表的某次终态写入是否
      恰好成功，比挂在 update_task_status 上更贴近事实、覆盖面更广。
      "llm" 桶的这个挂点对 try_register（/api/recalibrate 准入）和
      register_internal（transcription worker 内部交接）两种登记来源
      一视同仁——释放只认 kind+task_id，不区分登记时走的是哪个方法。
    - 队列拒绝路径：HTTP 路由自己在 QueueFull/queue.Full 分支里显式
      release（此时任务从未被提交给任何 worker，future 永远不会存在）。
    - 提交失败路径：消费者的 executor.submit() 自身抛异常时，消费者显式
      release（future 同样从未真正创建）——llm_ops.process_llm_queue 的
      这条路径此前对内部交接来源的 task_id 是空操作（未登记过，release
      幂等地静默忽略），register_internal 上线后自然生效为真正的释放。
    - 建库失败路径：HTTP 路由在 try_register 成功之后、任务行落库
      （create_task / recalibrate 的 INSERT）本身失败时显式 release。

    幂等：try_register/register_internal 对已登记的 task_id 直接返回
    （不重复占位、不报错）；release 对未登记的 task_id 或未知 kind 静默
    忽略，不抛错——上面这几条路径可能重复触达同一个 task_id，调用方不
    需要先自行判断"是否真的登记过"。
    """

    def __init__(self, capacities: Dict[str, int]):
        self._capacities = dict(capacities)
        # task_id -> monotonic execution start; None while awaiting first execution.
        self._entries: Dict[str, Dict[str, float | None]] = {
            kind: {} for kind in self._capacities
        }
        self._guard = threading.Lock()

    def try_register(self, kind: str, task_id: str) -> bool:
        """尝试为 task_id 在 kind 桶里占一个名额。

        容量已满返回 False（调用方应当以此判定 503，不落库/不入队）；
        成功占位或 task_id 已经登记过（幂等）返回 True。
        """
        with self._guard:
            bucket = self._entries[kind]
            if task_id in bucket:
                return True
            if len(bucket) >= self._capacities[kind]:
                return False
            bucket[task_id] = None
            return True

    def register_internal(self, kind: str, task_id: str) -> None:
        """无条件登记 task_id 到 kind 桶，不检查容量、不会失败（本地 codex
        review 第 13 轮唯一发现）：供进程内部"任务从一条流水线交接到另一
        条"场景使用，当前唯一调用方是 transcription.py 五处
        llm_task_queue.put() 前的 "transcription"->"llm" 交接。

        与 try_register 的语义分工：
        - try_register 是 HTTP 准入点专用的"是否接受新工作"决策——容量
          已满必须能够拒绝（返回 False，调用方据此判定 503，任务行不落
          库/不入队）。
        - register_internal 用于内部交接：调用时这份工作已经被上游接受、
          正在进行（transcription worker 已经完成下载+转录，即将把结果
          转交给 LLM 阶段），不存在"可以拒绝"这个选项——拒绝也无法撤销
          已经做完的转录工作，只会让任务在两个桶之间产生一段"哪个桶都
          不认领"的真空窗口（第 13 轮发现：这段真空期内若任务恰好超过
          运行期对账的宽限期，会被误判为孤儿写成 failed）。因此这里
          无条件登记、不检查 capacities，且幂等（重复调用同一 task_id
          直接返回，不重复计数、不报错）——调用方不需要、也不允许因为
          这一步失败而中断交接。

        瞬时上界依然成立（不会因为这里跳过容量检查而失控——真正的容量
        钳制留在两个 HTTP 准入点）（第 14 轮把这里原先的"数学上界"
        订正为"瞬时上界"，理由见下方新增段落）："llm" 桶里"仍在尝试
        交接"的登记数
        ≤ recalibrate 经 try_register 的准入量（硬上限 LLM_QUEUE_MAXSIZE）
        + transcription worker 经 register_internal 的内部交接量。后者
        的上界是 "transcription" 桶自身的容量（concurrent.queue_size）：
        调用 register_internal("llm", task_id) 的唯一时机是该 task_id
        仍在 "transcription" 桶里占着名额（调用方——转录 worker 线程
        本身——运行在 process_transcription 内部，其 future 只有在
        put() 完成、函数返回之后才会完成，"transcription" 名额届时才
        释放；见 transcription.py 调用处的注释），也就是说同一时刻能够
        执行这次内部交接的 task_id 数量，天然被 "transcription" 桶当前
        的占用数上限钳制住，不需要 register_internal 自己重复设限。

        队列满时内部 put() 的阻塞行为是这个瞬时上界成立的关键一环：
        llm_task_queue.put() 在队列已满（LLM_QUEUE_MAXSIZE）时会阻塞
        （而不是像 try_nowait 那样立即失败），阻塞期间该 worker 线程
        没有返回、"transcription" 名额没有释放——背压因此原样传导回
        "transcription" 桶（进而传导到 /api/transcribe 的 try_register
        准入拒绝），不需要 register_internal 参与阻塞或拒绝。

        但这个上界只在"该 task_id 仍在尝试交接"这一瞬间成立，不构成
        "持续"（sustained）意义上的上界（第 14 轮发现，订正上面这段
        此前的过度引申）：register_internal 登记、put() 都成功返回之后，
        "transcription" 名额立刻释放，但这个 task_id 在 "llm" 桶里的
        登记条目并不会同步释放——它要一直存活到对应的 LLM future 真正
        完成（release 挂在 track_future 的完成回调上，见类文档"释放
        挂点"一节）。转录耗时通常远短于 LLM 校对/总结耗时，持续过载
        下 "transcription" 桶会以远高于 LLM 完成速度的频率周转出新的
        distinct task_id，每次周转都在 "llm" 桶里留下一个存活期更长
        的条目——只看 register_internal 本身，"llm" 桶的持续总量并没
        有上界，且这张登记表本身也不适合用来堵这个口子：size("llm")
        同时统计"还在排队、消费者还没碰过"和"已经 submit、还没完成"
        两类条目，拿它与容量比较来决定要不要暂停 submit，在持续到达
        的交接把 size 推过容量、而消费者一个 future 都还没提交过时会
        死锁（第 14 轮实测复现：谁都无法完成、无法释放名额，闸门永久
        打不开）。真正堵住这个口子的是消费侧 process_llm_queue 新增的
        RuntimeContext.llm_submit_semaphore——只统计"已经 submit、
        尚未完成"这一类，与登记表的排队总量彻底分开计数，从空载状态
        起步、不依赖任何已有条目先完成，因此不会重现上面这个死锁。
        组合起来，"llm" 桶的持续总量才有一个真正意义上的上界，详见
        process_llm_queue 的 docstring 与本类文档"llm"分支末尾。

        Args:
            kind: 桶名（当前只有内部交接用到 "llm"）。
            task_id: 待登记的任务 ID，幂等——已登记过直接返回。
        """
        with self._guard:
            started_at = self._entries.get("transcription", {}).get(task_id)
            self._entries[kind].setdefault(task_id, started_at)

    def release(self, kind: str, task_id: str) -> None:
        """注销 task_id 在 kind 桶里的登记，归还一个名额。

        幂等：kind 未知或 task_id 未登记时静默忽略，不抛错。
        """
        with self._guard:
            bucket = self._entries.get(kind)
            if bucket is not None:
                bucket.pop(task_id, None)

    def mark_started(
        self, kind: str, task_id: str, *, now: float | None = None,
    ) -> None:
        """Record execution start (first call wins). Unknown kind/id is a no-op."""
        started = time.monotonic() if now is None else now
        with self._guard:
            bucket = self._entries.get(kind)
            if bucket is not None and task_id in bucket and bucket[task_id] is None:
                bucket[task_id] = started

    def overdue_entries(
        self, max_wallclock_seconds: float, *, now: float | None = None,
    ) -> list[tuple[str, str]]:
        """(kind, task_id) pairs whose started_at exceeded max_wallclock_seconds."""
        clock = time.monotonic() if now is None else now
        with self._guard:
            return [
                (kind, task_id)
                for kind, bucket in self._entries.items()
                for task_id, started_at in bucket.items()
                if started_at is not None and clock - started_at > max_wallclock_seconds
            ]

    def all_task_ids(self) -> set:
        """当前所有 kind 登记的 task_id 并集快照，供孤儿对账作排除名单。
        墙钟超时项由 app.py 先 CAS 为 failed 并 release，随后不会出现在这里。"""
        with self._guard:
            return {
                task_id
                for bucket in self._entries.values()
                for task_id in bucket
            }

    def size(self, kind: str) -> int:
        """返回某个 kind 当前登记的任务数，供测试/可观测性使用。"""
        with self._guard:
            return len(self._entries.get(kind, {}))


def admit_new_task(
    registry: _InflightTaskRegistry, kind: str, task_id: str,
) -> str | None:
    """Single admission for every new-task entry: slot plus deploy busy lock.

    转录、重新校对、重新生成总结、详细笔记、上传五个入口都只经这里受理：
    先占登记表名额，再取跨进程共享 flock（#428）。两步共用同一份生命周期，
    任一步被拒绝或抛异常都不留下半个受理——名额归还、fd 不开/已开的关闭。

    Returns:
        None 表示受理成功；否则返回调用方应当据此拒绝的 API 错误码——
        这两个码沿用既有对外契约（容量不足 / 部署窗口或锁不可用），
        本函数只做单一判定，不做第二套映射。

    Raises:
        准入中途的任何异常（启动期配置未解析、flock 基础设施错误）原样上抛，
        抛出前已归还本次占用的名额与已打开的 fd：异常不能变成容量泄漏。
    """
    if not registry.try_register(kind, task_id):
        return "task_capacity_reached"
    try:
        admitted = acquire_for_task(task_id)
    except BaseException:
        release_task_admission(registry, kind, task_id)
        raise
    if admitted:
        return None
    registry.release(kind, task_id)
    return "service_busy"


def release_task_admission(
    registry: _InflightTaskRegistry, kind: str, task_id: str,
) -> None:
    """Drop a slot taken by admit_new_task together with its busy lock fd.

    只用于「任务从未交给 worker」的回滚路径（拒绝、事务失败、提交失败、
    准入中途抛异常）。任务一旦交给 worker，登记表名额由 track_future 的
    完成回调归还、忙锁由终态写入
    （terminal_status.finalize_terminal_status_and_notify）释放。
    """
    registry.release(kind, task_id)
    release_for_task(task_id)
