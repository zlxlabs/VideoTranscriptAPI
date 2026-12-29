# zlxlabs/VideoTranscriptAPI 主动深审分诊（2026-12-01）

- 风险档：`personal`；P1 红线：数据丢失、静默出错、崩溃。
- 部署：合并即自动部署（personal 档：全绿自主合并，合并后核对 deploy run）。
- 基线：默认分支 `062a4494`。
- 上一轮分诊：`docs/sessions/261130-issue-triage/triage.md`（已结论、已转改进类条目不重开）。
- 开工时 open 缺陷（`bug` / `类型:缺陷`）：0 条。

## 1. 深审卡

只读卡（`Exec-Profile: readonly`，执行器 codex-pi-sol），按模块互不重叠切分。

| 卡 | 模块 | 状态 | dispatch | 结论 |
|---|---|---|---|---|
| VTA-D1 | api/cache/errors/web/main.py | 完成 | 首派 dlg-20261201-073517-964c21 被 cyber_policy 拒；重派 dlg-20261201-080639-d0b43f（ocgo-muse-pi） | 零 P1；5 条 P2 |
| VTA-D2 | llm/ | 完成 | dlg-20261201-085503-b10922（kimi-pi，--class big；codex-pi-sol 报 gated_7d） | 零 P1 |
| VTA-D3 | downloaders/transcriber/risk_control/terminology/i18n/utils | 完成 | dlg-20261201-093606-ec831b（cursor-pi，--class big） | 报 1 条 P1，主脑驳回；零 P1 |

### 执行器降级记录

- VTA-D1 首派 codex-pi-sol 运行约 18 分钟后被 OpenAI 安全过滤（cyber_policy）拒绝（dlg-20261201-073517-964c21）；同批 4 张深审卡中 3 张被拒。改走 `--class big` 自动路由（Codex 池同时满额 30/30）。

## 2. 发现与核实

（主脑逐条核实；先查重再开 issue。）

| 发现 | 处置 | 主脑核实 |
|---|---|---|
| VTA-D3-1 SIGTERM 信号处理器 `clean_up` 删除在途任务的临时媒体 | 驳回 | 处理器只在 `os.getpid() == os.getppid()` 时安装（`utils/tempfile_manager.py:442`），该条件在 Linux 恒假：PID 1 的 ppid 为 0；且镜像入口 `uv run python main.py --start`（`docker/Dockerfile:77`）下 python 是 uv 的子进程。执行器自己的探针也输出 `EQUAL False`。生产不会安装该处理器，触发路径不存在 |

结论：VTA 四张深审卡均无成立的 P1，本仓本轮不开缺陷单。

### P2 候选补充

- VTA-D3-P2-1 `utils/tempfile_manager.py:442` 信号处理器安装条件恒假，是死代码（若将来改成生效，`clean_up` 不看 `_active_tasks` 会删在途文件）。
- VTA-D3-P2-2 `risk_control/sensitive_words_manager.py:88` 多词库部分成功时用残缺词表覆盖本地缓存。

### P2 候选（汇总改进单用）

- VTA-D1-P2-1（已复现）`cache/cache_manager.py:811` 瞬时 503 烧毁上传幂等键，24h 内同 key 只得 failed 回执；`src/web/static/js/app.js:1613`。
- VTA-D1-P2-2（已复现）`api/routes/audit.py:924,937` 失败任务的摘要端点回 202「任务处理中」。
- VTA-D1-P2-3 `api/routes/uploads.py:246` 上传已接受后通知异常回 500。
- VTA-D1-P2-4 `api/routes/health.py:67-79` 探活异常路径不关 SQLite 连接。
- VTA-D1-P2-5 recalibrate 章节重算清笔记状态（设计取舍，可恢复）。

## 3. 根因归并

## 4. 双顾问意见与裁决

## 5. 分批计划

## 6. 打回明细

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|

## 7. 待用户批准

无。

## 8. 流程摩擦记录

- **深审 `cyber_policy` 拒审**：VTA-D1 首派 `codex-pi-sol` 运行约 18 分钟后被安全过滤拒绝，改走 `--class big` 完成。
- **只读深审误报需主脑在 `origin/main` 亲核**：VTA-D3 报 `os.getpid() == os.getppid()` 死代码（Linux 恒假）、VTA-D4 报 `transcription.py:1807` 在 `:1790` 前冻结 `media_id`（实际 `:1807` 在 `:1790` 之后且后续未改 `video_id`），均经主脑直接核实 `origin/main` 源码后驳回，避免无效开单。
- **只读工作树下 `uv run` 环境限制**：执行器在只读工作树内跑探针无法新建 `.venv`，改用主仓 `.venv` + `PYTHONPATH` 指向 `/tmp` 副本解决。

## 汇总改进单

- #385（`类型:改进`，2026-12-01 开）

## 第二轮细粒度深审（冲线加码，2026-12-01 盯守授权放宽上限）

按更细子模块/完整链路重切，与第一轮重叠但新卡之间互不重叠：
- **VTA-D4**（`api/services/`，dlg-20261201-142319-321eaa，cursor-pi）：报 D4-1（声称 `transcription.py:1807` 在 `:1790` 合并前冻结 `media_id` 导致短链预解析失败后任务行与缓存行分叉）。**主脑在 `origin/main`（`0c2bcee0`）亲核驳回**：`:1807` 的 `media_id = video_id` 实际位于 `:1790`（`video_id = final_metadata.get('video_id', video_id)`）**之后**，且此后至 `:2630` 常规路径中 `video_id` 从未再次修改，两变量恒等；探针系执行器手工构造分叉而非运行生产函数。零 P1。
- **VTA-D5**（`api/routes/`，dlg-20261201-142336-5812f7，cursor-pi）：完成（墙钟停手时结论已定），零新 P1（5 条 P2 备查，不与 #385 重复）。
- **VTA-D6**（`utils/`，dlg-20261201-142755-fae2c6，cursor-pi）：完成，全量审阅 38 文件，零 P1（5 条 P2 备查）。
