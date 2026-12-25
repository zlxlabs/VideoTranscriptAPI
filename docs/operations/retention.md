# 转录文本与任务记录的保留

以下配置放在运行配置的 `storage` 对象中；示例模板位于 `config/config.example.jsonc`。保留期以天数计，`0` 表示不按该保留期自动清理，并非备份保证。

- `cache_retention_days` 控制 `cache_dir` 中的转录缓存等文本产物的清理。
- `task_status_retention_days` 控制 `task_status` 中成功或失败的终态记录，不控制临时媒体。有限保留期应不短于缓存保留期；缓存设为永久时任务状态也应设为 `0`。运行时会钳制过短的任务状态保留期并记录警告。
- `temp_dir` 存放下载的视频和提取的音频等临时媒体，任务结束后清理；`temp_retention_hours` 为超龄孤儿文件的兜底清理时间。这与文本缓存保留期独立，长期保留文本不意味着保留原始媒体。
- 本地上传选择的 `30d` 控制分享链接有效期，而不是 30 天后删除纯文本；文本仍按缓存保留策略清理。链接永久有效的选择也不替代缓存保留配置。

## 保守默认：360 天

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
