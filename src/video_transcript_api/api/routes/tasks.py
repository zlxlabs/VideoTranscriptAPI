import asyncio
import datetime
import json
import os
import queue

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from ..context import (
    ApiError,
    get_audit_logger,
    get_cache_manager,
    get_config,
    get_inflight_registry,
    get_logger,
    get_task_queue,
    get_user_manager,
    lazy_resource,
)
from . import task_convergence
from .audit import check_view_token_ownership
from .task_status_view import get_task_status_impl
from ..inflight_registry import admit_new_task, release_task_admission
from ..services.transcription import (
    GenerateNotesRequest,
    RecalibrateRequest,
    ResummarizeRequest,
    TranscribeRequest,
    TranscribeResponse,
    normalize_processing_options,
    verify_token,
)
from ..services.view_token_resolver import load_action_cache
from ...errors import StorageReadError
from ...utils.llm_status import (
    CALIBRATION_PENDING_TASK_ID_KEY,
    CalibrationStatus,
    ChaptersStatus,
    LayerValidity,
    artifact_layer_validity,
)
from ...cache.variant_isolation import (
    generation_from_exact_snapshot,
    resolve_media_storage_identity,
)
from ...utils.notifications import get_notification_router
from ...utils.notifications.targets import resolve_notify_targets
from ...utils.task_status import TaskStatus
from ..services.terminal_status import finalize_terminal_status_and_notify
from ...i18n import t

logger = lazy_resource(get_logger)
config = lazy_resource(get_config)
audit_logger = lazy_resource(get_audit_logger)
cache_manager = lazy_resource(get_cache_manager)
# DI 一致性（本地 Codex review）：改用 ..context.get_user_manager（runtime 优先，
# 无 runtime 时退回全局单例），与 verify_token（services/transcription.py）、
# users.py、audit.py 三处对齐；此前这里单独 import 了
# utils.accounts.user_manager 的裸 get_user_manager，永远只读那个全局单例，
# 与 verify_token 的鉴权来源不是同一个 UserManager 实例，reload/换配置场景下
# 会各自持有过期状态。
user_manager = lazy_resource(get_user_manager)

router = APIRouter(prefix="/api", tags=["tasks"])


def _normalize_empty_string(value: str | None) -> str | None:
    """将空字符串规范化为 None"""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _admit_upload_reprocess(cursor, view_token, user_id, cache_data):
    """Lock current upload owner/eligibility with its child task INSERT."""
    if cache_data.get("platform") != "local_upload":
        return view_token
    if os.environ.get("VTA_UPLOADS_ENABLED") != "true":
        raise ApiError(404, "upload_share_unavailable")
    task_info = cache_data.get("task_info") or {}
    upload = cache_manager.get_active_local_upload_for_reprocess(
        cursor,
        view_token=view_token,
        owner_user_id=user_id,
        root_task_id=task_info.get("task_id"),
        media_id=cache_data.get("media_id"),
    )
    if upload is None:
        raise ApiError(404, "upload_share_closed")
    return ""


def _terminal_write_note(terminal_write_ok: bool) -> str:
    return "" if terminal_write_ok else t("error.terminal_write_note")


def _fail_task_after_creation(task_id: str, error_message: str, *, log_context: str) -> bool:
    """任务行已落库、尚未成功交接给队列消费者的窗口内，把任务 CAS 成 failed 终态。

    背景（本地 Codex review 第 14 轮）：transcribe/recalibrate 两条路径都是
    "先创建任务行（queued/processing），再把任务交给队列消费者"——这中间一旦
    出任何异常（队列满/普通入队异常/入队前的数据准备异常），任务行会卡在
    非终态，客户端拿着 task_id 永久轮询一个不会再被任何 worker 处理的任务。
    QueueFull/queue.Full 分支此前已经补了这层收口，但同一窗口内的其余异常
    （非容量类）没有对齐，运行期对账要等 24h 才兜底。此函数把两条路径三处
    "写 failed 收口"的重复逻辑收拢成一份，行为与此前 QueueFull 分支完全一致：
    - error_message 直接传给 update_task_status，terminal_snapshot 由它内部
      按 status='failed' 自动构建（含 status/error_message 等字段），不需要
      调用方重复拼装快照结构。
    - completed_at 由 update_task_status 在写入 success/failed 时无条件带上，
      不依赖这里额外处理。
    - CAS 语义：写入失败（已处于终态）只记 warning，不是需要向上抛出的错误，
      也不算这里说的"清理失败"——任务本身已经确认落在终态（不论是这次写入
      的，还是被其它路径先一步写入的），客户端不会永久轮询一个卡住的任务。

    调用约定：本函数只在 except 块内部调用，写入本身若抛异常在这里被吞掉
    （只记日志），绝不允许掩盖触发这次清理的原始异常——调用方在本函数返回
    后应继续 raise 原始的 HTTPException。

    返回值（K1，CI review 第 3 轮 major）：调用方应据此判断是否需要在
    ApiError 的 detail 里追加本地化终态清理提示——终态写入
    这一步本身失败（不是"已处于终态"这种 CAS 语义下的正常情况，而是
    update_task_status 调用本身抛出异常）时，任务行的真实状态无法确认，
    必须通过响应体这个请求边界让调用方知晓，不能只留一条只有服务端能看到
    的日志。

    Args:
        task_id: 已创建的任务行 ID。
        error_message: 写入 task_status.error_message 的失败原因。
        log_context: 清理写入自身失败时的日志前缀，用于区分调用场景。

    Returns:
        bool: True 表示任务已确认落在终态（本次写入成功，或已被其它路径
        先一步写成终态）；False 表示写入本身抛出异常，终态未被确认写入。
    """
    try:
        failed_status_written = finalize_terminal_status_and_notify(
            task_id,
            TaskStatus.FAILED,
            error_message=error_message,
            cache_manager=cache_manager,
            suppress_terminal_notification=True,
        )
        if not failed_status_written:
            logger.warning(
                f"任务状态 CAS 写入 failed 失败(可能已处于终态): {task_id}"
            )
        return True
    except Exception as cleanup_exc:
        logger.exception(f"{log_context}: {task_id}, 错误: {cleanup_exc}")
        return False


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe_video(
    request_body: TranscribeRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    user_info: dict = Depends(verify_token),
):
    url = request_body.url
    if not url:
        logger.warning("请求未提供视频URL")
        raise ApiError(400, "invalid_url")

    # 规范化空字符串为 None
    normalized_download_url = _normalize_empty_string(request_body.download_url)

    # 规范化 metadata_override 中的空字符串
    normalized_metadata_override = None
    if request_body.metadata_override:
        metadata_dict = request_body.metadata_override.model_dump()
        # 过滤掉 None 和空字符串
        filtered_metadata = {
            k: v for k, v in metadata_dict.items()
            if v is not None and (not isinstance(v, str) or v.strip())
        }
        # 只有在有有效字段时才设置 metadata_override
        normalized_metadata_override = filtered_metadata if filtered_metadata else None

    effective_processing_options = normalize_processing_options(request_body.processing_options)
    logger.info(
        f"收到转录API请求 - URL: {url}, 说话人识别: {request_body.use_speaker_recognition}, "
        f"自定义企微webhook: {request_body.wechat_webhook is not None}, "
        f"has_download_url: {normalized_download_url is not None}, metadata_override: {normalized_metadata_override}, "
        f"processing_options: {effective_processing_options}"
    )

    start_time = datetime.datetime.now()
    user_id = user_info.get("user_id")
    api_key = user_info.get("api_key")

    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint="/api/transcribe",
        video_url=url,
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )

    # 提前解析 URL，提取 platform+media_id 用于同源视频去重。
    # 短链在此受理边界一次性展开（URLParser 是唯一写端）：已知短链域名展开
    # 失败时不落库、不入队、不生成 view_token，直接 fail-fast 返回明确错误
    # （issue #463——旧行为是把短码当 video_id 放行，下游再展开一次）。
    parsed_platform = None
    parsed_media_id = None
    preparsed_url = None
    url_parse_attempted = True
    try:
        from ...utils.url_parser import ShortURLResolveError, URLParser
        # 短链展开含同步网络调用，挪出事件循环线程。
        preparsed_url = await asyncio.to_thread(URLParser().parse, url)
        parsed_platform = preparsed_url.platform
        parsed_media_id = preparsed_url.video_id
        logger.info(f"URL预解析成功: platform={parsed_platform}, media_id={parsed_media_id}")
    except ShortURLResolveError as exc:
        logger.error(f"短链展开失败，拒绝任务: url={url}, 错误: {exc}")
        raise ApiError(422, "short_url_resolve_failed", error=str(exc))
    except Exception as e:
        logger.warning(f"URL预解析失败，降级到精确URL匹配: {e}")

    storage_platform, storage_media_id = resolve_media_storage_identity(
        parsed_platform,
        parsed_media_id,
        download_url=normalized_download_url,
    )

    # 准入即登记（本地 codex review 第 12 轮 P1）：task_id 在落库/入队之前
    # 先生成，try_register 占满时直接 503——此时任务行尚未创建，"满载拒绝"
    # 根本不落库，比"先落库再 CAS 成 failed"更干净。容量语义见
    # RuntimeContext._InflightTaskRegistry（transcription 桶，容量取
    # concurrent.queue_size）。
    task_id = cache_manager.generate_task_id()
    inflight_registry = get_inflight_registry()
    # 准入即持锁（#428）：登记表名额与忙锁在同一处判定，所有新任务入口
    # 共用 admit_new_task；任一步被拒都不落库、不入队。
    denial = admit_new_task(inflight_registry, "transcription", task_id)
    if denial == "task_capacity_reached":
        logger.warning("在途转录任务已达受理上限，拒绝任务: {}", url)
        raise ApiError(503, "task_capacity_reached")
    if denial == "service_busy":
        # Fail-closed admission：部署排他锁在持，或锁基础设施不可用，对调用方
        # 同一拒绝路径。
        logger.warning("busy lock denied, reject transcription task: {}", url)
        raise ApiError(503, "service_busy")

    # 登记名额与忙锁从这里开始"归属"这次 HTTP 请求，直到下面 put_nowait
    # 成功把任务交给消费者（之后登记表名额由 track_future 的完成回调注销、
    # 忙锁由终态写入释放）——中途任何异常都必须在最下面的 finally 里一起
    # 回滚，否则名额与 fd 永久占用。
    admission_owned = True
    try:
        try:
            notification_webhooks = resolve_notify_targets(user_info, request_body)
            task_info = cache_manager.create_task(
                task_id=task_id,
                url=url,
                use_speaker_recognition=request_body.use_speaker_recognition,
                download_url=normalized_download_url,
                platform=storage_platform,
                media_id=storage_media_id,
                processing_options=effective_processing_options,
                submitted_by=user_id,
                notify_targets=notification_webhooks,
            )
            view_token = task_info["view_token"]
            # 状态以 DB 为唯一真相源；create_task 已写入 status='queued'

            try:
                notification_config = request_body.notification_config
                effective_channel = notification_config.channel if notification_config else None
                task_queue = get_task_queue()
                task = {
                    "id": task_id,
                    "url": url,
                    # API 已经完成一次 URL 解析；worker 必须复用这份事实，避免
                    # b23 等短链在后台再次跳转。原始 url 仍保留给通知和展示。
                    "preparsed_url": preparsed_url,
                    "url_parse_attempted": url_parse_attempted,
                    "use_speaker_recognition": request_body.use_speaker_recognition,
                    "wechat_webhook": notification_webhooks.get("wechat"),
                    "notification_webhooks": notification_webhooks,
                    "notification_channel": effective_channel,
                    "user_info": user_info,
                    "download_url": normalized_download_url,
                    "metadata_override": normalized_metadata_override,
                    "processing_options": effective_processing_options,
                }

                try:
                    # put_nowait（而非 await put）：asyncio.Queue.put 队列满时会无限
                    # 挂起等待空位，下面的 except asyncio.QueueFull 此前永远不可能
                    # 触发——是死代码（M2a，本地 codex review 第 10 轮）。put_nowait
                    # 立即返回，满了就抛 QueueFull，才能真正落到下面的 503 分支。
                    # 正常情况下这个分支现在应当极少触达——上面的 try_register
                    # 已经把准入容量提前到"受理位"，队列自身的 maxsize 只是
                    # 保留的第二道防线（本地 codex review 第 12 轮 P1）。
                    task_queue.put_nowait(task)
                    admission_owned = False
                    logger.info(f"任务已加入队列: {task_id}, URL: {url}")
                except asyncio.QueueFull:
                    logger.warning("任务队列已满，拒绝任务: {}, task_id={}", url, task_id)
                    # 任务行已经在上面 create_task() 里落库为 queued——队列拒绝后
                    # 不把它 CAS 成 failed 的话，客户端会永久轮询一个永远不会被
                    # 消费的任务（M2c）。error_message/CAS 写法与 worker 侧转录
                    # 异常时的既有失败模式一致（见
                    # transcription.py::transcribe_video 末尾的 except 分支）：
                    # update_task_status 是 compare-and-set，返回 False 只说明
                    # 任务已先一步进入终态，不是需要向上抛出的错误。清理写入自身
                    # 出错不能掩盖"队列已满"这个真正原因——_fail_task_after_creation
                    # 内部已吞掉自身异常，这里继续走到下面的 503；K1（CI review
                    # 第 3 轮 major）：清理写入若失败，返回值为 False，追加
                    # 追加本地化终态清理提示到 detail，把这个不确定性通过
                    # 响应体这个请求边界暴露给调用方。
                    terminal_write_ok = _fail_task_after_creation(
                        task_id,
                        t("error.task_failure.transcription_queue_rejected"),
                        log_context="队列已满后写入 failed 终态失败",
                    )
                    raise ApiError(
                        503,
                        "transcription_queue_full",
                        note=_terminal_write_note(terminal_write_ok),
                    )

                try:
                    display_url = url

                    # 如果用户提供了 metadata_override.title，优先使用它
                    if normalized_metadata_override and normalized_metadata_override.get("title"):
                        title = normalized_metadata_override["title"]
                        logger.info(f"使用用户提供的标题: {title}")
                    else:
                        # 根据平台生成默认标题
                        title = "转录任务已创建"
                        if "youtube.com" in display_url or "youtu.be" in display_url:
                            title = "YouTube视频转录"
                        elif "bilibili.com" in display_url or "b23.tv" in display_url:
                            title = "Bilibili视频转录"
                        elif "xiaoyuzhoufm.com" in display_url:
                            title = "小宇宙播客转录"
                        elif "podcasts.apple.com" in display_url:
                            title = "Apple播客转录"
                        elif "xiaohongshu.com" in display_url or "xhslink.com" in display_url or "xhslink.cn" in display_url:
                            title = "小红书内容转录"
                        elif "douyin.com" in display_url:
                            title = "抖音视频转录"
                        elif "weixin.qq.com" in display_url:
                            title = "视频号视频转录"
                        elif "twitter.com" in display_url or "x.com" in display_url:
                            title = "X视频转录"

                    notification_router = get_notification_router()
                    notification_router.send_view_link(
                        title=title,
                        view_token=view_token,
                        channel_name=effective_channel,
                        webhooks=notification_webhooks,
                        original_url=display_url,
                        task_id=task_id,
                    )
                    logger.info(f"已发送任务创建通知: {task_id}，使用URL: {display_url}")
                except Exception as exc:
                    logger.exception("发送任务创建通知失败: {}, 错误: {}", task_id, exc)
            except HTTPException:
                # 上面 QueueFull 分支显式抛出的 503 是最终答案，不能被下面
                # 这条兜底的 except Exception 重新包装成 500（HTTPException 本身
                # 也是 Exception 的子类，不加这条会被无条件吞掉——M2a 的一部分）。
                raise
            except Exception as queue_exc:
                logger.exception("任务加入队列失败: {}, 错误: {}", task_id, queue_exc)
                # 非 QueueFull 的普通入队异常（本地 Codex review 第 14 轮）：任务行
                # 已经落库为 queued，与上面 QueueFull 分支同样必须收口成 failed，
                # 否则客户端会永久轮询一个永远不会被消费的任务。终态写入自身出错
                # 不能掩盖这里真正的原因，仍然继续走到下面的 500（不吞掉原始异常）；
                # K1（CI review 第 3 轮 major）：清理写入若失败，追加本地化提示。
                terminal_write_ok = _fail_task_after_creation(
                    task_id,
                    t("error.task_failure.transcription_queue_failed", error=str(queue_exc)),
                    log_context="任务加入队列失败后写入 failed 终态失败",
                )
                raise ApiError(
                    500,
                    "task_queue_failed",
                    error=str(queue_exc),
                    note=_terminal_write_note(terminal_write_ok),
                )

            processing_time_ms = int(
                (datetime.datetime.now() - start_time).total_seconds() * 1000
            )
            audit_logger.log_api_call(
                api_key=api_key,
                user_id=user_id,
                endpoint="/api/transcribe",
                video_url=url,
                processing_time_ms=processing_time_ms,
                status_code=202,
                task_id=task_id,
                user_agent=request.headers.get("User-Agent"),
                remote_ip=request.client.host if request.client else None,
                wechat_webhook=notification_webhooks.get("wechat"),
            )

            return TranscribeResponse(
                code=202,
                message="任务已提交",
                data={"task_id": task_id, "view_token": view_token},
            )
        except HTTPException:
            raise
        except Exception as exc:
            processing_time_ms = int(
                (datetime.datetime.now() - start_time).total_seconds() * 1000
            )
            audit_logger.log_api_call(
                api_key=api_key,
                user_id=user_id,
                endpoint="/api/transcribe",
                video_url=url,
                processing_time_ms=processing_time_ms,
                status_code=500,
                user_agent=request.headers.get("User-Agent"),
                remote_ip=request.client.host if request.client else None,
            )
            logger.exception("提交转录任务失败: {}", exc)
            raise ApiError(500, "transcription_submission_failed", error=str(exc))
    finally:
        if admission_owned:
            release_task_admission(inflight_registry, "transcription", task_id)


@router.get("/task/{task_id}", response_model=TranscribeResponse)
async def get_task_status(
    task_id: str,
    request: Request,
    wait: int | None = Query(
        default=None,
        ge=1,
        le=60,
        description="长轮询秒数（1-60）；任务进终态或超时即返回，响应与无 wait 一致",
    ),
    user_info: dict = Depends(verify_token),
):
    # 实现在 task_status_view（tasks.py 已超文件体积 ratchet，禁止净增长）。
    return await get_task_status_impl(
        task_id, request, wait, user_info.get("user_id"), user_info.get("api_key")
    )


@router.get("/webhook-stats")
async def get_webhook_stats(user_info: dict = Depends(verify_token)):
    return TranscribeResponse(
        code=200,
        message="限流器已迁移至 wecom-notifier，不再提供详细统计",
        data={
            "deprecated": True,
            "message": "Rate limiter has been migrated to wecom-notifier package",
            "suggestion": "Rate limiting is now handled automatically by wecom-notifier",
        },
    )


@router.get("/webhook-status")
async def get_webhook_status_info(
    webhook_url: str,
    user_info: dict = Depends(verify_token),
):
    return TranscribeResponse(
        code=200,
        message="限流器已迁移至 wecom-notifier，不再提供详细状态",
        data={
            "deprecated": True,
            "webhook_url": webhook_url[:50] + "..." if len(webhook_url) > 50 else webhook_url,
            "message": "Webhook status is now managed by wecom-notifier package",
            "suggestion": "All webhooks are automatically rate-limited by wecom-notifier",
        },
    )


_RECALIBRATE_OPTIONAL_FIELDS = ("llm_status", "llm_summary")
_RESUMMARIZE_OPTIONAL_FIELDS = ("llm_calibrated", "llm_status", "llm_processed")
_GENERATE_NOTES_OPTIONAL_FIELDS = ("llm_status", "llm_chapters", "llm_calibrated")


def _read_reprocess_cache(view_token: str, required_optional_fields: tuple[str, ...]):
    """Load the cache for a reprocess route. Storage faults are HTTP 503, not 404."""
    try:
        return load_action_cache(
            cache_manager,
            view_token,
            required_optional_fields=required_optional_fields,
            exact_only=True,
        )
    except StorageReadError as exc:
        logger.exception(
            "STORAGE_READ_FAILED reprocess cache view_token={}",
            view_token,
        )
        raise ApiError(503, "service_unavailable") from exc


@router.post("/recalibrate", response_model=TranscribeResponse)
async def recalibrate(
    request_body: RecalibrateRequest,
    request: Request,
    user_info: dict = Depends(verify_token),
):
    """重新校对接口

    重新执行校对步骤（跳过下载、转录），需要 recalibrate 权限。
    若原任务缓存里 llm_summary.txt 缺失或为空，会自动补跑总结，
    避免老任务停留在"总结处理中..."状态；其他情况仍保留原总结文件。
    """
    view_token = request_body.view_token
    user_id = user_info.get("user_id")
    api_key = user_info.get("api_key")

    start_time = datetime.datetime.now()

    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint="/api/recalibrate",
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )

    # 权限检查：user_manager 走 runtime 优先的 DI 来源，与 verify_token 鉴权
    # 用的是同一个 UserManager 实例（见上方 import 处注释）。
    if not user_manager.check_permission(user_info, "recalibrate"):
        logger.warning(f"用户 {user_id} 无 recalibrate 权限")
        raise ApiError(403, "recalibration_permission_denied")

    cache_data = _read_reprocess_cache(view_token, _RECALIBRATE_OPTIONAL_FIELDS)
    if not (expected_files_loc := generation_from_exact_snapshot(cache_data)):
        logger.warning(f"view_token 对应的缓存不存在: {view_token}")
        raise ApiError(404, "transcript_not_found")

    # 验证有转录数据
    transcript_data = cache_data.get("transcript_data")
    if not transcript_data:
        logger.warning(f"缓存中无转录数据: {view_token}")
        raise ApiError(400, "recalibration_transcript_missing")

    task_info = cache_data.get("task_info", {})
    is_local_upload = cache_data.get("platform") == "local_upload"
    if is_local_upload:
        with cache_manager._get_cursor() as cursor:
            _admit_upload_reprocess(cursor, view_token, user_id, cache_data)

    # 归属校验（本地 codex review 第 8 轮 K1）：recalibrate 会创建新任务、
    # 覆盖共享媒体的校对/说话人产物并消耗 LLM 配额，不能像 GET
    # /view/{token} 那样对公开分享的 view_token 一律放行——只有 view_token
    # 关联任务的权威提交者才能触发。复用 audit.py::check_view_token_ownership
    # 与 /api/audit/summary 完全同一套判定逻辑（含 legacy 存量任务的审计行
    # 兜底），fail-closed：判定过程本身抛异常时拒绝而不是放行。
    #
    # to_thread 包装（本地 codex review 第 11 轮 N2）：check_view_token_
    # ownership 内部做多次同步 SQLite 查询（默认 busy timeout ~5s），在
    # async 路由里直接同步调用会整段阻塞事件循环，其它请求、健康检查全部
    # 随之停摆——与 M2b（llm_queue.put_nowait 替代阻塞 put）是同一类问题。
    # 与 audit.py::get_task_summary 对同一个函数的调用方式完全一致（同一套
    # 判定逻辑理应有同一套调度方式，不能一个在线程池跑、一个在事件循环里
    # 裸跑）。
    original_task_id = task_info.get("task_id")
    if original_task_id and not is_local_upload:
        try:
            owned = await asyncio.to_thread(
                check_view_token_ownership,
                view_token, original_task_id, user_id, cache_manager, audit_logger,
            )
        except Exception as e:
            logger.error(f"recalibrate 归属校验暂时不可用(fail-closed 拒绝): {e}")
            raise ApiError(503, "ownership_check_unavailable")
        if not owned:
            logger.warning(
                f"用户 {user_id} 无权对 view_token={view_token} 发起 recalibrate"
                f"（非该任务的权威提交者）"
            )
            raise ApiError(403, "recalibration_ownership_denied")

    platform = cache_data.get("platform")
    media_id = cache_data.get("media_id")
    use_speaker_recognition = cache_data.get("use_speaker_recognition", False)
    video_title = cache_data.get("title", "")
    author = cache_data.get("author", "")
    description = cache_data.get("description", "")

    # recalibrate 没有对应的请求级 processing_options 字段（RecalibrateRequest
    # 只有 view_token/wechat_webhook）：管线语义固定为"校对必跑"，总结层是否
    # 真正重新生成则由下方 llm_ops._handle_llm_task 里的 _should_backfill_summary
    # 视缓存现状决定（summary_backfill），并非由这里的开关控制。normalize_processing_options(None)
    # 就是 llm_ops.py 对同一个（不携带 processing_options 键的）llm_task 会独立算出的
    # 同一份归一化默认值——取同一个函数结果落库，保证这里持久化的行与任务完成后
    # 写入 terminal_snapshot 的 processing_options 语义一致，不会各说各话。
    recalibrate_processing_options = normalize_processing_options(None)

    # 创建新任务（复用原 view_token）。准入即登记（本地 codex review 第
    # 12 轮 P1）：task_id 提前到 INSERT 之前生成，try_register 占满时直接
    # 503——INSERT 根本不会发生，"满载拒绝"不落库。容量语义见
    # RuntimeContext._InflightTaskRegistry（llm 桶，容量取
    # LLM_QUEUE_MAXSIZE，与下方 llm_queue.put_nowait 共用同一个容量数字
    # 来源）。
    from ..context import get_inflight_registry, get_llm_queue

    task_id = cache_manager.generate_task_id()
    inflight_registry = get_inflight_registry()
    # 准入即持锁（#428）：名额与忙锁同一次判定、同一段生命周期。
    denial = admit_new_task(inflight_registry, "llm", task_id)
    if denial == "task_capacity_reached":
        logger.warning("在途 LLM 任务已达受理上限，拒绝重新校对任务: {}", view_token)
        raise ApiError(503, "task_capacity_reached")
    if denial == "service_busy":
        logger.warning("busy lock denied, reject recalibrate task: {}", view_token)
        raise ApiError(503, "service_busy")

    # 名额与忙锁从这里开始"归属"这次 HTTP 请求，直到下面 llm_queue.
    # put_nowait 成功把任务交给消费者（之后名额由 track_future 的完成回调
    # 注销、忙锁由终态写入释放）——中途任何异常都必须在最下面的 finally
    # 里一起回滚，否则名额与 fd 永久占用。
    registration_owned = True
    try:
        try:
            recal_webhooks = resolve_notify_targets(user_info, request_body)
            with cache_manager._get_cursor() as cursor:
                if is_local_upload:
                    cursor.execute("BEGIN IMMEDIATE")
                child_view_token = _admit_upload_reprocess(
                    cursor, view_token, user_id, cache_data
                )
                cursor.execute('''
                    INSERT INTO task_status
                    (task_id, view_token, url, platform, media_id,
                     use_speaker_recognition, status, title, author,
                     processing_options, submitted_by, notify_targets)
                    VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?, ?, ?, ?)
                ''', (
                    task_id, child_view_token, task_info.get("url", ""),
                    platform, media_id, use_speaker_recognition,
                    video_title, author,
                    json.dumps(recalibrate_processing_options, sort_keys=True),
                    user_id, json.dumps(recal_webhooks, sort_keys=True),
                ))
            logger.info(f"重新校对任务创建成功: {task_id}, view_token: {view_token}")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"创建重新校对任务失败: {e}")
            raise ApiError(500, "recalibration_creation_failed", error=str(e))

        # 状态以 DB 为唯一真相源；上方 INSERT 已写入 status='processing'

        # 准备转录内容（与 _handle_llm_task 的输入格式一致）
        #
        # try/except 收口（本地 Codex review 第 14 轮）：此前这段没有任何异常
        # 处理——transcript_data 是合法 JSON 但形状损坏时（如 dialog 缺字段），
        # format_transcript_with_speakers 内部的 .get() 链会直接抛异常，未被
        # 捕获则一路冒泡出整个路由函数，成为 FastAPI 默认的 500，而上面
        # INSERT 已经落库为 processing 的任务行永远没有机会被 CAS 成
        # failed——与 QueueFull/普通队列异常同一类"落库成功、交接失败前"缺口，
        # 必须同款收口。
        try:
            transcript_text = ""
            transcription_data_for_llm = None
            if cache_data.get("transcript_type") == "funasr":
                transcription_data_for_llm = transcript_data
                from ...transcriber import FunASRSpeakerClient
                funasr_client = FunASRSpeakerClient()
                transcript_text = funasr_client.format_transcript_with_speakers(transcript_data)
            else:
                transcript_text = transcript_data
        except Exception as format_exc:
            logger.exception(
                f"重新校对任务转录数据格式化失败: {task_id}, 错误: {format_exc}"
            )
            # K1（CI review 第 3 轮 major）：清理写入若失败，追加本地化提示到 detail。
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.recalibration_input_formatting_failed", error=str(format_exc)),
                log_context="转录数据格式化失败后写入 failed 终态失败",
            )
            raise ApiError(
                500,
                "recalibration_formatting_failed",
                error=str(format_exc),
                note=_terminal_write_note(terminal_write_ok),
            )

        # 放入 LLM 队列
        llm_queue = get_llm_queue()

        llm_task = {
            "task_id": task_id,
            "url": task_info.get("url", ""),
            "display_url": task_info.get("url", ""),
            "platform": platform,
            "media_id": media_id,
            "video_title": video_title,
            "author": author,
            "description": description,
            "transcript": transcript_text,
            "use_speaker_recognition": use_speaker_recognition,
            "expected_files_loc": expected_files_loc,
            "transcription_data": transcription_data_for_llm if use_speaker_recognition else None,
            "is_generic": False,
            "wechat_webhook": recal_webhooks.get("wechat"),
            "notification_webhooks": recal_webhooks,
            "calibrate_only": True,
            # 显式传递而非依赖 llm_ops.py 对缺失键的隐式默认——与上面落库到
            # task_status.processing_options 的值同源，杜绝两处各自计算默认值
            # 未来悄悄漂移的风险。
            "processing_options": recalibrate_processing_options,
        }

        try:
            # put_nowait（而非阻塞的 put）：llm_queue 是同步 queue.Queue，在 async
            # 路由里裸调用会阻塞（在没有可用空位前完全占住）整个事件循环——其它
            # 请求、健康检查、优雅关闭全部随之停摆（M2b，本地 codex review 第
            # 10 轮）。put_nowait 立即返回，满了就抛 queue.Full，转成下面的 503，
            # 比在事件循环里 await run_in_executor 带超时更干净。正常情况下这个
            # 分支现在应当极少触达——上面的 try_register 已经把准入容量提前到
            # "受理位"，队列自身的 maxsize 只是保留的第二道防线（本地 codex
            # review 第 12 轮 P1）。
            llm_queue.put_nowait(llm_task)
            registration_owned = False
            logger.info(f"重新校对任务已加入 LLM 队列: {task_id}")
        except queue.Full:
            logger.warning("LLM 队列已满，拒绝重新校对任务: {}", task_id)
            # 上面的 INSERT 已经把这个新任务行落库为 processing——队列拒绝后不
            # CAS 成 failed 的话，客户端会永久轮询一个永远不会被消费的任务
            # (M2c)。写法与 transcribe 路径的等价分支一致：update_task_status
            # 是 compare-and-set，返回 False 只说明任务已先一步进入终态。清理
            # 写入自身出错不能掩盖"队列已满"这个真正原因——
            # _fail_task_after_creation 内部已吞掉自身异常，这里继续走到下面
            # 的 503；K1（CI review 第 3 轮 major）：清理写入若失败，追加本地化提示。
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.recalibration_queue_rejected"),
                log_context="LLM 队列已满后写入 failed 终态失败",
            )
            raise ApiError(
                503,
                "llm_queue_full",
                note=_terminal_write_note(terminal_write_ok),
            )
        except Exception as e:
            logger.error(f"重新校对任务加入队列失败: {e}")
            # 非 queue.Full 的普通入队异常（本地 Codex review 第 14 轮）：任务行
            # 已经落库为 processing，与上面 queue.Full 分支同样必须收口成
            # failed，否则客户端会永久轮询一个永远不会被消费的任务。终态写入
            # 自身出错不能掩盖这里真正的原因，仍然继续走到下面的 500；K1（CI
            # review 第 3 轮 major）：清理写入若失败，追加本地化提示。
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.recalibration_queue_failed", error=str(e)),
                log_context="任务加入队列失败后写入 failed 终态失败",
            )
            raise ApiError(
                500,
                "task_queue_failed",
                error=str(e),
                note=_terminal_write_note(terminal_write_ok),
            )

        processing_time_ms = int(
            (datetime.datetime.now() - start_time).total_seconds() * 1000
        )
        audit_logger.log_api_call(
            api_key=api_key,
            user_id=user_id,
            endpoint="/api/recalibrate",
            processing_time_ms=processing_time_ms,
            status_code=202,
            task_id=task_id,
            user_agent=request.headers.get("User-Agent"),
            remote_ip=request.client.host if request.client else None,
            wechat_webhook=recal_webhooks.get("wechat"),
        )

        return TranscribeResponse(
            code=202,
            message="重新校对任务已提交",
            data={"task_id": task_id, "view_token": view_token},
        )
    finally:
        if registration_owned:
            release_task_admission(inflight_registry, "llm", task_id)


@router.post("/resummarize", response_model=TranscribeResponse)
async def resummarize(
    request_body: ResummarizeRequest,
    request: Request,
    user_info: dict = Depends(verify_token),
):
    """重新生成总结接口

    只重跑总结层（跳过下载、转录、校对和章节），复用缓存里已有的
    llm_calibrated 校对文本作为总结输入。权限复用 "recalibrate"——
    两者的爆炸半径同级（消耗 LLM 配额、写共享产物），不新增权限名，
    避免 users.json 迁移。llm_task 构造镜像 transcription.py 分层缓存
    部分命中分支的 else 路径（calibrate=False + transcription_data=None +
    cached_speaker_count 回传），校对层文件/状态均不动，只写总结层。
    """
    view_token = request_body.view_token
    user_id = user_info.get("user_id")
    api_key = user_info.get("api_key")

    start_time = datetime.datetime.now()

    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint="/api/resummarize",
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )

    # 权限检查：与 recalibrate 共用同一个权限名（见 docstring），user_manager
    # 同样走 runtime 优先的 DI 来源，与 verify_token 鉴权用同一个实例。
    if not user_manager.check_permission(user_info, "recalibrate"):
        logger.warning(f"用户 {user_id} 无 recalibrate 权限")
        raise ApiError(403, "resummary_permission_denied")

    cache_data = _read_reprocess_cache(view_token, _RESUMMARIZE_OPTIONAL_FIELDS)
    if not (expected_files_loc := generation_from_exact_snapshot(cache_data)):
        logger.warning(f"view_token 对应的缓存不存在: {view_token}")
        raise ApiError(404, "transcript_not_found")

    # 验证有转录数据（llm_calibrated 取不到时要回退到原始转录）
    transcript_data = cache_data.get("transcript_data")
    if not transcript_data:
        logger.warning(f"缓存中无转录数据: {view_token}")
        raise ApiError(400, "resummary_transcript_missing")

    task_info = cache_data.get("task_info", {})
    is_local_upload = cache_data.get("platform") == "local_upload"
    if is_local_upload:
        with cache_manager._get_cursor() as cursor:
            _admit_upload_reprocess(cursor, view_token, user_id, cache_data)

    # 归属校验：与 recalibrate 完全同一套判定（check_view_token_ownership +
    # asyncio.to_thread，fail-closed）——resummarize 同样会创建新任务、
    # 消耗 LLM 配额并覆盖共享媒体的总结产物，不能对公开分享的 view_token
    # 一律放行。
    original_task_id = task_info.get("task_id")
    if original_task_id and not is_local_upload:
        try:
            owned = await asyncio.to_thread(
                check_view_token_ownership,
                view_token, original_task_id, user_id, cache_manager, audit_logger,
            )
        except Exception as e:
            logger.error(f"resummarize 归属校验暂时不可用(fail-closed 拒绝): {e}")
            raise ApiError(503, "ownership_check_unavailable")
        if not owned:
            logger.warning(
                f"用户 {user_id} 无权对 view_token={view_token} 发起 resummarize"
                f"（非该任务的权威提交者）"
            )
            raise ApiError(403, "resummary_ownership_denied")

    # 幂等状态收敛放在归属校验之后的同一 BEGIN IMMEDIATE 事务里，避免向非
    # 任务归属方泄露总结层状态，也避免事务外快照与提前占槽互相打架。
    platform = cache_data.get("platform")
    media_id = cache_data.get("media_id")
    use_speaker_recognition = cache_data.get("use_speaker_recognition", False)
    video_title = cache_data.get("title", "")
    author = cache_data.get("author", "")
    description = cache_data.get("description", "")

    # resummarize 与 RecalibrateRequest 一样没有请求级 processing_options
    # 字段：管线语义固定为"只跑总结层"——校对层不动（calibrate=False，供
    # llm_ops._save_llm_results 的 suppress_calibration 保护已有校对产物）、
    # 章节不动（chapters=False，llm_status 合并语义保留旧值）、不做二次说话
    # 人姓名推断（infer_speaker_names=False）。INSERT 落库的值与下面交给
    # llm_ops 的 llm_task 里的值同源，保证创建行与终态快照语义一致。
    resummarize_processing_options = {
        "calibrate": False,
        "summarize": True,
        "infer_speaker_names": False,
        "chapters": False,
    }

    # 容量只在事务确认既无在途任务、产物也未就绪之后占用。收敛返回不占槽；
    # 槽位从真正 INSERT 成功起归属本次请求，直到 llm_queue.put_nowait 交接。
    from ..context import get_inflight_registry, get_llm_queue

    task_id = cache_manager.generate_task_id()
    inflight_registry = get_inflight_registry()
    registration_owned = False
    try:
        resum_webhooks = resolve_notify_targets(user_info, request_body)
        converged_response, registration_owned = task_convergence.admit_or_converge_task(
            layer="summary",
            cache_manager=cache_manager,
            admit_upload=_admit_upload_reprocess,
            view_token=view_token,
            user_id=user_id,
            api_key=api_key,
            cache_data=cache_data,
            task_id=task_id,
            task_info=task_info,
            processing_options=resummarize_processing_options,
            webhooks=resum_webhooks,
            audit_logger=audit_logger,
            endpoint="/api/resummarize",
            request=request,
            start_time=start_time,
            logger=logger,
            admit=lambda: admit_new_task(inflight_registry, "llm", task_id),
            release_registration=lambda: release_task_admission(
                inflight_registry, "llm", task_id
            ),
        )
        if converged_response is not None:
            return converged_response
        logger.info(f"重新生成总结任务创建成功: {task_id}, view_token: {view_token}")

        # 状态以 DB 为唯一真相源；上方 INSERT 已写入 status='processing'

        # 说话人识别任务：读缓存里已落盘的结构化产物（llm_processed.json）
        # 把真实说话人数回传给协调器，供总结环节选择正确的多/单说话人
        # Prompt——下面强制走纯文本路径（transcription_data=None），协调器
        # 的自动推断必然判成单说话人，必须用这个缓存值覆盖（与
        # transcription.py 分层缓存 else 分支同款逻辑）。
        cached_speaker_count = None
        if use_speaker_recognition:
            cached_structured = cache_data.get("llm_processed") or {}
            cached_speaker_mapping = cached_structured.get("speaker_mapping")
            if cached_speaker_mapping:
                cached_speaker_count = len(cached_speaker_mapping)

        # 总结输入优先取已有校对文本（质量更高）；取不到时回退原始转录
        # （覆盖"原任务未启用校对"的场景），funasr 格式化处理与 recalibrate
        # 同款，且同样必须在"落库成功、交接成功前"的窗口内 try/except 收口
        # 成 failed 终态，否则客户端会永久轮询一个不会被消费的任务。
        try:
            transcript_text = cache_data.get("llm_calibrated")
            if not transcript_text:
                if cache_data.get("transcript_type") == "funasr":
                    from ...transcriber import FunASRSpeakerClient
                    funasr_client = FunASRSpeakerClient()
                    transcript_text = funasr_client.format_transcript_with_speakers(
                        transcript_data
                    )
                else:
                    transcript_text = transcript_data
        except Exception as format_exc:
            logger.exception(
                f"重新生成总结任务转录数据格式化失败: {task_id}, 错误: {format_exc}"
            )
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.resummary_input_formatting_failed", error=str(format_exc)),
                log_context="转录数据格式化失败后写入 failed 终态失败",
            )
            raise ApiError(
                500,
                "resummary_formatting_failed",
                error=str(format_exc),
                note=_terminal_write_note(terminal_write_ok),
            )

        # 放入 LLM 队列
        llm_queue = get_llm_queue()

        llm_task = {
            "task_id": task_id,
            "url": task_info.get("url", ""),
            "display_url": task_info.get("url", ""),
            "platform": platform,
            "media_id": media_id,
            "video_title": video_title,
            "author": author,
            "description": description,
            "transcript": transcript_text,
            "use_speaker_recognition": use_speaker_recognition,
            # 强制纯文本路由（transcription_data=None），避免二次说话人推断
            # 浪费 LLM 调用；真实说话人数由上面的 cached_speaker_count 回传。
            "transcription_data": None,
            "expected_files_loc": expected_files_loc,
            "cached_speaker_count": cached_speaker_count,
            "is_generic": False,
            "wechat_webhook": resum_webhooks.get("wechat"),
            "notification_webhooks": resum_webhooks,
            # 不传 calibrate_only：它不是"重新校对"语义，避免走 llm_ops 的
            # "保留总结"分支；层选择完全由 processing_options 表达。
            "processing_options": resummarize_processing_options,
        }

        try:
            # put_nowait 而非阻塞 put：与 recalibrate 同款收口——同步
            # queue.Queue 在 async 路由里裸 put 会阻塞整个事件循环；满了
            # 抛 queue.Full 转成下面的 503，同时把已落库为 processing 的
            # 任务行 CAS 成 failed。
            llm_queue.put_nowait(llm_task)
            registration_owned = False
            logger.info(f"重新生成总结任务已加入 LLM 队列: {task_id}")
        except queue.Full:
            logger.warning("LLM 队列已满，拒绝重新生成总结任务: {}", task_id)
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.resummary_queue_rejected"),
                log_context="LLM 队列已满后写入 failed 终态失败",
            )
            raise ApiError(
                503,
                "llm_queue_full",
                note=_terminal_write_note(terminal_write_ok),
            )
        except Exception as e:
            logger.error(f"重新生成总结任务加入队列失败: {e}")
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.resummary_queue_failed", error=str(e)),
                log_context="任务加入队列失败后写入 failed 终态失败",
            )
            raise ApiError(
                500,
                "task_queue_failed",
                error=str(e),
                note=_terminal_write_note(terminal_write_ok),
            )

        processing_time_ms = int(
            (datetime.datetime.now() - start_time).total_seconds() * 1000
        )
        audit_logger.log_api_call(
            api_key=api_key,
            user_id=user_id,
            endpoint="/api/resummarize",
            processing_time_ms=processing_time_ms,
            status_code=202,
            task_id=task_id,
            user_agent=request.headers.get("User-Agent"),
            remote_ip=request.client.host if request.client else None,
            wechat_webhook=resum_webhooks.get("wechat"),
        )

        return TranscribeResponse(
            code=202,
            message="重新生成总结任务已提交",
            data={"task_id": task_id, "view_token": view_token},
        )
    finally:
        if registration_owned:
            release_task_admission(inflight_registry, "llm", task_id)


@router.post("/generate_notes", response_model=TranscribeResponse)
async def generate_notes(
    request_body: GenerateNotesRequest,
    request: Request,
    user_info: dict = Depends(verify_token),
):
    """按已有章节异步生成详细笔记，不触碰其它 LLM 缓存层。"""
    view_token = request_body.view_token
    user_id = user_info.get("user_id")
    api_key = user_info.get("api_key")
    start_time = datetime.datetime.now()

    audit_logger.log_api_call(
        api_key=api_key,
        user_id=user_id,
        endpoint="/api/generate_notes",
        user_agent=request.headers.get("User-Agent"),
        remote_ip=request.client.host if request.client else None,
    )

    if not user_manager.check_permission(user_info, "recalibrate"):
        logger.warning(f"用户 {user_id} 无 recalibrate 权限，拒绝生成详细笔记")
        raise ApiError(403, "notes_permission_denied")

    cache_data = _read_reprocess_cache(view_token, _GENERATE_NOTES_OPTIONAL_FIELDS)
    if not (expected_files_loc := generation_from_exact_snapshot(cache_data)):
        logger.warning(f"view_token 对应的缓存不存在，无法生成详细笔记: {view_token}")
        raise ApiError(404, "transcript_not_found")

    transcript_data = cache_data.get("transcript_data")
    if not transcript_data:
        logger.warning(f"缓存中无转录数据，无法生成详细笔记: {view_token}")
        raise ApiError(400, "notes_transcript_missing")

    task_info = cache_data.get("task_info", {})
    is_local_upload = cache_data.get("platform") == "local_upload"
    if is_local_upload:
        with cache_manager._get_cursor() as cursor:
            _admit_upload_reprocess(cursor, view_token, user_id, cache_data)
    original_task_id = task_info.get("task_id")
    if original_task_id and not is_local_upload:
        try:
            owned = await asyncio.to_thread(
                check_view_token_ownership,
                view_token,
                original_task_id,
                user_id,
                cache_manager,
                audit_logger,
            )
        except Exception as exc:
            logger.error(f"generate_notes 归属校验暂时不可用(fail-closed 拒绝): {exc}")
            raise ApiError(503, "ownership_check_unavailable")
        if not owned:
            logger.warning(
                f"用户 {user_id} 无权对 view_token={view_token} 发起 generate_notes"
                "（非该任务的权威提交者）"
            )
            raise ApiError(403, "notes_ownership_denied")

    llm_status = cache_data.get("llm_status") or {}
    if llm_status.get("chapters_status") != ChaptersStatus.GENERATED:
        logger.warning(f"详细笔记依赖的章节层尚未生成: {view_token}")
        raise ApiError(409, "notes_chapters_required")

    from ..context import get_inflight_registry, get_llm_queue

    inflight_registry = get_inflight_registry()
    if llm_status.get("calibration_status") == CalibrationStatus.PENDING:
        all_task_ids_fn = getattr(inflight_registry, "all_task_ids", None)
        inflight_task_ids = all_task_ids_fn() if callable(all_task_ids_fn) else ()
        if (
            artifact_layer_validity(
                cache_data,
                layer="calibration",
                inflight_task_ids=inflight_task_ids,
            )
            is LayerValidity.INFLIGHT
        ):
            logger.warning(
                f"notes-blocked-by-pending-backfill view_token={view_token} "
                f"pending_task_id={llm_status.get(CALIBRATION_PENDING_TASK_ID_KEY)}"
            )
            raise ApiError(409, "notes_pending_backfill")

    platform = cache_data.get("platform")
    media_id = cache_data.get("media_id")
    use_speaker_recognition = cache_data.get("use_speaker_recognition", False)
    video_title = cache_data.get("title", "")
    author = cache_data.get("author", "")
    description = cache_data.get("description", "")
    cache_file_path = cache_data.get("file_path")
    transcript_text = cache_data.get("llm_calibrated") or transcript_data

    notes_processing_options = {
        "calibrate": False,
        "summarize": False,
        "infer_speaker_names": False,
        "chapters": False,
        "notes": True,
    }

    task_id = cache_manager.generate_task_id()
    registration_owned = False
    try:
        notes_webhooks = resolve_notify_targets(user_info, request_body)
        converged_response, registration_owned = task_convergence.admit_or_converge_task(
            layer="notes",
            cache_manager=cache_manager,
            admit_upload=_admit_upload_reprocess,
            view_token=view_token,
            user_id=user_id,
            api_key=api_key,
            cache_data=cache_data,
            task_id=task_id,
            task_info=task_info,
            processing_options=notes_processing_options,
            webhooks=notes_webhooks,
            audit_logger=audit_logger,
            endpoint="/api/generate_notes",
            request=request,
            start_time=start_time,
            logger=logger,
            admit=lambda: admit_new_task(inflight_registry, "llm", task_id),
            release_registration=lambda: release_task_admission(
                inflight_registry, "llm", task_id
            ),
        )
        if converged_response is not None:
            return converged_response
        logger.info(f"详细笔记任务创建成功: {task_id}, view_token: {view_token}")

        llm_task = {
            "task_id": task_id,
            "url": task_info.get("url", ""),
            "display_url": task_info.get("url", ""),
            "platform": platform,
            "media_id": media_id,
            "video_title": video_title,
            "author": author,
            "description": description,
            "transcript": transcript_text,
            "use_speaker_recognition": use_speaker_recognition,
            "transcription_data": None,
            "is_generic": False,
            "cache_dir": cache_file_path,
            "expected_files_loc": expected_files_loc,
            "wechat_webhook": notes_webhooks.get("wechat"),
            "notification_webhooks": notes_webhooks,
            "processing_options": notes_processing_options,
        }

        llm_queue = get_llm_queue()
        try:
            llm_queue.put_nowait(llm_task)
            registration_owned = False
            logger.info(f"详细笔记任务已加入 LLM 队列: {task_id}")
        except queue.Full:
            logger.warning("LLM 队列已满，拒绝详细笔记任务: {}", task_id)
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.notes_queue_rejected"),
                log_context="LLM 队列已满后写入详细笔记 failed 终态失败",
            )
            raise ApiError(
                503,
                "llm_queue_full",
                note=_terminal_write_note(terminal_write_ok),
            )
        except Exception as exc:
            logger.error(f"详细笔记任务加入队列失败: {exc}")
            terminal_write_ok = _fail_task_after_creation(
                task_id,
                t("error.task_failure.notes_queue_failed", error=str(exc)),
                log_context="详细笔记任务加入队列失败后写入 failed 终态失败",
            )
            raise ApiError(
                500,
                "notes_queue_failed",
                error=str(exc),
                note=_terminal_write_note(terminal_write_ok),
            )

        processing_time_ms = int(
            (datetime.datetime.now() - start_time).total_seconds() * 1000
        )
        audit_logger.log_api_call(
            api_key=api_key,
            user_id=user_id,
            endpoint="/api/generate_notes",
            processing_time_ms=processing_time_ms,
            status_code=202,
            task_id=task_id,
            user_agent=request.headers.get("User-Agent"),
            remote_ip=request.client.host if request.client else None,
            wechat_webhook=notes_webhooks.get("wechat"),
        )
        return TranscribeResponse(
            code=202,
            message="详细笔记任务已提交",
            data={"task_id": task_id, "view_token": view_token},
        )
    finally:
        if registration_owned:
            release_task_admission(inflight_registry, "llm", task_id)
