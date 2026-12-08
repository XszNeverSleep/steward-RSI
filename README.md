# steward-RSI — Hierarchical Personal Agent

分层 Personal Agent 研究平台：**Steward（大内总管）+ Financial / Health 子 Agent + Verifier + RSI Optimizer**。  
Steward 是唯一和用户对话的入口，负责理解、拆任务、调子 Agent、追问、汇总和记忆；领域计算与健康判断都在子 Agent 内完成。

> 当前状态（2026-11-27）：Steward、金融 F1–F7、健康 Agent、加密记忆和本地可视化工作台可用；Verifier / Evaluation / Optimizer 仍是接口或骨架。产品文档见 [`docs/`](docs/)。

---

## 1. 现在能做什么

### Steward（入口）

- **任务分派**：一次路由模型输出 1–3 个步骤，支持多域并行和一层依赖（`after` / `pass_from`）。
- **追问**：把子 Agent 的 `needs_input` 合并成答题卡，跨轮续跑；金融答案跨轮累积后入记忆，健康答案归一化单位并保留本会话历史。
- **汇总**：按域分段展示子 Agent 原文；多域时再生成一句协调结论（数字必须来自子结果）；L3 安全闸原样置顶，L2 缺风险提示时补一行。
- **闲聊自答**：寒暄、写诗、笑话、问“你能做什么”由 Steward 用 hy4 直接回答，不调子 Agent。
- **越界拒答**：法律咨询、医疗诊断/用药、编程实现等回固定拒答，状态 `fail`。
- **记忆**：查看/删除财务事实、上次财务诊断、健康稳定字段；对话里不展示记忆清单，只通过「记忆」面板。

### 金融子 Agent（F1–F7）

| 能力 | 目录 | 说明 |
|---|---|---|
| F1 账本管理 | `agents/financial/ledger/` | 口述流水、支付截图/小票入账、区间汇总、撤销 |
| F2 财务健康诊断 | `agents/financial/diagnosis/` | 储蓄率、负债收入比、应急金、资产负债率与雷达图 |
| F3 预算生成 | `agents/financial/budget/` | 50/30/20 基础 + 固定支出/生活底线，合计严格等于收入 |
| F4 财务规划计算器 | `agents/financial/planning/` | 房贷/车贷/提前还款/教育金/首付储蓄等确定性计算 |
| F5 风险测评与配置 | `agents/financial/allocation/` | 8 题问卷、分档、资产配置比例与估算回撤 |
| F6 诈骗风险识别 | `agents/financial/fraud/` | YAML 规则库、风险等级、L3 安全账户拦截 |
| F7 市场行情与估值 | `agents/financial/market/` | AKShare 指数/汇率/黄金、区间涨跌、逐日表格/线图、A 股估值 |
| 主干编排 | `agents/financial/orchestrator/` | LangGraph Plan & Execute + ReAct，按 `capability_id` 调原子能力 |

### 健康子 Agent

- 档案：`health.manage_profile`（草稿、确认保存、查看、删除）
- 身体指标：`health.calculate_body_metrics`（BMI / BMR / TDEE / 目标热量 / 心率）
- 报告：`health.analyze_report`
- 症状分诊：`health.triage_symptoms`
- 饮食：`health.manage_diet`
- 运动：`health.generate_exercise_plan`
- 手机数据：`health.query_phone_data`（加密 HealthKit 缓存，可选）
- 组合：K1 报告+档案、K2 饮食+运动、K3 打卡+预算、K4 档案摘要

健康档案使用独立的加密 SQLite；iOS App / USB 同步 / MCP 说明见 [`integrations/health/README.md`](integrations/health/README.md)。

---

## 2. 快速开始

要求：Python 3.12、[uv](https://docs.astral.sh/uv/)、macOS / Linux。

```bash
uv sync

cp .env.example .env
# 必填：TOKENLINK_API_KEY
# 可选：TOKENLINK_hy4_flash_API_KEY（不填时复用 TOKENLINK_API_KEY）

# 生成健康/记忆加密密钥（写进 .env，务必自行备份；丢了数据打不开）
uv run python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())"
# 然后在 .env 写：
#   HEALTH_DATA_DIR=artifacts/health
#   HEALTH_ENCRYPTION_KEY=<上一步生成的 base64>
#   HEALTH_USER_ID=local
chmod 600 .env

uv run agent --help
```

常用命令：

```bash
# Steward 可视化控制台（端口 8766）
uv run agent console --port 8766 --open

# RSI 测试台（端口 8765）
uv run agent testbench --port 8765

# 一次性跑某个 Agent
uv run agent run steward "我有 20 万闲钱怎么理财"
uv run agent run financial "帮我做个财务健康诊断"
uv run agent run health "算一下我的 BMI，身高 175 体重 80"

# 健康 CLI
uv run python -m personal_agent.agents.health --help
```

### 重启单一控制台与测试台引擎

对外只有一个 HTTPS 入口 `https://10.2.39.116:8898/`：聊天控制台在 `/`，测试台在 `/testbench`。普通成员只看脱敏摘要；管理员登录后经本机引擎获得批跑、Verifier、Optimizer、版本中心、对话审定的全功能。链路为 `intranet_gateway(8898)` → `unified_site(8897)` → `account_console(8896)` / `lan_viewer(8895)` → `agent testbench(8765)`。

内部源站只绑 `127.0.0.1`，日志写到 `artifacts/logs/`。重启前先停掉占用端口的旧进程，并务必**在项目根目录**执行（否则找不到 `artifacts/logs`）：

```bash
cd /Users/finhe/大内总管/steward-RSI
mkdir -p artifacts/logs

# 1) 唯一控制台（账号、HTTPS、聊天；--persist-traces 落盘调用链与模型原文）
kill $(lsof -t -iTCP:8896 -sTCP:LISTEN) 2>/dev/null
nohup .venv/bin/python -m personal_agent.cli.account_console serve \
  --host 10.2.39.116 --subnet 10.2.0.0/16 --port 8896 --persist-traces \
  >> artifacts/logs/personal-console-8896.log 2>&1 &

# 2) 网站查看器（管理员登录后代理到 8765 引擎）
kill $(lsof -t -iTCP:8895 -sTCP:LISTEN) 2>/dev/null
nohup .venv/bin/python -m personal_agent.cli.lan_viewer \
  --public-host lung-completing-reporting-unit.trycloudflare.com \
  --run <可查看的本机运行ID> >> artifacts/logs/site-viewer.log 2>&1 &

# 3) 统一网站源站
kill $(lsof -t -iTCP:8897 -sTCP:LISTEN) 2>/dev/null
nohup .venv/bin/python -m personal_agent.cli.unified_site \
  --public-host lung-completing-reporting-unit.trycloudflare.com \
  --console-authority 10.2.39.116:8896 --console-host 10.2.39.116 \
  --console-port 8896 --viewer-port 8895 --port 8897 \
  >> artifacts/logs/unified-site.log 2>&1 &
```

`intranet_gateway(8898)` 由守护循环自动重启；`agent testbench --port 8765` 是测试台引擎，需保持长跑（Verifier / Optimizer 子进程不要随意中断）。用 `curl -s http://127.0.0.1:8765/api/status` 查看引擎状态（含 HY4 Verifier / Optimizer 是否就绪）；`/` 与 `/testbench` 经 8898 都应为 200，未登录时 `/api/versions` 返回 401。

> 端口 8765 很容易冲突；与其他本地服务同时开时请换端口。  
> 控制台必须**单进程长跑**：健康的续跑令牌保存在进程内存里，重启后未答问题需要重新发起。  
> `--persist-traces` 会把登录用户的调用链和模型原文写入 `artifacts/traces/`；按隐私要求不落盘时去掉该参数即可。

---

## 3. Steward 可视化工作台

启动：`uv run agent console --port 8766 --open` → <http://127.0.0.1:8766/>

功能：

- **对话**：聊天、多域任务、闲聊；支持会话恢复。
- **答题卡**：金融/健康结构化问题合并成一张卡；数字字段带单位（元 / cm / kg / 岁），支持单选、确认、进度显示。
- **本轮回执**：每个目标的步骤、状态、安全级别、span 耗时、模型调用次数，以及本轮 `trace` / `calls` 文件路径。
- **记忆抽屉**：
  - 财务事实（6 个槽位，可删除；删除后进 `declined`，不再自动问）；
  - 上次财务诊断（日期、指标、短板，仅供参考，不参与计算）；
  - 健康记忆（答题卡提交的稳定身体字段，可一键清除）；
  - 健康档案（加密库，只读；删除请在健康对话里走确认流程）。
- **测试用例抽屉**：常见金融/健康/多域/安全闸示例，点一下填入输入框。
- **并发行为**：一轮对话进行中可以打开记忆查看；删除/清除会等到本轮结束后再执行。

控制台健康数据只对 loopback 请求返回值；非本机访问不返回健康数值。

---

## 3.5 RSI 测试台

启动：`uv run agent testbench --port 8765` → <http://127.0.0.1:8765/>

RSI 自迭代闭环的操作界面。可以指定代码版本把 Steward 对评测数据集跑端到端（每个样本用隔离的档案和记忆），HY4 Verifier 逐样本判分（追问通过 / 回答通过 / 失败 / 待定 / 待补充，待补充时可补充信息再续跑），再把只含训练集和用户样本的总结交给 Optimizer（本机 tclaude，模型固定 HY4），在隔离的 git worktree 里直接改代码、经守卫与回归测试和 Gate 后，由弹窗选择实验更新 / 正式更新 / 保持 / 丢弃。顶部按钮还提供数据审计（缺图修复、同族标记、验收权限、审计清单与数据版本冻结）、闭环流程图、用户对话分组、版本中心与回滚、记忆与健康档案的查看和校准。

352 条独立验收集按用例标 `acceptance_only`，不会进入 Verifier 证据、RSI 任务包或 Optimizer；验收运行只允许使用已冻结的数据版本（当前为 `cases_v4`）。真实 HY4 调用需在 `.env` 配好 `TOKENLINK_API_KEY` 后才可用。首次启动会把当前工作区存成基线版本 `v0`（写入 git ref `refs/rsi/versions/v0`），建议代码整理好后再第一次启动。详见 [`docs/plans/Verifier与Optimizer闭环实施计划.md`](docs/plans/Verifier与Optimizer闭环实施计划.md)。

运行列表按来源分成「训练评测」和「Optimizer 回归」两组：Optimizer 自己发起的定向回归、完整训练回归不会混进人工训练评测。这个标记落在运行清单的 `origin` 字段（`manual` / `optimizer`），历史运行按标签前缀 `t-xxxx` 回填识别。

### 局域网共享入口与邀请码

> 当前部署只启动上面的统一入口（8898），同一套账号库与邀请码仍适用；下面是早期局域网直连入口的运维参考。

两个 HTTPS 入口，均只放行私有网段 `10.2.0.0/16`。自签证书首次生成后持久化在 `artifacts/` 下（私钥 `0600`，有效期 10 年），重启复用同一张证书——同事在浏览器信任一次后长期有效，不必每次重启重新信任。只有证书临近过期或本机 IP 变化时才会重新生成。

| 入口 | 地址 | 未登录 / 普通成员 | 管理员登录后 |
|---|---|---|---|
| 共享测试台 | <https://10.2.39.106:8885/> | 脱敏训练评测，可发起/取消，结果经投影 | 与本机测试台功能完全一致 |
| 个人控制台 | <https://10.2.39.106:8886/> | 需登录才能使用 | 与普通账号相同（账号、健康档案、记忆各自独立） |

**两个入口各用一个统一邀请码，互不通用**：

| 用途 | 邀请码 | 注册后的角色 |
|---|---|---|
| 共享测试台（`8885`） | `j3h0ideqxtQg9QkwnTzbo4Jnmz7ZWLyTJeM3ySSJ9r4` | 管理员：登录即全功能；不注册只能看普通成员的脱敏内容 |
| 个人控制台（`8886`） | `uJL7seZn-MNG7NgCNmeiIgIiXve5JnL8ElSDb9w1e18` | 普通用户：各人账号、健康档案、记忆独立 |

两个码都可重复使用、注册人数不限。拿测试台码去控制台注册、或反过来，都会被拒绝。注册时自定用户名和密码，密码只存 scrypt 哈希，邀请码只存 SHA-256 摘要。管理命令：

```bash
cd /Users/finhe/大内总管/steward-RSI

# 更换测试台统一码（旧码立即失效，已注册账号不受影响）
uv run python -m personal_agent.cli.account_console invite --shared --admin

# 更换控制台统一码
uv run python -m personal_agent.cli.account_console invite --console

# 把某个既有邀请码登记为测试台 / 控制台统一码（码字符串不变）
uv run python -m personal_agent.cli.account_console invite --shared --admin --token <CODE>
uv run python -m personal_agent.cli.account_console invite --console --token <CODE>

# 停用统一码
uv run python -m personal_agent.cli.account_console invite --revoke-shared
uv run python -m personal_agent.cli.account_console invite --revoke-console

# 单独提升 / 撤销某个已注册账号的管理员权限
uv run python -m personal_agent.cli.account_console set-admin <用户名>
uv run python -m personal_agent.cli.account_console set-admin <用户名> --revoke
```

启动共享测试台：

```bash
kill $(lsof -t -iTCP:8885 -sTCP:LISTEN) 2>/dev/null
nohup .venv/bin/python -m personal_agent.cli.lan_viewer \
  --host 10.2.39.106 --subnet 10.2.0.0/16 --port 8885 --backend-port 8765 \
  --enable-runs --run <可查看的本机运行ID> > artifacts/lan-viewer/serve.log 2>&1 &
```

> ⚠️ 本文件受 git 跟踪。把上面两个邀请码提交并 push，等于把「注册即成管理员」的测试台入口和普通用户注册入口一起公开。若不需要随代码分发，请改用本地未跟踪文件保存，或提交前用 `git update-index --skip-worktree README.md` 抑制本文件的差异。

> 放行的是**来源网段**，不是 Wi‑Fi 名称。设备仍打不开时，多数是无线 AP 客户端隔离、公司路由或防火墙拦截，需要先用 `telnet 10.2.39.106 8885` 确认能否建立连接。

---

## 4. 仓库架构

```text
steward-RSI/
├── src/personal_agent/
│   ├── cli/                    # 组合根 + 入口
│   │   ├── wiring.py           # 模型、注册表、存储、上下文、.env 加载
│   │   ├── console/            # Steward 工作台（stdlib HTTP + SSE + 静态页）
│   │   └── commands/           # run / console（其余命令仍是 stub）
│   ├── agents/                 # 具体 Agent（三者互不导入）
│   │   ├── base.py             # Agent 协议、capability/stage YAML 加载
│   │   ├── registry.py         # AgentRegistry
│   │   ├── financial/          # F1–F7 + orchestrator + devtools
│   │   ├── health/             # 健康 Agent、工具、存储、prompt
│   │   └── steward/            # 路由、调度、追问、记忆、汇总、prompts
│   ├── contracts/              # 最底层 Pydantic 契约（DRAFT）
│   ├── runtime/                # 共享运行时（不能导入具体 Agent）
│   │   ├── models/             # RoleRoutedClient、OpenAI 兼容客户端、call 记录
│   │   ├── context/            # ExecutionContext.child、BudgetTracker
│   │   ├── tracing/            # EventTracer、JsonlSink、PII 打码
│   │   ├── storage/            # EncryptedJsonStore（AES-GCM SQLite）
│   │   ├── media/ tools/ policies/
│   ├── verification/           # Verifier / case verifier（部分实现）
│   ├── evaluation/             # testbench、held-out 加载（部分实现）
│   └── optimization/           # RSI Optimizer（骨架）
├── tests/
│   ├── unit/                   # runtime / cli / 小型单测
│   ├── regression/             # financial / health / steward / testbench
│   └── integration/            # Steward + 真实子 Agent
├── configs/models.yaml         # 角色 → 模型绑定（steward→hy4，sub_agent→hy4-flash）
├── benchmarks/ data/mock/      # 评测与模拟数据
├── integrations/health/        # iOS App / Swift CLI / MCP（Apache-2.0 快照）
├── docs/                       # PRD、ARCHITECTURE、ADR、产品能力/Case 文档
├── scripts/                    # 检查脚本（部分 stub）
├── artifacts/                  # 本地运行数据（gitignored）
└── .importlinter               # 分层与领域独立性约束
```

### 依赖方向（`.importlinter` 强制）

```text
cli
optimization
evaluation
verification | agents        （siblings，互不导入）
runtime
contracts
```

- `agents.steward`、`agents.financial`、`agents.health` **互不导入**；Steward 只能通过 `AgentRegistry` 和 `Agent` 协议调用子 Agent。
- `contracts/` 不能导入其他 `personal_agent` 模块。
- `runtime/` 不能导入具体 Agent。
- 共享层（`contracts/`、`runtime/`、`cli/`、`agents/base.py`、`configs/`、`.importlinter`、`pyproject.toml`）走 `shared/<topic>` 分支；金融走 `fin/<capability>`，健康走 `health/<capability>`；`main` 只接受人工合并。

### 运行时组件

| 组件 | 作用 |
|---|---|
| `runtime.models.routing.RoleRoutedClient` | 按 `steward` / `sub_agent` / `judge` 角色选择 provider/model |
| `runtime.models.recording` | `RecordingModelClient` + `JsonlCallRecorder`：记录 prompt、模型原文、工具 I/O |
| `runtime.context.ExecutionContext` | `child(request, **overrides)` 派生子上下文；预算 carve |
| `runtime.context.budget.BudgetTracker` | 子 Agent 扣费回流父级，carve 不超过父级剩余 |
| `runtime.tracing.EventTracer` / `JsonlSink` | 事件树、span、token/耗时、脱敏 payload |
| `runtime.storage.EncryptedJsonStore` | AES-GCM SQLite，按 owner + kind 存加密记录 |
| `runtime.tools` | `ToolExecutor` 协议；金融自带 `RetryingToolExecutor` |
| `agents.registry.AgentRegistry` | 注册/发现子 Agent、catalog、绑定策略 |

---

## 5. 一轮对话怎么走

1. 载入 `constraints.steward_session` 和长期记忆。
2. 调一次路由模型（hy4，`reasoning_effort=none`），输出意图：
   - `task`：金融/健康任务；
   - `chitchat`：闲聊/简单创作，Steward 自答；
   - `out_of_scope`：法律/医疗诊断/编程等，固定拒答；
   - `memory`：查看/删除记忆；
   - `answer`：回答待答问题；
   - `cancel`：放弃当前问题。
3. `task` 输出 1–3 个步骤；互不依赖的步骤并行，`after` 表示一层依赖，`pass_from` 传递上游结论。
4. 子 Agent 通过 `AgentRegistry` 调用：
   - 金融：带 `constraints.profile`（6 个财务数字）、`orchestrator_state`、`today`；
   - 健康：带会话上文和用户提供过的稳定身体字段，不复制健康档案；跨域传入健康结果前必须用户同意。
5. 子 Agent 返回 `structured_output`（status / data / sections / safety_level）；Steward 按域分段，多域生成协调结论，L3 原样置顶，L2 补风险提示。
6. 更新会话、写记忆，把 `session` 原样带回下一轮。

状态映射：产品 `success` → `SUCCESS`；`need_info` / `safety_confirm` → `NEEDS_INPUT`；`fail` → `FAILED`。

---

## 6. 记忆与存储

### 位置

```text
artifacts/health/health.sqlite3     # 加密库（AES-GCM），金融记忆 + 健康档案
artifacts/memory/<owner>.json       # 仅无密钥的开发回退或旧数据；首次启动会迁移后删除
```

`HEALTH_DATA_DIR` + `HEALTH_ENCRYPTION_KEY` 同时配置才启用加密库；只有一个配置会直接报错，密钥错误也不会静默降级。相对 `HEALTH_DATA_DIR` 按仓库根解析。

### 存什么

| 数据 | 位置 | 规则 |
|---|---|---|
| 财务事实 | `kind=memory` → `facts` | 只存用户明确说过的 6 个数字：月收入/月支出/每月还贷/可动用存款/总资产/总负债；答题卡成功提交会跨轮累积后入库 |
| 上次财务诊断 | `kind=memory` → `domain_state.financial.last_diagnosis` | 日期、短板、最多 6 个指标；只展示，不参与计算 |
| 健康记忆 | `kind=memory` → `domain_state.health.fields` | 答题卡提交的稳定字段：身高/体重/年龄/性别/活动量/目标；只注入健康任务 |
| 健康档案 | `kind=profile` / `kind=history` | 健康助手自己的档案，必须用户确认才保存；删除只删这两个 kind |
| 拒绝项 | `kind=memory` → `declined` | 删除后不再自动提起 |

**不入记忆**：子 Agent 推导值（储蓄率、月供、结余）、症状/用药/报告指标、行情与一次性消费、健康档案内容（除非用户明确保存）。

### 删除

- 财务事实：记忆抽屉逐项删除，进入 `declined`。
- 健康记忆：记忆抽屉「清除健康记忆」。
- 健康档案：健康对话里说“删除全部健康数据”，走健康自己的确认流程。
- 密钥丢失 = 数据不可恢复；请把 `HEALTH_ENCRYPTION_KEY` 备份到密码管理器。

---

## 7. 日志与排障

每轮对话产生两个文件（都在 gitignore 的 `artifacts/` 下）：

```text
artifacts/traces/<trace_id>.jsonl         # 事件树：span、耗时、token、状态、脱敏 payload
artifacts/traces/<trace_id>.calls.jsonl   # 完整 prompt、模型原文、参数、工具入参/返回
```

### 事件流（`<trace_id>.jsonl`）

- 只放元数据：`intent_parsed`、`agent_handoff`、`span_start/end`、`tool_call/tool_result`、`task_finished` 等。
- payload 经过 `mask_pii` 打码（证件/银行卡/手机号），不含完整用户原文。
- 适合看“执行了哪些步骤、谁调了谁、耗时多少”。

### 调用日志（`<trace_id>.calls.jsonl`）

- `type=model_call`：完整的 system/user prompt、`response.content`、`tool_calls`、`finish_reason`、token 用量、`latency_ms`、`span_id`。
- `type=tool_call/tool_result`：工具名、入参、返回；长列表摘要成 `{"count", "first", "last"}`。
- 字符串 64KB、单条 200KB 上限；PII 打码、**金额/数值保留**（供后续 Verifier 使用）。
- 只存在本地，不上报 LangFuse；文件在 gitignore 的 `artifacts/` 下。
- 关闭：`PA_RECORD_MODELS=0`，或 `agent run --no-model-log` / `agent console --no-model-log`。

### 去哪里找

- 控制台「本轮回执」直接显示本轮 `trace` 和 `calls` 路径、模型调用次数。
- `agent run` 结束会打印 `trace:` / `calls:`。
- 命令行：

```bash
ls -t artifacts/traces | head
uv run python - <<'PY'
import json, pathlib
p = next(pathlib.Path("artifacts/traces").glob("*.calls.jsonl"))
for line in p.read_text().splitlines():
    e = json.loads(line)
    if e.get("type") == "model_call":
        print(e["role"], e["latency_ms"], e["usage"])
PY
```

其他本地数据：

```text
artifacts/health/health.sqlite3   # 加密记忆/健康档案（不要提交）
artifacts/market_cache/           # AKShare 行情缓存
artifacts/memory/                 # 无密钥回退/旧 JSON（正常应迁移后为空）
artifacts/devtools/               # 金融 devtools 本地产物
```

控制台服务端日志输出到启动它的终端（stdout），包含 turn 状态和 trace 路径。

---

## 8. 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `TOKENLINK_API_KEY` | 是 | tokenlink OpenAI 兼容接口凭证 |
| `TOKENLINK_hy4_flash_API_KEY` | 否 | `sub_agent` 专用；不填时复用 `TOKENLINK_API_KEY` |
| `HEALTH_DATA_DIR` | 推荐 | 加密库目录，默认 `artifacts/health`（相对仓库根） |
| `HEALTH_ENCRYPTION_KEY` | 推荐 | base64 32 字节密钥；必须与 `HEALTH_DATA_DIR` 同时配置 |
| `HEALTH_USER_ID` | 否 | 本机主体标识，默认 OS 用户；控制台用 `local` |
| `PA_HELDOUT_DIR` | 评测时 | 仓库外的 held-out 数据目录 |
| `PA_WORKTREE_DIR` | Optimizer | 候选 worktree 目录（仓库外） |
| `HEALTHSYNC_*` | 可选 | 手机同步/MCP，见 `integrations/health/README.md` |

`.env` 被 gitignore；请保持 `chmod 600`，不要把密钥写进 commit、日志或 trace。

---

## 9. 测试与检查

```bash
uv run pytest -q -m "not live"          # 确定性测试
uv run pytest tests/regression/financial -m live   # 真实模型，约 2–3 分钟
uv run pytest tests/regression/steward -m live
uv run ruff check .
uv run lint-imports                     # 分层 + 领域独立性
```

测试约定（详见 `CLAUDE.md`）：

- 优先断言 `status`、`safety_level`、`data` 数值、`missing_fields`、`questions` 的 `field/kind`。
- 解释文本只断言必须出现的信息（数值、合规话术、禁止词），不钉整句措辞。
- 确定性模板引用模块常量；LLM 生成文本只做不变量断言。
- 每个能力一个测试文件，功能代码放对应能力目录。

---

## 10. 添加一个能力

1. 在 `agents/financial/<capability>/` 或 `agents/health/` 下建功能目录：模型、确定性计算/规则、LLM 抽取/解释、service。
2. 在 `tests/regression/<agent>/` 建**一个** `test_<capability>.py`，覆盖正常、缺信息、边界、安全。
3. 新增/更新 `capabilities/<name>.yaml`（`status: active`、`test_ids`）和 `stages.yaml`。
4. 更新对应 `README.md` 和能力状态表。
5. 验证：`pytest`、`ruff`、`lint-imports`，有 key 再跑 live。
6. 不要修改共享层；需要改 `contracts/ runtime/ cli/` 时单独开 `shared/<topic>` 分支并说明原因。

用户输入理解一律走模型结构化 JSON；代码只做字段校验、归一化和安全 flag → status 映射，不用正则猜语义。

---

## 11. 当前状态与已知限制

| 模块 | 状态 |
|---|---|
| Steward（路由/并行/依赖/追问/记忆/汇总/闲聊） | ✅ 可用 |
| 金融 F1–F7 + 主干编排 | ✅ 可用 |
| 健康 H1–H6 / K1–K4 + 加密档案 | ✅ 可用 |
| Steward 控制台 | ✅ 可用（单进程） |
| 模型/工具调用日志 | ✅ 可用（默认开启，可关闭） |
| `verification/` | 部分：健康 case verifier；通用 Verifier 待实现 |
| `evaluation/` | 部分：testbench / held-out 加载 |
| `optimization/` | 骨架 |
| CLI `trace/verify/eval/optimize/compare/review` | stub |
| `UserProfileStore` / 共享 `ToolExecutor` | stub（金融用自带 `RetryingToolExecutor`） |

已知限制：

- 路由完全依赖 prompt；误判只能通过改 prompt + live 回归修正。
- 最多 3 步、只支持一层依赖。
- “比现在胖 X 斤”这类相对体重目前由健康规划器换算（1 斤=0.5kg），不是 Python 工具计算。
- 健康续跑令牌在进程内存，控制台需单进程长跑。
- 跨会话只持久化 6 个财务槽位、F2 诊断摘要和健康稳定字段；偏好、账本、风险测评状态不跨会话。
- 健康档案与 Steward 健康记忆是两份数据，前者需确认保存，后者只用于少问一遍。
- `docs/大内总管_*.md`、`docs/大内总管_Case扩充数据集.xlsx` 仍只在本机，未提交（held-out）。
- `PA_ARTIFACTS_DIR` 目前仍是预留配置，日志路径固定在 `artifacts/`。

---

## 12. 文档索引

- [CLAUDE.md](CLAUDE.md)：开发约定、能力状态、各能力实现经验、测试断言约定
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：目录职责、依赖方向、协议、多模态、待决问题
- [docs/PRD.md](docs/PRD.md)：产品目标与阶段
- [docs/adr/0001-initial-decisions.md](docs/adr/0001-initial-decisions.md)：初始技术决策
- [integrations/health/README.md](integrations/health/README.md)：健康 Agent、iOS App、USB 同步、MCP、testbench
- [src/personal_agent/agents/financial/README.md](src/personal_agent/agents/financial/README.md)：金融能力与主干约定
- [src/personal_agent/agents/steward/README.md](src/personal_agent/agents/steward/README.md)：Steward 状态机、记忆、子 Agent 约定
