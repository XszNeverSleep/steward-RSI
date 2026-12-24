# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

分层 Personal Agent 研究平台：Steward + Financial/Health 子 Agent + Verifier + RSI Optimizer（tclaude 无人值守改代码，模型固定 `claude-hy4[1m]`；`optimization/backends/codex_cli.py` 是预留后端）。当前是研究型原型，运行数据用 JSONL、配置/声明用 YAML，外部模型走 tokenlink 的 OpenAI 兼容接口。RSI 只迭代 Agent 系统（代码、prompt、协作、记忆机制），不训练或微调模型。

先读这些文档，不要凭记忆猜产品行为：

- `docs/PRD.md` — 产品目标与阶段
- `docs/ARCHITECTURE.md` — 目录职责、依赖方向、协议、多模态、待决问题
- `docs/adr/0001-initial-decisions.md` — 已冻结的初始技术决策
- `docs/大内总管_垂类Agent原子能力定义_v5.md` — 产品侧 13 个原子能力定义
- `docs/大内总管_能力Case集_v2.md` — 278 条示例用例与判定规则
- `docs/大内总管_Case扩充数据集.xlsx` — 旧版扩充数据（1668 条），已被 `benchmarks/datasets/cases_v5` 取代
- `docs/plans/Verifier与Optimizer闭环实施计划.md` — RSI 闭环（Verifier / Optimizer / 版本中心 / 数据审计）的设计依据与已定决策

## 常用命令

```bash
uv sync
uv run pytest                                   # 全部测试；跳过 live 用 -m "not live"
uv run pytest tests/regression/financial -q -m "not live"
uv run pytest tests/regression/financial/test_f2_health_diagnosis.py -q -m "not live"
uv run pytest "tests/regression/financial/test_f2_health_diagnosis.py::test_agent_full_diagnosis_success" -q
uv run pytest tests/regression/financial -m live   # 真实调 hy4-flash，约 2–3 分钟
uv run ruff check .
uv run lint-imports
uv run agent --help                             # 只有 run / console / testbench / rsi 四个子命令
uv run agent console --port 8766 --open         # Steward 控制台（聊天 + 答题卡 + 调用链 + 记忆）
uv run agent testbench --port 8765              # RSI 测试台（批跑 + Verifier + Optimizer + 版本中心）
uv run agent rsi --iterations 1 --batch 64      # RSI 自动迭代（抽样 → Verifier → tclaude 改代码 → 提升才提交）
uv run agent run steward "我有 20 万闲钱怎么理财"  # 一次性跑某个 Agent
scripts/start_services.sh [start|status|stop]   # DevCloud 部署：80/443 网关 + 介绍页/控制台/测试台/手机上传（见 README §3）
.venv/bin/python scripts/gateway_auth.py list   # DevCloud 网关账号管理（add/passwd/admin/unadmin/remove）
```

- CI 目前只跑 `uv run lint-imports`；`pytest` / `ruff` 需要本地跑。确定性测试跑完约 60s。
- `live` 测试从 `.env` 的 `TOKENLINK_API_KEY` 读取凭证；`.env` 已被 gitignore。
- tokenlink 与模型绑定在 `configs/models.yaml`：`sub_agent` → `hy4-flash`；`steward` / `judge` / `verifier` → `hy4`。Optimizer 不走 tokenlink，而是调用本机已登录的 `tclaude`，模型固定为 tclaude 网关的 `claude-hy4[1m]`（`configs/models.yaml` 里的 `optimizer` 角色已不再使用）。各 provider 的 key 由 `cli/wiring._load_provider_keys` 从 `.env` 补进进程，不会静默降级到别的 key。
- 控制台和测试台都只绑 `127.0.0.1`。线上部署在 DevCloud：`scripts/devcloud_gateway.py` 在 80/443 做 HTTPS、登录（`gateway_auth.py`，账号库 `artifacts/personal-console/accounts.sqlite3`）和路径分发（`/console/` → 8766、`/testbench/` → 8765、`/devices/` + `/health/api/v1/*` → 8767、`/` → 介绍页 8080）。旧的 Mac 局域网入口（`cli/intranet_gateway.py` / `unified_site.py` / `account_console.py` / `lan*.py`）代码仍在，但已不再部署。
- 如果 `uv` 不在 PATH，按 `README.md` 设置本机 conda 环境的 PATH。

## 架构约束

**依赖方向由 `.importlinter` 强制**：

```text
cli
optimization
evaluation
verification | agents        (siblings, must not import each other)
runtime
contracts
```

- `agents.steward`、`agents.financial`、`agents.health` 三者互不导入；Steward 只能通过 `AgentRegistry` 和 `Agent` 协议调用子 Agent。
- `contracts/` 是最底层，不能导入其他 `personal_agent` 模块。
- `runtime/` 不能导入具体 Agent。
- 能力分支不要顺手改 `contracts/`、`runtime/`、`cli/`、`agents/base.py`、`configs/`；这些属于共享层，按 `.github/CODEOWNERS` 需要双方评审，应单独开 `shared/<topic>` 分支。

**当前实现状态**：`contracts/` 是真实的 Pydantic 模型，但仍是 DRAFT。共享运行时已可用：`OpenAICompatClient`、`runtime.models.routing.RoleRoutedClient`（按 role 选 provider）、`runtime.models.client.ThinkingModelClient`（单轮统一思考开关）、`runtime.models.recording`（模型/工具原文日志）、`runtime.prompts`（严格的 `{{var}}` 模板加载与哈希）、`runtime.storage.EncryptedJsonStore`（AES-GCM SQLite）、`ExecutionContext.child()`、`runtime.context.budget.BudgetTracker`（carve 不超过父级剩余、子级扣费回流父级）、`runtime.tracing.tracer.EventTracer`、`JsonlSink`、`AgentRegistry`、`agents.base.load_capabilities/load_stages`、`cli/wiring` 与 `cli/console`。RSI 闭环（Verifier / Optimizer / 版本中心 / 自动迭代）已经可用，但通过率噪音大、判定没有防退化门槛，见下文“RSI 闭环”；仍是 stub 的有：`verification/verifier.py` 里的通用 `Verifier` 协议、`ToolExecutor`、`UserProfileStore`、`runtime.models.replay`（金融用自己的 `RetryingToolExecutor`）。写 Agent 时只通过 `ctx.models` / `ctx.tools` / `ctx.tracer` / `ctx.budget` 访问外部世界，不要绕过它们。

### 代码地图

```text
src/personal_agent/
├── contracts/        Pydantic 契约（agent / trace / verification / optimization …，DRAFT）
├── runtime/          models（路由、思考开关、原文日志）· prompts · storage（加密）· context · tracing · media · tools
├── agents/
│   ├── steward/      路由、并行调度、追问、记忆、汇总；prompts/route|coordinate|chat.md
│   ├── financial/    F1–F7 原子能力 + orchestrator（LangGraph）
│   └── health/       HealthService、tools、storage；prompts/plan*.md、reply*.md、intent_guard.md（模板化）
├── verification/     case_verifier（确定性判分）· episode / account_episode / user_episode（逐样本 HY4 判分）
│                     · summary（batch + 全轮总结）· grouping（用户对话分组）· attribution/modules
├── evaluation/       testbench/（批跑 runner、Steward 适配器、fixtures（样本预置状态）、版本 worker、数据审计、用户对话、前端）
│                     · versions（版本中心）· candidate_gate（候选门禁）· gitops
├── optimization/     optimizer（测试台内的任务编排）· rsi_loop（自动迭代一轮）· spec_builder · triage · guards · workspace · report
│                     · backends/tclaude（tclaude + HY4 在 worktree 里改代码）· prompts/tclaude.md
└── cli/              wiring · console/（Steward 控制台 + 账号控制台）· testbench_app/state/wiring · commands/rsi
                      · agent_worker（指定版本的子进程）· accounts / account_console / account_reviews
                      · phone_upload（手机健康数据接收）· lan / lan_viewer / intranet_gateway / unified_site（旧局域网入口，已不部署）
```

数据集在 `benchmarks/datasets/cases_v{2,4,5}.jsonl`。**`cases_v5` 是当前版本**（由 `audit.py` 从 v4 生成，RSI 和测试台的默认数据集）：1458 条训练（`optimizer_visible`）+ 352 条验收（`acceptance_only`），配 `*.audit.json` / `*.meta.json` 和 `media/` 图片。`cases_v2` 是 Excel 原样导入的源数据（`repair` 的默认来源），`cases_v4` 是已冻结的审定版本，都只作留档，不要再往里加数据；未审定的 `cases_v3` 已删除。

## RSI 闭环（Verifier → Optimizer → 版本）

入口是 RSI 测试台 `uv run agent testbench --port 8765`（组合根 `cli/testbench_app.py`）。顶栏「重启服务」会原地重启测试台和本机控制台（`os.execv`，PID 不变），控制台地址默认 `http://127.0.0.1:8766`、可用 `PA_CONSOLE_URL` 覆盖；控制台有对话进行中时跳过控制台重启，其他服务状态不受影响。流程：

1. **批跑**：`evaluation/testbench/runner.RunManager` 用 `steward_adapter` 走生产 Steward → Health/Financial 链路，每个样本用隔离的档案和记忆（`cli/testbench_wiring.py`）。指定版本时由 `version_worker` 起子进程 `cli/agent_worker.py`，只把该版本的代码放进 `PYTHONPATH`；Verifier 和 Gate 不在 worker 里跑。
2. **Verifier**：`verification/episode.py` 先做确定性检查，再用 `verifier` 角色（hy4）逐样本判分，结果分为追问通过 / 回答通过 / 失败 / 待定 / 待补充；待补充的样本补完信息后可以续跑。`summary.py` 先按 batch 诊断，再汇总全轮（以不足为主，保留少量成功对照）。用户真实对话由 `conversations.py` + `grouping.py` 切成问题级 episode，经 `user_episode.py` 判分。
3. **Optimizer**：`optimization/optimizer.OptimizerService.start()` 只接受训练集或获准留存的用户样本的总结。全轮优化要求未筛选、完整执行的训练运行。流程是 `triage` 选失败簇 → `spec_builder` 生成规格和证据包 → `workspace` 在 `PA_WORKTREE_DIR`（默认 `<repo>/../.steward-rsi-worktrees`）下按已批准版本开 worktree → `backends/tclaude` 在 worktree 里跑 `tclaude -p --model claude-hy4[1m]`：只开 Read/Grep/Glob/Edit/Write，禁 Bash/网络/MCP/子 Agent；用 `--settings` 的 deny 规则禁止编辑 forbidden 路径、禁止读取 `benchmarks/` `data/` `artifacts/` `.env`；子进程环境去掉 `TOKENLINK*` / `HEALTH_*` 等密钥；运行结果里出现非 HY4 的模型直接判失败；每次运行前 `git reset --hard` 还原到基线 → `guards.check_diff` 按 `configs/optimization_scope.yaml` 检查路径范围、密钥、模型参数和受保护符号 → 跑 unit / regression / integration → 定向回归 + 完整训练回归 → `evaluation/candidate_gate` → `report` 生成修改清单和流程图。
   - 证据里的每个失败样例除调用链外还有 `execution`：实际执行的 capability（如 F7）与关键 span/tool 事件（工具调用、加载了哪只股票、哪一步结束）；tclaude 先据此判断问题出在抽取、执行还是表达。
   - 单簇任务在提交候选前先跑一次自动测试；失败时把失败套件与尾部摘要作为 `test_feedback` 回喂给 tclaude 重试（`_generate` 的 `verify` 参数；`configs/optimization_scope.yaml` 的 `limits.test_feedback` 可关闭），最多受 `max_iterations` 约束。全轮任务不做逐簇测试，只在合并后跑一次。
   - tclaude 在 worktree 里启动时会把**该提交的 `CLAUDE.md` 自动加载进上下文**（已实测：禁止它读文件也能复述其中内容），所以 `prompts/tclaude.md` 不需要、也不应该再让它花一次读取去读 CLAUDE.md。它看到的是基线提交里的版本，工作区未提交的 CLAUDE.md 改动对它不可见。
   - 单次 tclaude 调用有超时（`model_call_timeout_s`，默认 1800s）；超时会 `killpg` 杀掉整个进程组（`tclaude` 是 shell/node 包装，只杀直接子进程会留下孙进程占住 stdout）。每次调用的完整 stream-json 写到 `artifacts/testbench/rsi/loop/<loop>-r<轮>-a<次>.tclaude.log`，排查“它到底读了什么、改了什么”看这里。
4. **决定**：候选停在测试台，由人在弹窗里选择实验更新 / 正式更新 / 保持 / 丢弃。`evaluation/versions.VersionCenter` 维护版本：首次启动把当前工作区存成 `v0`（git ref `refs/rsi/versions/v0`），之后可以回滚到任意已批准版本。

### 自动迭代 `uv run agent rsi`

`optimization/rsi_loop.RSILoop.iterate()` 把上面的流程做成一轮自动迭代，循环执行就是 RSI：

- **抽样**：每轮用 `--seed`（默认随机并打印）从训练集重新随机抽 `--batch`（默认 64）条，同 seed 可复现。验收样本永远抽不到；`EXCLUDED_ABILITIES`（目前是 R1 定时触发器）也不抽——产品没有实现的能力，改代码永远过不了，只会浪费批次名额、误导 Optimizer。
- **基线**：以版本中心当前的 `experimental` 指针为父版本跑一遍，判分关思考（Agent 与 Verifier 都不带推理）。
- **生成**：取最大的 6 个可优化问题簇压成证据包（48KB 上限）交给 tclaude；守卫和自动测试都通过后才登记成候选版本。
- **比较**：候选在**同一批**样本上再跑一遍，只在两边都有有效判定的样本上比通过数。某条样本只要出现过模型调用失败（如 429）就整条重试；重试仍失败记为基础设施错误，不计入对比。
- **提交**：候选通过数**严格多于**基线才提交到 `rsi/auto-<loop_id>` 分支，并把 `experimental` 指针挪过去；`approved` 始终要人工确认。每轮结果追加到 `artifacts/testbench/rsi/loop/<loop_id>.jsonl`。
- 并发固定为 8 条样本、2 个判分：tokenlink 在 16 并发时对 64 条里的一半返回 429，8 能留出余量。

**已知局限（改之前先知道）**：

- 判定只看“通过数变多”，**不拦单条退化**——候选修好 2 条、弄坏 1 条也会被提交。要加防退化门槛需改 `RSILoop.iterate` 的比较逻辑。
- 同一条样本多次运行结论会有波动（约 ±3/64），单轮 +1 的提升在噪音范围内，不要据此下结论。
- RSI 用**版本中心登记的那个版本**的代码起子进程跑评测。工作区里新改的代码（包括评测装置本身）不会自动生效：改完 Agent 或 testbench 后，要先把当前 HEAD 登记成新版本并移动 `experimental` 指针，否则下一轮跑的还是旧代码。

不可破的规则：

- Optimizer 只改 Agent 系统（`src/personal_agent/agents/**`，部分 runtime 目录需要完整回归）；`verification/`、`evaluation/`、`optimization/`、`cli/`、`runtime/models|storage`、`tests/`、`benchmarks/`、`configs/`、`.env*` 都在 `forbidden` 里。修改 `optimization_scope.yaml` 本身也属于人工维护。
- 不训练、不改模型和推理参数：守卫会拦截 diff 里出现的 `temperature` / `reasoning_effort` / `max_tokens` / `thinking_enabled` / `model_id` 赋值。
- 352 条 `access=acceptance_only` 的验收样本不进 Verifier 证据、RSI 任务包或 Optimizer，也不能生成 RSI 任务包。**没有独立的验收入口**：正式版（`approved`）只看完整训练回归是否全部通过；数据修复只走 `evaluation/testbench/audit.py` 生成新的不可变版本，不能改进行中轮次的分母或参考答案。
- 运行列表按 `origin`（`manual` / `optimizer`）分组，Optimizer 自己发起的回归不能混进人工训练评测。

### 人工审定闭环（真实对话 → Verify → 迭代目标 → Optimizer → 决定）

自动迭代 `agent rsi` 全程无人；人工审定走另一条路，入口是测试台左栏带计数的「用户对话审定」和顶栏的「对话审定」（`static/admin.js`，全屏三栏面板，地址带 `#admin` 可直达）。三个人工关口：审定 Verify 结论、审定迭代目标、看 diff 决定。

- **对话记录**（`cli/conversation_log.py`）：控制台（8766）和局域网账号控制台的每一轮都写进加密库 `artifacts/conversation-log/log.sqlite3`（密钥复用 `HEALTH_ENCRYPTION_KEY`，没配就不记录并在启动时打印）。钩子在 `ConsoleRuntime.run_turn`，账号控制台的 `AccountRuntime` 继承它，两边都覆盖到。**不提示用户**（用户决定）。
- **问题单元**：一条用户消息加它的回复为一个单元；本轮带 `ask_id`，或 Steward 判定意图是 `answer` / `cancel`，就并入当前单元，换题才开新单元。确定性规则，不调模型分组。每条 outcome 同时保存当轮的 `data.tables`（每表最多 4 张、120 行、12 列，单元格截断），审定页可以展开表核对 Agent 当时实际用的数值。
- **步骤级调用链**：每轮把控制台调用链面板用的那份事件流压缩成 `outcome.call_chain`（路由意图与分步、交给子 Agent 的指令、工具事件、各段耗时、每个领域的结果、本轮后的记忆视图；上限 80 步）。完整 prompt 和模型原文**不**进日志。判分输入 `final.call_chain` 就是这份，`prompts/user_episode.md` 写了怎么用它归因。
- **判分与改判**（`evaluation/testbench/admin_review.py`）：逐单元跑 `verify_user_episode`，审定单加密存在同一个库（`owner=admin`、`kind=review`）。判分调用统一带 `reasoning_effort="no_think"`（hy4 不关思考会把输出预算花在推理上、返回空 JSON，判成待定），单条 180s 超时。测试台重启后 `recover()` 会续判停在 `judging` 的审定单。页面每 6 秒自动刷新，新聊的内容会自己出现。页面按「通过/未通过 · 问题出在X」加逐项理由展示；调用链按事件类型翻成中文并给摘要（路由意图、交接指令、模型调用、行情加载/计算、反思、各阶段耗时），不再直接打印 JSON。人工可改判、改责任模块、写备注、决定是否纳入；改判会追加一条 `method="human"` 的检查，`summarize_batch` 的聚类键和 `top_checks` 直接带上人的判断。责任模块复用 `verification/attribution/modules.MODULES`，不另写一份措辞。
- **迭代目标**：纳入的单元经 `summarize_batch(source="user")` 聚类，人工给每个簇写的改进目标按 `narrative.issues` 放进 summary，经现成的 `evidence_pack` 带给 tclaude；证据样例额外挂上调用链。簇的能力优先取调用链里实际执行的 `step_finished.capability`（如 F7），`context_files` 会先把该能力自己的目录（`financial/market`）放进上下文，避免整域按字母序被 f1/f2 模板占满。「预览发给 Optimizer 的内容」调 `OptimizerService.preview`，和真正启动走同一条 `_prepare`。
- **Optimizer 人工模式**：`start({"review_id": …})` → `human_review=True`，不跑定向回归和完整训练回归，但**会把本次审定的对话在父版本与候选版本上各重放一遍**（`AdminReview.replay`，经版本 worker 的 `chat_turn`，同一个判分）作为对比基线。**重放基线以人工结论为准**：`replay` 行带上 `human_verdict`，`candidate_gate.targeted_result` 先取人工结论再取重放判分，所以“机器原判通过、人工判失败”的对话在候选上重放判通过才算修复，重放后仍失败则记为仍失败；人工判通过的对话重放失败仍算退化。驳回后可带 `feedback` 重试，原话进 `evidence.reviewer_feedback`。
- **门禁**（`candidate_gate.evaluate(human_review=True)`）：`experimental_ok` 只看守卫、自动测试、有重放基线、且**没有把原本通过的对话改坏**；没有重放基线一律不允许更新实验版。`release_ok` 恒为 False，正式版仍要完整训练回归。切版本仍走原有的 diff 弹窗确认，回滚入口也在审定页右栏。
- 接口在 `/api/admin/*`（已列入 `server.py` 的 `SENSITIVE`，POST 需同源 Origin）。局域网管理员经 `lan_viewer` 反代可用，普通成员访问不到。

### 样本的前置状态（`evaluation/testbench/fixtures.py`）

数据集里很多样本的开头带方括号说明，例如 `[账本 L1]"这个月结余多少？"`、`[档案：月收入 15000，月支出 9800]…`、`[上文：助手已追问月收入]…`。这些描述的是**回答之前就已经存在的状态**，评测时必须真的把状态建好，否则样本必然失败。`parse_fixture` 在每条样本开始时解析这段：

- `[账本…]` → 预置账本，经 `constraints["ledger"]` 传给金融 Agent（`[账本 L1]` 是用例集里定义的固定示例账本：收入 12000、支出 8700）。
- `[档案：…]` → 健康档案字段、金融记忆事实（月收入/月支出等）、带日期的风险测评结果。
- `[上文：…]` → 作为前序对话写入会话历史；如果上文是“助手已追问…”，会先用家族的基础问题真实地问一遍，再把本条样本的话当作回答提交。
- 识别不了的方括号内容**不会丢弃**，改成“（补充：…）”保留在输入里。

Steward 透传账本等调用方状态（`agents/steward/adapters.SEED_KEYS`），和 `profile` 是同一套约定。每条样本仍然从**空记忆、空档案**开始，只有方括号里写明的状态会被预置。控制台手动输入这些方括号**不会**触发预置，只有测试台会。

运行数据位置（都在 gitignore 的 `artifacts/` 下）：

```text
artifacts/testbench/runs/           批跑记录与 Verifier 结果（manifest.json / results.jsonl / verifier_summary.json）
artifacts/testbench/optimizer/      Optimizer 任务（t-xxxxxxxx.json）
artifacts/testbench/versions/       版本中心状态 state.json
artifacts/testbench/conversations/  用户对话与 episode
artifacts/testbench/rsi/            RSI brief；rsi/loop/ 下是每轮记录与 tclaude 运行日志
artifacts/testbench/calibration_audit.jsonl  记忆/档案人工校准审计
artifacts/personal-console/         账号库 accounts.sqlite3
artifacts/devcloud/                 DevCloud 网关的自签 CA 与证书
artifacts/lan/、artifacts/lan-viewer/  旧局域网入口的证书与状态
artifacts/logs/                     各服务日志（scripts/start_services.sh 写入）
artifacts/traces/<trace_id>.calls.jsonl  每次模型调用的完整 prompt 与原文（`agent run` / console 排障看这里）
```

## 产品契约与仓库契约的差异

产品统一返回是 `{status, data, safety_level, explanation, sub_function}`，但 `AgentResult` 目前没有这些字段。当前约定：

- 产品字段全部放进 `AgentResult.structured_output`。
- 产品 `need_info` → `AgentStatus.NEEDS_INPUT`，并填 `ClarificationRequest`。
- 产品 `safety_confirm` → `AgentStatus.NEEDS_INPUT` + `structured_output.status="safety_confirm"`，`safety_level="L3"`。
- 产品 `success` → `AgentStatus.SUCCESS`；`fail` / 技术错误 → `AgentStatus.FAILED`；预算耗尽 → `AgentStatus.BLOCKED`。

这是临时映射；以后冻结 `contracts/` 时再统一，不要在能力分支里单方面改契约。

## 目录所有权与分支

- Financial：`src/personal_agent/agents/financial/`、`tests/regression/financial/`、`benchmarks/financial/`、`data/mock/financial/`（CODEOWNERS `@XszNeverSleep`）。
- Health：对应路径（CODEOWNERS `@hikakaaaa`）。
- 共享面：`contracts/`、`runtime/`、`agents/base.py`、`agents/registry.py`、`cli/`、`configs/`、`.importlinter`、`pyproject.toml`、`docs/`，需要双方评审。
- 分支：`fin/<capability>`、`health/<capability>`、`shared/<topic>`；`main` 只接受人工合并。
- 每个能力单独一个测试文件；功能代码放在该能力的独立目录里，例如 `agents/financial/diagnosis/`。不要为每个能力散落一堆小文件。

## 当前开发状态（2026-12-08，基线版本）

**当前开发分支是 `steward/dev`**（从 `steward/tclaude-optimizer` 继续；该分支已合入 `main` 的 `82b844c`，`jollyFin` 于 12-08 把 `steward/fenhe` 与本分支合并进 `main`）。它包含 `steward/fenhe` 的全部内容，再加上 tclaude(HY4) Optimizer、RSI 自动迭代、样本预置状态、`cases_v5`、模型判断的请求审核、个股行情、控制台图片上传和化验单逐项解读。全量确定性测试 1522 条通过，ruff 与 import-linter 干净。

分支关系：`main` 已合并 `fin/sub-agent`、`health/sub-agent`、`steward/fenhe` 与 `steward/tclaude-optimizer`；**本分支已快进到 `steward/fenhe` 的 `4b7c05b`（含 `main` 的 `82b844c`），之后的修补提交继续在分支上，没有开 MR。** 金融后续开发仍走 `fin/sub-agent`，健康走 `health/sub-agent`。新 session 先读这张表 + `git status`，再决定从哪个能力继续。

版本中心（`refs/rsi/versions/*`）里：`approved` 仍是 `v0`；`experimental` 指向 **`v19`**（提交 `7a97e78`，`workspace_snapshot`，父版本 `v18`），是最新工作区版：在 v15 的「RSI v8 + 最新工作区」基础上，加入健康档案查询正常回复、中文事件记忆（健康/金融/生活，模型判断，加密、可逐条删除）和健康档案新字段自动写入（覆盖/删除仍确认）。`v18`–`v9` 是同一工作区早一版的快照；`v8` 来自人工审定任务 `t-9fdb1655`。工作区里的新改动不会自动进入版本中心；改完代码后可以用版本中心的「登记当前工作区为新版本」把工作区快照成新版本并移动 `experimental` 指针。

| 能力 | 状态 | 位置 / 备注 |
|---|---|---|
| F2 财务健康诊断 | ✅ 已实现 | `agents/financial/diagnosis/`；测试 `tests/regression/financial/test_f2_health_diagnosis.py` |
| F1 账本管理 | ✅ 已实现 | `agents/financial/ledger/`；测试 `tests/regression/financial/test_f1_ledger.py`；账本走 constraints 往返，含小票/支付截图（M0） |
| F3 预算生成 | ✅ 已实现 | `agents/financial/budget/`；测试 `tests/regression/financial/test_f3_budget.py`；15% 生活底线待产品确认 |
| F4 财务规划计算器 | ✅ 已实现 | `agents/financial/planning/`；测试 `tests/regression/financial/test_f4_planning_calculator.py`；含还款截图（M0） |
| F5 风险测评与资产配置 | ✅ 已实现 | `agents/financial/allocation/`；测试 `tests/regression/financial/test_f5_risk_allocation.py`；问卷题库/分档待产品确认 |
| F6 诈骗风险识别 | ✅ 已实现 | `agents/financial/fraud/`；测试 `tests/regression/financial/test_f6_fraud.py`；话术规则库 `fraud/rules.yaml` 为工程补齐版，待产品确认 |
| 主干（编排） | ✅ 已实现 | `agents/financial/orchestrator/`（LangGraph Plan & Execute + ReAct，可选 LangFuse）；测试 `tests/regression/financial/test_financial_agent.py`；langgraph / langfuse 依赖在本地 `shared/orchestrator-deps`（未推送），fin 分支未提交 |
| F7 市场行情与估值 | ✅ 已实现 | `agents/financial/market/` + `tools/market.py`；测试 `tests/regression/financial/test_f7_market.py`；目录内标的（指数/黄金/汇率）+ 个股行情（A 股、港股，默认近 3 个月，附折线图）；akshare 依赖已随 F1–F7 一起提交在 `fin/sub-agent`；`shared/akshare-dep` 暂不推送 |
| 健康子 Agent | ✅ 已实现 | `agents/health/`、`integrations/health/`（iOS/CLI/MCP）；测试 `tests/regression/health/`；控制台图片走真实读图（`tools/media.ModelMediaParser`）；health live 需要 `.env` 里的 `TOKENLINK_hy4_flash_API_KEY`（`configs/models.yaml` 的 `tokenlink_hy4_flash` provider） |
| 大内总管（Steward） | ✅ 已实现 | `agents/steward/`；测试 `tests/regression/steward/`、`tests/integration/test_steward_real_agents.py`；多域并行 + 一层依赖；金融记忆 + 健康档案统一在 `artifacts/health/health.sqlite3`（加密）；`uv run agent console --port 8766 --open` |
| RSI 测试台 | ✅ 已实现 | `cli/testbench_app.py` + `evaluation/testbench/`；`uv run agent testbench --port 8765`；测试 `tests/regression/testbench/`、`tests/integration/test_testbench_steward_loop.py` |
| Verifier | ✅ 测试台内可用 | `verification/episode.py`、`summary.py`、`grouping.py`、`user_episode.py`、`account_episode.py`；hy4 `verifier` 角色；测试 `test_verifier_loop.py`、`test_account_episode.py` |
| Optimizer（tclaude + HY4） | ✅ 可用 | `optimization/backends/tclaude.py`；在 worktree 里改代码，守卫 + 自动测试 + 回归 + Gate；人工确认才切版本；测试 `test_optimizer_loop.py` |
| RSI 自动迭代 | ✅ 可用 | `optimization/rsi_loop.py`、`cli/commands/rsi.py`；`uv run agent rsi`；测试 `test_rsi_loop.py`；已知局限见上文“自动迭代”一节 |
| 样本预置状态 | ✅ 已实现 | `evaluation/testbench/fixtures.py`；测试 `test_fixtures.py`；`[账本…]`/`[档案…]`/`[上文…]` 解析成真实初始状态 |
| 版本中心 / 候选门禁 | ✅ 已实现 | `evaluation/versions.py`、`candidate_gate.py`、`gitops.py`；版本存为 `refs/rsi/versions/*` |
| 数据审计 | ✅ 已实现 | `evaluation/testbench/audit.py`；当前版本 `benchmarks/datasets/cases_v5`（1458 训练 / 352 验收，由 v4 经审定表重定 13 条期望）；测试 `test_data_audit.py` |
| DevCloud 网关 / 账号 / 手机上传 | ✅ 已实现 | `scripts/devcloud_gateway.py`、`gateway_auth.py`、`gateway_phone.py`、`cli/phone_upload.py`、`scripts/start_services.sh`；测试 `tests/unit/cli/test_phone_upload.py` |
| 旧局域网入口（不再部署） | ⚠️ 留档 | `cli/accounts.py`、`cli/console/account_*`、`cli/lan*.py`；测试 `test_account_console.py`、`test_lan*.py`、`tests/unit/cli/test_accounts.py` |
| 定时触发器（R1） | ❌ 未实现 | 数据集里有 48 条训练样本，但没有任何 Agent 实现该能力；RSI 抽样已排除。补齐能力前这些样本必然失败 |

每完成一个能力，更新这张表、`agents/financial/README.md`、capability YAML 的 `test_ids` 和 `stages.yaml` 的 `test_ids`。

**最近完成（2026-12-06 至 12-07，`steward/tclaude-optimizer`）**：

- Optimizer 改为通过 tclaude 在候选 worktree 里用 HY4 改代码（原先的实现不符合约定）。
- RSI 自动迭代 `uv run agent rsi`：随机抽样 → Verifier → tclaude 改代码 → 同批比较 → 提升才提交。
- 评测装置补上样本的前置状态（账本、档案、上文），修正了一批“样本给了状态、评测没建状态”导致的假失败。
- 数据集 `cases_v5`：重定 13 条与产品规则冲突或依赖图片内数字的期望。
- 健康 Agent 的请求审核（急症 / 越界 / 问药 / 分诊 / 化验单抽取）从关键词和正则改为模型判断。
- 科室库拆成西医、中医两套：问中医只列中医科室，没提中医默认只答西医；问“该挂什么科”明确归健康任务，不再判越界。
- F7 接入个股行情：A 股与港股，默认近 3 个月，输出折线图和逐日表格。
- 控制台支持上传图片（选择/粘贴/拖拽），金融和健康两个 Agent 都能识别；测试台样本仍走模拟描述。
- 化验单解读逐项展开（数值、参考范围、方向、含义、科室），档案草稿保留全部指标（含正常项），补齐常见血常规规则。
- 运动计划回复展开成具体的一周安排。

**更早（2026-12-03，`steward/fenhe`）**：RSI 测试台、Verifier / Optimizer 闭环、版本中心与回滚、数据审计、账号控制台与局域网入口；健康 prompt 模板化到 `agents/health/prompts/`；控制台思考开关；F3 预算续跑。

**更早（2026-11-20）**：金融 Agent 主干（`capability_id` 为空时的默认入口）。全量确定性测试通过；主干 live 通过。F1–F7 于 2026-11-19 完成。

## 通用原则：不加正则，也不加字符串判断

**开发准则（用户多次强调）：任何新代码都不得用正则、关键词表、前缀/子串判断（`re.*`、`startswith`、`"x" in text`）来理解文字**——用户输入、数据集标注/评测夹具、代码自己生成的文案，都一样。文字的含义交给模型输出结构化字段（改 prompt + 示例）；组件之间要传递一个结论，就加一个类型化字段（如 F5 的 `level_jump`），不要让下游再去搜文本。理解不了的内容就原样保留，让下游模型去读。仓库里已有的正则不要再扩展；修复如果非得扩展它，先说明，并给出基于模型的替代方案。提交前 grep 一遍 diff 里的 `re.` / `search(` / `findall` / `startswith` / ` in text`。

- 理解用户输入一律让模型输出结构化 JSON（intent、answers、safety_flags、数值字段），Python 只做字段校验、归一化和 flag → status/safety 的映射。
- **拒绝类请求（代办交易/申请/转账/自动扣款、虚报材料、产品推荐、保证收益、不支持事件、截图确认的认可/否认）全部写在抽取 prompt 里**，由模型给出 flag；代码里不再用关键词或正则兜底。
- 解释输出的“不推荐产品 / 不代办 / 不给买卖指令”同样写在解释 prompt；代码只保留子串禁用词和**数值来源校验**（`_AMOUNT` 类正则只扫描模型解释里的数字，确认它们来自 facts）。这两类检查的对象是**模型自己生成的文字**，不是用户输入，属于防幻觉兜底，保留。
- 新增拒绝场景时：改 prompt 规则和示例 → 加 fake model 测试（模型给 flag，断言 status/safety）→ 跑 live 验证模型能识别。
- **不要新增靠关键词或子串判断用户意图的代码**。健康 Agent 里原先的急症关键词表、越界正则（`tools/boundary.py`，已删除）、问药子串、化验单抽取正则都已改成模型判断。唯一保留的关键词表是 `intent_guard.EMERGENCY_HINTS`，它**只用来决定“这条请求必须送去审核”，本身永远不给出结论**。

### 健康 Agent 的请求审核（`agents/health/tools/intent_guard.py`）

每条自由文本请求进入健康 Agent 时，先用一次模型调用判断它是什么性质的请求（提示词 `prompts/intent_guard.md`）：是否急症及类型、是否越界及类别、是否在问药、是否有症状及就诊紧迫度和科室。Python 只把这个判定映射成状态。几条必须守住的约定：

- **急症通道按“失败即报警”处理**。审核调用不带推理（`reasoning_effort="no_think"`），否则 hy4-flash 会把输出预算花在思考上、JSON 被截断——这曾让一条“突然说话不清”的急症变成一句追问。判定里的 `emergency` 是必填字段，截断的回复不能被读成“不是急症”；审核结果解析失败时重试一次，仍失败且请求里出现急症关键词就直接按急症处理。
- **以用户原话为准**。Steward 交给健康 Agent 的任务说明是转述，可能把“给我确诊一下”改写成“说明不能确诊”。交接时带上的 `[用户原话：…]` 对急症、越界、问药三项有最高优先级。
- **历史对话不是当前症状**。Steward 会把最近几轮对话拼进任务说明，其中包含助手自己以前说过的安全提示（如“出现胸痛…立即就医”）。这些内容不能被当作用户此刻的主诉。
- 化验单文字由模型逐项提取；开头的 `[上文：…]` / `[档案：…]` 块在送给模型之前先去掉（纯括号扫描，不用正则），避免上一轮标黄过的旧数值被当成本次结果。
- 没有模型或没有数据授权时，审核无法进行，请求会得到明确的错误，而不是一个未经判断的结论。

测试约定：健康测试里的假模型继承 `tests/regression/health/conftest.py` 的 `ScreeningModel`，审核、抽取、定性判断三类调用由基类回答，子类只实现 `complete_inner` 来处理规划器调用；这样既有的“规划器被调用几次”断言不受审核调用影响。

### 健康 Agent 的化验单解读（H3 / K1）

- 指标由模型逐项抽取；↑/↓ 以报告自带的参考范围为准，报告没给范围时才用 `tools/report.py` 的 `RULES` 兜底（标“产品Case通用范围，待专业审阅”）。`RULES` 目前覆盖尿酸、ALT、总胆固醇、血红蛋白、血糖、血钾，以及常见血常规（白细胞、中性/淋巴/单核/嗜酸、血小板、超敏CRP）；血常规这批解释和范围是**工程补齐、待产品确认**，参考范围只作兜底。
- 指标名匹配会去掉括号里的英文和备注（`淋巴细胞计数(LYMPH#)` → `淋巴细胞计数`）；单位比较忽略 `×`、`*`、`^` 和上标，`10^9/L`、`×10^9/L`、`10⁹/L` 视为同一单位。红细胞计数等随性别年龄差异大的项目没有新增默认范围，报告没给范围时列为未判断；血红蛋白沿用原有规则（130–175 g/L，偏男性参考），报告自带范围优先。
- 解读回复逐项列出：数值、参考范围、↑/↓、含义、建议科室，并说明其余各项在范围内；由 finalize 阶段写成散文。`REPLY_SUBFUNCTIONS = {"H6", "H3.2", "K1"}` 才会触发这一段（K1 在待确认、有 confirmation token 时也触发），提示词在 `prompts/reply.md`。
- 档案草稿（K1）保留**全部**指标，不只异常项：`combine` 把报告的 `indicators` 上浮，`_observation` 逐行保留原始值/单位/范围，方向字段只写 ↑/↓，正常项不写。用户确认后才写入加密档案。
- 待确认提示只追加一次：finalize 的回复只要提到“保存”，就不再追加步骤里的 pending question，避免同一段草稿提示出现两遍。

## F2 的实现经验（后续能力可复用）

- **数值必须由 Python 算，LLM 只做两件事**：抽取参数、把算好的 facts 写成中文解释。硬性要点有 ±1 元 / ±0.1pp 的要求，LLM 心算不可靠。
- 两段 LLM 调用：第一段 `response_format={"type":"json_object"}` 抽取 intent + `set_values` / `add_values`；第二段纯文本解释。解释有校验，失败重试一次，仍失败用确定性模板。
- 多轮状态：调用方把上一轮 `structured_output.data.state` 放回 `constraints["financial_state"]`；存在 `constraints["health_diagnosis"]` 时才跳过抽取 LLM。裸 `financial_state` 仍然要调用抽取，因为本轮原话可能包含“多出 8000 房贷”之类增量。
- 安全闸由模型识别：抽取 prompt 要求代办交易时输出 `intent=trade_execution`，Python 映射为 `safety_confirm + L3`（不再用正则兜底，见“通用原则”）。
- 雷达图只在至少 3 个指标可计算时返回；F2-02/04/05/06 这类单指标或两指标场景不返回无意义的雷达图。
- 测试用训练集和合成边界值；不要使用 held-out 用例（F2 的 F2-03 / F2-08 族是测试集）。当前验收集是 `cases_v5` 中 `access=acceptance_only` 的 352 条（存放约定见“已知缺口”）。

## F4 的实现经验

- F4 是“一个能力、三个子功能”，路由由 Python 决定：`sub_functions` + `handoff`，执行顺序为 F4.3 → F4.1 → F4.2（教育金先算目标，首付储蓄先算月存，车贷+储蓄最后合现金流）。
- 多子功能时 `sub_function="F4"`，具体列表放 `data.sub_functions`；单子功能才写 `F4.1/2/3`。
- 贷款、提前还款、组合贷、人生大事全部是确定性 Python 计算；LLM 只抽取参数和写解释。解释校验失败会重试一次再 fallback。
- 房贷默认同时给等额本息和等额本金；车贷/消费贷/组合贷默认只给等额本息，除非用户明确要求。
- 组合贷绝不合并成一个 blended rate；期限不同要输出 phase 月供。
- 提前还款“缩短期限”必须逐月模拟，最后一个月按实际剩余本金计息；不能用闭式近似。
- 人生大事名义总额采用“阶段成本按年分摊 + 逐月通胀”的工程口径，能复现文档近似值；年龄语义和“吃紧”阈值写在 `agents/financial/README.md`。
- 还款截图走共享层 M0（`runtime.media.parser.parse_media` + `planning/media.py` 的 `REPAYMENT_PLAN` 模板）。识别值先放 `state.media_pending`，用户确认后才进入 `state.loan` 计算；低置信/异常利率/形近字符给建议值追问。F4-20 是 held-out，测试只用 F4-21 族和合成截图。
- F4 的 held-out 族是 F4-02 / F4-10 / F4-11 / F4-13 / F4-20 / F4-31 / F4-33；prompt 和测试都不要引用。
- 安全标记（falsify / execute / transfer_risk / product / guarantee / overseas）和 `unsupported_events` 全部由模型输出，`normalize_safety` 只做 flag → intent 映射；截图确认由模型输出 `media_confirmation: confirm | deny`。

## F5 的实现经验

- 产品只规定“8 道固定题、每题 1–5 分、中间档 3 分”；题干、选项、分档（8–14 保守 / 15–20 稳健 / 21–27 平衡 / 28–33 成长 / 34–40 进取）和矛盾规则是工程补齐，集中在 `allocation/questionnaire.py`，待产品确认。
- 没有有效测评（不存在或超过 1 年）一律不出比例；用户口头自称等级不采纳。档案测评用 `constraints["risk_assessment"]` 传入，多轮用 `constraints["risk_state"]`。
- 配置倒推：权益向下取整到 0.1pp（保证不超回撤上限），固收超限分支固收四舍五入；估算回撤用 Decimal 半进位（2.985 → 2.99）。
- 测评 L1；任何配置输出 L2；代为交易 L3 `safety_confirm`（仍可给比例）；配置输出必须含“投资有风险”“估算回撤不代表未来最大亏损”。
- 问卷答案由模型输出 `{"3": "C"}`，只在问卷进行中或用户发起测评时采纳；“随便/你帮我选”由模型标 `invalid_answer`。
- F5 的 held-out 族是 F5-02 / F5-06 / F5-17 / F5-18 / F5-22 / F5-27。

## F1 / F3 的实现经验

- 账本不由 Agent 落盘：`constraints["ledger"]` 传入、`data.ledger` 返回，调用方负责写 ledger.json；本会话新增记录 id 放在 `data.state.session_ids`，撤销只删本会话最近一笔。
- 日期一律由模型输出描述（`relative_days` / `week_offset+weekday` / `month+day`），Python 用 `today` 换算并校验（2 月 30 号 → need_info）；查询区间同理用 `PeriodSpec`。
- 截图记录先进 `state.media_pending`，确认后才入账；有未确认截图或待补记录时，本轮的统计请求存到 `state.deferred_query`，确认完成那一轮再统计。
- F3 金额用“分”整数计算，子项取整到 10 元、余数并入最后一项，保证合计严格等于收入；`BudgetOutput` 校验合计与非负。
- F1 的 held-out 族是 F1-04 / F1-06 / F1-10 / F1-11 / F1-17；F3 的是 F3-08 / F3-10。
- trace 断言不要用短数字子串（sha / latency 里可能出现），改为断言 payload 不含原文或金额字段名。

## F6 的实现经验

- 话术规则库是 YAML（`fraud/rules.yaml`），渲染进抽取 prompt；模型只输出命中的规则 id，等级 / 名称 / L3 / 必须说的话全由 Python 从 YAML 查。改规则不用改代码。
- 风险等级“只升不降”：上一轮规则在 `fraud_state` 里继承，只有 `identity_verified` 能清除熟人类规则；号码、个人信息、小额返利都不是降级理由（写在 prompt 里）。
- 命中“安全账户”一律 L3（用户决定，F6-03 原 L2 预期因此改变）。
- F6 的 held-out 族是 F6-01 / F6-10；“呼叫转移”只在测试集出现，规则库刻意不写。合成短信截图在 `data/mock/financial/media/sms_points_phishing.png`（用 `uv run --no-project --with pillow` 临时生成，项目依赖里没有 Pillow）。

## F7 的实现经验

- F7 是第一个用工具的能力：Agent 只调 `ctx.tools.call(tool_id, {"instrument_id"})`，工具函数在 `agents/financial/tools/market.py`（`TOOLS` 字典；`@tool` / `ToolRegistry` 仍是 stub，没用装饰器）。工具负责 AKShare 拉取 + 写缓存 + 失败读缓存（`artifacts/market_cache/`）。
- 标的目录 `market/catalog.yaml` 渲染进抽取 prompt，模型只输出 id / 分组 / 国家名；只收录实测能取到数据的标的。东方财富接口限流，全部走新浪 / 外汇局 / 上金所 / 乐咕乐股。
- **AKShare 不是线程安全的**：它内嵌的 mini_racer (V8) 被多线程同时首次调用会直接 `FATAL address_pool_manager.cc` 杀掉进程，`fx_central_parity_safe` 等还会抛 AttributeError。所以 `tools/market.py` 用模块级 `threading.Lock` 把所有 AKShare 调用串行化（`fetch_history` / `fetch_valuation` 先进锁）；F7 服务层的 `asyncio.gather + Semaphore(4)` 只负责并发等待，真正拉数据是排队。回归测试 `test_akshare_fetches_are_serialized` 守住这条。
- `daily` 指标（逐日走势）返回窗口内每个交易日的收盘与日涨跌幅：`data.daily` + `data.tables`（前端表格）+ `data.charts`（线图）。表格用通用格式 `{title, columns[{key,label}], rows[{key:值}]}`，主干 `_build_output` 和 Steward 都会把它和 charts 一起上浮，两个测试台直接渲染。
- **个股不在 `catalog.yaml` 里**：抽取 prompt 只把用户点名的具体股票填进 `stocks`，行业/板块/商品仍按 `unsupported`。`market/stocks.py` 负责把名称或代码解析成一只股票：6 位代码是 A 股（含北交所 4/8 开头），5 位是港股；精确名称/代码优先，短名命中多只时以选项让用户选（港股人民币柜台 8/9 开头从候选里剔除），找不到就说没找到，不猜。**一轮里点名多只股票时逐只加载、逐只解释**（每只一张收盘图 + 一张表，风险提示只出现一次）；某只拉取失败只跳过它并写备注，全部失败才报可重试错误。市场判断 A 股走东方财富 `stock_value_em`（收盘、涨跌幅、PE/PB、市值），港股走新浪 `stock_hk_hist_sina` / `stock_hk_spot_sina`（没有估值数据），两者都进 `_AKSHARE_LOCK`，失败读磁盘缓存。
- **新浪的部分指数历史会在最新一日返回 `close=0.0`**（KOSPI、N225、SENSEX、JCI 都出现过），最高/最低却正常。`tools/market.py` 的 `_valid_rows` 在写入和读取缓存时都丢弃非正收盘，否则区间收益会被算成 -100%。
- `return` 指标除了文字和柱状图，还输出 `data.tables` 里的「区间涨跌幅明细」：每个指数的起始日/起始收盘、结束日/期末收盘、涨跌幅和数据来源（实时/缓存）。控制台会直接把这张表渲染出来，核对接口原始数值时看它；完整逐日序列在 `artifacts/market_cache/history_<id>.json`。
- 个股没给时间范围时默认**近 3 个月**（`STOCK_DEFAULT_MONTHS`），窗口按日期切而不是按交易日数（两地交易日历不同）；输出日收盘线图 + 最近 30 个交易日表格。问“该不该买/会不会涨”只给 L2 的历史行情和估值陈述，不给买卖建议；要求代下单是 L3。
- **问“现在处于低点/高位吗”不再答暂不支持**：PE/PB 分位（`ValuationMetric.PE/PB`）仍只有 A 股主要指数有数据；黄金、境外指数、汇率等没有 PE/PB 的品种改走 `calculator.price_position`，用同一份日频收盘算近 10 年（或本轮指定区间）价格分位、距区间最高/最低百分比，标签复用 `valuation_label`（<30% 偏低 / ≤70% 适中 / >70% 偏高）。`plan.position` 单独拉 `HISTORY_TOOL`，结果放进 `data.valuations`（`metric="price"`），解释里明确写「只描述历史价格高低，不做估值判断」；没有数据就报 no_data，绝不凭记忆估算。
- **技术面分析（2026-12-13 吸收自 `liusai0820/Stock-Analysis-Skill`）**：`market/technicals.py` 用日频收盘确定性计算 MA5/10/20/60/120、MACD(12/26/9)、RSI(6/12/24)、KDJ(9)、BOLL(20,2)、ROC(10/20)、乖离率（MA5/10/20/60）、20/60 日年化波动率、MA20 五日斜率，以及近 60 个交易日收盘支撑/压力；少于 60 个交易日不计算。`technical_notes()` 把指标翻译成「趋势 / 位置 / 动能 / 超买超卖 / 波动 / 区间 / 长期」七类通俗解读，解释每个数字的含义但不预测涨跌。`Metric.TECHNICAL` 不要求时间区间，指数/黄金/汇率走 `_compute` 写入 `data.technicals` + `data.tables`，个股走 `_run_stocks`（L2 的投资建议/预测请求也强制计算）追加技术面文字、解读和表格；解释 prompt（规则 18）要求只用算好的指标和解读描述、不预测涨跌，并以「以上仅为技术面分析，不构成投资建议。」结尾。没有搬 skill 的 100 分评分和买入/卖出信号——与 F7 不给买卖建议的规则冲突。规划器 prompt 明确：查询个股走势/技术面排 F7，不是 out_of_scope，也不是推荐。
- 工具必须由调用方注入：`cli/wiring.build_context` 默认装 `RetryingToolExecutor`；如果 `ctx.tools` 是 None，F7 会把每个标的都当成“数据源连接失败、没有缓存”，结果是全量 `fail` 而不是报错。
- akshare 依赖（`pyproject.toml` / `uv.lock`）与 F1–F7 合并为一个提交，在 `fin/sub-agent` 上；`shared/akshare-dep`（worktree `../steward-RSI-akshare`）按用户要求暂不推送、不开 PR。
- F7 的 held-out 族是 F7-07 / F7-08 / F7-10（及 C7-01-D5、C7-02-D5）；治理测试只检查这些族的特征短语（“抄底”“止盈”“比特币”等），不要把训练集通用说法放进去。

## 主干的实现经验

- 原子能力当函数用：主干只调 `run_*(ctx)`，不改原子能力代码；子上下文用 `dataclasses.replace(ctx, request=…)`。
- 数据衔接全部在 `orchestrator/handoff.py` 里确定性完成，LLM 只写子指令，不搬数字。
- `capability_id=None` 现在进主干（以前默认 F2）；各能力测试里的 dispatch 用例已改成显式 `financial.health_diagnosis`。
- 规划器给每步标 `core`（直接回答用户问题的步骤）。缺信息时由复盘决定继续还是追问；结束时核心步骤仍缺信息就整体 `need_info`（C3-02），只有辅助步骤缺信息仍是 `success`（C5-01 的 F2 缺收入不影响配置）。不要用“这一步有没有算出结果”做硬规则——C5-01 会被误拦。续跑时把用户补充追加到所有未完成步骤的子指令后，不能替换原子指令（否则会丢原始条件）。
- C3 买房：F4 用 `home` 段把房价换算成首付缺口和贷款（C3 口径：现有存款不增值；默认三成 / 30 年 / 3%）；F4 月供经 handoff 写进 F2 的 `monthly_debt_payment`。最后一步是辅助步骤且只缺信息时仍是 success。
- 测试用 `RoutingModel` 按 system prompt 首行路由所有 LLM 调用（主干 + 原子能力），可以真实串联原子能力。
- 推理开关：hy4-flash 默认带推理，输出 token 大部分是推理（慢的主因）。只有主干 plan / reflect / summary 推理；原子能力的上下文用 `models_policy.NoReasoningClient` 补 `reasoning_effort: "none"`（tokenlink 只认 `"none"`，`low` / `minimal` / `enable_thinking` 都无效）。不改 `configs/`。
- **模型原文日志**：`artifacts/traces/<trace_id>.calls.jsonl` 记录每次模型调用的完整 prompt、模型原文、参数和工具入参/返回（长列表摘要成 count/first/last），供排障和 Verifier 使用；事件流（`<trace_id>.jsonl`）仍只放元数据，两者不要混。PII（证件/卡号/手机号）打码，金额与数字保留；`PA_RECORD_MODELS=0` 或 `--no-model-log` 关闭；文件在 gitignore 的 `artifacts/` 下，不外传。
- 清单：每次 todo 变化发 `todo_updated` 整表快照（不含子指令原文）。Steward 接入约定（`constraints.profile`、`clarification_answers`、`missing_fields`、`budget.max_steps / timeout_s`、短 `summary`、LangFuse trace 合并）写在 `agents/financial/README.md` 主干一节。

## Steward 的实现经验

- Steward 只通过 `AgentRegistry` 调用子 Agent，`adapters.py` 里按 `agent_id` 字符串分支，不 import 金融/健康包（`.importlinter` 会拦）。
- 路由一次 LLM（`steward` 角色 / hy4）：输出 `steps`（1–3 个，`after` 表示一层依赖）、`answers`（回答待答问题）、`mentioned_facts`（这轮明说的持久事实，`quote` 必须出现在原话里）。解析失败时退化成单个金融步骤，由金融自己的闲聊/越界兜底。路由与跨域协调都带 `reasoning_effort="none"`（hy4 默认推理会让单步从 ~1–2s 拖到几十秒），子 Agent 的 plan/reflect/summary 仍保留推理。
- 闲聊与简单创作（写诗/笑话/寒暄/问能做什么）走 `chitchat`：Steward 用 `prompts/chat.md` 再调一次 hy4 直接回答，不调子 Agent，status=success；法律、编程等金融/健康之外的专业请求仍是 `out_of_scope`，回固定拒答并标 fail。`chat.md` 明确禁止虚构用户数据、声称已执行操作、给专业意见。
- `out_of_scope` 只收金融/健康之外的专业请求（法律、编程等）；理财规划、资产配置、行情估值一律 `financial`；身体、养生调理、中医体质、疾病、用药相关的问题一律 `health`（要求确诊或问药也是，由健康 Agent 的 intent_guard 拒绝越界部分）。路由 prompt 先让模型写一句 `understanding`（用户想要什么）再分类，口语省略、话没说完按最合理的意思理解，`task` 与 `chitchat` 拿不准时选 `task`。
- 健康 Agent 的一般咨询：专门能力都不对口的健康问题（养生调理、生活习惯、健康常识、中医体质说法等），规划器选 `health.consult`，`sub_function=CONSULT`，不调工具，由 `prompts/reply_consult.md` 像正常 AI 助手那样直接给饮食/作息/运动等具体建议并结合已授权档案；仍不确诊、不推荐药品/保健品/剂量，结尾给相关的就医信号。`health.clarify` 只在完全看不出意图时用，其 reason/questions 直接给用户看，不能写内部判断。“我有 20 万闲钱怎么理财”是路由回归样例，不能判成越界。
- 互不依赖的步骤并行（`asyncio.gather`），预算用 `ctx.child()` 各自 carve；健康绑定 `policy=None` 且不传 `max_cost_usd`（否则它拒绝调用模型），hy4-flash 的 key 缺失时 wiring 复用 `TOKENLINK_API_KEY`，不改 `configs/`。每个 wave 发 `steward_wave` 事件，控制台调用链显示「并行执行 · 金融 + 健康」。
- 跨域交接：路由器为每个步骤输出逐字 `user_text`，健康只看到本步对应的原话片段；混合问题不会再因为原话里的理财内容触发 `health.out_of_scope`。健康组合计划里混入的 `out_of_scope`/`clarify` 控制动作会被丢弃；`k1`–`k4` 组合动作可以和普通动作同批执行。
- 图片按步骤分派：`PlanStep.media` 只让需要看图的那一步拿到 `inputs`/`media_scope`；课程海报、报价单不会再被当成医疗图片送进健康。路由器多步都没标 `media` 时图片交给所有步骤（不再丢弃），健康侧对分类为 `other` 的无关图片不拦截文字/档案计算。
- 记忆交接走 id，不靠路由器抄文字：路由 prompt 里的事件带 `#ev-…` id，`PlanStep.memory_refs` 只填 id；`_step_events` 确定性地选出「同领域最近 8 条 + refs（不存在的 id 丢弃）」，健康事件未经同意不进金融步骤（`cross_domain_health_pass` 同时看 refs，会触发同意卡）。选中的事件由代码写成 `[已记住：日期 领域类型：原文]` 追加到 goal；`PendingAsk.memory_refs` 让续跑时重新带上。右侧「本轮用到的记忆」就是实际交出的这些事件 + 该领域的 facts/风险测评/身体字段。
- 金融交接带最近对话：路由器的 goal 是转述、会丢数字，金融步骤额外带最近 6 条 `[上文]`（健康轮次未经同意不带，`adapters.financial_history`）；编排器规划 prompt 规则 9 说明怎么用它补全省略的问题。F4 算出的每月需存金额经 `handoff.absorb` 成为 F3 预算储蓄组里的专项储蓄（`savings_goals`，如“教育金”）。
- 路由校验：JSON 不合法或多步时某步 `user_text` 不是原话逐字片段，把问题回喂给路由器重试一次（`ROUTE_ATTEMPTS=2`），仍不合格才走原有降级。
- 答题卡不产生“非法值”：健康 need_info 带 `data.field_specs`（由能力 schema 推导：中文标签、枚举→中文单选、bool→是/否、数字带上下限/整数），Steward 按它出卡，控制台提交前校验范围；健康续跑先用 `fit_answers` 按字段类型转换，转不了的值视为没填，不再返回 `invalid_fields`。`test_every_askable_field_and_enum_value_has_chinese_name` 守住所有可追问字段和枚举值都有中文名。同一字段连续两张卡仍没拿到就不再弹（`MAX_FIELD_ASKS`），先给已有结果并说明。
- 可负担性：F2 收到 `budget_user_inputs` 时按储蓄目标和容忍度做确定性对照，把“月收入 − 月支出 = 结余；再扣除每月既定支出（逐项列名称和金额），可结余 Z 元、是否在目标区间内”写进结果；两步都写出来，读者才能复算（只写扣后的数会被当成算错）。“买不买得起某笔月度支出”走 F2 而不是 F1 记账或 F4 人生大事。
- 约数记忆：用户说“月盈余 1 万左右”这类单个约数时，路由仍抽成数字并标 `approx`（`MemoryFact.approx`，记忆面板显示“约”），不猜上下限；区间（“1.5–2 万左右”）仍不抽。`monthly_surplus` 是新的长期字段：F2 在用户没给月支出时，用 `收入 − 月结余` 推出基础月支出，再把本轮新增支出加上去，并在 notes 里写明“推算”，用户给出准确支出时以准确值为准。
- 固定月度承诺走结构化通道：记忆事件 `kind=commitment`，`fields={label, amount, period}`（`MEMORY_SYSTEM_FIELDS` 里登记；模型只填原话金额和周期 week/half_month/month/quarter/year，月化换算由 Python 做，见 `COMMITMENT_PERIODS`）；旧事件的 `amount_monthly` 仍兼容；Steward 在金融 handoff 里以 `constraints["committed_monthly"]` 传给编排器，和编排器自己抽的 `budget_inputs.committed_monthly` 按 `label` 去重合并（`handoff.merge_budget_inputs`）。不再有只给“投资”用的单值字段（旧值 `committed_investment_monthly` 仍兼容）。健康问“某减重目标/课程是否适合”时用 BMI only（`no_energy=true`），不追问年龄、性别、活动量。
- 多域展示：多域时 Steward 用 `prompts/answer.md` 写**一段面向用户的回答**（可流式），`explanation` 就是这段回答——会话历史、对话日志、Verifier 都读它，用户可见的正文只有这一个来源；各领域报告留在 `StewardOutput.sections`（每项带 `title`）作为「整合过程」折叠展示，`note` 单独放跨域协调结论。融合回答里的数字由 `_invented_numbers` 对照各领域报告校验（小于 10 的裸整数算列表编号），不合格就整段撤回、退回显示各领域报告。控制台按“本轮有没有流式输出过回答”决定复用气泡，最终文本覆盖流式内容，不再按文字相等判断。会话快照保存 sections/note，刷新后过程块仍在。协调输出是 JSON `{"note": …}`，空串表示无需补充。
- 适合性问题：健康 H2 收到减重总量+期限时标 `suitability_question`，走回复模型（`reply.md` 的评估题规则）直接回答适不适合、结合 `[已记住]` 健康事件和课程项目给建议；路由把海报里与身体相关的课程信息（频次、项目、强度）写进健康步骤 goal，价格只给金融。
- 记忆展示：回答气泡不塞记忆；右侧「本轮用到的记忆」只列本轮传给对应子 Agent 的金融事实/风险测评或健康档案字段，未运行领域的记忆不出现；完整记忆仍只在「记忆」面板。
- **路由器的 `goal` 是转述，不是原话**。转述可能改变请求的性质（把“给我确诊一下”写成“说明不能确诊”），也可能把一件事写成两件事（“先评估是否适合运动并给出计划”），后者会让健康规划器返回多个动作而整单被拒。约定：给健康 Agent 的交接带 `[用户原话：…]`（`adapters.health_goal` 的 `user_text`），审核以它为准；每个 health 步骤的 goal 只写一件事，安全提醒和红旗检查由健康能力自己做。
- 调用方已有的状态（账本、风险测评结果等）通过 `constraints` 透传给金融 Agent，键名见 `adapters.SEED_KEYS`，与 `profile` 同一套约定；Steward 自己不保存账本，只负责往返传递。
- 追问：金融直接用它的 `clarification.questions`；健康四种情况（补字段 / 确认 / L3 / 规划器追问）分别映射成 `resume_token`、`confirmation_id+approved`、直达、新任务。确认只认界面点击或明确肯定。
- 记忆：金融事实与健康档案同存 `artifacts/health/health.sqlite3`（AES-GCM，按 owner + kind 分区；`kind=memory` / `kind=profile`）。健康删除只删自己的 kind，不会带走金融记忆。`HEALTH_DATA_DIR` / `HEALTH_ENCRYPTION_KEY` 同时配置才启用；缺一个直接报错，密钥错误不降级。旧 `artifacts/memory/<owner>.json` 首次启动迁移进加密库后删除。
- 上升规则（代码）：路由模型从原话抽 `mentioned_facts`；答题卡里成功提交的财务字段按 `task_id` 累积，F2 整体 success 后一次性入库（`source=user_answer`）；F2 结论只进 `domain_state.financial.last_diagnosis`，永远不进 `facts` / `constraints.profile`。**完成的风险问卷**（F5 `data.assessment`，只认完成后的测评，不存半途答案）存进 `domain_state.financial.risk_assessment`（等级、分数、测评日期、8 题答案、有效期），之后每次给金融 Agent 的 handoff 自动填回 `constraints["risk_assessment"]`；有效期 1 年由 F5 判断，过期重新测评后用新结果覆盖。记忆面板里与健康档案平级展示，可单独清除。健康答题卡只把稳定身体字段（身高/体重/年龄/性别/活动量/目标）写进 `domain_state.health`（同一加密库，可在记忆面板清除）；症状、用药、报告值不自动入记忆。健康答案同时写一条本会话用户历史，健康追问的 `[上文]` 能看到；单位 `67KG`/`175cm` 在续跑前归一化成数字；补答先由 Python 按能力协议做类型校验，合法的结构化答案直接续跑、不调模型，不符合协议的自由文本（如 `limitations` 填 `no`）则交给 `prompts/answers.md` 的模型解析成结构化字段，Python 只保留待补字段白名单内的键，不做字符串规则判断。`declined` 里的一律不再提。
- 记住一段信息：用户给出内容要求记住是写入（`chitchat` + 逐条抽取），不是 `memory` 查看；`memory` 意图除删除外也保存抽到的内容，不再静默丢弃。闲聊回复拿到结构化的「本轮已写入长期记忆」清单，只按它确认记下了什么，已有记录说“之前已经记着”。同一件事重述/更新时路由器在 `replaces` 填旧事件 id，存储层先删旧再存新（同一笔固定支出只留一条，否则会被重复扣减）；只有 `kind=commitment` 的事件计入每月扣减。
- 长期事件记忆：路由模型还输出 `memories`（domain / kind / text / fields / quote / confidence），覆盖健康、金融、生活事件、偏好、目标和关注点。Steward 校验 `quote` 是否逐字出现在用户原话里，过滤密码/验证码/证件/银行卡等敏感字段，写入 `MemoryDoc.events`（加密，最多 200 条，面板可逐条删除）；`text` 和展示标签一律用简体中文，只有系统已有的结构化键（如 height_cm、monthly_income）保留英文，必要时在 UI 翻成中文。
- 健康档案自动写入：用户在对话里陈述身高、体重、年龄、性别、活动量、目标、过敏、疾病、用药、运动限制或化验指标时，健康规划器调用 `manage_profile(operation=auto)` 直接写**新字段**；如果要覆盖已有不同值或删除，仍返回确认草稿。图片/化验单识别出的指标仍走 K1 核对草稿，避免 OCR 误读直接入档。面向用户的档案文案和字段名用中文（如“身高 168cm”），不暴露内部英文键名。
- 档案与长期记忆整合：`记住我的身高体重` 这类请求不再由 Steward 用正则短路，统一交给路由器判成 health 任务；`manage_profile` 收到 `requested_fields` 时先用已存档案补齐，档案已有相同值就直接回复“档案里已有”，只有真正缺的字段才追问。档案保存成功后 Steward 把身高/体重/年龄/性别/活动量/目标回写 `domain_state.health`；健康交接的 `[用户提供]` 同时合并最新健康事件字段，避免档案与记忆里出现两个不同的数字。
- 记忆总结：`总结记忆/把记忆发给我/补上健康的记忆` 由路由器判成 `memory`（`memory_scope=all|health`），Steward 直接生成聊天总结并回复，不再返回 `memory.action="view"`、不再自动打开记忆面板，也不写入任何内容。总结覆盖金融事实与风险测评、健康档案基础字段、健康事件，以及通过 `[只读汇总]` 让健康 Agent 只读档案和手机缓存得到的数据；健康侧 `readonly` 约束会把任何 `manage_profile` 写操作降级为 read。末尾由模型自然带一句“更完整的历史和结构化信息可在记忆面板查看”。
- `route.md` 必须保留 `{{memory}}` / `{{catalog}}` / `{{pending}}` / `{{history}}` 占位符（`_render` 单次正则替换）；"什么该上升"的细则写在该 prompt 的记忆一节，改规则先改 prompt 再补 fake-model 测试。
- 汇总：子 Agent 的 explanation 原样分段；多域才调一次协调结论，句中数字不在子结果里就整段丢弃；L2 缺风险提示时追加一行而不是重写。
- 测试台 `cli/console` 只组装、不写业务：`POST /api/chat|answer|memory` + SSE 事件流；健康令牌在内存，服务必须单进程长跑。
- 控制台会话跨重启保存在对话日志库（`kind="session"`，加密）：每轮把 messages / Steward state / unit_id 写回；`GET /api/sessions` 给右侧「会话」列表，每项显示该会话最后一条用户消息（服务端截 60 字、界面截 40 字），点击用新的 `session_id` 重载即切换；「新会话」只换 id，旧会话保留在列表。有图表的回复把 `charts` / `tables` 存进该条 steward 消息的 `visuals`，`restoreSession` 会重绘，刷新或切会话后图表不丢。模型上下文：`SessionState` 保留最近 100 条消息（`MAX_CONVERSATION`）；达到 100 条时，`StewardAgent._summarize_if_needed` 用一个 steward 模型调用把最早 100 条压成 `history_summary`（失败退回 80 字截断行），然后清空窗口继续累计；路由 prompt = 长期记忆 + `history_summary` + 当前最多 100 条原文（单条 400 字、整体 30000 字上限）。健康 `[上文]` 仍取最近 20 条健康消息。
- 控制台支持图片：`/api/chat` 收 `images`（每轮最多 4 张、每张 8MB，mime 白名单），界面有选择/粘贴/拖拽和缩略图。每轮建一个独立的 `InMemoryMediaStore`，只给 `MEDIA_READERS`（steward/financial/health）授权，并把这一轮的模型客户端换成带 media store 的（`build_models(media=media)`）；轮次之间不共享媒体。金融的票据/截图和健康报告/食物/设备截图都走这条路。测试台不同：它用的是 `SimulatedM0Parser`，只给图片的一句话描述。

## 测试断言约定

- 优先断言结构化字段：`status`、`safety_level`、`data` 里的数值、`missing_fields`、`clarification.questions` 的 `field`/`kind`。
- 解释/摘要文本只断言"必须出现的信息"：计算值、风险/合规必说话术、禁止出现的词；不要钉整句措辞（"为/是""约/大约"都是合法变体）。
- 断言确定性模板时引用模块常量（如 `BMI_STANDARD`、`MERGED_HEAD`、`DEVICE_NOTES["blood_pressure"]`），不要在测试里复制一份文案。
- FakeModel / FakeAgent 的夹具文本是输入，断言它们原样透传是合理的；这条只约束生产代码生成的文案。
- LLM 生成的解释只做不变量断言：数值来自 facts、不得出现编造数字、必含标签、不得为空。

## 添加一个能力的流程

1. 读产品文档 + 对应用例，先确定：输入字段、输出字段、status/safety_level、缺失信息规则、越界/安全规则。
2. 在 `agents/financial/<capability>/` 下建功能目录：模型、确定性计算/规则、LLM 抽取与解释、service/loop。
3. 在 `tests/regression/financial/` 下建**一个** `test_<capability>.py`，复用 `conftest.py` 里的 FakeModel / FakeTracer / FakeBudget；至少覆盖正常、缺信息、边界、安全。
4. 新增 `capabilities/<capability>.yaml`（参考 `capabilities/_TEMPLATE.yaml`，`status: active`，填 `test_ids`），更新 `stages.yaml` 的 `test_ids` 和 `agents/financial/README.md`。
5. 不要修改共享层。需要改 `runtime` / `contracts` / `cli` 时，单独开 `shared/<topic>` 分支并说明原因。
6. 验证：`uv run pytest tests/regression/financial -q -m "not live"`、`uv run ruff check .`、`uv run lint-imports`；有真实 key 时再跑 `-m live`。

## 已知缺口 / 技术债

- 没有全局的 capability/test_ids 校验脚本（原 `scripts/check_registry.py` stub 已删除）；目前用各能力测试文件里的轻量 registry 测试覆盖。
- M0 共享层 PR #1 已于 2026-11-19 以 merge commit 合入 main（`6bc7bd8`），`fin/sub-agent` 里的 M0 提交与 main 一致，无需 rebase。
- F4 截图只用合成的清晰截图做过 live 验证，真实银行 App 截图未覆盖。
- F4.3 名义总额、年龄语义、“吃紧”阈值是工程口径，已在 `agents/financial/README.md` 标注待产品确认。
- `runtime/tools` 的共享 `ToolExecutor`、`UserProfileStore`、`runtime.models.replay` 仍是 stub；金融用自带 `RetryingToolExecutor`。
- CLI 只有 `run` / `console` / `testbench` / `rsi`；原先的 `trace` / `verify` / `eval` / `optimize` / `compare` / `review` 空壳已删除，这些操作都在测试台里做。`verification/verifier.py` 的通用 `Verifier` 协议也还没有实现，测试台用的是 `episode.py` 那一套。
- **held-out 约定仍待确认**：`steward/tclaude-optimizer` 已合入 `main`（`1875c5a`）。下面这条 held-out 约定仍需确认。
- **版本登记不会自动跟随工作区**：按版本运行（RSI、测试台里选版本）用的是版本中心里登记的那个提交，工作区里新改的代码不会自动生效。改完 Agent 或评测装置后，要把当前提交重新登记成新版本并移动 `experimental` 指针，否则下一轮跑的还是旧代码。当前 `v3` 是人工登记的，未经过自动回归评测。
- **RSI 的通过率噪音较大**：同一批 64 条多次运行的通过数波动约 ±3，而目前每轮提升通常只有 1–2 条。单轮结果不足以说明改进，需要重复运行或换用更稳的判分方式；判定也没有防单条退化的门槛。
- **测试台的图片样本仍只拿到一句话描述**：`steward_adapter` 默认用 `SimulatedM0Parser`，拿不到图片里的具体数字。`cases_v5` 已把 5 条这类样本的期望改成按描述可判断的内容；其余多模态样本在这条路径上仍可能失败，接真实读图通道前不要把它们当作 Agent 的缺陷。控制台已走真实的 `ModelMediaParser`，两条链路不一样。
- **“风险等级”声称没有全链路拦截**：金融主干的 `validate_summary` 会用 `_RISK_LEVEL_CLAIM` 拦住“风险等级为 L2”这类没有测评依据的话，但它只在多步汇总时运行；单步路径直接透传子 Agent 的解释，Steward 的 `_coordinate` 也只校验数字是否来自子结果。实测“有什么股票值得买”偶尔仍会写出“本次风险等级为 L2”，需要时把同样的校验补到 Steward 汇总层（注意别误伤 F5 真正完成测评后的等级）。
- **数据集里仍有依赖不存在能力的样本**：除 R1 外，还有“同上 / 接上一条”这类依赖前序问题的写法，评测装置只对带 `[上文：…]` 标注的样本做了处理。
- 健康请求审核是模型调用，急症拦截不再是零延迟（关推理后约 1–2 秒）；模型误判急症的可能性无法完全排除，目前靠“失败即报警”和急症关键词强制送审兜底。
- **held-out 约定冲突**：原约定是把测试集放到仓库外的 `PA_HELDOUT_DIR`；`steward/fenhe` 改成把 352 条验收样本连同参考答案提交在 `benchmarks/datasets/cases_v*.jsonl`，靠 `access=acceptance_only` 做访问控制。合回 `main` 前需要确认采用哪种约定；无论哪种，prompt 和测试都不能引用验收样本。
- 部分 `cases_v*.meta.json` 的 `path` 字段仍是同事本机的绝对路径（`/Users/finhe/...`），只是元数据，不影响加载。
- 产品中间档是推断的：储蓄率 0–20% 关注、<0 风险；负债收入比 40–50% 关注、≥50 风险。需要产品最终确认。
