# 本仓真实浏览器回归

阻断入口：`npm run test:browser`。使用本地 Chromium、`e2e/` 锁定依赖、动态回环端口和测试 server 每次新建的临时 SQLite 数据库；每个 case 调用 `POST /__e2e__/reset` 独立重种。测试 server 仅在 `tests/browser_server.py`，不接生产配置、数据库或服务，不启动 ASR、LLM、通知服务。提交接口的 HTTP 响应为受控 fixture，因此本套测试验证现有页面与交互，不代表后台上传实现通过。

## 页面与覆盖

| 实际页面 / 路由 | 级别 | 阻断 spec 与可见断言 |
|---|---|---|
| `/`（`views.py` 的生产 HTML 常量） | 次要 smoke | `home page smoke`：标题及提交/历史链接 |
| `/add_task_by_web`（`src/web/static/index.html`） | 主路径 | `submission page sends...`：填令牌与 URL、点击提交、核对浏览器实际 POST payload 及成功状态；另有表单 smoke |
| `/static/history.html`（真实静态页面） | 主路径 | `history query renders...`：真实查询渲染 SQLite 种子、打开阅读页、已读状态变化；另有控件 smoke |
| `/view/{view_token}` 成功阅读（`src/web/templates/transcript.html`） | 主路径 | `public reading page...`：正文可见、展开导出控件、点击 TXT/HTML 导出并核对结果 |
| `/view/{view_token}` 处理中（`processing.html`） | 次要 smoke | `processing view smoke`：处理中状态与刷新控件 |
| `/view/{view_token}` 失败（`error.html`） | 次要 smoke | `failed view smoke`：错误标题和消息 |
| `/view/{view_token}` 文件清理（`cleaned.html`） | 次要 smoke | `cleaned view smoke`：清理状态和恢复指引 |

`/view/{token}?raw=...` 与 `?page=...` 是阅读页导出目的地，主路径测试通过真实链接点击断言。`/robots.txt`、`/sitemap.xml`、`/sw.js`、manifest 与 API 是资源/接口，不是额外页面；profile 路由是 API JSON，不是 UI。浏览器测试收集 console error、page error、request failed 及 HTTP 4xx/5xx，任一均使 case 失败。

普通断言失败或 Playwright 用例超时、且 Chromium step 正常以失败结束时，failure-only 上传步骤会运行并上传 Playwright `outputDir`。末尾 console/network 汇总仅在业务断言通过后运行；更早失败时应结合原断言消息与 trace 取证。job 超时、手动取消或 runner 终止时不承诺执行 artifact 上传。

## 运行及 CI

首次运行：`uv sync`、根目录 `npm ci`、`npm --prefix e2e ci`，并安装 Chromium：`cd e2e && npx playwright install chromium`。之后 `npm run test:browser`；保留的 Vitest 契约层单独以 `npm run test:web` 运行。缺 Chromium、服务无法启动或断言不符均非零；无 skip/retry。单一 spec、`fullyParallel: false`、`workers: 1` 避免共享 fixture 并发污染。

`.github/workflows/ui-browser.yml` 对 PR 的 `opened`、`synchronize`、`reopened`、`ready_for_review` 事件触发（不含 `converted_to_draft`）；Draft PR 跳过浏览器回归，Ready PR 仅在改动全部属于非源码安全路径白名单时跳过，diff 异常、未知路径或任何 `src/**` 改动均 fail-closed 执行。`push: branches: [main]` 提供全量浏览器回归兜底，`workflow_dispatch` 也全量运行。该 workflow 使用最小权限 `permissions: contents: read`，运行在 GitHub 托管的临时 `ubuntu-latest` runner 上（不再使用自托管池），将不可信的 fork 与 `dependabot[bot]` PR 代码隔离在托管环境中并保留全部 Ready PR 的阻断覆盖，job 超时为 30 分钟。命中 `run_browser == 'true'` 后，CI 在 runner 上准备 Python 3.11、`uv`（启用缓存）、`ffmpeg`/`ffprobe`（缺失时通过 `apt-get` 安装）和 Node 22，再依次执行 `uv sync --frozen`、根目录 `npm ci`、`e2e/` 下 `npm ci` 与 `npx playwright install --with-deps chromium`，随后运行 `npm run test:web`（Vitest）与 `npm run test:browser`（Chromium 回归）。`.github/workflows/gate.yml` 的 caller 已设置 `has_ui: true`；引用的 `zlxlabs/gate/.github/workflows/gate-v2.yml@v2` 在实际 tag 的 `workflow_call.inputs` 声明 `has_ui: boolean`（tag `v2` 当前解析为 commit `805856b9c6a501145521e8cae06000dc669af8c6`，已通过 GitHub API 读取实际 workflow_call schema 确认）。gate-hub 台账仍待 #1393，不能据本仓 caller 推断登记已生效。

真实 Chromium 回归保持阻断。本开源仓不接维护者私有 PWRS 服务，也不要求 `PWRS_REPORTER_TOKEN`；失败时由 Browser regression workflow 上传 Playwright `outputDir`，包含失败 trace 与截图，artifact 保留 7 天。该政策取代 #199 的限时豁免和待接 PWRS 待办。
