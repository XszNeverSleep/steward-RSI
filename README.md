# steward-RSI — Hierarchical Personal Agent

分层 Personal Agent 研究平台：**Steward（大内总管）+ Financial / Health 子 Agent + Verifier + RSI Optimizer**。
Steward 是唯一和用户对话的入口，负责理解、拆任务、调子 Agent、追问、汇总和记忆；领域计算与健康判断都在子 Agent 内完成。RSI 闭环用 Verifier 给批跑结果判分，再由 Optimizer（本机 `tclaude`，模型固定 HY4）在隔离 worktree 里改代码，过守卫、测试和门禁后由人决定是否采纳。

> 当前状态（2026-12-23）：Steward、金融 F1–F7、健康 Agent、加密记忆、Steward 控制台、RSI 测试台、Verifier、Optimizer、版本中心和自动迭代都可用。RSI 的已知局限：通过率噪音约 ±3/64，比较只看“通过数变多”，没有防单条退化的门槛（详见 [CLAUDE.md](CLAUDE.md#rsi-闭环verifier--optimizer--版本)）。

---

## 1. 现在能做什么

### Steward（入口）

- **任务分派**：一次路由模型输出 1–3 个步骤，支持多域并行和一层依赖（`after` / `pass_from`）。
- **追问**：把子 Agent 的 `needs_input` 合并成答题卡，跨轮续跑。
- **汇总**：多域时生成一条流式回复，各域原文折叠在过程块里；L3 安全闸原样置顶，L2 缺风险提示时补一行。
- **闲聊自答**：寒暄、写诗、问“你能做什么”由 Steward 直接回答。
- **越界拒答**：法律咨询、医疗诊断/用药、编程实现等回固定拒答。
- **记忆**：财务事实、上次财务诊断、健康稳定字段、中文事件记忆；通过控制台「记忆」面板查看与删除。

### 金融子 Agent（F1–F7）

| 能力 | 目录 | 说明 |
|---|---|---|
| F1 账本管理 | `agents/financial/ledger/` | 口述流水、支付截图/小票入账、区间汇总、撤销 |
| F2 财务健康诊断 | `agents/financial/diagnosis/` | 储蓄率、负债收入比、应急金、资产负债率与雷达图 |
| F3 预算生成 | `agents/financial/budget/` | 50/30/20 + 固定支出/生活底线，合计严格等于收入 |
| F4 财务规划计算器 | `agents/financial/planning/` | 房贷/车贷/提前还款/教育金/首付储蓄等确定性计算 |
| F5 风险测评与配置 | `agents/financial/allocation/` | 8 题问卷、分档、资产配置比例与估算回撤 |
| F6 诈骗风险识别 | `agents/financial/fraud/` | YAML 规则库、风险等级、L3 安全账户拦截 |
| F7 市场行情与估值 | `agents/financial/market/` | 指数/汇率/黄金/A 股与港股个股、逐日表格与线图 |
| 主干编排 | `agents/financial/orchestrator/` | LangGraph Plan & Execute + ReAct |

### 健康子 Agent

档案管理、身体指标（BMI/BMR/TDEE）、化验单解读、症状分诊、饮食、运动计划、手机健康数据（加密缓存，可选），以及 K1–K4 组合。详见 [`integrations/health/README.md`](integrations/health/README.md)。

---

## 2. 本地开发

要求：Python 3.12、[uv](https://docs.astral.sh/uv/)、macOS / Linux。

```bash
uv sync
cp .env.example .env
# 必填：TOKENLINK_API_KEY
# 可选：TOKENLINK_hy4_flash_API_KEY（不填时复用 TOKENLINK_API_KEY）

# 生成健康/记忆加密密钥（写进 .env，务必备份；丢了数据打不开）
uv run python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())"
#   HEALTH_DATA_DIR=artifacts/health
#   HEALTH_ENCRYPTION_KEY=<上一步生成的 base64>
#   HEALTH_USER_ID=local
chmod 600 .env
```

常用命令：

```bash
uv run agent console --port 8766 --open     # Steward 控制台 http://127.0.0.1:8766/
uv run agent testbench --port 8765          # RSI 测试台   http://127.0.0.1:8765/
uv run agent rsi --iterations 1 --batch 64  # RSI 自动迭代
uv run agent run steward "我有 20 万闲钱怎么理财"   # 一次性跑某个 Agent（steward / financial / health）
```

`agent` 只有 `run` / `console` / `testbench` / `rsi` 四个子命令。

---

## 3. 部署（DevCloud）

线上部署在 DevCloud 开发机上，用 [`scripts/start_services.sh`](scripts/start_services.sh) 一键启停。对外只暴露 80/443 网关，所有后端只绑回环地址。

```bash
scripts/start_services.sh           # 停掉旧进程并全部重启（首次会自动 uv sync）
scripts/start_services.sh status    # 端口与健康检查
scripts/start_services.sh stop      # 全部停止
```

| 端口 | 服务 | 启动方式 |
|---|---|---|
| 80 / 443 | 网关 `scripts/devcloud_gateway.py`（HTTPS、登录、路径分发） | 对外入口 |
| 8080 | 产品介绍页 `site/serve.py` | 公开，网关 `/` |
| 8766 | Steward 控制台 `personal_agent.cli.console.server` | 网关 `/console/`，需登录 |
| 8765 | RSI 测试台 `agent testbench` | 网关 `/testbench/`，默认仅管理员 |
| 8767 | 手机健康数据接收 `personal_agent.cli.phone_upload` | 网关 `/health/api/v1/*`，设备令牌鉴权 |

网关路由：

| 路径 | 说明 |
|---|---|
| `/` | 介绍页（公开） |
| `/login`、`/auth/*` | 登录 / 注册 / 退出 |
| `/console/` | Steward 控制台（登录后可用，账号间会话、记忆、手机数据互相隔离） |
| `/testbench/` | RSI 测试台 |
| `/admin/` | 账号管理（仅管理员） |
| `/devices/` | 连接手机：签发 / 撤销上传令牌、下载根证书 |

可选环境变量（在执行脚本前 export）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PA_PUBLIC_DOMAIN` | `steward-rsi.devcloud.woa.com` | 对外主域名，写进自签证书 |
| `PA_EXTRA_DOMAINS` | `finhe-any1.devcloud.woa.com` | 证书里额外的域名，逗号分隔 |
| `PA_AUTH_REGISTER` | `1` | `0` 关闭自助注册，只能由管理员开通 |
| `PA_TESTBENCH_ROLE` | `admin` | `any` 时所有登录账号都能进测试台 |
| `PA_OPTIMIZER_COMMAND` | — | `tclaude` 不在 PATH 时指向它的绝对路径 |
| `PA_BIND` | `0.0.0.0` | 介绍页监听地址 |
| `PA_HEALTH_LEGACY_ACCOUNT` | `finhe` | 沿用本机原有健康档案 / 手机数据的账号 |

账号管理（账号库 `artifacts/personal-console/accounts.sqlite3`，scrypt 哈希，会话 12 小时）：

```bash
.venv/bin/python scripts/gateway_auth.py list
.venv/bin/python scripts/gateway_auth.py add <名字> [--admin]
.venv/bin/python scripts/gateway_auth.py passwd <名字>
.venv/bin/python scripts/gateway_auth.py admin|unadmin|remove <名字>
```

日志在 `artifacts/logs/`（`devcloud-gateway.log`、`console-8766.log`、`testbench-8765.log`、`phone-upload-8767.log`、`site-serve.log`）。

> - 换 DevCloud 环境（改名 / 迁移）后直接重跑脚本，网关会按当前 IP 与域名重签证书。
> - 测试台需要长跑，Verifier / Optimizer 子进程不要随意中断；控制台也应单进程长跑（健康续跑令牌在进程内存里）。
> - 测试台首次启动会把当前工作区存成基线版本 `v0`（`refs/rsi/versions/v0`），建议代码整理好再首次启动。

<details>
<summary>旧版 Mac 局域网入口（不再维护）</summary>

`cli/intranet_gateway.py`（8898）→ `cli/unified_site.py`（8897）→ `cli/account_console.py`（8896）/ `cli/lan_viewer.py`（8895）→ 测试台（8765）这条链路是早期在 Mac 上给局域网同事用的，只放行私网段。代码仍在，DevCloud 部署不再使用。授予管理员 / 审核员可用：

```bash
uv run python -m personal_agent.cli.account_console set-admin <用户名> [--revoke]
uv run python -m personal_agent.cli.account_console set-reviewer <用户名> [--revoke]
```

</details>

---

## 4. 两个界面

### Steward 控制台（8766）

- **对话**：聊天、多域任务、闲聊、图片上传（选择 / 粘贴 / 拖拽）；会话可恢复。
- **答题卡**：金融 / 健康结构化问题合并成一张卡，数字字段带单位。
- **调用链**：每轮的步骤、状态、安全级别、耗时、模型调用次数。
- **记忆**：财务事实（可逐项删除）、上次财务诊断、健康记忆、事件记忆、健康档案（只读）。
- **示例**：常见金融 / 健康 / 多域 / 安全闸示例，点一下填入输入框。

### RSI 测试台（8765）

- 指定代码版本，把 Steward 对评测数据集端到端批跑（每个样本用隔离的档案和记忆）。
- HY4 Verifier 逐样本判分：追问通过 / 回答通过 / 失败 / 待定 / 待补充。
- Optimizer 只看训练集和用户样本的总结，在 worktree 里改代码，经守卫、回归测试和门禁后由人选择实验更新 / 正式更新 / 保持 / 丢弃。
- 用户对话审定（`#admin`）、数据审计、版本中心与回滚、记忆与健康档案校准。

当前数据集是 `benchmarks/datasets/cases_v5`：1458 条训练 + 352 条验收（`acceptance_only`，不进 Verifier 证据和 Optimizer）。`cases_v2` 是从 Excel 导入的原始数据，`cases_v4` 是已冻结的审定版本，只作留档。

---

## 5. 仓库结构

```text
steward-RSI/
├── src/personal_agent/
│   ├── contracts/          # 最底层 Pydantic 契约（DRAFT）
│   ├── runtime/            # 模型路由、prompt 模板、加密存储、上下文/预算、tracing、media、tools
│   ├── agents/             # steward / financial / health（三者互不导入）
│   ├── verification/       # 确定性判分 + HY4 逐样本判分、总结、分组、归因
│   ├── evaluation/         # testbench（批跑、适配器、fixtures、数据审计、前端）、版本中心、候选门禁
│   ├── optimization/       # Optimizer、rsi_loop、spec_builder、guards、tclaude 后端
│   └── cli/                # wiring、console、testbench_app、账号、手机上传、旧局域网入口
├── tests/                  # unit / regression / integration
├── configs/                # models.yaml（角色→模型）、optimization_scope.yaml（Optimizer 可改范围）
├── benchmarks/datasets/    # cases_v2 / v4 / v5 + 媒体
├── data/mock/              # 模拟数据
├── integrations/health/    # iOS App / Swift CLI / MCP
├── scripts/                # DevCloud 网关、登录、手机入口、启停脚本、录屏处理
├── site/  banner/          # 产品介绍页、banner 导出
├── docs/                   # PRD、ARCHITECTURE、ADR、能力定义与 Case 集、实施计划
└── artifacts/              # 本地运行数据（gitignored）
```

依赖方向由 `.importlinter` 强制：`cli → optimization → evaluation → verification | agents → runtime → contracts`。

---

## 6. 一轮对话怎么走

1. 载入 `constraints.steward_session` 和长期记忆。
2. 路由模型（hy4）输出意图：`task` / `chitchat` / `out_of_scope` / `memory` / `answer` / `cancel`。
3. `task` 输出 1–3 个步骤；互不依赖的并行，`after` 表示一层依赖，`pass_from` 传递上游结论。
4. 通过 `AgentRegistry` 调子 Agent：金融带 `profile`（6 个财务数字）、`orchestrator_state`、`today`；健康带会话上文和稳定身体字段，跨域传健康结果前须用户同意。
5. 子 Agent 返回 `structured_output`（status / data / sections / safety_level），Steward 汇总成一条回复。
6. 更新会话、写记忆，把 `session` 带回下一轮。

状态映射：`success` → `SUCCESS`；`need_info` / `safety_confirm` → `NEEDS_INPUT`；`fail` → `FAILED`。

---

## 7. 记忆与存储

`HEALTH_DATA_DIR` + `HEALTH_ENCRYPTION_KEY` 同时配置才启用加密库（`artifacts/health/health.sqlite3`，AES-GCM）；只配一个会直接报错，密钥错误不会静默降级。

| 数据 | 规则 |
|---|---|
| 财务事实 | 只存用户明确说过的 6 个数字：月收入/月支出/每月还贷/可动用存款/总资产/总负债 |
| 上次财务诊断 | 日期、短板、最多 6 个指标；只展示，不参与计算 |
| 健康记忆 | 答题卡提交的稳定字段：身高/体重/年龄/性别/活动量/目标 |
| 事件记忆 | 用户说“记住…”的中文事件（健康/金融/生活），可逐条删除 |
| 健康档案 | 健康 Agent 自己的档案，用户确认才保存 |
| 拒绝项 | 删除后不再自动提起 |

**不入记忆**：推导值（储蓄率、月供、结余）、症状/用药/报告指标、行情与一次性消费。密钥丢失 = 数据不可恢复，请把 `HEALTH_ENCRYPTION_KEY` 备份到密码管理器。

---

## 8. 日志与运行数据

都在 gitignore 的 `artifacts/` 下，可随时删除（加密库、账号库、版本中心状态除外）：

```text
artifacts/traces/<trace_id>.jsonl          # 事件树：span、耗时、token、脱敏 payload
artifacts/traces/<trace_id>.calls.jsonl    # 完整 prompt、模型原文、工具入参/返回（PA_RECORD_MODELS=0 关闭）
artifacts/testbench/runs/                  # 批跑记录与 Verifier 结果
artifacts/testbench/optimizer/             # Optimizer 任务
artifacts/testbench/versions/              # 版本中心状态（不要删）
artifacts/testbench/rsi/loop/              # 自动迭代每轮记录与 tclaude 日志
artifacts/market_cache/                    # 行情缓存（可重建）
artifacts/logs/                            # 服务日志
artifacts/health/  personal-console/  conversation-log/   # 加密库与账号库（不要删）
```

---

## 9. 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `TOKENLINK_API_KEY` | 是 | tokenlink OpenAI 兼容接口凭证 |
| `TOKENLINK_hy4_flash_API_KEY` | 否 | `sub_agent` 专用；不填时复用 `TOKENLINK_API_KEY` |
| `HEALTH_DATA_DIR` / `HEALTH_ENCRYPTION_KEY` | 推荐 | 加密库目录与密钥，必须同时配置 |
| `HEALTH_USER_ID` | 否 | 本机主体标识 |
| `PA_WORKTREE_DIR` | Optimizer | 候选 worktree 目录（仓库外，默认 `../.steward-rsi-worktrees`） |
| `PA_HELDOUT_DIR` | 评测 | 仓库外的 held-out 数据目录 |
| `HEALTHSYNC_*` | 可选 | 手机同步 / MCP，见 `integrations/health/README.md` |

`.env` 已 gitignore，保持 `chmod 600`；不要把密钥写进 commit、日志或 trace。

---

## 10. 测试与检查

```bash
uv run pytest -q -m "not live"                   # 确定性测试
uv run pytest tests/regression/financial -m live # 真实模型
uv run ruff check .
uv run lint-imports                              # 分层 + 领域独立性（CI 只跑这一项）
```

添加能力、测试断言约定、“不用正则理解文字”等开发准则见 [CLAUDE.md](CLAUDE.md)。

---

## 11. 文档索引

- [CLAUDE.md](CLAUDE.md)：开发约定、能力状态、RSI 闭环细节、各能力实现经验
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：目录职责、依赖方向、协议（早期设计文档，以代码和 CLAUDE.md 为准）
- [docs/PRD.md](docs/PRD.md)：产品目标与阶段
- [docs/plans/Verifier与Optimizer闭环实施计划.md](docs/plans/Verifier与Optimizer闭环实施计划.md)：RSI 闭环设计与已定决策
- [integrations/health/README.md](integrations/health/README.md)：健康 Agent、iOS App、MCP
- [src/personal_agent/agents/financial/README.md](src/personal_agent/agents/financial/README.md)：金融能力与主干约定
- [src/personal_agent/agents/steward/README.md](src/personal_agent/agents/steward/README.md)：Steward 状态机、记忆、子 Agent 约定
- [site/README.md](site/README.md)：产品介绍页
