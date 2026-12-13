# 视频转录 API (Video Transcript API)

**中文** | [English](README.en.md)

> 基于 Python 3.11+ 的异步视频转录服务，支持多平台下载、双引擎转录、智能文本处理和企业级功能集成。

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.101+-green.svg)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-yellow.svg)](LICENSE)

开发契机和玩法分享：[LLM 吞噬一切，我用 AI 长出来的那些工具](https://mp.weixin.qq.com/s/w8VnWJcUp5VkD5J-fYCUrg)

![转录结果页面](docs/images/overview.jpg)

---

## 核心特性

- **多平台支持**：YouTube、Bilibili、抖音、小红书、微信视频号与 X(Twitter)（经 MediaResolverAPI）、小宇宙播客、Apple Podcast，工厂模式自动匹配下载器
- **双引擎转录**：[CapsWriter ASR Server](https://github.com/zlxlabs/CapsWriter-ASR-Server) 协议 v2（通用转录）+ FunASR（说话人识别）
- **智能文本处理**：LLM 自动校对 ASR 错误、专有名词纠错、按说话人采样+置信度降级的说话人推断、内容总结
- **处理深度可控**：`processing_options` 开关按任务控制是否校对/总结，分层缓存产物只增不减，重复请求自动复用已有层
- **诚实状态模型**：校对（full/partial/none/disabled）与总结（generated/skipped_short/failed/pending/disabled）状态全链路透传，不再用占位字符串掩盖失败
- **企业级功能**：SQLite + 文件系统双层缓存、多用户管理、审计日志（含 LLM token 用量统计）、多渠道通知（企业微信 + 飞书）、任务历史浏览器
- **风控系统**：敏感词检测、多策略文本脱敏、风险模型自动切换

## 外部依赖

- [Tikhub API key，用于音视频解析下载。有 aff](https://user.tikhub.io/register?referral_code=YArXsaWi)
- [funasr_spk_server：funasr server 对应暴露 api，支持音视频转写，分角色，自动合并相同人物的话。](https://github.com/zj1123581321/funasr_spk_server)
- [CapsWriter ASR Server：局域网语音识别服务。本项目通过官方 SDK 使用协议 v2，不再使用手写 v1 帧。字段与错误码以协议文档为准。](https://github.com/zlxlabs/CapsWriter-ASR-Server/blob/master/docs/reference/protocol.md)
- [youtube_download_api：YouTube 视频下载服务，作为 yt-dlp 的可选替代后端。](https://github.com/zj1123581321/youtube_download_api)（可选）
- [MediaResolverAPI](https://github.com/zlxlabs/MediaResolverAPI)：短视频/视频号 URL → 无水印直链 + 元数据的集中解析服务，接管抖音/小红书/微信视频号/X(Twitter) 解析（见[使用指南](docs/guides/media_resolver.md)，X 自动选最低码率 variants 档提速）。
- OpenAI 兼容的 API，比如 Deepseek，量大管饱。

---

## 快速开始

### 环境要求

- Python 3.11+
- FFmpeg
- 转录服务器（[CapsWriter ASR Server 协议 v2](https://github.com/zlxlabs/CapsWriter-ASR-Server) / FunASR 二选一或同时部署）

### 本地安装

```bash
# 克隆仓库
git clone <repository-url>
cd video-transcript-api

# 安装依赖（使用 uv）
curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync

# 配置服务
cp config/config.example.jsonc config/config.jsonc
# 编辑 config.jsonc，填写 api.auth_token、tikhub.api_key 等
# 语言：顶层 language 取 "zh-CN"（默认）或 "en"，控制 Web 界面文案与总结/详细笔记/章节的输出语言；企业微信/飞书通知暂不随之切换
# 配置 media_resolver 段，启用抖音/小红书/微信视频号/X 的 MediaResolverAPI 解析
#   （使用指南：docs/guides/media_resolver.md）

# 启动
uv run python main.py --start
```

可在启动前执行无副作用配置预检；该命令不会连接外部服务、迁移数据库或启动线程：

```bash
uv run python main.py --check-config --config config/config.jsonc
```

### Docker 部署

```bash
# 准备配置
cp config/config.example.jsonc config/config.jsonc

# 本地构建并启动（使用固定的 dev 标签，不用于生产部署）
cd docker/
docker compose up -d --build
```

**Docker 镜像**：[`ghcr.io/zj1123581321/video-transcript-api`](https://ghcr.io/zj1123581321/video-transcript-api)

镜像内置 ffmpeg、BBDown、yt-dlp，无需额外安装。

生产部署禁止向任何 registry 推送或使用可变 tag（含 `latest`）。构建脚本会拒绝脏工作区，只从干净提交以 12 位 Git SHA 生成唯一 tag 并推送 GHCR（公开镜像构建口，不部署）。部署机本地的 `video-transcript-api:latest` 不是 registry 可变 tag：它是 D3 部署脚本把 ACR 不可变 SHA 镜像 retag 后的本机别名，只存在于部署机，compose 与镜像对账认这个本地名，不入任何 registry。

```bash
./docker/push_to_ghcr.sh
```

生产部署由 D3 自动链路完成：push `main` 自动触发 `.github/workflows/deploy.yml`（构建 → ACR → n305 `/opt/media/VideoTranscriptAPI` → 健康探针 → 部署）；workflow 自身修复后用 `workflow_dispatch` 手动补发。部署细节与灾备兜底见 [docker/DEPLOY.md](docker/DEPLOY.md)；配置文件位于 `<deploy-dir>/config/config.jsonc`。

> **注意**：CapsWriter ASR Server（协议 v2）与 FunASR 需单独部署，配置中的服务地址不能用 `localhost`，需改为宿主机 IP 或 `host.docker.internal`。协议说明见 [CapsWriter ASR 协议 v2](https://github.com/zlxlabs/CapsWriter-ASR-Server/blob/master/docs/reference/protocol.md)。

**忙锁配置 `VTA_BUSY_LOCK_PATH`（启动前必须显式选择一项）**：服务侧在每个新任务准入时对部署锁文件持共享 flock（部署脚本对同一文件取排他锁，用于避开在飞任务），该配置在**启动时只解析一次**，三态语义：

| 值 | 行为 |
| --- | --- |
| 可访问的既有锁文件路径（如 `/app/.deploy-state/busy.lock`） | 启动成功，准入时对该文件持共享 flock |
| 字面 `disabled` | 启动成功并记一条 `busy-lock-disabled` warning，不参与部署互斥 |
| 未设置 / 空值 / 路径不存在或不可读 | **启动失败**（`busy-lock-config-missing` / `busy-lock-config-invalid`），进程不接请求 |

服务侧永不自建锁文件或目录（自建文件落在容器层时与宿主部署锁不同 inode，互斥会静默失效）：锁文件由部署侧预建。`docker/docker-compose.yml`（公开开发用）显式选择 `disabled`；`docker/docker-compose.deploy.yml`（生产种子）显式指向挂载进容器的 `/app/.deploy-state/busy.lock`。不使用 Docker 直接裸跑时同样必须显式设置该变量，例如 `VTA_BUSY_LOCK_PATH=disabled uv run python main.py --start`。

---

## 最小配置

复制 `config/config.example.jsonc` 为 `config/config.jsonc`，并至少调整以下配置。示例文件对每个字段都有中英双语注释，可作为其他配置项的完整参考。

```jsonc
{
    // "zh-CN"（默认）或 "en"，控制 Web 界面与生成内容（总结、详细笔记、章节）的语言。
    // 企业微信和飞书通知不随此设置切换。
    "language": "zh-CN",

    "api": {
        "port": 8000,
        "host": "0.0.0.0",
        "auth_token": "your-auth-token-here"
    },
    "tikhub": {
        "api_key": "your-tikhub-api-key-here"
    },
    "llm": {
        "api_key": "your-llm-api-key-here",
        "base_url": "https://your-api.com/v1"
    },
    "capswriter": {
        "server_url": "ws://localhost:6016"
    },
    "funasr_spk_server": {
        "server_url": "ws://localhost:8767"
    }
}
```

将 `language` 设为 `"en"` 可使用英文面向用户体验；合法值为 `"zh-CN"` 和 `"en"`，缺省为 `"zh-CN"`，其他值会导致启动失败。启动前可运行 `uv run python main.py --check-config --config config/config.jsonc` 验证配置。

### 语言

在配置文件顶层设置 `"language": "zh-CN"` 或 `"language": "en"`；缺省为 `"zh-CN"`，非法值会导致服务启动失败。该设置切换 Web 界面、总结/详细笔记/章节、API 错误响应的 `detail`、任务失败原因，以及任务状态响应的 `message`。

公开分享结果页也可通过 `/view/{token}?lang=en` 或 `?lang=zh-CN` 单独切换界面语言，页面里的切换、导出和复制链接会保留语言参数。访客只切换界面；既有标题、转录与总结正文保持原样，复制的内置深度阅读 Prompt 仍跟随站点 `language`。

该设置不会切换企业微信/飞书通知自身的固定文案，也不会翻译用户内容（如标题和转录正文）。失败原因中插入的异常原文保持原样；已存储的历史失败原因不会迁移或重新翻译。

切换语言后，已有缓存中的旧语言产物仍照常显示；再次处理时，总结、详细笔记和章节会按新语言重新生成，校对稿不会因此重跑。

## 基本用法

### 提交转录任务

```bash
curl -X POST "http://localhost:8000/api/transcribe" \
  -H "Authorization: Bearer your-auth-token" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://www.youtube.com/watch?v=xxx",
    "use_speaker_recognition": true
  }'
```

### 只转录不校对/不总结

通过 `processing_options` 按任务控制处理深度，`calibrate`、`summarize`、`infer_speaker_names` 均默认 `true`（等价历史行为）：

```bash
curl -X POST "http://localhost:8000/api/transcribe" \
  -H "Authorization: Bearer your-auth-token" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://www.youtube.com/watch?v=xxx",
    "processing_options": {
      "calibrate": false,
      "summarize": false,
      "infer_speaker_names": false
    }
  }'
```

三个开关全部为 `false` 时不会调用 LLM。分层缓存产物只增不减：后续若对同一视频提交 `calibrate: true` 或 `infer_speaker_names: true` 的请求，只会补跑缺失且有效性校验未通过的层，已存在的转录不会重新下载。完整语义见 [处理深度开关功能文档](docs/features/processing_options.md)。

### 查询任务状态

```bash
curl -X GET "http://localhost:8000/api/task/{task_id}" \
  -H "Authorization: Bearer your-auth-token"
```

### Web 界面

- **提交任务**：`GET /add_task_by_web`
- **查看结果**：`GET /view/{view_token}` — 不可猜测的公开只读分享 capability；写操作仍需认证
- **任务历史**：`GET /static/history.html` — 支持按日期、平台、频道、关键词搜索，已读追踪，摘要预览
- **导出文件**：`GET /export/{view_token}/{type}`（支持 `calibrated`、`summary`、`notes`、`transcript`）

#### 浏览器访问令牌与公开阅读边界

首页、任务历史页和转录结果页共用同一个浏览器访问令牌。令牌以
`vta_bearer_token` 为 canonical 键保存，并由统一的 Bearer 鉴权模块读取。读取时
canonical 永远优先；迁移尚未封存时，才按 `api_key`、`vta_api_key_persist`、
`vta_api_key` 的固定顺序兜底。迁移 API 不会在普通读取时自动调用；在浏览器存储逐键
写入/删除均成功的正常路径中，成功写入 canonical 或显式清除会写入迁移标记并清理旧
别名，清除/更换会同步其他打开的标签页，旧凭据不会复活。逐键存储失败、memory
fallback 或跨标签 clear 异常属于 personal 风险下接受不修的 P2/P3 边界，真实语义见
[鉴权 SPEC](docs/sessions/260729-1709-auth/SPEC.md) 与
[实现评审分诊](docs/sessions/260729-1709-auth/IMPLEMENTATION-REVIEW.md)。浏览器存储
不可用时仅在当前标签页内存中封存令牌，刷新页面后需要重新输入。

- 结果页 `/view/{view_token}` 及其 `GET` 导出链接是不可猜测的公开只读 capability，
  拿到链接即可阅读对应结果；这条公开阅读路径不会替代写操作鉴权。
- 提交转录、查询私有任务/历史，以及转录页的重新校对、重新总结、生成详细笔记等
  写操作仍通过 `Authorization: Bearer <访问令牌>` 保护。已有令牌时这些操作直接使用
  它并直接提交；令牌缺失时先显示输入框，POST 或轮询首次收到 `401` 时可再次提示并
  最多重放一次，因此“缺令牌 + 401”组合可能出现第二个弹窗（按上述评审记录为 P2）。
  `403/404/409` 和不确定的 POST 网络错误不会自动重试。
- 首页在“高级设置”中填写令牌；历史页的“清除鉴权”会撤销私有请求并清空当前页的
  私有数据；转录结果页提供“设置/更换访问令牌”和“清除访问令牌”。上述同步与旧别名
  清理承诺仅适用于存储操作全部成功的正常路径；逐键失败、memory fallback 和跨标签
  clear 异常按 personal P2/P3 分诊接受不修。访问令牌只应输入到可信浏览器，不要把它
  放进 URL、分享链接或日志。

#### PWA 缓存刷新注意事项

Service Worker 对鉴权脚本采用 network-first，并在每次静态资产版本升级时预缓存
`auth-storage.js` 与 `transcript-protected-action.js`；API 和 `/view/` 导航不会写入
缓存。部署包含前端鉴权变更时必须随 `sw.js` 一起递增缓存版本，随后重新打开页面等待
Service Worker 激活。若已安装的 PWA 仍显示旧页面，请在浏览器的 Service Worker
面板执行“更新/重新加载”后再重试；不要用清除站点数据代替刷新（那会同时删除本地
访问令牌和其他页面偏好）。

### API 错误响应

应用生成的 API 错误响应形如 `{"detail": "<本地化字符串>", "error_code": "<snake_case>"}`。客户端应按稳定的 `error_code` 分支处理，并仅将 `detail` 用于展示；`detail` 会随服务端 `language` 设置变化。FastAPI 请求校验产生的 422 响应保持默认形状，不含 `error_code`。

完整错误码、HTTP 状态及中英文文案见[API 错误码参考](docs/guides/api/error-codes.md)。

### API 端点一览

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/transcribe` | POST | 提交转录任务（支持 `processing_options` 处理深度开关） |
| `/api/task/{task_id}` | GET | 查询任务状态 |
| `/api/recalibrate` | POST | 重新校对（唯一强制重做例外，忽略分层缓存保护；总结缺失时仍会自动补跑，但单独重跑总结请用 `/api/resummarize`） |
| `/api/resummarize` | POST | 只重新生成总结（跳过下载、转录、校对和章节，复用已有校对文本） |
| `/api/generate_notes` | POST | 按已有章节异步生成详细笔记（只新增 notes 缓存层，不改写校对、总结或章节） |
| `/api/audit/stats` | GET | 调用统计，含 LLM token 用量聚合（按阶段汇总 prompt/completion/total tokens） |
| `/api/audit/calls` | GET | 调用记录 |
| `/api/audit/history` | GET | audit.db 独立终态任务历史（状态仅支持 `success`、`failed`、`all`；支持过滤、分页、关键词搜索），含处理状态与 `content_expired` |
| `/api/audit/filter-options` | GET | 获取过滤选项（webhook/平台/频道列表） |
| `/api/audit/summary` | GET | 任务摘要预览（前 300 字），基于诚实状态模型返回 `summary_status` |
| `/api/users/profile` | GET | 当前用户信息 |
| `/view/{view_token}` | GET | 结果查看页 |
| `/view/{view_token}?raw=calibrated` | GET | 纯文本导出 |
| `/view/{view_token}?page=calibrated` | GET | HTML 页面导出 |
| `/view/{view_token}?raw=notes` | GET | 详细笔记纯文本导出（生成后可用） |
| `/view/{view_token}?page=notes` | GET | 详细笔记 HTML 页面导出（生成后可用） |
| `/export/{view_token}/{type}` | GET | 文件下载 |

更多 API 细节请参考 [功能文档](docs/)。

---

## 项目结构

```
video-transcript-api/
├── src/video_transcript_api/
│   ├── api/              # FastAPI 服务、路由、依赖注入
│   ├── downloaders/      # 多平台下载器（工厂模式）
│   ├── transcriber/      # 转录引擎（CapsWriter + FunASR）
│   ├── llm/              # LLM 处理引擎（协调器-处理器-核心组件）
│   ├── cache/            # 缓存系统（SQLite + 文件系统）
│   └── utils/            # 工具模块（日志、通知、风控、用户管理等）
├── tests/                # 测试套件
├── docs/                 # 详细文档
├── config/               # 配置文件
├── docker/               # Docker 部署文件
└── main.py               # 入口文件
```

---

## 文档

详细文档位于 [docs/](docs/) 目录：

- **架构设计**：[系统架构与模块详解](docs/architecture.md)
- **使用指南**：[多渠道通知（企微+飞书）](docs/guides/notification.md) · [多用户系统](docs/guides/multi_user_setup.md) · [MediaResolverAPI 集成（抖音/小红书/视频号/X）](docs/guides/media_resolver.md)
- **API 指南**：[错误码参考](docs/guides/api/error-codes.md) · [FunASR](docs/guides/api/funasr_spk_server_client_api.md) · [YouTube](docs/guides/api/youtube_client_guide.md) · [BBDown](docs/guides/api/bbdown_guide.md)
- **语言配置**：[语言切换与缓存行为](#语言)
- **开发文档**：[LLM 工程指南](docs/development/llm/engineering_guide.md) · [并发处理](docs/development/concurrency.md) · [日志系统](docs/development/logging.md)
- **功能特性**：[处理深度开关（processing_options）](docs/features/processing_options.md) · [Raw/Page 导出](docs/features/raw_export.md) · [Download URL 与元数据覆盖](docs/features/source_url_and_metadata_override.md)

---

## 测试

```bash
make test
```

`make test` 只运行 `tests/unit` 和 `tests/cache`，不是全套测试。

---

## 开源协议

基于 **[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0)** 开源。允许任何**非商业用途**的使用、学习、修改和分发；**禁止一切商业用途**（包括企业内部用于盈利业务、对外售卖或商业集成）。学术、教育、公益、政府等非营利机构的使用视为许可范围内。详见 [LICENSE](LICENSE)。
