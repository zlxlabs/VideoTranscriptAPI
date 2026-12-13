"""快轨队列与后台静默补校对的独立基础设施。

卡 2B 接线消费本模块的公开符号。本模块不 import ``api.context`` 或
``api.services`` 包的其他子模块，避免 ``api.context`` 在运行时局部
import ``PrioritizedLLMQueue`` 时形成 ``context <-> services`` 循环。
"""

from __future__ import annotations

import functools
import heapq
import itertools
import queue
from typing import Any, Callable, Optional

from ..processing_options import normalize_processing_options
from ...utils.llm_status import (
    CALIBRATION_PENDING_TASK_ID_KEY,
    TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
    CalibrationStatus,
    calibration_backfill_inflight_id,
    calibration_content_fingerprint,
    resolve_task_transcript_fingerprint,
)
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
    "fast_track_enabled",
    "is_fast_track_eligible",
    "build_backfill_llm_task",
    "enqueue_calibration_backfill",
    "mark_pending_calibration_status",
    "handle_calibration_backfill",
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
    llm_task: dict, *, recompute_chapters: bool
) -> dict:
    """构造后台补校对任务。不修改调用方传入的 dict，并丢掉 perf_tracker。"""
    task = dict(llm_task)
    task.pop("perf_tracker", None)
    raw_options = task.get("processing_options")
    options = {} if raw_options is None else dict(raw_options)
    options["calibrate"] = True
    options["summarize"] = False
    options["chapters"] = recompute_chapters
    task["processing_options"] = options
    task["calibration_backfill"] = True
    inflight_id = calibration_backfill_inflight_id(
        task.get("task_id"), task.get("expected_files_loc")
    )
    if inflight_id is not None:
        task["inflight_task_id"] = inflight_id
    task["queue_priority"] = PRIORITY_BACKFILL
    task["calibrate_only"] = True
    task["recompute_chapters_on_backfill"] = recompute_chapters
    return task


def enqueue_calibration_backfill(
    llm_queue: queue.Queue,
    backfill_task: dict,
    *,
    inflight_registry: Any = None,
) -> bool:
    """非阻塞入队。提供 inflight_registry 时先登记再入队，队列满或异常立即释放。"""
    inflight_id = (
        backfill_task.get("inflight_task_id")
        if isinstance(backfill_task, dict)
        else None
    )
    if inflight_registry is not None and inflight_id:
        inflight_registry.register_internal("llm", inflight_id)
    enqueued = False
    try:
        llm_queue.put_nowait(backfill_task)
        enqueued = True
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
    finally:
        if not enqueued and inflight_registry is not None and inflight_id:
            inflight_registry.release("llm", inflight_id)
    return True


def fast_track_enabled(config: Any) -> bool:
    """快轨总开关的唯读口径：llm.async_calibration_backfill（缺省 False）。"""
    llm_section = config.get("llm") if isinstance(config, dict) else None
    return bool((llm_section or {}).get("async_calibration_backfill", False))


def mark_pending_calibration_status(
    result_dict: dict, *, task_id: Optional[str] = None
) -> None:
    """快轨主链路落盘前标记：本轮 calibration_status 置为 PENDING（原地改 stats）。

    快轨轮 skip_calibration=True 时协调器输出 DISABLED；但快轨的语义不是
    「用户关闭校对」，而是「校对延后到低优先级后台补校对」，落盘诚实状态
    必须是 pending，否则与 DISABLED（用户主动关闭，根本没尝试）混淆。
    同时记录本次补校对归属的 task_id，供缓存命中侧校验同代在途登记。
    """
    result_dict.setdefault("stats", {})["calibration_status"] = (
        CalibrationStatus.PENDING
    )
    if isinstance(task_id, str) and task_id.strip():
        result_dict[CALIBRATION_PENDING_TASK_ID_KEY] = task_id.strip()


def handle_calibration_backfill(
    llm_task: dict,
    *,
    expected_files_loc: Optional[str],
    llm_coordinator: Any,
    cache_manager: Any,
    save_llm_results: Callable[..., Any],
    prepare_llm_content: Callable[..., Any],
    build_result_dict: Callable[..., dict],
    resolve_timeline_segments: Callable[..., Any],
    publish_inflight_result: Callable[..., Any],
    publication_guard: Callable[..., Any],
) -> None:
    """后台静默补校对执行 helper（卡 2B 接线主体）。

    由 ``llm_ops._handle_llm_task`` 在 ``task_lock(task_id)`` 内、分支判定
    ``llm_task.get("calibration_backfill") is True`` 时调用。依赖全部显式
    注入：本模块不 import ``api.context`` 或 ``api.services`` 的其他子模块
    （零循环依赖）。

    静默语义（卡 2B 锁定决策 3）：
    - ``skip_calibration=False``（真实校对）、``skip_summary=True``（总结层
      原样保留）、``skip_chapters = not recompute_chapters_on_backfill``
      （多说话人 1:1 dialog ID 对齐不重算；无说话人 plain 源重算以对齐
      新段落锚点）；
    - 产物与 ``llm_status.json`` 经 ``save_llm_results`` 在媒体锁内原子
      更新；任务终态已由快轨主链路 CAS 赢得 SUCCESS，本 helper 绝不写
      终态、绝不调用通知；
    - 任何异常记 ``FAST_TRACK_BACKFILL_FAILED``（含 task_id）后吞掉隔离：
      绝不让异常上抛到 ``_handle_llm_task`` 的失败收口（那里会写 FAILED
      并发失败通知），已落盘的 summary/chapters 完好不动。
    """
    task_id = llm_task.get("task_id")
    try:
        platform = llm_task.get("platform")
        media_id = llm_task.get("media_id")
        use_speaker_recognition = bool(
            llm_task.get("use_speaker_recognition", False)
        )
        content = prepare_llm_content(
            llm_task, llm_task["transcript"], use_speaker_recognition
        )
        round_content_fingerprint = calibration_content_fingerprint(llm_task["transcript"])
        transcript_source_fp = resolve_task_transcript_fingerprint(llm_task)
        plain_structured_active = (
            not use_speaker_recognition and isinstance(content, list)
        )
        skip_chapters = not llm_task.get("recompute_chapters_on_backfill", False)
        timeline_seed = None
        timeline_kind = "none"
        if not skip_chapters:
            timeline_seed, timeline_kind = resolve_timeline_segments(
                llm_task=llm_task,
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition,
            )
        processing_options = normalize_processing_options(
            llm_task.get("processing_options")
        )
        coordinator_result = llm_coordinator.process(
            content=content,
            title=llm_task.get("video_title", ""),
            author=llm_task.get("author", ""),
            description=llm_task.get("description", ""),
            platform=platform or "",
            media_id=media_id or "",
            skip_summary=True,
            skip_calibration=False,
            infer_speaker_names=processing_options.get("infer_speaker_names", True),
            contradiction_scan=False,
            skip_chapters=skip_chapters,
            timeline_segments=timeline_seed,
            timeline_segments_kind=timeline_kind,
            publication_guard=functools.partial(
                publication_guard, cache_manager, task_id
            ),
            expected_files_loc=expected_files_loc,
            use_speaker_recognition=use_speaker_recognition,
        )
        result_dict = {
            **build_result_dict(coordinator_result),
            "expected_files_loc": expected_files_loc,
            "calibration_content_fingerprint": round_content_fingerprint,
        }
        if transcript_source_fp is not None:
            result_dict[TRANSCRIPT_SOURCE_FINGERPRINT_KEY] = transcript_source_fp
        effective_status = publish_inflight_result(
            cache_manager,
            task_id,
            save_llm_results,
            task_id=task_id,
            platform=platform,
            media_id=media_id,
            use_speaker_recognition=use_speaker_recognition,
            result_dict=result_dict,
            calibrate_only=True,
            summary_backfill=False,
            processing_options=processing_options,
            plain_structured_active=plain_structured_active,
        )
        logger.info(
            "FAST_TRACK_BACKFILL_DONE task_id={} calibration_status={}",
            task_id,
            (effective_status or {}).get("calibration_status"),
        )
    except Exception as exc:
        # 隔离（卡 2B 行为验收 3）：绝不上抛——_handle_llm_task 的外层
        # except 会写 FAILED 终态并发失败通知，而本任务已是 SUCCESS。
        logger.exception(
            "FAST_TRACK_BACKFILL_FAILED task_id={} error={}", task_id, exc
        )
