"""快轨队列与后台静默补校对的独立基础设施。

卡 2B 接线消费本模块的公开符号。本模块不 import ``api.context`` 或
``api.services`` 包的其他子模块，避免 ``api.context`` 在运行时局部
import ``PrioritizedLLMQueue`` 时形成 ``context <-> services`` 循环。
"""

from __future__ import annotations

import heapq
import itertools
import queue
from typing import Any, Optional

from ...utils.logging import setup_logger

logger = setup_logger(__name__)

# 数字越小越先出队。停机哨兵优先级最低，排在已经入队的普通任务和
# 后台补校对之后，与原 queue.Queue 的 FIFO 停机一致；硬停由 llm_stop_event 负责。
PRIORITY_SHUTDOWN = 100
PRIORITY_NORMAL = 0
PRIORITY_BACKFILL = 10

__all__ = [
    "PRIORITY_SHUTDOWN",
    "PRIORITY_NORMAL",
    "PRIORITY_BACKFILL",
    "PrioritizedLLMQueue",
    "is_fast_track_eligible",
    "build_backfill_llm_task",
    "enqueue_calibration_backfill",
]


class PrioritizedLLMQueue(queue.Queue):
    """兼容 ``queue.Queue`` 公开接口的优先级队列。

    ``put`` / ``get`` 对外仍是原始对象（dict 或 None）。内部用
    ``(priority, sequence, item)`` 入堆：同优先级按单调序号 FIFO，
    不会走到 ``dict < dict``。None 使用最低优先级，不会越过已入队任务。
    """

    def _init(self, maxsize: int) -> None:
        self.queue: list[tuple[int, int, Any]] = []
        self._fifo = itertools.count()

    def _qsize(self) -> int:
        return len(self.queue)

    def _put(self, item: Any) -> None:
        heapq.heappush(
            self.queue, (_priority_of(item), next(self._fifo), item)
        )

    def _get(self) -> Any:
        return heapq.heappop(self.queue)[2]


def _priority_of(item: Any) -> int:
    if item is None:
        return PRIORITY_SHUTDOWN
    if isinstance(item, dict) and "queue_priority" in item:
        priority = item["queue_priority"]
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError(
                "queue_priority must be an int, "
                f"got {type(priority).__name__}"
            )
        return priority
    return PRIORITY_NORMAL


def _non_empty_text(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.strip() != ""


def is_fast_track_eligible(
    *,
    enabled: bool,
    calibrate_only: bool,
    calibration_backfill: bool,
    calibrate_requested: bool,
    summarize_requested: bool,
    chapters_requested: bool,
    platform: Optional[str],
    media_id: Optional[str],
) -> bool:
    """快轨资格：开关开、不是只校对、不是补校对自身、要校对、还要总结或章节、且身份齐全。"""
    return bool(
        enabled
        and not calibrate_only
        and not calibration_backfill
        and calibrate_requested
        and (summarize_requested or chapters_requested)
        and _non_empty_text(platform)
        and _non_empty_text(media_id)
    )


def build_backfill_llm_task(
    llm_task: dict, *, plain_structured_active: bool
) -> dict:
    """构造后台补校对任务。不修改调用方传入的 dict，并丢掉 perf_tracker。"""
    task = dict(llm_task)
    task.pop("perf_tracker", None)
    raw_options = task.get("processing_options")
    options = {} if raw_options is None else dict(raw_options)
    options["calibrate"] = True
    options["summarize"] = False
    options["chapters"] = plain_structured_active
    task["processing_options"] = options
    task["calibration_backfill"] = True
    task["queue_priority"] = PRIORITY_BACKFILL
    task["calibrate_only"] = True
    task["recompute_chapters_on_backfill"] = plain_structured_active
    return task


def enqueue_calibration_backfill(llm_queue: queue.Queue, backfill_task: dict) -> bool:
    """非阻塞入队。队列满时记可 grep 的警告并返回 False，不把 Full 抛给调用方。"""
    try:
        llm_queue.put_nowait(backfill_task)
    except queue.Full:
        task_id = (
            backfill_task.get("task_id")
            if isinstance(backfill_task, dict)
            else None
        )
        logger.warning(
            "FAST_TRACK_BACKFILL_ENQUEUE_FULL task_id={}",
            task_id,
        )
        return False
    return True
