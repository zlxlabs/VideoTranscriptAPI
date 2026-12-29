"""Task state and query persistence for :class:`CacheManager`."""

import datetime
import json
import secrets
import uuid
from typing import Any, Callable, Dict, List, Optional

from ..errors import StorageReadError
from ..utils.logging import AuditLogger, setup_logger
from ..utils.url_parser import normalize_share_url
from ..utils.task_status import TaskStatus
from .variant_isolation import resolve_media_storage_identity

logger = setup_logger("cache_manager")


class _TaskStoreMixin:

    def generate_task_id(self) -> str:
        """生成全局唯一任务ID"""
        return f"task_{uuid.uuid4().hex}"

    def generate_view_token(self) -> str:
        """生成查看token"""
        return f"view_{secrets.token_urlsafe(32)}"

    def create_task(self, url: str, use_speaker_recognition: bool = False,
                    download_url: str = None, platform: str = None,
                    media_id: str = None, processing_options: Optional[dict] = None,
                    submitted_by: Optional[str] = None,
                    task_id: Optional[str] = None,
                    notify_targets: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """
        创建新任务，相同URL或相同(platform, media_id)会复用view_token

        查重策略（按优先级）：
        1. 精确 URL 匹配（现有行为）
        2. (platform, media_id) 语义匹配（新增，解决同一视频不同 URL 格式的问题）

        Args:
            url: 视频URL（平台链接，用于 view_token 和缓存）
            use_speaker_recognition: 是否使用说话人识别
            download_url: 实际下载地址（可选，如果提供则优先使用）
            platform: 平台名称（可选，由 URLParser 提取）
            media_id: 媒体ID（可选，由 URLParser 提取）

        Returns:
            Dict: 包含task_id和view_token的字典
        """
        # task_id 可由调用方预先生成传入（本地 codex review 第 12 轮 P1）：
        # HTTP 路由需要在真正落库之前先拿到 task_id 去注册在进程内在途任务登记表
        # 里（证实有容量才落库、满载拒绝时根本不落库），详见
        # api/routes/tasks.py 的 /api/transcribe 路由。未提供（None，旧调用方的既有行为）时
        # 仍由本方法内部生成。
        task_id = task_id if task_id is not None else self.generate_task_id()
        # chapters defaults follow summarize when omitted (same contract as
        # api.processing_options.normalize_processing_options / R2). Do not
        # seed chapters=True before merge — that would ignore summarize=false.
        normalized_options = {
            "calibrate": True,
            "summarize": True,
            "infer_speaker_names": True,
        }
        allowed_option_keys = set(normalized_options) | {
            "chapters",
            "contradiction_scan",
        }
        if processing_options:
            unexpected = set(processing_options) - allowed_option_keys
            if unexpected:
                raise ValueError(f"unknown processing option: {sorted(unexpected)[0]}")
            for key, value in processing_options.items():
                if key == "chapters":
                    continue
                normalized_options[key] = value
            if "chapters" in processing_options and processing_options["chapters"] is not None:
                normalized_options["chapters"] = processing_options["chapters"]
            else:
                normalized_options["chapters"] = bool(
                    normalized_options.get("summarize", True)
                )
        else:
            normalized_options["chapters"] = True
        if any(not isinstance(value, bool) for value in normalized_options.values()):
            raise ValueError("processing_options values must be booleans")

        # 将空字符串转换为 None，避免存储无意义的空字符串
        if download_url is not None:
            stripped_download_url = download_url.strip()
            download_url = stripped_download_url or None

        storage_platform, storage_media_id = resolve_media_storage_identity(
            platform, media_id, download_url=download_url
        )

        from .task_dedup import TaskDedup

        task_dedup = TaskDedup(self)
        # None 表示这次提交复用了已有令牌，没有发生签发；非 None 就是本次
        # 签发的请求地址（可能为空字符串：签发时确实没有来源）。
        issued_url: Optional[str] = None
        # 策略1: 精确 URL 匹配（现有行为，限定在同命名空间内）
        existing_task = task_dedup.get_existing_task_by_url(
            url, use_speaker_recognition, download_url=download_url
        )
        if existing_task:
            view_token = existing_task['view_token']
            logger.debug(f"通过URL精确匹配复用view_token: {view_token} (状态: {existing_task['status']}) for URL: {url}")
        else:
            # 策略2: (platform, media_id) 语义匹配（限定在同命名空间内）
            media_task = task_dedup.get_existing_task_by_media(
                storage_platform,
                storage_media_id,
                use_speaker_recognition,
                download_url=download_url,
            )
            if media_task:
                view_token = media_task['view_token']
                logger.info(
                    f"通过平台+媒体ID语义匹配复用view_token: {view_token} "
                    f"(platform={storage_platform}, media_id={storage_media_id})"
                )
            else:
                view_token = self.generate_view_token()
                issued_url = url
                logger.info(f"生成新view_token: {view_token} for URL: {url}")

        try:
            with self._get_cursor() as cursor:
                cursor.execute('''
                    INSERT INTO task_status
                    (task_id, view_token, url, download_url, use_speaker_recognition,
                     status, platform, media_id, processing_options, submitted_by, notify_targets)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                ''', (
                    task_id, view_token, url, download_url, use_speaker_recognition,
                    storage_platform, storage_media_id, json.dumps(normalized_options, sort_keys=True),
                    submitted_by,
                    json.dumps(
                        notify_targets if notify_targets is not None else {},
                        sort_keys=True,
                    ),
                ))
                if issued_url is not None:
                    # 签发与任务行同一个事务：来源记录与令牌同生同灭，不存在
                    # “令牌已发出但没有来源”的中间状态。复用令牌的提交走不到
                    # 这里，所以后来者永远覆盖不了首次签发的地址。
                    cursor.execute(
                        "INSERT INTO view_token_issued_source "
                        "(view_token, issued_url) VALUES (?, ?)",
                        (view_token, normalize_share_url(issued_url, storage_platform)),
                    )

            logger.info(
                f"任务创建成功: {task_id}, view_token: {view_token}, "
                f"platform: {storage_platform}, media_id: {storage_media_id}, "
                f"has_download_url: {download_url is not None}"
            )
            return {
                "task_id": task_id,
                "view_token": view_token
            }
        except Exception as e:
            logger.error(f"创建任务失败: {e}")
            raise

    def update_task_status(self, task_id: str, status: str, platform: str = None,
                          media_id: str = None, title: str = None, author: str = None,
                          cache_id: int = None, download_url: str = None,
                          force: bool = False, error_message: str = None,
                          calibration_status: str = None, summary_status: str = None,
                          chapters_status: str = None,
                          terminal_snapshot: Optional[dict] = None,
                          suppress_terminal_notification: bool = False,
                          progress: Optional[dict] = None) -> bool:
        """
        更新任务状态

        终态黏性:一旦任务写入终态(success/failed),该行永远不会被后续调用覆写——
        下方 WHERE 子句无条件为 status NOT IN ('success','failed')，不读取
        force 的值，防止慢半拍的旧 worker、重复任务或异常重试把已完成的任务
        覆回处理中。force 无法绕过这层保护，见
        test_terminal_snapshot_is_write_once_even_with_force 锁死此行为。

        Args:
            task_id: 任务ID
            status: 状态 (queued/processing/calibrating/success/failed)
            platform: 平台名称
            media_id: 媒体ID
            title: 视频标题
            author: 作者
            cache_id: 关联的缓存ID
            download_url: 实际下载地址
            force: [deprecated，无调用方实际传 True] 当前实现中完全不生效——
                无论传 True 还是 False，终态(success/failed)永远不可覆写，
                非终态之间的转换走的也是同一句无条件 compare-and-set，行为
                完全相同。保留该参数仅为不破坏现有调用签名，不建议新代码
                依赖它；本次仅修正文档，未改动签名/删除参数。
            calibration_status: CalibrationStatus 取值(full/partial/none)，
                "诚实状态模型"落盘到 task_status 表，供 /api/audit/history 等查询消费。
                None 表示不更新该列。
            summary_status: SummaryStatus 取值(generated/skipped_short/failed/pending)，
                None 表示不更新该列。
            chapters_status: ChaptersStatus 取值，None 表示不更新该列。
            progress: 详细笔记生成进度对象，按 JSON 文本写入；None 表示不更新该列。
            suppress_terminal_notification: 为 True 时，本次终态写入**不产生**
                task_terminal_notifications 行（I6：抑制在写入期决定）。调用方
                （HTTP 建行后清理路径）据此表达「这个终态不该通知用户」；
                写完之后 DB 里没有任何可投递的行，不存在「先插 pending 再标
                sent」那个自找的崩溃窗口。
        """
        try:
            # 将空字符串转换为 None，避免存储无意义的空字符串
            if download_url is not None and isinstance(download_url, str):
                download_url = download_url.strip() or None
            platform, media_id = resolve_media_storage_identity(
                platform, media_id, download_url=download_url
            )

            with self._get_cursor() as cursor:
                if status in (TaskStatus.SUCCESS, TaskStatus.FAILED):
                    cursor.execute("BEGIN IMMEDIATE")
                # 构建更新语句
                update_fields = ["status = ?"]
                params = [status]

                if platform:
                    update_fields.append("platform = ?")
                    params.append(platform)
                if media_id:
                    update_fields.append("media_id = ?")
                    params.append(media_id)
                if title:
                    update_fields.append("title = ?")
                    params.append(title)
                if author:
                    update_fields.append("author = ?")
                    params.append(author)
                if cache_id:
                    update_fields.append("cache_id = ?")
                    params.append(cache_id)
                if download_url is not None:  # 只有非空的 download_url 才更新
                    update_fields.append("download_url = ?")
                    params.append(download_url)
                if error_message is not None:
                    update_fields.append("error_message = ?")
                    params.append(error_message)
                if calibration_status is not None:
                    update_fields.append("calibration_status = ?")
                    params.append(calibration_status)
                if summary_status is not None:
                    update_fields.append("summary_status = ?")
                    params.append(summary_status)
                if chapters_status is not None:
                    update_fields.append("chapters_status = ?")
                    params.append(chapters_status)
                if progress is not None:
                    update_fields.append("progress = ?")
                    params.append(
                        json.dumps(progress, ensure_ascii=False, sort_keys=True)
                    )

                if status in ['success', 'failed']:
                    update_fields.append("completed_at = CURRENT_TIMESTAMP")
                    snapshot = dict(terminal_snapshot or {})
                    snapshot["status"] = status
                    if platform is not None:
                        snapshot["platform"] = platform
                    if media_id is not None:
                        snapshot["media_id"] = media_id
                    if title is not None:
                        snapshot["title"] = title
                    if author is not None:
                        snapshot["author"] = author
                    if calibration_status is not None:
                        snapshot["calibration_status"] = calibration_status
                    if summary_status is not None:
                        snapshot["summary_status"] = summary_status
                    if chapters_status is not None:
                        snapshot["chapters_status"] = chapters_status
                    if error_message is not None:
                        snapshot["error_message"] = error_message
                    update_fields.append("terminal_snapshot = ?")
                    params.append(
                        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
                    )

                params.append(task_id)

                # 所有转换都使用 compare-and-set。force 只保留为兼容参数，
                # 可用于非终态恢复，但永远不能覆盖已写入的终态快照。
                where = "task_id = ? AND status NOT IN (?, ?)"
                params.extend([TaskStatus.SUCCESS, TaskStatus.FAILED])

                query = f"UPDATE task_status SET {', '.join(update_fields)} WHERE {where}"
                cursor.execute(query, params)

                updated = cursor.rowcount == 1
                if updated and status in ['success', 'failed']:
                    cursor.execute(
                        """UPDATE local_uploads
                           SET terminal_at = (
                                   SELECT completed_at FROM task_status WHERE task_id = ?
                               ),
                               expires_at = CASE WHEN retention = '30d' THEN (
                                   SELECT datetime(completed_at, '+30 days')
                                   FROM task_status WHERE task_id = ?
                               ) ELSE NULL END
                           WHERE root_task_id = ? AND terminal_at IS NULL""",
                        (task_id, task_id, task_id),
                    )
                    cursor.execute("SELECT * FROM task_status WHERE task_id = ?", (task_id,))
                    AuditLogger.write_task_snapshot(cursor, dict(cursor.fetchone()))
                if not updated:
                    logger.info(
                        f"任务状态更新被终态黏性拦截(已是终态,跳过): {task_id} -> {status}"
                    )
                else:
                    logger.info(f"任务状态更新: {task_id} -> {status}")
                    if status in (TaskStatus.SUCCESS, TaskStatus.FAILED) and not suppress_terminal_notification:
                        cursor.execute(
                            '''INSERT INTO task_terminal_notifications
                               (task_id, status, error_message, completed_at)
                               SELECT task_id, status, error_message, completed_at
                               FROM task_status WHERE task_id = ?''',
                            (task_id,),
                        )

            return updated

        except Exception as e:
            logger.error(f"更新任务状态失败: {e}")
            raise

    def update_task_progress(self, task_id: str, progress: dict) -> bool:
        """仅更新非终态任务的 progress 元数据，不改变生命周期字段。"""
        try:
            progress_json = json.dumps(progress, ensure_ascii=False, sort_keys=True)
            with self._get_cursor() as cursor:
                cursor.execute(
                    "UPDATE task_status SET progress = ? WHERE task_id = ? "
                    "AND status NOT IN ('success', 'failed')",
                    (progress_json, task_id),
                )
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(f"更新任务进度失败: {e}")
            raise

    def stage_progress_sink(self, task_id: str) -> Callable[[dict], bool]:
        return lambda progress: self.update_task_progress(task_id, progress)

    def get_task_by_id(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        根据任务ID获取任务信息
        
        Args:
            task_id: 任务ID
            
        Returns:
            Dict: 任务信息；仅查无此行时返回 None，读取异常原样上抛。
        """
        with self._get_cursor(task_id=task_id) as cursor:
            cursor.execute("SELECT * FROM task_status WHERE task_id = ?", (task_id,))
            row = cursor.fetchone()

        if row is None:
            return None
        task = dict(row)
        for field in ("processing_options", "terminal_snapshot"):
            if task.get(field):
                try:
                    task[field] = json.loads(task[field])
                except (TypeError, json.JSONDecodeError):
                    logger.warning("Invalid {} JSON for task {}", field, task_id)
                    task[field] = None
        if task.get("notify_targets") is not None:
            task["notify_targets"] = json.loads(task["notify_targets"])
            if not isinstance(task["notify_targets"], dict):
                raise ValueError(
                    f"notify_targets must be a JSON object for task {task_id}"
                )
        if task.get("progress") is not None:
            try:
                progress = json.loads(task["progress"])
            except (TypeError, json.JSONDecodeError):
                logger.warning("Invalid progress JSON for task {}", task_id)
                progress = None
            if not isinstance(progress, dict):
                logger.warning(
                    "Progress JSON is not an object for task {}", task_id
                )
                progress = None
            task["progress"] = progress
        return task

    def get_task_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        """Resolve the highest-priority live task for a shared view token."""
        if not view_token or view_token.startswith("upload_"):
            return None
        try:
            with self._get_cursor() as cursor:
                cursor.execute(f"""
                    SELECT * FROM task_status
                    WHERE view_token = ? AND {self._LIVE_TASK_PREDICATE}
                    ORDER BY {self._TASK_STATUS_PRIORITY_ORDER_BY}
                    LIMIT 1
                """, (view_token,))
                row = cursor.fetchone()
                return dict(row) if row is not None else None

        except Exception as e:
            logger.error("STORAGE_READ_FAILED lookup task by view token: {}", e)
            raise StorageReadError(retryable=True) from e

    # Legacy cleanup could leave a live task row beside a revoked snapshot.
    _LIVE_TASK_PREDICATE = """NOT EXISTS (
        SELECT 1 FROM task_audit_snapshots s
        WHERE s.task_id = task_status.task_id AND s.content_expired = 1
    )"""

    def list_tasks_by_view_token(self, view_token: str) -> List[Dict[str, Any]]:
        """Return live ownership evidence, including tasks not yet terminal."""
        try:
            with self._get_cursor() as cursor:
                cursor.execute(
                    "SELECT task_id, submitted_by FROM task_status "
                    f"WHERE view_token = ? AND {self._LIVE_TASK_PREDICATE}",
                    (view_token,),
                )
                return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error("STORAGE_READ_FAILED list tasks by view token: {}", e)
            raise StorageReadError(retryable=True) from e

    def update_task_llm_config(self, task_id: str, llm_config: Dict[str, Any]) -> bool:
        """
        更新任务的 LLM 模型配置信息

        Args:
            task_id: 任务ID
            llm_config: LLM 模型配置字典，包含:
                - calibrate_model: 校对模型
                - calibrate_reasoning_effort: 校对模型推理强度
                - summary_model: 总结模型
                - summary_reasoning_effort: 总结模型推理强度
                - validator_model: 校验模型
                - validator_reasoning_effort: 校验模型推理强度
                - risk_detected: 是否检测到风险内容
                - recorded_at: 记录时间

        Returns:
            bool: 是否更新成功
        """
        try:
            # 添加记录时间
            if 'recorded_at' not in llm_config:
                llm_config['recorded_at'] = datetime.datetime.now().isoformat()

            llm_config_json = json.dumps(llm_config, ensure_ascii=False)

            with self._get_cursor() as cursor:
                cursor.execute(
                    "UPDATE task_status SET llm_config = ? WHERE task_id = ?",
                    (llm_config_json, task_id)
                )

                if cursor.rowcount > 0:
                    logger.info(f"LLM配置已保存: task_id={task_id}, risk_detected={llm_config.get('risk_detected', False)}")
                    return True
                else:
                    logger.warning(f"未找到任务: {task_id}")
                    return False

        except Exception as e:
            logger.error(f"更新LLM配置失败: {e}")
            return False

    def get_task_llm_config(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取任务的 LLM 模型配置信息

        Args:
            task_id: 任务ID

        Returns:
            Dict: LLM 模型配置字典，如果不存在则返回 None
        """
        try:
            with self._get_cursor() as cursor:
                cursor.execute(
                    "SELECT llm_config FROM task_status WHERE task_id = ?",
                    (task_id,)
                )
                row = cursor.fetchone()

                if row and row['llm_config']:
                    return json.loads(row['llm_config'])
                return None

        except Exception as e:
            logger.error(f"获取LLM配置失败: {e}")
            return None
