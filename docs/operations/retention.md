# 转录文本与任务记录的保留

以下配置放在运行配置的 `storage` 对象中；示例模板位于 `config/config.example.jsonc`。保留期以天数计，`0` 表示不按该保留期自动清理，并非备份保证。

- `cache_retention_days` 控制 `cache_dir` 中的转录缓存等文本产物的清理。
- `task_status_retention_days` 控制 `task_status` 中成功或失败的终态记录，不控制临时媒体。有限保留期应不短于缓存保留期；缓存设为永久时任务状态也应设为 `0`。运行时会钳制过短的任务状态保留期并记录警告。
- `temp_dir` 存放下载的视频和提取的音频等临时媒体，任务结束后清理；`temp_retention_hours` 为超龄孤儿文件的兜底清理时间（缺省 24 小时）。这与文本缓存保留期独立，长期保留文本不意味着保留原始媒体。
- 本地上传分享链接与缓存清理的交互（见 `src/video_transcript_api/cache/cleanup.py` 与 `src/video_transcript_api/cache/local_upload_store.py`）：
  - `30d` 仅控制分享链接有效期（`expires_at`），不会在 30 天后强制删除纯文本；链接过期或被撤销后，文本和终态任务记录按常规保留期清理。
  - 只要本地上传分享链接仍处于**有效状态**（`state = 'accepted'`、`revoked_at IS NULL`，且满足 `retention = 'never' AND expires_at IS NULL` 或 `retention = '30d' AND expires_at > now`），定期清理会跳过对应的转录缓存（`_has_active_local_upload_for_media`）与根 `task_status` 记录（`_has_active_local_upload_for_task`）。即使关闭了本地上传功能开关，该保护依然生效（关闭访问不等于删除数据）。
  - 因此：未过期的 `30d` 分享链接会把对应缓存和任务记录的保留期至少延长到链接到期；而未撤销的永久分享链接（`retention = 'never'` 且 `expires_at IS NULL`）会**静默跳过**过期清理，即使配置了有限的 `cache_retention_days`，对应纯文本也会被无限期保留（缓存清理记 info 日志，`task_status` 清理直接跳过且不报错）。如需按保留期回收，须先撤销对应分享链接。另一方面，永久分享链接只保护该上传记录本身，不替代其他媒体的全局 `cache_retention_days` 配置。

## 示例模板默认与运行时缺键值差异

对于已有配置文件或省略字段的部署，**示例模板值**与**运行时缺键值**并不完全相同，排查实际保留期时请以运行时行为为准：

| 字段 | 示例模板 (`config/config.example.jsonc`) | 运行时省略该键时的默认值（`src/video_transcript_api/api/app.py`） |
| --- | --- | --- |
| `cache_retention_days` | `360` | `0`（永久保留，不执行过期缓存清理） |
| `task_status_retention_days` | `360` | `180`；若 `cache_retention_days` 为 `0`/省略，会记警告并跳过任务状态清理；若 `cache_retention_days` 为正整数且大于 `180`，会钳制为该值并记警告（显式设为 `0` 时直接永久保留、不执行清理） |
| `audit_log_retention_days` | `180` | `180`（显式设为 `0` 时永久保留、不执行清理） |
| `temp_retention_hours` | `24` | `24`（`src/video_transcript_api/utils/tempfile_manager.py`） |

## 示例模板默认：360 天

```json
{"storage": {"cache_retention_days": 360, "task_status_retention_days": 360}}
```

## 个人知识库：约十年

```json
{"storage": {"cache_retention_days": 3650, "task_status_retention_days": 3650}}
```

## 永久保留

```json
{"storage": {"cache_retention_days": 0, "task_status_retention_days": 0}}
```

上述片段只展示相关字段，请合并到已有配置，不要覆盖其他必需设置。长期保留应另行规划磁盘容量、访问权限和可恢复的备份；审计日志保留期由 `audit_log_retention_days` 单独控制。
