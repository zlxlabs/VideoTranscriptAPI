"""LLM 阶段交接与在途注册（自 ``transcription.py`` 拆出）。

职责边界：

* :func:`_register_llm_handoff` —— 转录 worker 在 ``llm_task_queue.put()`` 之前
  登记 ``inflight_registry`` 的 "llm" 桶名额；
* :func:`_handoff_to_llm_stage` —— 转录到 LLM 的五处内部交接共用的唯一顺序与
  失败处理（先写 CALIBRATING 并检查 CAS，赢了才注册名额并入队）。

门面访问约定：``get_inflight_registry`` / ``get_temp_manager`` /
``cache_manager`` / ``finalize_terminal_status_and_notify`` /
``llm_task_queue`` / ``logger`` / ``_register_llm_handoff`` 都是
``transcription`` 门面上被测试 monkeypatch 的属性，本模块一律在**函数体内**
通过 ``from . import transcription as _facade`` 动态读取。
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any, Optional, Self

from ...i18n import t
from ...utils.notifications import slow_alert
from ...utils.perf_tracker import PerfTracker
from ...utils.task_status import TaskStatus


_UNSET: Any = object()


@dataclass(frozen=True, eq=False, init=False)
class LLMJob(Mapping[str, Any]):
    """Typed handoff with a shallow, read-only view of the original payload."""

    task_id: str
    url: str | None = None
    display_url: str | None = None
    platform: str | None = None
    media_id: str | None = None
    expected_files_loc: str | None = None
    video_title: str | None = None
    author: str | None = None
    description: str | None = None
    transcript: str | None = None
    use_speaker_recognition: bool = False
    transcription_data: dict[str, Any] | list[dict[str, Any]] | None = None
    cached_speaker_count: int | None = None
    is_generic: bool = False
    wechat_webhook: str | None = None
    notification_channel: str | None = None
    notification_webhooks: dict[str, Any] | None = None
    perf_tracker: PerfTracker | None = None
    processing_options: dict[str, Any] | None = None
    calibrate_only: bool = False
    summary_backfill: bool = False
    summary_only: bool = False
    notes_only: bool = False
    timeline_segments: list[dict[str, Any]] | None = None
    timeline_segments_kind: str | None = None
    transcript_source_fingerprint: str | None = None
    speaker_mapping: dict[str, str] | None = None
    cache_dir: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    # Preserve key order and distinguish omitted keys from explicit None/False.
    _payload_keys: tuple[str, ...] | None = field(default=None, repr=False)

    def __init__(
        self,
        task_id: str,
        url: str | None = _UNSET,
        display_url: str | None = _UNSET,
        platform: str | None = _UNSET,
        media_id: str | None = _UNSET,
        expected_files_loc: str | None = _UNSET,
        video_title: str | None = _UNSET,
        author: str | None = _UNSET,
        description: str | None = _UNSET,
        transcript: str | None = _UNSET,
        use_speaker_recognition: bool = _UNSET,
        transcription_data: dict[str, Any] | list[dict[str, Any]] | None = _UNSET,
        cached_speaker_count: int | None = _UNSET,
        is_generic: bool = _UNSET,
        wechat_webhook: str | None = _UNSET,
        notification_channel: str | None = _UNSET,
        notification_webhooks: dict[str, Any] | None = _UNSET,
        perf_tracker: PerfTracker | None = _UNSET,
        processing_options: dict[str, Any] | None = _UNSET,
        calibrate_only: bool = _UNSET,
        summary_backfill: bool = _UNSET,
        summary_only: bool = _UNSET,
        notes_only: bool = _UNSET,
        timeline_segments: list[dict[str, Any]] | None = _UNSET,
        timeline_segments_kind: str | None = _UNSET,
        transcript_source_fingerprint: str | None = _UNSET,
        speaker_mapping: dict[str, str] | None = _UNSET,
        cache_dir: str | None = _UNSET,
        extra: Mapping[str, Any] | None = None,
        _payload_keys: tuple[str, ...] | None = None,
    ) -> None:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("llm-job-missing-task-id")
        values = locals()
        provided_keys: list[str] = []
        for name in _LLM_JOB_FIELDS:
            value = values[name]
            if value is _UNSET:
                object.__setattr__(self, name, _LLM_JOB_FIELD_DEFAULTS[name])
            else:
                object.__setattr__(self, name, value)
                provided_keys.append(name)
        extra_dict = dict(extra) if extra is not None else {}
        if any(key in _LLM_JOB_FIELDS for key in extra_dict):
            raise ValueError("llm-job-extra-overlaps-field")
        extra_mapping = MappingProxyType(extra_dict)
        object.__setattr__(self, "extra", extra_mapping)
        if _payload_keys is None:
            resolved_keys = tuple(dict.fromkeys((*provided_keys, *extra_mapping)))
        else:
            resolved_keys = tuple(_payload_keys)
        object.__setattr__(self, "_payload_keys", resolved_keys)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> Self:
        if isinstance(payload, cls):
            return payload
        known = {key: value for key, value in payload.items() if key in _LLM_JOB_FIELDS}
        known.setdefault("task_id", "")
        extra = {key: value for key, value in payload.items() if key not in _LLM_JOB_FIELDS}
        return cls(**known, extra=extra, _payload_keys=tuple(payload))

    def __getitem__(self, key: str) -> Any:
        if key in _LLM_JOB_FIELDS and key in self._payload_keys:
            return getattr(self, key)
        return self.extra[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload_keys)

    def __len__(self) -> int:
        return len(self._payload_keys)

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


_LLM_JOB_FIELDS = tuple(
    info.name for info in fields(LLMJob) if info.name not in {"extra", "_payload_keys"}
)
_LLM_JOB_FIELD_DEFAULTS = {
    info.name: info.default
    for info in fields(LLMJob)
    if info.name not in {"task_id", "extra", "_payload_keys"}
}


def _register_llm_handoff(task_id: str) -> None:
    """转录 worker 把任务通过 llm_task_queue.put() 交给 LLM 阶段前，先登记
    进 inflight_registry 的 "llm" 桶（本地 codex review 第 13 轮唯一发现，
    详见 _InflightTaskRegistry.register_internal 的方法文档）。

    调用时机是这个函数存在的唯一理由：必须在 put() 之前调用，
    且仍在 process_transcription 所在的 worker 线程内——此时该 task_id 仍占着
    "transcription" 桶的名额（future 尚未完成），两桶之间因此无缝
    衔接，不会出现"transcription 名额已释放、llm 名额尚未登记"的真
    空窗口，运行期对账（app.py::_periodic_maintenance 的 all_task_ids()
    排除名单）任何时刻查询都能看到这个任务。

    用 get_inflight_registry() 而非 get_runtime().inflight_registry：
    process_transcription 除了生产环境的 run_with_runtime worker 线程，
    也被大量既有单测（如 tests/integration/test_layered_cache.py、
    tests/features/test_transcription_flow_regression.py）在未绑定
    runtime 的主线程里直接调用——get_runtime() 在这种环境下会抛
    RuntimeError，get_inflight_registry() 则按设计优雅降级为一次性的
    空登记表（不缓存单例，不影响任何真实背压/对账逻
    辑），保证这里的登记调用在测试环境下是安全的纯
    粹 no-op，不会连带让下面真正重要的 llm_task_queue.put() 交接失败。
    """
    from . import transcription as _facade

    _facade.get_inflight_registry().register_internal("llm", task_id)


def _handoff_to_llm_stage(
    task_id: str,
    llm_payload: Mapping[str, Any],
    *,
    calibrating_status_kwargs: dict,
    task_notifier,
    log_context: str,
    observability: dict,
) -> Optional[dict]:
    """把已完成转录、待补 LLM 层的任务交给 LLM 阶段——转录到 LLM 的五处内部
    交接（process_transcription 的缓存复用分支、YouTube API Server 的两条快速路
    径、平台字幕分支、常规下载转录分支）共用同一份顺序与失败处理
    （本地 codex review 第 15 轮唯一发现）。

    调用约定：转录 worker 已经拿到可以喂给 LLM 阶段的产物（transcript/
    transcription_data 等），装好 llm_payload 后调用本函数。返回 None 表示交接
    完全成功（CALIBRATING 已落库、任务已入队）——调用方据此继续构造并返回自己的
    "success" 响应；返回非 None 的 dict 表示交接未完成——调用方必须原样 return
    这个 dict，绝不能再假装成功继续往下走（这正是重排前第一处分支的 bug：
    CALIBRATING 写入异常被当成入队失败处理、写了 failed，函数却仍然 return 了
    "status": "success"）。

    重排后的顺序（本次修复的核心）：先写 CALIBRATING、检查 CAS 返回值，赢了才
    register_internal + put()——不是旧版"先 put 入队、再写 CALIBRATING"。旧版的
    问题：queue.Queue.put() 一旦成功，队列消费者立刻可能取走任务开始处理，不可
    撤回；这之后才发现 CALIBRATING 写入失败或被终态黏性拒绝（CAS False）的话，
    任务对外已经呈现某个终态（通常是 failed 或维持原有 success/failed），LLM
    worker 却仍会继续处理这个已经被放弃的任务——烧 token、写共享产物，最终 LLM
    阶段的 success CAS 因终态黏性被静默拒绝，一次不可观测的重复劳动。重排后
    CALIBRATING 写入是唯一"是否交给 LLM 阶段"的关卡，赢了才有资格入队。

    三种结果分支：
    1. CALIBRATING 写入本身抛异常：不注册 llm 名额（还没走到那一步）、不入队；
       尝试收敛写 failed；这次写入成功则返回 failed 响应。这次写入若也失败
       （G1 修复，CI review 第 2 轮 major）：记日志后重新抛出，不再静默返回
       failed 响应假装已经收敛——异常沿 process_transcription 的外层兜底继续
       传播，最终可被 worker future 观察到（详见下面 except 分支的注释）。
    2. CALIBRATING 写入返回 False（终态黏性：任务已被运行期对账/关闭清算/另一
       次并发写入判定为 success/failed）：不入队、不注册 llm 名额、不覆盖已有
       终态；按任务当前实际终态如实返回，而不是硬编码 failed。
    3. CALIBRATING 写入成功（True）：register_internal 登记 llm 名额，随后
       put()。put() 抛异常：释放 llm 名额、收敛写 failed。这次写入若也失败
       （G1 修复同上）：记日志后重新抛出，不返回 failed 响应；写入成功则
       返回 failed 响应。put() 成功：返回 None，交接完成。

    Args:
        task_id: 任务 ID。
        llm_payload: 由调用方按分支产物组装的任务载荷。
        calibrating_status_kwargs: 透传给 update_task_status(...,
            TaskStatus.CALIBRATING, **kwargs) 的关键字参数（platform/media_id/
            title/author/download_url），由调用方按各自分支的变量名组装。
        task_notifier: 绑定了通知渠道的任务通知器，put() 失败时通过终态
            通知路径发送告警（与重排后的单终态通知约定一致）。
        log_context: 日志里标识调用分支的简短中文标签（如"缓存""youtube-api"
            "平台字幕""常规转录"），拼进本函数内部的日志文案，方便按分支定位
            问题。

    Returns:
        None 表示交接成功；否则返回调用方应直接 return 的 failed 响应 dict
        （含 "status"/"message" 两个键）。
    """
    from . import transcription as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager
    llm_task_queue = _facade.llm_task_queue
    finalize_terminal_status_and_notify = _facade.finalize_terminal_status_and_notify

    try:
        job = LLMJob.from_mapping(llm_payload)
        if job.task_id != task_id:
            raise ValueError("llm-job-task-id-mismatch")
    except ValueError as validation_exc:
        logger.exception(
            f"LLM 交接载荷校验失败，放弃交接（{log_context}）: "
            f"{task_id}, 错误: {validation_exc}"
        )
        try:
            finalize_terminal_status_and_notify(
                task_id,
                TaskStatus.FAILED,
                error_message=t(
                    "error.task_failure.calibrating_status_write_failed",
                    error=str(validation_exc),
                ),
                terminal_snapshot={"observability": observability},
                cache_manager=cache_manager,
                notify_via=task_notifier,
            )
        except Exception:
            logger.exception(f"收敛 failed 终态写入也失败（{log_context}）: {task_id}")
        raise

    if job.platform == "local_upload":
        # The LLM queue consumer can start as soon as put() publishes. Retire
        # every upload-owned media/ASR artifact before exposing that payload.
        _facade.get_temp_manager().clean_up_task(task_id)

    try:
        calibrating_written = cache_manager.update_task_status(
            task_id, TaskStatus.CALIBRATING, **calibrating_status_kwargs,
        )
    except Exception as status_exc:
        logger.exception(
            f"CALIBRATING 状态写入异常，放弃 LLM 交接（{log_context}）: "
            f"{task_id}, 错误: {status_exc}"
        )
        try:
            finalize_terminal_status_and_notify(
                task_id,
                TaskStatus.FAILED,
                error_message=t(
                    "error.task_failure.calibrating_status_write_failed",
                    error=str(status_exc),
                ),
                terminal_snapshot={"observability": observability},
                cache_manager=cache_manager,
                notify_via=task_notifier,
            )
        except Exception:
            # G1 修复（CI review 第 2 轮 major）：此前这里只记日志、不重新
            # 抛出，函数继续往下 return failed 字典——调用方（process_
            # transcription 的各分支）会把这当成"已经妥善收敛"，任务实际
            # 停在 CALIBRATING 之前的非终态（多为 PROCESSING），只能靠运行
            # 期对账（最长 ~27h）才会被发现，违反"repository 清理/保存失败
            # 必须抛错"的设计条款。这里还没有走到 register_internal（还未
            # 注册 llm 名额），没有需要额外释放的配额；改为记日志后重新
            # 抛出：异常会传出这个 except 块（不会被本函数其它 except 再次
            # 捕获），一路传播到 process_transcription 最外层的 `except
            # Exception as exc:`——那里会再尝试一次 FAILED 写入，如果同样
            # 失败会再抛出，最终传播到 run_and_finalize/线程池 future，被
            # RuntimeContext.track_future 的完成回调观察到（future 完成即
            # 释放 inflight_registry 名额，不依赖终态写入是否成功）。
            logger.exception(f"收敛 failed 终态写入也失败（{log_context}）: {task_id}")
            raise
        return {"status": "failed", "message": f"任务状态写入异常: {status_exc}"}

    if not calibrating_written:
        current_task = cache_manager.get_task_by_id(task_id)
        current_status = (current_task or {}).get("status") or "unknown"
        logger.warning(
            f"CALIBRATING 写入被终态黏性拦截，任务已被外部终态化，跳过 LLM 交接"
            f"（{log_context}）: {task_id}, 当前状态: {current_status}"
        )
        reported_status = (
            current_status
            if current_status in (TaskStatus.SUCCESS, TaskStatus.FAILED)
            else "failed"
        )
        return {
            "status": reported_status,
            "message": f"任务已被并发流程终态化（当前状态: {current_status}），跳过 LLM 交接",
        }

    _facade._register_llm_handoff(task_id)
    try:
        llm_task_queue.put(job)
    except Exception as exc:
        logger.exception(f"将LLM任务加入队列失败（{log_context}）: {exc}")
        # R3 修复（PR3 review hardening）：release 提到通知之前——release()
        # 是 InflightRegistry 内部一次加锁的 dict.pop，幂等且不会抛异常
        # （见 api/context.py::InflightRegistry.release 的文档），而终态
        # 通知是外部 webhook 调用，可能因超时/限流抛
        # 异常。旧顺序里通知排在 release 之前：通知一旦抛异常，会直接跳出
        # 这个 except 块，release 和下面的 FAILED 收敛写入都不会执行——
        # "llm" 桶里的登记条目永久漏掉一个名额（且没有 future 完成回调能
        # 补救，因为 put() 从未成功、根本没有对应的 future），每次这种
        # 组合故障都会让可用配额缩水一个，最终耗尽到 recalibrate 恒 503，
        # 直到进程重启。release 不会抛异常，提前执行不会引入新的失败面。
        _facade.get_inflight_registry().release("llm", task_id)

        # W5 修复（PR3 review hardening 二轮）：FAILED 终态写入提到通知之前——
        # 与 R2/K3（llm_ops.py 里成功/失败两侧的同一顺序重排，见该文件
        # _handle_llm_task 的注释）同一套顺序原则：先写终态 CAS 并检查返回值，
        # 终态落定后再尝试通知；通知放进独立 try/except 兜住，异常只记日志，
        # 不影响已经写定的终态。旧顺序里任务通知（外部 webhook 调用，可能因
        # 超时/限流抛异常）排在终态写入之前，一旦抛异常会
        # 直接跳出这个 except 块，下面的 FAILED 写入永远不会执行——任务永久停在
        # CALIBRATING（非终态），客户端只能一直轮询、再也等不到结果；既有测试
        # 还反过来锁死了"通知异常会传播"这个错误行为，本次一并修正（见
        # tests/features/test_transcription_flow_regression.py）。
        try:
            fail_status_written = finalize_terminal_status_and_notify(
                task_id,
                TaskStatus.FAILED,
                error_message=t(
                    "error.task_failure.llm_handoff_queue_failed",
                    error=str(exc),
                ),
                notify_error=f"【LLM任务加入队列失败】{exc}",
                terminal_snapshot={"observability": observability},
                cache_manager=cache_manager,
                notify_via=task_notifier,
            )
        except Exception:
            # G1 修复（CI review 第 2 轮 major）：此前这里只记日志、不重新
            # 抛出，函数继续往下发通知 + return failed 字典——调用方会把
            # 这当成"已经妥善收敛"直接 return，任务实际停在 CALIBRATING
            # （已经在上面成功写入过一次），既不是 failed 也不会再被任何
            # 路径推进，只能靠运行期对账（最长 ~27h）才会被发现。llm 名额
            # （release("llm", task_id)）已经在上面完成，这里不需要额外
            # 清理；改为记日志后重新抛出，异常会传出这个 except 块，一路
            # 传播到 process_transcription 最外层的 `except Exception as
            # exc:`——那里会再尝试一次 FAILED 写入，如果同样失败会再抛出，
            # 最终传播到 run_and_finalize/线程池 future，被 RuntimeContext.
            # track_future 的完成回调观察到（future 完成即释放
            # inflight_registry 名额，不依赖终态写入是否成功）。L1 修复
            # （CI review 第 5 轮 P1）：不再在 finally 里无条件发通知——写入
            # 本身抛异常时终态未落定，这里直接向上抛出，不发任何确定性的
            # 失败通知。
            logger.exception(f"收敛 failed 终态写入异常（{log_context}）: {task_id}")
            raise

        if fail_status_written:
            logger.info(f"任务状态已更新为 failed（{log_context}）: {task_id}")
            return {"status": "failed", "message": f"LLM任务加入队列失败: {exc}"}

        # M1 修复（PR3 review hardening 收尾轮）：CAS 返回 False 只代表"这次
        # 没有写入"，无法区分"任务行已是 success/failed 终态"与"任务行根本
        # 不存在"——两种情况下 update_task_status 的 UPDATE ... WHERE task_id=?
        # AND status NOT IN ('success','failed') rowcount 都是 0。因此除
        # success 分支要如实改写返回值外，其余一律不再发失败通知：已是 failed
        # 的话，真正的 CAS 胜者早已发过一次；行不存在/unknown 的话，不为不存在
        # 的终态编造通知（上一轮 L1 修复遗留的口子：曾经对"非 success"一律继续
        # 发通知，未做这个区分）。
        current_task = cache_manager.get_task_by_id(task_id)
        current_status = (current_task or {}).get("status") or "unknown"
        logger.warning(
            f"任务状态 CAS 写入 failed 失败（任务已处于终态 "
            f"{current_status}，未被本次异常覆盖，跳过失败通知，{log_context}）: {task_id}"
        )
        if current_status == TaskStatus.SUCCESS:
            return {
                "status": TaskStatus.SUCCESS,
                "message": f"任务已被并发流程标记为 success，跳过失败通知（{log_context}）",
            }
        return {"status": "failed", "message": f"LLM任务加入队列失败: {exc}"}

    # 偏慢提醒（卡 2）：交接成功即转录阶段结束，取消转录阶段计时；
    # 大模型阶段的计时由 LLM worker 自己启动。本函数是五处转录→LLM 交接
    # 的唯一汇合点，在这里收口一次即可覆盖全部分支。
    slow_alert.finish_transcription(task_id)
    return None

