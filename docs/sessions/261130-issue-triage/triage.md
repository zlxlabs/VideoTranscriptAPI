# 2026-11-30 缺陷 issue 分诊与分批根治

- 主脑：Claude Opus 5.5（lead worktree `lead-261130-9a154750`）
- 基线：`origin/main` = `8a1e18199e60e3255be325a1a038f068c55ee24b`（与 11-26/27 各审计基线相同；`8c8f2733..8a1e1819` 只改部署 workflow 环境绑定）
- 接续：上一轮 `docs/sessions/20261125-issue-triage/design.md`（#327/#328/#329，已全部结案）。本轮 7 个 bug issue 全部为 11-26 之后新开，无重分诊条目。
- 范围：open + `bug` 标签：#337 #338 #340 #341 #342 #343 #344。#339 为 `enhancement` 减法清理，非缺陷，不纳入（未改标签）。
- risk-tier：personal（P1 红线：数据丢失、静默出错、崩溃）。部署：合并即自动部署，全绿自主合并。
- 执行器纪律（盯守 11-30 纠偏）：所有卡显式 `--executor codex-pi-sol`；续修轮用完升 `--executor codex`；仅当 delegate 因在途上限/水位拒派这两条腿才退回其他池，并在此抄录拒派原文。

## 1. 逐条核实（R1 只读卡）

核实卡 `dlg-20261130-034721-732df1`（grok-pi，盯守纠偏前派出），在 `/tmp` 干净检出 @ `8a1e1819` 复跑全部既有 `rerun.sh`/replay，报告 `~/.local/state/delegate/20261130-034737-big-grok-pi-VideoTranscriptAPI/report.md`。

| issue | 子项 | 仍成立 | 关键证据 | 根机制 |
|---|---|---|---|---|
| #337 | CE-1 LLM 永不返回 → 永久 calibrating | yes | `REPLAY-OK task still calibrating after 10h (reconciled=0)` | `app.py:198-199` 对账排除本进程登记表；登记槽只在 future 完成时释放 |
| #337 | OBS-1 去重读失败吞异常 | yes | `OBS-1 by_url=None by_media=None` | `task_dedup.py:67-69,123-125` `except Exception: return None` |
| #337 | CE-2 同变体迟到写者 Mismatch 假失败 | yes（安全，响亮失败） | `REPLAY-OK CacheGenerationMismatch raised`，B 内容未动 | `variant_isolation.py:40-43` |
| #337 | CE-3 对账排除名单仅进程内存 | yes（单实例部署下不触发） | `second_registry=set()` | `context.py:913-921` |
| #338 | funasr 死配置段被接受 | yes | `PASS F-A` | `context.py:342` vs 全部消费者读 `funasr_spk_server` |
| #338 | `send_terms` 不在 allowlist | yes | `PASS F-D` + 变异翻红 | `context.py:343-351` vs `funasr_client.py:641` |
| #338 | `VTA_UPLOADS_ENABLED` 宽严两套解析 | yes | `PASS F-B` + 变异翻红 | 严：`uploads.py:178`、`local_upload_check.py:186`；宽：`tasks.py:118`、`view_token_resolver.py:324` |
| #338 | CapsWriter 默认端口 6016/6006 | yes | `PASS F-C` | `health.py:49` vs `capswriter_client.py:38,58,66`、`transcriber.py:52,64` |
| #340 | `/api/resummarize`、`/api/recalibrate` 入队无代次 | yes | `worker wrote A summary beside B transcript and marked success` | `tasks.py:721-742,1014-1035`；`variant_isolation.py:40` None 即不校验 |
| #341 | CapsWriter 同 stem 串写 | yes | `same stem persisted B text and timing sidecar under A` | `capswriter_client.py:880-909` 按音频 stem；`transcriber.py:129-131` 丢弃已算好的 `output_base` |
| #342 | D1 旧笔记失败污染新代次状态 | yes | `replacement status absent -> failed` | `llm_ops.py:588-595` 失败 `save_llm_status` 不带代次 |
| #342 | D3 失败总结判全命中 | yes | `no LLM work on resubmission; old summary included` | `transcription.py:1236-1239,1293` 只看文件存在不看状态 |
| #342 | D4 通知与查看页变体不一致 | yes | `plain request completes with speaker summary` | `transcription.py:1194-1198` 未传 `exact_variant`；`cache_manager.py:1415-1421` 默认 `ORDER BY use_speaker_recognition DESC` |
| #342 | 死代码 3 项 | yes | `cx references` 仅定义/测试 | `llm_ops.py:2834`、`cache_manager.py:3760,3864` |
| #343 | F1 接受 `finish_reason=length` | yes | `stop and length -> GENERATED` | `llm.py:468-470` 丢弃 finish_reason；`summary_processor.py:312-314` |
| #343 | F2 校对丢正文仍 FULL | yes | `7-character condensed answers both report FULL` | `speaker_aware_processor.py:884` 只数锚点 ID |
| #343 | F3 末块超上限 | yes | `1550 above cap` | `dialog_segmenter.py:94-100` |
| #343 | F4 章节语言整篇统计 | yes | `English + Chinese -> GENERATED` | `chapters_validation.py:150-155` |
| #343 | F5 重叠区间坐标错位 | yes | `overlapping spans remove unrelated YZ` | `text_sanitizer.py:198-208` |
| #343 | 死代码 2 项 | yes | 仅定义 | `llm.py:63`、`unified_quality_validator.py:255` |
| #344 | D2 FunASR total_timeout 失效 | yes | `accepted completed at t=11; late first delay returned at t=120` | `funasr_client.py:538,555-556` |
| #344 | D3 通道构造失败仍写 notified_at | yes | `declared missing-only and mixed targets retired` | `router.py:37-43,70-72`；`terminal_status.py:333-353` `{}` 当合法零目标 |
| #344 | D4 链接清洗删 B 站 `p` | yes | `identify Bilibili page 1 rather than page 2` | `channel.py:82` 一律 `split("?")[0]` |
| #344 | D5 Markdown 破坏代码缩进 | yes | `valid Python fence ... invalid displayed indentation` | `markdown_renderer.py:23-54` 不跟踪围栏 |
| #344 | 死代码 2 项 | yes | 仅测试引用 / 只写不读 | `wechat.py:296-340`；`capswriter_client.py:44-45`、`transcriber.py:73-74` |

R1 新发现（同类，未在 issue 正文）：
- N1：`/api/generate_notes` 入队同样不带 `expected_files_loc`（`tasks.py:1280-1298`），worker `llm_ops.py:415-435` 用当前快照回填——即 #342 D1 的上游入口，与 #340 同型。并入 #340 的根治卡。
- N2：失败任务查看页 `view_token_resolver.py:380-384` 的 `get_cache` 也不传 `exact_variant`，与成功页不一致。并入 #342 D4 的根治卡。

结论：无已修复/重复项可直接关闭。#337 CE-3 单独处置见 §2 G7。

## 2. 根因归并

（初稿；§3 双顾问挑战后的修订以 §3 裁决为准，§4 为定稿）

### G1 代次快照是可选参数而不是写入前置条件 —— #340、#342 D1、N1、（#337 CE-2）
- 根因：LLM 写 API（`save_llm_result` / `save_llm_status` / `invalidate_llm_status`）的 `expected_files_loc` 默认 `None`，`variant_isolation.py:40` 把 None 解释为「写当前代次、不校验」。生产者漏传即跨代次静默成功。
- 为何反复：闸门在最底层，但每个生产者（API 入队 dict、worker 失败分支、notes 回填）各自手写，类型系统和测试都不要求它存在；11-25 的 #328-A 只补了当时已知的 handoff 点。
- 根治：把代次从「可选校验」改成「写入必填契约」——LLM 写 API 对 `expected_files_loc=None` fail-fast（抛错并记日志），全部生产者（三个 API 入队点、notes 失败分支、worker 拷贝）在入队时快照当前精确变体行的 `files_loc`。之后任何新入口漏传都会在测试/首次运行时响亮失败，而不是静默串代。
- 只修症状会漏：只给 #340 两个入口补键，会漏 N1 与 D1，且下一个新入口照样漏。
- CE-2（迟到写者假失败）是这条契约「过期即拒写」的预期结果，安全；频率由 G7 OBS-1 修复降低。不单独修。

### G2 读缓存默认「回退到说话人变体」—— #342 D4、N2
- 根因：`get_cache(exact_variant=False)` 默认按 `use_speaker_recognition DESC` 选行，普通任务会读到 speaker=1 结果。
- 为何反复：正确性靠每个调用点记得传 `exact_variant=True`；llm_ops 与成功页已逐点补上，完成通知与失败页漏了。
- 根治：默认改为精确变体；回退复用改为显式参数，仅 `view_token_resolver.py:175-180` 那一处有意的 0→1 回退使用。
- 只修症状会漏：只改 `transcription.py:1194` 会漏 N2 与未来新调用点。

### G3 缓存命中/产物合格判据不以状态为真相源 —— #342 D3
- 根因：总结层命中判定 `"llm_summary" in cache_data`（看字节），而状态已转 `failed`；失败写路径不删旧字节，二者组合让失败被判命中。校对、章节层已状态敏感，唯独总结层没有。
- 根治：命中判定统一以 `llm_status.json` 的层状态为准（GENERATED 才算命中），字节存在只是必要条件。
- 只修症状会漏：只在失败时删旧文件，读侧仍把「字节在」当真相，其他路径残留照样误判。

### G4 LLM 产物质量门各层各判、互不一致 —— #343 F1、F2、F4
- 根因：没有共享的「这一层产物算不算合格」判据：总结不看传输层 `finish_reason`，校对只数锚点 ID 不比正文保留率，章节语言按整篇合并统计。
- 根治：传输层把 `finish_reason` 透传出来；总结把 `length` 一律判截断；校对质量判据加正文保留率下限（逐段比对）；章节语言逐条校验 title/gist。三者放进各自 processor 的验证出口，不新造跨层抽象（第二消费者不成立）。
- 只修症状会漏：F1 若只在 summary 里补判断而传输层仍丢弃 finish_reason，校对/章节/笔记同样会接受截断。

### G5 转录器工作区产物按输入文件名而非任务身份命名 —— #341
- 根因：`Transcriber.transcribe` 已算出带 task_id 的 `output_base`，但未传入 `transcribe_file`，CapsWriter 写盘仍用音频 stem + 共享目录。
- 根治：写盘路径由调用方传入的任务级 `output_base` 唯一决定；SDK 内部不再自行按 stem 命名（无 `output_base` 时 fail-fast）。顺带删 `generate_srt/generate_lrc` 只写不读标志（#344 死代码）。

### G6 超时只是单跳局部，没有任务级墙钟 —— #337 CE-1、#344 D2
- 根因：每段 I/O 各自 timeout，FunASR 的 `total_timeout` 不约束 sleep/完成帧；而运行期对账把登记表内任务永久豁免，没有墙钟上限。
- 根治：(a) FunASR 每次 sleep/recv 前按剩余 deadline 截断、完成帧到达时再核 deadline；(b) 在途登记记录 `started_at`，对账对超过最大墙钟的登记任务也 CAS 到 `failed` 并释放槽位（不依赖外部调用返回）。
- 两处文件不重叠，分两张卡。

### G7 静默降级 / 单实例假设 —— #337 OBS-1、CE-3
- OBS-1：`task_dedup` 读失败 `return None` → 改为上抛，去重失败即请求失败（符合 fail-fast 红线）。并入 G6(b) 同卡（同属任务生命周期子域）。
- CE-3：只在双实例部署下触发，本仓 personal 单实例部署，按设计约束记录，不修；关闭时在 #337 写明「若改双实例须先迁移登记表到 SQLite」。

### G8 通知结清只看已注册通道，不看已声明目标完备性 —— #344 D3
- 根因：通道构造失败即从路由表消失，`已注册 ∩ 已声明` 变小，`{}` 被当合法零目标，`notified_at` 被写死。
- 根治：结清条件改为「每个持久化声明目标都显式返回 True」；声明了但未装配 = 未送达，不写 `notified_at`，留给补发。

### G9 配置校验器 allowlist 手抄、与消费者两套现实 —— #338 全部
- 根因：校验器词表与 `config.get` 读取点独立维护；同一环境变量各处自写解析；默认值各处硬编码。
- 根治：删死 `funasr` 段、补 `send_terms`；增加一条测试从消费者侧收集被读取的键，断言「allowlist == 被读取键」（双向）；`VTA_UPLOADS_ENABLED` 收敛为单一解析函数；CapsWriter 默认 URL 收敛为单一常量（以客户端实际使用的 6006 为准还是 6016 需核对生产配置——见 memory `prod-config-and-asr-facts`）。

### G10 文本处理不识别结构（各自独立算法缺陷）—— #343 F3、F5，#344 D4、D5
- 无共同深层根因，按算法逐个修：末块合并前复核上限；重叠区间先并集再删；B 站链接保留 `p`（白名单式保留查询参数）；Markdown 表格预处理跳过代码围栏。

死代码 7 项随所在模块的根治卡一起删除（#339 的独立清理不在本轮范围）。

## 3. 双顾问咨询

载荷：`~/projects/personal/agent-records/sessions/2611/261130-vta-triage/consult-payload.md`（§1+§2+拆卡草案）。
- Codex：`consult.sh --advisor codex`，报告 `/tmp/vta-consult/codex.md`（已归档至 consult 事件目录）。
- agy neon：`consult.sh --advisor gemini-neon --via agy`。首轮失败（无头模式仍尝试执行命令被自动拒绝，见 §6），原样重试成功，报告 `/tmp/vta-consult/neon2.md`。

### 逐条采纳 / 驳回

| # | 来源 | 意见 | 裁决 | 理由 |
|---|---|---|---|---|
| 1 | 两家 | G6 拆开：FunASR 截止（#344 D2）与任务墙钟（#337 CE-1）不是同一根因 | 采纳 | 修复契约不同，分别成卡 D2、G |
| 2 | 两家 | OBS-1 不该与 CE-3 绑组；Codex：OBS-1 修了也不会降低 CE-2 频率 | 采纳 | OBS-1 单独成卡 H；删去「OBS-1 降低 CE-2 频率」的说法 |
| 3 | agy | CE-1 与 CE-3 同组，考虑以 SQLite 租约替代进程内登记表 | 驳回租约，部分采纳 | 单实例部署下租约是无第二消费者的新机制；但采纳其两条前提：超时后旧执行者只能从运行态 CAS 迁出（不得回写终态/发布结果），并核查 LLM 底层 HTTP 超时以防线程泄漏 |
| 4 | Codex | G 的验收要含「迟到结果不得发布 + 执行容量能回收」 | 采纳 | 写进卡 G 完成条件 |
| 5 | agy | F1 在 `llm.py` 传输出口对 `finish_reason=length` 默认 fail-fast，而非各 processor 各自检查 | 采纳（与 Codex 冲突，见裁决 A） | 传输层有 4+ 消费者，第二消费者成立；「透传后各自记得检查」重演 G1/G2 的靠调用方自律 |
| 6 | Codex | F1 透传 finish_reason，核实各消费者都拒绝截断 | 部分采纳 | 以 #5 为实现，以本条为验收：校对/章节/笔记各一条截断用例 |
| 7 | 两家 | C 拆开：质量门收紧（F1/F2/F4）与确定性算法修复（F3/F5）分卡，独立回滚 | 采纳 | C1、C2 |
| 8 | 两家 | D 拆开：CapsWriter 串写与 FunASR 截止分卡 | 采纳 | D1、D2 |
| 9 | 两家 | A2 在 A1 合并后立即补位，不排到第 6 | 采纳 | §4 优先级 |
| 10 | 两家 | G9「allowlist == 被读取键」全仓扫描测试脆弱/过度设计 | 采纳 | 改为定向测试 + 单一解析函数/常量；agy 提议的 Pydantic schema 驳回（新机制无第二消费者） |
| 11 | agy | G1 用无默认值 keyword-only 参数，签名层面即报错；禁止 worker 回填 | 采纳 | 已写入 A1 锁定决策 |
| 12 | 两家 | CE-2 的迟到写者被拒后不得发误导性失败通知 | 采纳 | A1 要求失败文案明示「被更新代次取代」、不重试 |
| 13 | agy | G8 还要改 router：已声明通道构造失败不得静默消失；区分合法零目标与未送达；多目标部分成功不得重复推送已成功目标 | 采纳 | 写进 F1 卡 |
| 14 | agy | A2 把「按状态判命中」放 `cache_manager.py`，`transcription.py` 只改调用点（零增长棘轮） | 采纳 | 写进 A2 卡 |
| 15 | 两家 | 存量风险：无 `llm_status.json` 的老缓存、旧链接、跨重启持久化队列 | 采纳为验收项 | A1/A2 卡要求执行器核实并在报告写明；不做数据迁移 |
| 16 | agy | E 合并前核实生产配置（funasr 段残留、端口、`VTA_UPLOADS_ENABLED` 写法），否则可能部署即崩 | 采纳 | E 卡前置主脑只读核查（grep 单键，不外泄值） |
| 17 | agy | F2 保留率门槛对短口语段误杀；F4 中文标题夹英文专名误杀；F1 截断后同 max_tokens 重试空转 | 采纳为验收项 | C1 卡加对照用例 |
| 18 | agy | D4 只对 B 站保留 `p`，不影响 YouTube 等平台既有处理 | 采纳 | F2 卡 |
| 19 | agy | OBS-1 fail-fast 后 SQLite `database is locked` 会变 500 | 采纳为核查项，不改方向 | fail-fast 是红线要求；H 卡核实 `busy_timeout` 已配置 |
| 20 | Codex | CE-3 延期前核实实际进程数与滚动重启是否重叠 | 采纳 | 关 #337 前主脑核查部署形态 |

### 裁决 A（F1 截断判定放哪一层）
Codex 主张透传 `finish_reason` 由各处理器判定，agy 主张传输层默认抛截断异常。裁决：采用 agy 方案——`llm.py` 对 `finish_reason == "length"` 抛专用截断异常；既有压缩重试（#329 已有）改为捕获该专用异常类型。理由：让「截断输出被判 GENERATED」在所有消费者上物理不可能，而不是靠每个消费者记得检查；Codex 的「逐消费者验证」保留为验收条件。

### 两家各改变了哪些决策
- Codex：G 卡验收加「迟到结果不得发布、容量回收」；取消固定串行队列改为按释放补位；CE-3 关闭前核查部署形态；删除「OBS-1 降 CE-2 频率」的错误推论。
- agy：F1 下沉到传输层；C/D 各拆两卡；G1 签名级必填；G8 同时改 router；A2 判定函数下沉到 cache_manager；E 合并前核生产配置。

## 4. 分批计划（定稿）

在途实现卡 ≤ 2（本仓上限）。只按产物依赖与文件重叠排串行；P1 优先；一张合并/封存即补一张。

| 卡 | 覆盖 issue | 主要文件 | 依赖 | 验收判据（摘要） |
|---|---|---|---|---|
| A1 代次必填契约 | #340、#345（#342 D1 + N1 + 3 死代码） | cache_manager.py 写 API、variant_isolation.py、llm_ops.py、routes/tasks.py | 无 | 三入口入队 payload 带精确代次；A→B 后旧任务成功/失败/失效写全部被拒且 B 字节不变；None 即抛错 |
| D1 CapsWriter 任务级输出 | #341（+ #344 死标志） | capswriter_client.py、transcriber.py | 无 | 同 stem 双任务各自落盘字节属于各自任务；缺 output base 抛错 |
| A2 读侧精确变体与状态真相 | #346（#342 D3、D4、N2） | cache_manager.get_cache、transcription.py（只改调用点）、view_token_resolver.py | A1（同改 cache_manager.py） | 普通任务通知与查看页同一变体；失败总结不判命中且不交付旧总结 |
| C1 LLM 质量门 | #343 F1、F2、F4 + 2 死代码 | llm/llm.py、summary/speaker_aware/chapters_validation | 视是否需改 llm_ops.py 决定是否等 A1 | length 截断在总结/校对/章节/笔记均被拒；丢正文校对非 FULL；中英混章节被拒，中文含英文专名不误杀 |
| F1 通知结清 | #348（#344 D3） | notifications/router.py、terminal_status.py | 无 | 声明未装配目标不写 notified_at；恢复后补发；已成功目标不重复推送；零目标仍结清 |
| G 任务墙钟 | #350（#337 CE-1） | app.py、api/context.py 登记表 | 无（与 E 同改 context.py，G 先） | 超墙钟登记任务被 CAS 到 failed、槽位释放；迟到结果不得发布/改终态 |
| D2 FunASR 截止 | #347（#344 D2） | funasr_client.py | 无 | t>total_timeout 的完成帧被拒；首轮等待不超过剩余预算 |
| H 去重 fail-fast | #351（#337 OBS-1） | api/services/task_dedup.py | 无 | 读失败上抛不新建任务 |
| C2 文本算法 | #343 F3、F5 | dialog_segmenter.py、text_sanitizer.py | 无 | 末块不超上限；重叠区间按并集删除 |
| F2 链接与渲染 | #349（#344 D4、D5 + wechat 死代码） | notifications/channel.py、wechat.py、rendering/markdown_renderer.py | F1 完成后（同目录，避免冲突） | B 站 `?p=2` 保留；代码围栏内含 `|` 的行缩进不变 |
| E 配置契约 | #338 | api/context.py allowlist、health.py、uploads.py、tasks.py、view_token_resolver.py、capswriter 默认值 | A1、A2、D1、G（文件重叠）；合并前主脑核生产配置 | 死 funasr 段被拒；send_terms 可配置并传到客户端；上传开关单一解析；健康检查与客户端同一默认端点 |

补位顺序：第 1 波 A1 + D1（两张 P1，已派）→ A1 合并即补 A2 → 其余按 C1、F1、G、D2、H、C2、F2、E 顺序补位，遇文件冲突跳过取下一张。

不修并带理由关闭：#337 CE-2（迟到写者被拒是 A1 契约的预期行为，A1 锁回归并修文案）、#337 CE-3（仅双实例触发；核查部署形态后关闭）。

### 拒派记录（Codex 两腿被拒时退回其他池的原文）

| 时间 | 卡 | 命令 | 拒派原文 |
|---|---|---|---|
| 2026-11-30T12:44+08:00 | D1 | `delegate --executor codex-pi-sol ... --dry-run` | `would_refuse:executor_inflight_limit(20/20,pool=codex)` |
| 2026-11-30T12:44+08:00 | D1 | `delegate --executor codex ... --dry-run` | `would_refuse:executor_inflight_limit(20/20,pool=codex)` |
| 2026-11-30T13:20+08:00 | A1 | `delegate resume ... --executor codex-pi-sol --wait` | `executor_inflight_limit(20/20,pool=codex)`；13:2x 预演再次 `would_dispatch:codex-pi-sol`，名额回落后仍按 codex-pi-sol 续派，未退回其他池 |
| 2026-11-30T13:37+08:00 | A1 | `delegate resume ... --executor codex-pi-sol --wait`（第 3 次） | `executor_inflight_limit(20/20,pool=codex)`；按规则 ③ 改 `--class big` 续派（A1、D1 同） |
| 2026-11-30T15:16+08:00 | C1、F1、G | `delegate --executor codex-pi-sol ... --wait`（三张各一条） | 三张均 `executor_inflight_limit(20/20,pool=codex)`；按规则 ③ 改 `--class big` |
| 11-30 16:3x | A1 修复轮（终审 P2 补测试） | `delegate resume dlg-20261130-054742-318796 --executor codex-pi-sol` | `executor_inflight_limit(20/20,pool=codex)`；改 `--class big` 续派 |
| 11-30 16:4x | A1 修复轮（--class big 重派） | `delegate resume dlg-20261130-054742-318796 --class big` | 路由依次被拒 `executor_inflight_limit(20/20,pool=codex)`、`executor_inflight_limit(4/4,pool=glm)`，落 cursor-pi（`dlg-20261130-083022-aa15b9`） |
| 11-30 17:0x | D2（#347） | `delegate --class big --executor codex-pi-sol` | `executor_inflight_limit(20/20,pool=codex)`；改 `--class big` |

## 5. 打回明细

| 卡号 | PR | 轮次 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| A1 | #354 | 1 | Codex 终审（codex-pi-sol 只读，dlg-20261130-070638-4ba369） | 语义：测试设计 | 回归只在入队后换代，未锁「读正文后、入队前换代」窗口，无法防将来改成二次查询 | resume（同执行器补测试） |
| F1 | #358 | 1 | draft CI（gate / quality，run 46379923208） | 实现越过卡面 | 零声明目标时不再调用 notify_task_status，27 个既有用例红；执行器只跑了窄验证 | resume（同执行器 grok-pi） |
| C1 | #356 | 1 | Codex 终审（codex-pi-sol 只读，dlg-20261130-081000-4de42d） | 语义：卡面不变式未全覆盖 | 结构化校对截断后原样重放；拒答判定先于截断守卫；中文默认路径未接章节语言闸；测试未锁这三处 | resume（同执行器 grok-pi） |
| C1 | #356 | 2 | draft CI（gate / quality，run 46387187352） | 实现连带面未覆盖 | 中文章节语言闸接上后，3 个既有用例的假模型返回英文标题而判语言不符；执行器只跑了窄验证 | 待暂停解除后 resume（grok-pi，第 2 轮） |
| D2 | #360 | 1 | Codex 终审（codex-pi-sol 只读，dlg-20261130-103241-bbe82d） | 语义：不变式未全覆盖 + P1 | 关闭连接阶段独立 60s 超时，预算耗尽后仍报成功（P1）；握手/发送/术语探测未受截止线约束；等号边界口径相反；welcome 超时被内层吞；重连首等多 1 秒；测试未锁 | resume（改派 codex-pi-sol） |
| F1 | #358 | 2 | Codex 终审（codex-pi-sol 只读，dlg-20261130-103447-403d33） | 语义：边界状态未区分 | 任务被保留期清理后补发读到 None，被当零目标结清，通知永久丢失；绑定发送器忽略剩余地址致补发后重复推送 | resume（改派 codex-pi-sol） |
| C2 | #364 | 1 | Codex 终审（codex-pi-sol 只读，dlg-20261130-104048-cfb4bb） | 语义：坐标前提不成立 | lower() 扩长字符使敏感词下标与原文错位，误删/误报、URL-only 误替换；长对话丢空白为存量另开 issue | resume（codex-pi-sol） |
| G | #367 | 4 | 远程 gate / quality（run 46406649115） | 漏跑测试目录 + 语义混淆 | 查不到任务行被当墙钟超时，features 两例判 failed；执行器本地只跑 unit/integration | resume（codex-pi-sol） |
| D2 | #360 | 2 | 远程 gate / quality（run 46406548174） | 漏跑测试目录 | integration 7 例替身未跟随 _finalize 新增 deadline 参数；执行器只跑 unit -k funasr | resume（codex-pi-sol） |
| D2 | #360 | 3 | Codex 复审（codex-pi-sol 只读，dlg-20261130-121506-a13d5f） | 语义：库默认行为越线 | websockets 默认压缩致 5 MiB 大帧截止后才写入；术语探测新设 5 秒总上限，重定向场景提前放弃术语；NETRC 与 3.11 取消竞态另开 #368 | resume（升档 codex） |
| G | #367 | 5 | Codex 终审（codex-pi-sol 只读，dlg-20261130-121814-f9844f） | 语义：异常边界 + 围栏覆盖不全 | P1：墙钟扫描写锁异常杀死整个维护协程（本 PR 回归，本卡修）；P1：协调器内部提前写说话人映射/关键信息（存量覆盖不全，拆 #369 后续卡）；P2 读失败与缺行混淆拆 #370 | resume（升档 codex） |
| F1 | #358 | 4 | Codex 复审（codex-pi-sol 只读，dlg-20261130-130711-cd03f6） | 设计：保留策略副作用 | 永久保留有待发通知的任务，跳过快照链接到期，同 URL 重新提交后复用旧 view_token，过期链接复活 | resume（升档 codex），主脑改裁：到期即作废待发通知，记 ERROR 日志 |
| G | #367 | 6 | 完整门禁主审（run 46428240272） | 语义：围栏覆盖不全 | 主审 major 与终审 P1-1 是同一问题：协调器内说话人映射和关键信息两处写入未受墙钟围栏。拆到 #369 的做法挡不住门禁，撤回，并回本 PR 修 | resume（codex） |
| F1 | #358 | 5 | 完整门禁主审（run 46433194730） | 可靠性：异常边界 | inline 通知读任务的异常逃出 deliver_terminal_notification，没有落在既有记录日志并留待发的边界里 | resume（codex-pi-sol） |

## 6. 流程摩擦记录

（进行中，收尾时补全耗时与结论）

- consult.sh 三连拒：`--payload` 须绝对路径；`--payload`/`--out` 不得位于任何主 checkout（含私有 agent-records 仓），只能放 /tmp 或 linked worktree——简报未提，耗 3 轮。delegate 卡文件却允许放 agent-records 主 checkout，两工具口径不一致。
- agy neon 首轮：载荷首行已写「只基于载荷作答、不要执行命令」，无头 agy 仍尝试调用 command 工具被自动拒绝、exit 1；原样重试成功。简报的首行约束不足以保证一次成功。
- R1 只读卡用 `--class big` 被路由到 grok-pi，与盯守「优先烧 Codex」意图冲突，盯守中途纠偏（之后全部显式 `--executor codex-pi-sol`）。
- A1 首发卡写了 `Scope-Globs: tests/**`，导致并行 D1 被 `scope_conflict_active_dispatch` 拒派；停掉 A1 重派时又被 `issue_conflict_active_dispatch` 拒（died 派发仍持有 issue 认领），需先 `delegate seal --decision died`，封存本身耗时 >2 分钟。教训：并行卡的测试范围必须逐文件列出，不能用 `tests/**`。
- Codex 池 20/20 满额，12:44–13:37 三次拒派；派发准备阶段本身 10–15 分钟，预演显示有名额、正式派时名额已被抢走。A1 最终以 `--class big` 续派、路由当时挑到 codex-pi-sol（`dlg-20261130-054742-318796`）；D1 以 `--class big` 落到 glm-pi（`dlg-20261130-055819-43e931`）。
- D1 另踩两坑：Memory-Refs 引用的记忆 `prod-config-and-asr-facts` 正文含 `/tmp/...` 路径，触发 `CARD-TMP-UNDER-PRIVATETMP` 拒派（卡面本身无 /tmp）；失败派发残留同名工作树，重派报 `worktree_exists`，需换名。
- `delegate resume --wait` 只返回派发信封不阻塞，需另跑信封里的 `wait_command` 才能等到终态。
- 简报要求终审用 `delegate --executor codex`，但 review 卡为只读执行档，delegate 拒绝：`readonly exec profile requires a PI-harness executor, got: codex`。改用同额度池的 `--executor codex-pi-sol`。简报与工具约束冲突。
- review 卡须写 review-discipline 绝对路径指针（`CARD-LINT-DOWNGRADED`），card check 不报、派发时才报。
- A1 执行中 4 次范围申请：seq1 测试跟随（批）、seq2 说话人映射扩面（拒，另建 #353）、seq3 硬预算 700→950（批，测试跟随机械改动）、seq4 通知 outbox 测试夹具（批）。卡面低估了「必填参数」对既有测试替身的连带面（`test_cache_manager.py` 50+ 处）。
- accept_precheck 两维 unknown：`red_on_base` 因 `.venv` 为 Python 3.11、分片脚本用 3.12；`verify_on_merged_main` 因 gate 日志无已测证据行。均为工具/仓配置问题，红验改由终审核对。
- F1、G 两张卡的 `Scope-Globs`/「允许」行点名了 `cache_manager.py`，`card_scope_named_path_unauthorized` 拒派；G 与 F1 共用同一份共享资源清单也触发范围冲突。改成 G 自带新清单 `inventory-inflight.md`。
- G 执行中被行数棘轮挡住（`context.py` 2126 行已超 1500 行硬上限）。卡内申请改 `.file-size-exceptions.json` 被工具拒：`scope_approve_file_size_exception_refused`（#6939，例外须先单独合入主干）。主脑另开一行配置 PR #357 合入（`4dadfcf1`），再续派 G。教训：卡面若预知要改超限文件，先合例外再派卡。
- F1 要给生产 SQLite 加列 `channel_sent`，属于数据迁移，已用提问工具征得用户同意（11-30）。
- 预演 `delegate resume --dry-run` 卡 20 分钟无输出，后查明是全局归档协调锁排队：16:15 前后一个他会话的 resume（pid 2139660）持锁 23 分钟以上，以约 200 MB/s 反复读 3575 个派发目录；约 70 个 seal/resume/派发进程排队，本仓 A1 修复轮、G 续派、D1/C1 终审都被卡住，已交回的卡也封存不了。已在 agent-config#8627 补证据。盯守提的「交回后尽快封存」在这种情况下主脑做不到。
- C1 执行器推送时 `ssh.github.com:443` 超时，`branch_publish_failed`；执行器自行重推成功，PR #356 正常。

- 批复 G 范围申请 seq3 时文件名凭报错里的用例名猜成 `test_task_queue_webhooks.py`，实际在 `tests/unit/test_runtime_lifecycle.py`；scope-approve 同一 seq 只能批一次（`seq 已记录：3`），无法更正，只能等执行器再提新 seq。教训：批复前先 `git grep` 核实路径。- G 第二次被行数检查拦：`tests/unit/test_runtime_lifecycle.py` 2936 行（硬上限 2500、未登记例外），G 改动净减 2 行也不放行（`2936 -> 2934 (hard limit 2500)`）。主脑另开 PR #361 登记零增长上限并合入（`50214086`）。这类「已超限却未登记」的文件，任何改动都会撞闸，卡面应预查改动文件是否在例外清单。
- C1 修复轮执行器已推送 `82343bcf`，但 delegate 封账时 fetch `origin/main` 失败（`frozen_main_tip_missing`），`SEAL_FAILED`；重跑 wait_command 重新封账。
- 记分卡工具连续 4 次参数拒绝（证据须 `kind:value`、豁免维度仅限四项、`--rework-trigger` 必填、`--decisions-ref` 必填），每次只报第一个错。
- 11-30 约 17:30，主管通知：全机集中修 agent-config#8627，暂停新派卡、续修、终审；在跑的卡、验收、CI、合并照常。暂停时在途：H（dlg-20261130-092625-778388）、C2（dlg-20261130-092624-27a61b）。待终审：C1（#356，head 82343bcf）、D2（#360，c07fa096）、F1（#358，bc8fe657，draft CI 绿）。待续修：G（例外 #361 已合入）。待派：A2（等 G）、F2（等 F1）、E（最后）、#353。

- F1 终审 P3：升级后不会回放历史上被 D3 错误结清的通知（旧行保留 notified_at）。personal 档接受不追溯：旧记录无法证明哪些目标已成功，批量清空会引入重复或过期通知。

- 摩擦：执行器多次只跑窄验证（unit 子集），漏掉 tests/features 与 tests/integration 中的替身，导致远程 gate 红后多一轮续修（G、D2、F1 各一次）。后续卡的验证命令应显式写 `tests/unit tests/integration tests/features` 全量。
- 摩擦：封账行数闸以原卡基线比较，不认主干已合入的 .file-size-exceptions.json ceiling，G 被误判 file_size_gate=failed。

- 决策：G 终审 P1-1（协调器内部写点绕过墙钟围栏）拆到 #369，等 #367 合并后另派一张卡。理由：这是 #367 之前就存在的覆盖缺口，不是本 PR 引入的回归；修它要动协调器内部的写入点，超出原卡范围；#367 的改动量也已超出预算。

- 决策：F1 保留期策略改为「到期清理时作废未结清通知，并记 NOTIFY-ABANDONED-RETENTION ERROR 日志」，不再永久保留任务。理由：通知超过保留期（默认 180 天）就失去时效；不伪造已送达记录；公开链接到期语义保持不变。

- 决策更正：撤回「G 终审 P1-1 拆到 #369」的决定。完整门禁主审就这一条拒绝合并，拆出去 #367 合不进主干，所以并回本 PR 修。教训：拆后续卡前要先估计 primary 门禁会不会照样拒，终审 P1 级的问题基本拆不出去。

- 摩擦：只读终审（codex-pi-sol）和完整门禁主审的关注点不一致。G、F1 都是终审通过或主脑读 diff 验收之后，又被 primary 门禁拦下。primary 只在 ready 后才跑，每被拒一次就多一轮「续修→草稿 CI→ready→门禁」，大约 40–60 分钟。可考虑在终审卡里加一条「按 primary 主审视角自查」，或终审前先对草稿触发一次 primary。

### 决策：#349 死代码项移入 E 卡（2026-11-30 14:48）

F2 dry-run 两次报 `scope_conflict_active_dispatch`：在途 A2（dlg-20261130-143254-60c4af）的 Scope-Globs 覆盖 `tests/unit/**` 和 `tests/integration/**`。F2 的回归测试改放 `tests/features/test_notify_url_markdown_f2.py`；删除 WeChat `_get_status_emoji` 必须同时改 `tests/unit/test_notification_router.py`，所以这一项移到 E 卡（第 5 项）。E 也改 `wechat.py`，等 A2、F2 都合并后再派。

### 进度（14:48）

- G #367 已合并（2f0035eb18d88b09ff45d3fb57933f4fa80677ff），主干 quality-main 46438515586、deploy 46438516489 均 success；#369 已关闭。
- F1 #358 经 F1b（dlg-20261130-140528-035b76，提交 4a1f25c199c596d6de3fbeeac8f9875841b2482d，主脑代推）后门禁全绿，已合并（89189c1f2a96a5145e314f489398375db97de21a），quality-main 46441049796、deploy 46441050531 均 success。
- A2 已派（dlg-20261130-143254-60c4af），scope seq1 已批。F2 已派。

### 进度（15:30）

- A2 #371 已合并（83552dee2c16b58843527ffc15e4274c705b7c67）。主干 quality-main 46444978893 第 1 次尝试失败：`tests/unit/test_funasr_deadline.py::test_large_upload_write_starts_before_deadline` 实测 0.212s 超出 0.2s 预算；A2 对 transcriber 零改动。`--failed` 重跑 attempt 2 通过，deploy 46444979410 success。偶发计时测试另开 #373 跟进，本轮不修。
- F2 #372 已合并（23e2467f03742bfb330983c066d2adcf11838c74），quality-main 46449477243、deploy 46449478276 均 success。草稿阶段的 `gate / gate (draft)` 失败原因为门禁系统源码拉取失败（SOURCE-CLIENT-FAILED），ready 后的完整门禁（含 quality、primary）全绿。
- E 已派（基线 23e2467f），含自 #349 移入的 WeChat `_get_status_emoji` 死代码项。

### 摩擦：在途卡宽 Scope-Globs 迫使后续卡改放测试位置

A2 卡写了 `tests/unit/** tests/integration/**`，在途期间任何并行卡只要动这两个目录都会被 `scope_conflict_active_dispatch` 拒派。F2 只能把回归测试放到 `tests/features/`，并把需要改 `tests/unit/` 的死代码项移到 E。教训：实现卡的测试 glob 写到具体文件或子目录，不要整目录占用。

### 进度（12-01 00:4x）：全部卡合并

- E #374：完整门禁主审（run 46456462356）拒合，blocker `test_integrity.removed_wechat_status_emoji_coverage`：删 WeChat 死方法时连带删掉了生产仍在用的状态表情映射断言。codex-pi-sol 续修第 1 轮（dlg-20261130-161252-c5e7f3）把 17 条映射改挂共享函数 `channel._get_status_emoji`，并补走 WeChat `notify_task_status` 真实入口的断言；本地三目录 4626 通过。门禁全绿后合并（cddb37eca30f73ea137912ec1692244b157e3f5b），主干 quality-main 46464531468、deploy 46464532028 均 success。卡累计 263 行超硬预算 200，超出部分为主审要求恢复的测试覆盖，主脑接受。
- 关闭 issue（附修复 PR）：#340 #345（#354）、#341（#355）、#351（#363）、#347（#360）、#348（#358）、#350（#367）、#346（#371）；父单 #342 #343 #344 #337。#349（#372）、#338（#374）由 Fixes 自动关闭。
- #337 CE-3 关闭前只读核对生产 n305：单容器 video-transcript-api，容器内仅 `uv run` 外壳 + 1 个 `main.py --start` 进程，无多 worker。

### 本轮新开、未修（跟进项）

| issue | 内容 | 来源 |
|---|---|---|
| #353 | 说话人映射 speaker_mapping.json 写入未绑定缓存代次 | A1 范围申请 seq2 拒绝后另建 |
| #366 | 长对话拆分丢失句间空白 | C2 终审 |
| #368 | FunASR 术语探测读 NETRC；py3.11 wait_for 吞取消 | D2 复审 |
| #370 | get_task_by_id 把读失败和缺行混为 None | G 终审 |
| #373 | test_funasr_deadline 大文件写入计时断言偶发超时 | A2 合并后主干 quality-main 46444978893 attempt 1 |

### 摩擦：门禁主审与卡面「删死代码」口径不一致

卡面要求「删死方法及只为它写的对比断言」，执行器把整组映射用例一起删了；主审判为测试完整性 blocker。教训：删死代码的卡要写明「被删方法的测试若描述的是仍在用的行为，改挂到现存实现，不得删减断言条目」。
