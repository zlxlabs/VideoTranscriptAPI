# 共享资源清单：进程内在途登记表与任务终态行

Mechanism-Id: inflight-task-wallclock
Issue: #350 / #337 CE-1

| 资源 | 写入方 | 读取方 | 守卫 | 文件:行 |
| --- | --- | --- | --- | --- |
| 进程内在途登记表 `_InflightTaskRegistry`（kind → task_id → `started_at`） | HTTP 准入 `try_register`；转录→LLM 交接 `register_internal` 继承起点；两个 executor 的线程入口 `run_inflight_with_runtime` → `mark_started`；future 完成回调 / 提交或入队失败 / 墙钟超时 `release` | `reconcile_runtime_orphaned_tasks` 取 `all_task_ids()` 作排除名单；`fail_inflight_wallclock_exceeded` 取 `overdue_entries()` | 进程内 `threading.Lock`（`_InflightTaskRegistry._guard`） | `src/video_transcript_api/api/context.py`；`src/video_transcript_api/api/app.py`；`src/video_transcript_api/api/services/{transcription,llm_ops}.py` |
| SQLite `task_status` 行（非终态 → 终态） | `CacheManager.update_task_status` 唯一写入口。调用方：worker 成功/失败（`transcription.py` / `llm_ops.py` / `finalize_terminal_status_and_notify`）；运行期孤儿对账 / 启动恢复 / 关闭 drain（`_fail_non_terminal_tasks`）；HTTP 入队失败清理（`routes/tasks.py`）；墙钟超时（`app.py` `fail_inflight_wallclock_exceeded`） | 任务查询 API、`get_task_by_id`、通知 outbox、运行期对账 SELECT、审计快照 | 条件 CAS：`UPDATE ... WHERE task_id=? AND status NOT IN ('success','failed')`；`force` 不能绕过。迟到写入返回 False，不改终态、不插成功通知行 | `src/video_transcript_api/cache/cache_manager.py` `update_task_status`；CAS WHERE 与 `task_terminal_notifications` 同事务 |
| 转录及 LLM 缓存产物 | 转录六处 `save_cache`；LLM 派生产物提交、说话人映射、关键信息、详细笔记产物及其状态提交 | 缓存命中、正文与历史查看、后续 LLM 层 | 发布与墙钟 CAS 共用按 task_id 的短锁；锁内先读取 SQLite 终态再写入，锁外调用模型 | `src/video_transcript_api/api/context.py` `inflight_result_guard`；`src/video_transcript_api/api/services/{transcription,llm_ops}.py`；`src/video_transcript_api/llm/{processors/speaker_aware_processor,core/key_info_extractor}.py` |
