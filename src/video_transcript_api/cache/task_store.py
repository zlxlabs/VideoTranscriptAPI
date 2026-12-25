"""Task state and query persistence for :class:`CacheManager`."""

import datetime
import json
import secrets
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..errors import StorageReadError
from ..utils.logging import setup_logger
from ..utils.url_parser import normalize_share_url
from ..utils.task_status import TaskStatus
from .variant_isolation import resolve_media_storage_identity

logger = setup_logger("cache_manager")


class _TaskStoreMixin:

    def list_terminal_tasks(
        self,
        *,
        limit: int = 500,
        after: Optional[Tuple[Optional[str], str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return at most 500 terminal tasks for audit repair/archive.

        Keyset（seek）分页，取代此前的持久 OFFSET（codex review 第 4 轮 T3，
        见 AuditLogger.repair_task_snapshots 调用侧的详细动机说明）。

        根治动机：OFFSET 是"数第几行"，其含义依赖于查询时集合的当前顺序；
        `cleanup_task_status` 会按 `COALESCE(completed_at, created_at)` 从旧
        到新删除终态任务——与本方法的排序完全同向。若 repair 上一轮停在
        OFFSET=500，下一轮维护周期开始前 cleanup 恰好删掉了最旧的一批行，
        剩余集合会整体左移：原本排在第 500~999 位的任务现在变成排在第
        300~799 位（差值等于被删的行数），resume 时用的还是旧 OFFSET=500，
        实际会从"新顺序下的第 500 位"续扫——把第 300~499 位这一整段任务
        （在被删除之前，它们原本排在第 500~699 位，此前从未被扫到过）
        永久跳过，直到游标绕回 0 重新整轮扫描（若真的会绕回的话）。

        Keyset 分页把"续扫位置"表达成一个具体的值（上一页最后一条记录的
        排序键、task_id），而不是行号：`WHERE (排序键, task_id) > (?, ?)`
        天然只依赖"排在这个值之后"这一关系，与集合中排在这个值*之前*的行
        是否被删除完全无关——cleanup 删掉的行永远只会让"已经在游标之前"
        的这一段变短，绝不会导致游标之后的行被跳过。

        SQLite 行值（row value）比较自 3.15.0（2016）起支持；本项目部署
        目标 `python:3.11-slim`（Debian bookworm）自带 SQLite 3.40+，本地
        开发环境验证为 3.50.4（`sqlite3.sqlite_version_info`），均远高于
        该门槛，故直接使用行值比较写法，不需要展开成
        `排序键 > ? OR (排序键 = ? AND task_id > ?)` 的等价形式。

        排序键为什么是 COALESCE(completed_at, created_at, '') 而不是原始
        completed_at（本地 codex review 第 5 轮 F1 修复）：completed_at
        列本身允许 NULL（历史遗留行/迁移边缘场景），而 SQLite 行值比较
        一旦遇到 NULL 就恒为 unknown（WHERE 中视为 false）。若排序键仍是
        原始 completed_at：(a) 某一页最后一行恰好 completed_at IS NULL
        时，调用方按约定取该行的排序键作为下一页游标，得到 (NULL,
        task_id)——下一页 `(completed_at, task_id) > (NULL, ?)` 对任何行
        都不成立，返回空集，被误判为"整轮扫描完成"；(b) 即便游标本身非
        NULL，只要集合中还有别的 completed_at IS NULL 的行，它们与非
        NULL 游标比较同样恒为 unknown，会被永久排除在所有后续页面之外。
        与 `cleanup_task_status` 同口径改用 COALESCE 后，NULL 行会有一个
        确定、可比较的排序键（回退到 created_at，理论上不应为空的
        NOT-NULL-by-convention 列；用 '' 再兜底一层防御性极端情形），彻底
        消除这两类"NULL 打断 keyset 游标"的场景。

        Args:
            limit: 期望返回的最大行数，仍钳制到 [1, 500]（与此前的 500 上限
                语义保持一致）。
            after: 上一页最后一条记录的 (排序键, task_id)；排序键即
                COALESCE(completed_at, created_at, '') 的值，不是原始
                completed_at。为 None 时从头开始扫描（游标归零后的首轮）。

        Returns:
            按 COALESCE(completed_at, created_at, ''), task_id 升序排列的
            任务字典列表。
        """
        # 排序键/比较键统一用 COALESCE(completed_at, created_at, '') ——
        # 与 cleanup_task_status 同口径（见其 SQL），既处理历史遗留的
        # completed_at IS NULL 终态行，也兜底 created_at 本身异常为空的
        # 极端情形。SQLite 行值比较遇 NULL 时结果恒为 unknown（WHERE 中
        # 视为 false）：若仅在 ORDER BY 侧兜底、WHERE 侧仍用原始
        # completed_at 比较，NULL 行依然会在游标非 NULL 后被永久排除；
        # 若仅在 WHERE 侧兜底、ORDER BY 侧不兜底，则返回顺序与比较基准
        # 不一致，keyset 语义整体失效。两处必须同一个表达式（本地 codex
        # review 第 5 轮 F1）。
        sort_key = "COALESCE(completed_at, created_at, '')"
        bounded = min(max(int(limit), 1), 500)
        with self._get_cursor() as cursor:
            if after is not None:
                after_completed_at, after_task_id = after
                cursor.execute(
                    "SELECT task_id FROM task_status WHERE status IN (?, ?) "
                    f"AND ({sort_key}, task_id) > (?, ?) "
                    f"ORDER BY {sort_key}, task_id LIMIT ?",
                    (
                        TaskStatus.SUCCESS,
                        TaskStatus.FAILED,
                        after_completed_at,
                        after_task_id,
                        bounded,
                    ),
                )
            else:
                cursor.execute(
                    "SELECT task_id FROM task_status WHERE status IN (?, ?) "
                    f"ORDER BY {sort_key}, task_id LIMIT ?",
                    (TaskStatus.SUCCESS, TaskStatus.FAILED, bounded),
                )
            task_ids = [row[0] for row in cursor.fetchall()]
        return [task for task_id in task_ids if (task := self.get_task_by_id(task_id))]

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

        from ..api.services.task_dedup import TaskDedup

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
                          skip_archive: bool = False,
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
            skip_archive: 为 True 时跳过终态写入附带的同步审计快照归档
                （archive_task_snapshot）。默认 False 与原有行为一致：正常终态写入
                仍同步归档，保证 /api/audit/history 等查询可以立即看到
                新完成的任务。仅关闭清算（drain_non_terminal_tasks_on_
                shutdown）传 True：关闭路径与仍在跑的维护线程（如
                repair_task_snapshots）共享 _terminal_archive_lock，同步归档可能
                被它阻塞，从根上避开这个锁竞争窗口；跳过的
                归档由下次启动的 repair_task_snapshots 补录（它对已存在
                快照的任务直接跳过，天然幂等）。（本地 codex review
                第 7 轮 H3）
        """
        try:
            # 将空字符串转换为 None，避免存储无意义的空字符串
            if download_url is not None and isinstance(download_url, str):
                download_url = download_url.strip() or None
            platform, media_id = resolve_media_storage_identity(
                platform, media_id, download_url=download_url
            )

            with self._get_cursor() as cursor:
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

            # Cross-database writes cannot be atomic. Persist the task terminal
            # state first, then best-effort its audit-owned snapshot. A failed
            # snapshot never deletes the task row; startup/maintenance repair
            # can safely retry this idempotent upsert. skip_archive=True (shutdown
            # drain, see the Args docstring above) deliberately skips this
            # synchronous archive step to avoid contending on
            # _terminal_archive_lock with an in-flight maintenance call.
            if (
                updated
                and status in (TaskStatus.SUCCESS, TaskStatus.FAILED)
                and not skip_archive
            ):
                with self._terminal_archive_lock:
                    try:
                        task = self.get_task_by_id(task_id)
                        if task is not None and self.audit_logger is not None:
                            self.audit_logger.archive_task_snapshot(task)
                    except Exception:
                        logger.exception("终态任务审计快照归档失败，将由修复任务重试: {}", task_id)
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
        """
        根据view_token获取任务信息

        排序策略分三段，不穷举具体状态值，避免状态机演进（新增状态）时腐化：
        - success 永远最高优先级（优先返回成功状态的任务）
        - failed 永远垫底，避免旧的失败记录掩盖同一 view_token 下更新的、
          仍在处理中（queued/processing/calibrating 等）或已成功的任务
        - 其余任何状态（不管是当前已知的还是未来新增的）统一排在中间优先级，
          组内按 created_at DESC 排序，返回最新的一条
        （具体排序表达式见类级常量 _TASK_STATUS_PRIORITY_ORDER_BY）

        K4 修复（本地 codex review 第 8 轮）：此前只取排序后的第一条候选，
        若它的审计快照标记 content_expired 就直接整体返回 None——但同一个
        view_token 下可能存在排序更靠后、仍然有效（未过期）的兄弟任务
        （例如清理流程在"标记过期"与"物理删除"之间崩溃残留、或新任务复用了
        同一 view_token），这条过期候选会把它们一并遮蔽，本该可见的有效
        任务因此查不到。现在改为按排序依次遍历候选，过期的跳过继续看下一
        条，全部过期（或压根没有候选）才返回 None——既保持既有排序语义，
        又不再让单条过期兄弟行拖垮整个 view_token 的可见性。

        Args:
            view_token: 查看token

        Returns:
            Dict: 任务信息；没有有效候选时返回 None。

        Raises:
            StorageReadError: 任务或撤销快照查询失败。
        """
        if not view_token or view_token.startswith("upload_"):
            return None
        try:
            with self._get_cursor() as cursor:
                # success 最高优先级；failed 垫底；其余状态居中按最新排序。
                # 不加 LIMIT 1：需要在过期候选上跳过继续看下一条，见上方
                # K4 修复说明。
                cursor.execute(f"""
                    SELECT * FROM task_status
                    WHERE view_token = ?
                    ORDER BY
                        {self._TASK_STATUS_PRIORITY_ORDER_BY}
                """, (view_token,))
                for row in cursor.fetchall():
                    task = dict(row)
                    if self.audit_logger is not None:
                        snapshot = self.audit_logger.get_task_snapshot(task["task_id"])
                        if snapshot and snapshot.get("content_expired"):
                            logger.warning(
                                "跳过已撤销的候选任务，继续查找同 view_token 下的有效任务: "
                                "task_id={}", task["task_id"]
                            )
                            continue
                    return task
                return None

        except Exception as exc:
            logger.error("STORAGE_READ_FAILED: get_task_by_view_token: {}", exc)
            raise StorageReadError("get_task_by_view_token", exc) from exc

    def list_tasks_by_view_token(self, view_token: str) -> List[Dict[str, Any]]:
        """按 view_token 枚举 cache.db task_status 里的全部任务行（任意状态，
        含尚未终态的 queued/processing/calibrating 等），只投影归属判定需要
        的最小字段。

        用途：routes/audit.py::get_task_summary 的 view_token 归属校验
        （本地 codex review 第 5 轮 F2）。此前该校验只兜底
        `task_audit_snapshots` 里同一 view_token 下的其它任务——但那张表
        只有任务终态归档后才有对应行（见 AuditLogger.archive_task_snapshot
        的调用时机：任务完成时/repair_task_snapshots 补录）。同一
        view_token 下，若当前用户自己提交的任务尚未终态（还在排队/处理
        中），它在 task_audit_snapshots 里完全没有行，仅存在于这里
        （cache.db 的 task_status），旧的两级归属检查会漏掉它，导致合法
        提交者查询自己尚在处理中的任务摘要时被误判为 403。

        R1（PR3 review hardening）：跳过已撤销（content_expired）的候选行，
        与 get_task_by_view_token 对同一份 task_status 结果集的处理方式
        （上方方法的 K4 修复）保持同一语义——撤销时 AuditLogger.expire_
        task_snapshot 会把 task_audit_snapshots 里对应行的 view_token 置
        NULL、content_expired 置 1，但 cache.db 这张 task_status 表不受
        影响，撤销后残留的行仍然带着原 submitted_by。若不过滤，这行残留
        证据会被 routes/audit.py::check_view_token_ownership 当作"正面
        归属证据"采信，让已撤销任务的提交者继续凭共享 view_token 读取
        （甚至触发 recalibate）该 view_token 下其他人仍然有效的任务。

        轻量性：`view_token` 列已有索引 `idx_view_token`（见
        `_init_database`），且一个 view_token 下的任务行数通常是个位数
        （同 URL/同 platform+media_id 重复提交才会复用同一个 view_token，
        见 create_task 的查重策略），不会是全表扫描或大结果集；逐行查一次
        审计快照的开销可忽略。

        Args:
            view_token: 查看token

        Returns:
            List[Dict]: 每条为 {"task_id": str, "submitted_by": Optional[str]}，
            已跳过 content_expired 的行，按 task_status 表的自然顺序返回，
            不保证排序（调用方只需要做成员归属判定，不关心顺序）。

        Raises:
            StorageReadError: 任务或撤销快照查询失败；归属校验不得回退旧证据。
        """
        try:
            with self._get_cursor() as cursor:
                cursor.execute(
                    "SELECT task_id, submitted_by FROM task_status WHERE view_token = ?",
                    (view_token,),
                )
                rows = cursor.fetchall()

            results = []
            for row in rows:
                task_id, submitted_by = row[0], row[1]
                if self.audit_logger is not None:
                    snapshot = self.audit_logger.get_task_snapshot(task_id)
                    if snapshot and snapshot.get("content_expired"):
                        logger.warning(
                            "跳过已撤销的候选任务，不作为 view_token 归属证据: "
                            "task_id={}", task_id
                        )
                        continue
                results.append({"task_id": task_id, "submitted_by": submitted_by})
            return results
        except Exception as exc:
            logger.error("STORAGE_READ_FAILED: list_tasks_by_view_token: {}", exc)
            raise StorageReadError("list_tasks_by_view_token", exc) from exc

    def task_exists(self, task_id: str) -> bool:
        """Check task existence for cross-database cleanup; database errors propagate."""
        with self._get_cursor() as cursor:
            cursor.execute("SELECT 1 FROM task_status WHERE task_id=?", (task_id,))
            return cursor.fetchone() is not None

    def get_view_data_by_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self).get_view_data_by_token(view_token)

    def get_cache_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        # Deprecated: use ViewTokenResolver
        from ..api.services.view_token_resolver import ViewTokenResolver

        return ViewTokenResolver(self).get_cache_by_view_token(view_token)

    def get_existing_task_by_url(self, url: str, use_speaker_recognition: bool = False,
                                 download_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
        # Deprecated: use TaskDedup
        from ..api.services.task_dedup import TaskDedup

        return TaskDedup(self).get_existing_task_by_url(
            url, use_speaker_recognition, download_url=download_url
        )

    def get_existing_task_by_media(self, platform: str, media_id: str,
                                   use_speaker_recognition: bool = False,
                                   download_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
        # Deprecated: use TaskDedup
        from ..api.services.task_dedup import TaskDedup

        return TaskDedup(self).get_existing_task_by_media(
            platform, media_id, use_speaker_recognition, download_url=download_url
        )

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
