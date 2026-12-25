# VideoTranscriptAPI 端点参考

只有当 CLI 无法满足，或需要排查异常响应、使用未暴露的字段时才读这份文档。否则优先走 `scripts/videotranscript.py`。

## 鉴权

所有 `/api/*` 端点需要：

```
Authorization: Bearer <token>
```

token 可能是 `config.jsonc` 中 `api.auth_token`（单用户），或 `config/users.json` 中某个用户的 `api_key`（多用户）。

`/view/*`、`/export/*`、`/health` 无需鉴权。

## API 错误响应

应用生成的 API 错误响应形如：

```json
{"detail": "<localized string>", "error_code": "<snake_case>"}
```

客户端应按稳定的 `error_code` 分支处理；`detail` 仅用于展示，并会随服务端 `language` 配置变化。FastAPI 请求校验产生的 422 响应保持默认形状，不含 `error_code`。错误码与中英文文案完整清单见 [`docs/guides/api/error-codes.md`](../../docs/guides/api/error-codes.md)。

## 端点清单

| 端点 | 方法 | 鉴权 | 说明 |
|------|------|------|------|
| `/api/transcribe` | POST | ✓ | 提交转录任务 |
| `/api/task/{task_id}` | GET | ✓ | 查询任务状态 |
| `/api/recalibrate` | POST | ✓（需权限） | 触发重新校对 |
| `/api/audit/stats` | GET | ✓ | 调用统计（默认近 30 天） |
| `/api/audit/calls` | GET | ✓ | 最近调用记录 |
| `/api/audit/history` | GET | ✓ | 历史任务过滤查询（`q` 只匹配标题/作者/URL） |
| `/api/search` | POST | ✓ | 只读正文搜索，JSON 体传搜索词，片段窗口最多 160 字 |
| `/api/audit/summary` | GET | ✓ | 任务摘要预览（前 300 字） |
| `/api/audit/filter-options` | GET | ✓ | 获取可选的过滤值 |
| `/api/users/profile` | GET | ✓ | 当前用户信息 |
| `/view/{view_token}` | GET | — | HTML 查看页 / 带 `?raw=` 导出纯文本 |
| `/export/{view_token}/{type}` | GET | — | 文件下载（带 YAML front matter） |
| `/health` | GET | — | 服务健康检查 |

## POST /api/transcribe

**Request body**

```json
{
  "url": "https://...",                        // 必填
  "use_speaker_recognition": false,            // 可选，默认 false
  "wechat_webhook": "https://qyapi...",        // 可选，企微 webhook
  "feishu_webhook": "https://open.feishu.cn/...", // 可选，飞书 webhook
  "notify": "default",                         // 可选，"default" | "none"
  "download_url": "https://direct-link.mp4",   // 可选，绕过平台解析
  "metadata_override": {                       // 可选
    "title": "...",        // ≤ 200 字
    "author": "...",       // ≤ 200 字
    "description": "..."   // ≤ 2000 字
  }
}
```

**Response (HTTP 200, `code=202`)**

```json
{
  "code": 202,
  "message": "任务已提交",
  "data": {
    "task_id": "task_xxx",
    "view_token": "vt_yyy"
  }
}
```

**典型错误**

| HTTP | 场景 | 处理 |
|------|------|------|
| 400 | `url` 为空或格式不对 | 修正请求体 |
| 401 | 无/错误 Authorization header | 检查 token |
| 503 | 队列已满 | 退避 1–2 分钟重试 |

## GET /api/task/{task_id}

**业务状态判定（HTTP 与 JSON `code`）**

除 `task_id` 不存在返回 HTTP 404（`error_code="task_id_not_found"`）外，其余查询均返回 **HTTP 200**，业务状态由 JSON `code` 与 `data.status` 判定：

| HTTP | JSON `code` | `data.status` | 含义 |
|------|-------------|---------------|------|
| 200 | 202 | `queued` \| `processing` \| `calibrating` | 排队中 / 转录中 / LLM 校对与总结生成中 |
| 200 | 200 | `success` | 完成，返回任务元信息；正文不内联返回，需通过 `/view/{view_token}?raw=<type>` 获取 |
| 200 | 500 | `failed` | 失败，`data.error` 是失败文案文本（通常写入时按服务端语言本地化），不是 locale key；内容不稳定，不可用于分支 |
| 404 | — | — | `task_id` 不存在 |

**`status=success` 时的响应**

```json
{
  "code": 200,
  "message": "查询成功",
  "data": {
    "status": "success",
    "view_token": "vt_yyy",
    "title": "...",
    "author": "...",
    "platform": "bilibili",
    "completed_at": "2026-04-20T12:34:56",
    "progress": null
  }
}
```

> 进行中（`queued` / `processing` / `calibrating`）时 `data.progress` 包含阶段进度对象（如 `{"stage": "llm_calibration", "stage_state": "running", ...}`）或 `null`。接口不返回 `video_title`、`cached`、`speaker_recognition` 或内联正文；正文通过下方 `GET /view/{view_token}?raw=...` 获取。

## GET /view/{view_token}

三种查询参数，返回类型不同：

| Query | Content-Type | 用途 |
|-------|--------------|------|
| 无 | `text/html` | 交互式查看页 |
| `?raw=calibrated\|summary\|transcript\|notes` | `text/plain; charset=utf-8` | 纯文本（推荐给 agent） |
| `?page=calibrated\|summary\|transcript\|notes` | `text/html` | 爬虫友好 HTML |

**HTTP code 与机器可读原因（`X-VTA-Error-Code`）**

| HTTP | `X-VTA-Error-Code`（异常时） | 含义 |
|------|------------------------------|------|
| 200 | — | 正常返回 |
| 202 | — | 任务仍在处理 |
| 400 | `abnormal_task_status` \| `unsupported_export_type` | 任务状态异常或不支持的导出类型 |
| 404 | `view_token_not_found` \| `notes_not_generated` \| `cache_missing` \| `artifact_missing` | `view_token` 无效，或对应产物/缓存/笔记不存在 |
| 410 | `file_cleaned` | 结果已清理 |
| 500 | `task_failed` \| `export_read_failed` | 任务本身失败（`task_failed`）或服务端读取文件失败（`export_read_failed`） |

**`type` 说明**

- `summary`：LLM 生成的总结（只有长文本任务会生成）
- `calibrated`：LLM 校对过的完整文字稿
- `transcript`：原始 ASR 输出（FunASR JSON 或 CapsWriter 纯文本）

## GET /export/{view_token}/{type}

同 `?raw=` 但 Content-Disposition 为 `inline`，文件名形如 `{title}-{type}-{platform}.txt`，开头带 YAML front matter（title/author/platform/url）。

## GET /api/audit/history

**Query params**

| 参数 | 说明 |
|------|------|
| `start_date` / `end_date` | `YYYY-MM-DD` |
| `platform` | `youtube` / `bilibili` / `douyin` / `xiaohongshu` / `xiaoyuzhou` |
| `author` | 频道/作者名（支持逗号分隔多选） |
| `status` | `all` / `success` / `failed`（默认 `success`，终态历史不含 `processing`） |
| `webhook` | webhook URL |
| `q` | 关键词（只命中标题/作者/URL，不搜 summary/校对正文；正文用 `/api/search`） |
| `limit` | 默认 20，上限 10000 |
| `offset` | 分页偏移 |

**Response**

```json
{
  "code": 200,
  "data": {
    "total": 123,
    "limit": 20,
    "offset": 0,
    "api_key_masked": "sk-xxx***",
    "items": [
      {
        "task_id": "...",
        "view_token": "...",
        "title": "...",
        "author": "...",
        "platform": "bilibili",
        "status": "success",
        "request_time": "2026-04-20 12:34:56",
        "video_url": "https://...",
        "wechat_webhook": "..."
      }
    ]
  }
}
```

注意：字段名是 `items`（不是 `tasks`），时间字段是 `request_time` 且为本地时间字符串。`q` 不检索 summary / calibrated 正文。

## POST /api/search

只读搜索调用方自己已完成的 URL 任务。先按租户归属筛候选，再在有界窗口内对 `summary` / `calibrated` 做大小写不敏感子串匹配（含中文 2 字短词）。本地上传任务不在结果里。请求体是 JSON，**不接受 URL query string `q`**，避免搜索词进入访问日志。`snippet` 是围绕命中的有界上下文窗口，上限 160 原始字符；超过窗口的长正文不整篇返回，短于窗口的正文在窗口内原样作为片段展示。查看完整正文仍走 `GET /view/{view_token}?raw=summary|calibrated`。

**JSON body**

| 字段 | 说明 |
|------|------|
| `q` | 必填，1–200 字符。去掉首尾空白后为空返回 `invalid_search_query` |
| `scope` | `meta` / `summary` / `calibrated` / `all`，默认 `all` |
| `platform` | 平台精确匹配 |
| `author` | 频道/作者，逗号分隔多选 |
| `start_date` / `end_date` | 配置时区 `YYYY-MM-DD` |
| `limit` | 默认 20，1–100 |
| `offset` | 默认 0 |

缺 `user_id` 返回 401 `caller_identity_missing`。`audit.db` 查询失败返回 503 `search_unavailable`，不会伪装成空列表。

**Response（HTTP 200）**

```json
{
  "code": 200,
  "message": "搜索成功",
  "data": {
    "items": [
      {
        "task_id": "...",
        "view_token": "...",
        "title": "...",
        "author": "...",
        "platform": "bilibili",
        "created_at": "...",
        "request_time_display": "...",
        "status": "success",
        "summary_status": "...",
        "calibration_status": "...",
        "matched_in": ["summary"],
        "snippet": "...命中片段..."
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0,
    "has_more": false,
    "query": "算力",
    "coverage": {
      "scope": "all",
      "scanned_tasks": 1,
      "total_candidates": 1,
      "truncated": false,
      "unreadable_tasks": 0,
      "missing_content_tasks": 0,
      "excluded_sources": ["local_upload"],
      "timezone": "UTC+8"
    }
  }
}
```

`total` 是本次扫描窗口内的命中数。`coverage.truncated=true` 表示候选超过扫描上限，更早的任务没有被检索。

## GET /api/audit/filter-options

返回可选的平台/作者/webhook 集合，用于 UI 下拉或参数校验：

```json
{
  "code": 200,
  "data": {
    "platforms": ["youtube", "bilibili", ...],
    "authors": [...],
    "webhooks": [...]
  }
}
```

## GET /api/audit/summary

Query：`view_token=...`。返回摘要前 300 字（快速预览用）。

## GET /api/users/profile

```json
{
  "code": 200,
  "message": "获取用户配置成功",
  "data": {
    "user_info": {
      "user_id": "...",
      "name": "...",
      "api_key": "sk-xxx***",
      "wechat_webhook": "...",
      "feishu_webhook": "...",
      "enabled": true,
      "is_legacy": false
    },
    "is_multi_user_mode": true
  }
}
```

## GET /health

无鉴权，排查连通性用：

```json
{
  "status": "healthy",        // 或 "degraded"
  "checks": {
    "sqlite": "ok",
    "capswriter": "ok",
    "funasr": "ok",
    "disk": "ok"
  }
}
```

## 裸 HTTP Fallback（无 Python 时）

```bash
# 提交
curl -X POST "$BASE/api/transcribe" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://www.bilibili.com/video/BVxxx"}'

# 查进度
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/task/$TASK_ID"

# 拉总结（不需要 token）
curl -s "$BASE/view/$VIEW_TOKEN?raw=summary"
```
