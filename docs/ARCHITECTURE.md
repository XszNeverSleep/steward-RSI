# Hierarchical Personal Agent — Repo Architecture v0.2

**整体形式**：Python Monorepo + CLI + 可插拔模型/工具适配器 + 独立 Agent Loop。
**设计目标**：
- 多名开发者能并行实现领域 Agent；
- 协作契约统一、日志统一；
- 可测试、可回归；
- 给 Codex 代码级优化留出清晰且安全的编辑边界。

**状态**：这是项目初期的设计文档，保留作设计依据。很多“骨架/待实现”的描述已过时（Steward、子 Agent、Verifier、Optimizer、测试台均已实现；`benchmarks/` 的分领域目录、`experiments/`、`scripts/check_registry.py` 和 CLI 的 `trace/verify/eval/optimize/compare/review` 已删除）。当前实现以代码、[README](../README.md) 和 [CLAUDE.md](../CLAUDE.md) 为准。`contracts/` 的字段仍是 **DRAFT**。

## v0.2 变更记录（相对 v0.1）

| # | 变更 | 原因 / 对应 PRD 缺口 |
|---|---|---|
| 1 | 技术选型定稿：Python 3.12 / Pydantic v2 / Typer / uv / httpx / pytest(+asyncio) / ruff / import-linter | v0.1 中留有“二选一” |
| 2 | 新增 §4.1 模型 Role 配置：代码只引用 role，具体模型绑定在 `configs/models.yaml` | 解耦模型；记录 Judge 自评偏差 |
| 3 | Agent 协议改为 async | Steward 需要并行委派；PRD/v0.1 都没说明 |
| 4 | 新增 `needs_input` 状态和 `ClarificationRequest` | PRD 提到“澄清请求”，但契约里没有对应字段 |
| 5 | 新增 §4.4 ID 体系 | PRD 用到了 `run_id`，但没有定义 |
| 6 | TraceEvent 增加 `run_id/task_id/capability_id/stage/media_ids` | v0.1 §5 要求日志带 task_id/capability_id，但 PRD 契约里缺这些字段；stage 用来对齐 Lifecycle Stage Registry |
| 7 | Capability / Tool / Stage 改为声明式注册 | 原子能力尚未冻结，变化时只改声明 |
| 8 | 新增 §5.1 LLM record/replay（cassette） | PRD 要求“Mock 确定性测试”，但没有给出实现路径 |
| 9 | Mock 数据归入 `data/mock/` 并受保护 | v0.1 没说明 Mock 数据放在哪里、归谁所有 |
| 10 | 新增只读 `UserProfileStore` | PRD 提到“偏好”，但没有对应模块 |
| 11 | 预算按父子任务传递 | PRD 要求预算，但没有说明跨 Agent 怎么传 |
| 12 | 新增 `tests/evaluator`、`tests/optimizer_safety`、`benchmarks/injected_faults` | PRD §8/§11 P2 有要求，v0.1 目录中缺失 |
| 13 | 受保护范围补充配置文件和 Mock 数据；明确测试由人编写 | 防止评测投机 |
| 14 | 新增 §9.1 Git 分支/Tag 约定 | PRD §9.7 要求“使用上一轮已批准的版本”，但没有给出约定 |
| 15 | 依赖方向用 import-linter 强制 | v0.1 §3 只是“建议” |
| 16 | 新增 §4.5 多模态（图片/PDF） | PRD/v0.1 都没有覆盖 |
| 17 | 新增 §12 待决问题 | 汇总 PRD §13 和本次新发现的问题 |
| 18 | 数据统一用 JSONL，配置用 YAML；首版去掉 SQLite 索引 | 格式统一，便于流式处理和 diff |
| 19 | 新增 §9.2 P1 两人并行约定；`CODEOWNERS` 与 `lint-imports` CI | v0.1 没有覆盖两人并行的分支流程 |

## 1. 顶层目录

```text
steward-RSI/
├── src/personal_agent/
│   ├── contracts/              # cross-module protocols (DRAFT), errors, capability/tool/stage specs, media refs, ids
│   ├── agents/
│   │   ├── base.py             # Agent Protocol + declarative loaders
│   │   ├── registry.py         # AgentRegistry (steward discovers sub-agents here)
│   │   ├── steward/            # agent.py, capabilities/*.yaml, stages.yaml, prompts/
│   │   ├── financial/          # + tools/
│   │   └── health/             # + tools/
│   ├── runtime/
│   │   ├── models/             # ModelClient, OpenAI-compat adapter, roles, record/replay
│   │   ├── tools/              # @tool decorator, ToolRegistry, ToolExecutor
│   │   ├── tracing/            # Tracer, JSONL sink, redaction
│   │   ├── context/            # ExecutionContext, BudgetTracker, UserProfileStore
│   │   ├── media/              # MediaStore, MediaAccessPolicy, converters (PDF->img/text)
│   │   ├── policies/           # Policy (limits, retries, media size)
│   │   └── config.py           # settings; secrets only from env
│   ├── verification/           # taxonomy, rules/, judge/(rubrics/), attribution/
│   ├── evaluation/             # suites, runner, gates, compare, heldout loader
│   ├── optimization/           # triage, spec_builder, workspace, guards, backends/(codex_cli)
│   └── cli/                    # main, wiring (composition root), commands/
├── tests/  unit/ integration/ regression/{financial,health,steward}/ e2e/ evaluator/ optimizer_safety/
├── benchmarks/  financial/ health/ cross_agent/ eval_specs/ injected_faults/
├── data/mock/  financial/ health/ (each with media/), profiles/
├── configs/  models.yaml budgets.yaml eval_gates.yaml optimization_scope.yaml agents/
├── experiments/  scripts/  docs/(PRD, ARCHITECTURE, adr/)
├── artifacts/                  # gitignored; override via PA_ARTIFACTS_DIR
├── .importlinter  .env.example  pyproject.toml
```

**外部目录（不在仓库内）**：
- `PA_HELDOUT_DIR`：held-out Case 和答案；
- `PA_WORKTREE_DIR`：优化候选的 git worktree；
- `PA_ARTIFACTS_DIR`（可选）：大体量的 Trace 和媒体。

held-out 数据绝不能放在优化器能读到的地方。仓库内最多存放评测接口规范和不泄漏答案的元数据。

## 2. 各目录的职责与“禁止负责”

| 模块 | 应该做什么 | 不应该做什么 |
|---|---|---|
| `contracts/` | AgentRequest/Result、TraceEvent、VerificationReport、OptimizationSpec、Capability/Tool/Stage Spec、MediaRef、ID 约定 | 业务规划、调用 LLM、导入任何其他模块 |
| `agents/steward/` | 自主 Loop、拆解、路由、Handoff、澄清、综合 | 内嵌金融/健康逻辑；导入领域 Agent 包 |
| `agents/financial/`、`agents/health/` | 完整的领域 Loop、能力声明、工具、Prompt、自检 | 依赖 Steward 或另一个领域 Agent |
| `runtime/` | 模型/工具/媒体接口、Trace、上下文、预算、凭证隔离 | 统一各 Agent 的规划/反思算法；判定任务对错 |
| `verification/` | 规则 + Judge + Trace 归因，产出带证据的报告 | 编辑 Agent、修改 Benchmark、自动发布 |
| `evaluation/` | 固定 Suite、基线/候选比较、Gate 判定、held-out 加载 | 修改被测代码；把 Codex 的自评当作依据 |
| `optimization/` | 诊断 → Spec → 隔离工作区 → 调用编码后端 → 范围守卫 → 送评 | 修改评测/评分器；绕过人工合并；写稳定分支 |
| `cli/` | 装配依赖（`wiring.py` 是唯一的组合根）、触发各流程 | 堆放业务逻辑，或变成隐形的 Agent |
| `tests/`、`benchmarks/`、`data/` | 可复现的输入、判定规则、覆盖映射 | 在优化任务中被 Codex 修改 |

## 3. 依赖方向（由 `.importlinter` 强制执行）

层次由高到低：

```
cli
optimization
evaluation
verification | agents        (siblings, must not import each other)
runtime
contracts
```

另有一条独立性约束：`agents.steward`、`agents.financial`、`agents.health` 三者之间互不导入。Steward 只能通过 `AgentRegistry` 和协议调用子 Agent。

`uv run lint-imports` 必须通过，CI/提交前都要检查。**核心原则**：Agent Loop 的实现可以自由选择；Agent 的行为边界和 Trace 格式不能自由选择。

## 4. Agent 协议、Loop 与 Handoff

**对外入口**：`async run(ctx: ExecutionContext) -> AgentResult`，其中 `ctx.request` 就是 `AgentRequest`。

`ExecutionContext` 由 CLI 或 Steward 注入，内含：
- `models`、`tools`、`tracer`、`budget`、`media`、`profiles`、`policy`。

Agent 只能通过这些对象访问外部世界，因此每次调用都会被追踪、都受预算约束。

**内部行为**：各 Agent 自行实现 Parse → Plan → Act/Tool → Reflect → Finalize，可以迭代、回退或增加步骤。

**Handoff**：Steward 用 `ctx.child(request)` 派生子上下文。子上下文包含：
- 新的 span；
- 从父预算中切出的子预算；
- 收窄后的 `tool_scope` / `media_scope`。

`AgentRequest` 中必须显式写明：`goal`、`constraints`、`context_ref`、`inputs`、`parent_task_id/parent_span_id`。不允许只靠一句自然语言作为唯一的机器可读交接形式。

### 4.1 模型 Role

代码只引用 role：`steward`、`sub_agent`、`judge`。role → provider/model/modalities 的映射写在 `configs/models.yaml`。

| role | 当前绑定 | 模态 |
|---|---|---|
| steward | tokenlink / `hy4` | text, image |
| sub_agent | tokenlink / `hy4-flash` | text, image |
| judge | tokenlink / `hy4` | text, image |

- provider 是 OpenAI 兼容接口（`https://tokenlink.woa.com/openapi/v1`）。key 只从环境变量 `TOKENLINK_API_KEY` 读取（本地放在 `.env`，已被 gitignore）。
- **已知风险**：judge 和 steward 是同一个模型，存在自评偏差（self-preference）。缓解措施：
  - 规则优先；
  - Judge 结果和人工校准集对比；
  - 等有异构模型后，只改配置即可替换。
- 每次运行把 role → model 的映射写入 `RunManifest.model_roles`。

### 4.2 状态与澄清

`AgentStatus` 的取值：

| 状态 | 含义 |
|---|---|
| `success` / `partial` / `failed` | 子 Agent 自报的执行结果 |
| `blocked` | 被预算、权限或策略中止 |
| `needs_input` | 需要用户补充信息 |

`needs_input` 时，`AgentResult.clarification` 中包含 `question / missing_fields / options / resume_token`，流程如下：
- **CLI**：把问题展示给用户，拿到回答后以 `clarification_answers` 续跑。
- **评测**：用 Case 中预置的答案模拟用户。
- **Steward**：如果子 Agent 返回 `needs_input`，Steward 要么用已有信息直接回答，要么向上冒泡。

子 Agent 的 `status=success` **不等于** Verifier 认定任务成功。

### 4.3 声明式 Capability / Tool / Stage（原子能力可变）

- **Capability**：`agents/<agent>/capabilities/<name>.yaml`，一个能力一个文件，字段见 `_TEMPLATE.yaml` 和 `contracts.capability.CapabilitySpec`。`status: draft|active|deprecated`。
- **Tool**：放在 `agents/<agent>/tools/*.py`，用 `@tool(...)` 声明（含 `accepts_mime`/`produces_mime`）。由 `ToolRegistry.discover()` 收集。工具归 Agent 所有，执行、超时、权限和 Trace 包装由 Runtime 负责。
- **Lifecycle Stage**：每个 Agent 在 `stages.yaml` 中声明自己的阶段（阶段名不强制统一）。Span 通过 `TraceEvent.stage` 标注所属阶段。
- **增删改原子能力只需改声明文件和对应的工具或 Prompt**，不需要改 Runtime、Steward 或 CLI，因为 Steward 通过 `AgentRegistry.catalog()` 动态获取能力列表。
- **`scripts/check_registry.py`**：检查每个 `active` 的 capability 和每个 stage 的 `test_ids` 都非空，并且对应的测试真实存在。未登记的功能不算完成。
- **pytest marker**：`@pytest.mark.capability("financial.x")` 和 `@pytest.mark.stage("financial.plan")` 用于反向校验覆盖。

### 4.4 ID 体系

| ID | 含义 |
|---|---|
| `run_id` | 一次具体执行（一条 CLI 命令，或评测中的一个 Case），绑定一个 RunManifest |
| `trace_id` | 一个用户任务的整棵调用树 |
| `task_id` / `parent_task_id` | 一个（子）任务及其父任务 |
| `invocation_id` | 一次 `run()` 调用；同一任务重试会产生多个 invocation |
| `span_id` / `parent_span_id` | Trace 树上的一个节点（Agent / 模型 / 工具 / Handoff / 媒体转换） |
| `case_id` | Benchmark Case |
| `candidate_id` / `rsi_iteration_id` | 优化候选 / RSI 轮次 |
| `media_id` | 媒体内容的 hash 寻址 ID |

### 4.5 多模态（图片 / PDF）

- **按引用传递**：`MediaRef(media_id, mime_type, uri, sha256, source, derived_from, meta)`。`AgentRequest.inputs` 是 `ContentPart`（text | media）的列表。`AgentResult` 和工具结果通过 `media_refs` 返回媒体。契约中不出现内联 base64。
- **来源**：用户输入经由 Steward 转交；工具也可以产出或消费媒体（如 OCR 裁剪图、PDF 分页）。
- **MediaStore**：按 sha256 内容寻址，存放在 artifact 目录。同一份内容只有一个 id，便于去重和回放。
- **访问控制**：`MediaAccessPolicy`。子 Agent 只能读取 `media_scope` 中授权的 media_id；Handoff 时由 Steward 显式授权。越权访问记为 `media_access_error`。
- **模型网关**：负责把 MediaRef 转成 OpenAI 兼容的 `image_url` content part。按 role 声明的 `modalities` 做校验，不匹配时返回 `modality_unsupported`。PDF 需先经 converter 转换（转换方式待决，见 §12）。
- **限额**：图片像素和 PDF 页数上限由 Policy 控制，并计入 Token/费用预算。
- **Trace / 脱敏**：事件中只记录 `media_ids`（以及 hash/mime），不记录原始内容。图片和 PDF 视为可能包含个人信息，Debug 快照遵循文本的留存策略。
- **回放**：cassette 的请求指纹使用媒体的 sha256。
- **Verifier**：
  - 规则可以对“从媒体抽取的结构化值”与 Ground Truth 做比对；
  - Rubric 可声明 `needs_media: true`，让 Judge 查看原图或原页；
  - 新增故障类型 `perception_error` 和 `media_access_error`。

#### 4.5.1 M0 多模态解析层（使用约定）

对应产品共享层 M0：图片 → 结构化字段 + 置信度。**机制在 runtime，模板在各 Agent**：共享代码不含任何财务/健康字段，各 Agent 在自己目录（如 `agents/health/media_templates.py`）定义 `ParseTemplate`，调用时传入。

```python
from personal_agent.runtime.media.parser import FieldSpec, ParseTemplate, parse_media

LAB_REPORT = ParseTemplate(
    doc_type="lab_report",
    description="血常规/体检报告",
    record_fields=[
        FieldSpec(name="item", label="项目名称"),
        FieldSpec(name="value", label="结果", kind="number", key=True),
        FieldSpec(name="unit", label="单位"),
        FieldSpec(name="reference", label="参考范围"),
    ],
)
result = await parse_media(ctx, ref, templates=[LAB_REPORT], agent_id="health")
```

- **输入**：`ref` 来自 `AgentRequest.inputs` 里的 `MediaPart`。`ref.media_id` 必须同时在 `request.media_scope` 中、且已通过 `MediaAccessPolicy.grant` 授权给该 agent，否则抛 `MediaAccessDenied`（→ `MEDIA_NOT_ACCESSIBLE`）。
- **输出**：`contracts.media.MediaParseResult`，`status` 为：
  - `success`：所有字段置信度 ≥ 0.85 且无关键字段；
  - `need_confirm`：存在 `needs_confirmation=True` 的字段（置信度 < 0.85，或模板里 `key=True`）。下游**不得直接用这些值计算**，先向用户确认（例如“利率是 3.9% 吗？”）；
  - `fail`：`doc_type="other"` 或没有可用字段，告知“未识别到可处理的内容”，不要强行解析。
- **列表类图片**：用 `record_fields`，每行一个 `ParsedRecord`，不合并。
- **打码**：所有字符串值经 `runtime.tracing.redaction.mask_pii` 处理（身份证前 3 后 4、银行卡前 4 后 4、手机号 `138****5678`）；`sensitive=True` 的字段整体打码。下游和日志只能看到打码后的值。
- **原图不保留**：`InMemoryMediaStore` 只在进程内存中存图，解析结束后 `discard`；trace 只发 `media_parsed` 事件（字段名、状态、`media_ids`），不含字段值。
- **模型**：一次 VLM 调用（默认 role `sub_agent`，JSON 输出），非法 JSON 重试一次；预算耗尽抛 `BudgetExhausted`（→ `BLOCKED`）。`OpenAICompatClient` 负责把 `MediaPart` 转成 `image_url` data URL，并按 role 的 `modalities` 校验。
- **类型**：目前只支持 `image/png|jpeg|webp`；PDF 抛 `ModalityUnsupportedError`（PDF 策略仍待决，见 §12）。
- **测试**：`tests/unit/test_m0_multimodal.py`；`-m live` 用一张生成的纯色图验证 tokenlink 图片通道。
## 5. Tracing 与实验管理

每个用户任务有唯一的 `trace_id`。Agent、LLM、Tool、Handoff、媒体转换都用 `span_id` / `parent_span_id` 组成调用树。每条事件至少带：
- `run_id`、`task_id`、`agent_id`；
- `capability_id`、`stage`（适用时）；
- 时间戳、状态、`payload_ref`、`version_ref`。

三个不同的存储概念：
- **Event Log**：JSONL，只追加，是唯一的事实来源。
- **Trace / Artifact**：artifact 目录中脱敏后的载荷快照和媒体，由事件中的 `payload_ref` / `media_ids` 引用。首版不建 SQLite 索引；需要查询时从 JSONL 重建，JSONL 始终是唯一的事实来源。
- **Run Manifest**：记录 git commit/dirty、config hash、prompt hash、model roles、mock 数据版本、Suite 版本、评测器版本、`replay_mode`、seed、RSI 轮次和候选 ID。

只记录公开可观察的计划、动作、结果和自检摘要，不要求隐藏的思维链。以后可以通过 OpenTelemetry exporter 迁移。

Debug 用途的完整模型原文单独存放：`artifacts/traces/<trace_id>.calls.jsonl` 记录每次模型调用的 prompt、响应、参数以及工具入参/返回值（列表摘要、PII 打码、保留数字），供 Verifier 做归因；事件日志里仍只保留元数据，不重复原文。该文件只存在于本地 artifact 目录（已 gitignore），不上报 LangFuse，可用 `PA_RECORD_MODELS=0` 关闭。

长期记忆与健康档案共用 `artifacts/health/health.sqlite3`：AES-GCM，按 `owner + kind` 分区（Steward 为 `kind=memory`，健康为 `profile`/`history`），`HEALTH_DATA_DIR` / `HEALTH_ENCRYPTION_KEY` 必须同时配置，密钥错误时直接报错而不是静默降级。健康删除只作用于自己的 kind；旧 `artifacts/memory/<owner>.json` 首次启动写入加密库、读回校验后删除明文。记忆内容与事件日志/调用日志分离，不进入 LangFuse。

### 5.1 确定性回归：record / replay

`ReplayModelClient` 包在真实 `ModelClient` 外层，有三种模式：
- `live`：直接调用真实 API；
- `record`：调用真实 API 并录制 cassette；
- `replay`：只从 cassette 读取，不访问网络。

**请求指纹** = role + messages（媒体用 sha256 表示）+ tools + params。

回归 Suite 默认使用 `replay`，保证确定性。`live` 评测重复 N 次，结果单独统计，避免把模型的随机波动当成真实提升。如果 Prompt 改动导致 cassette 失配，回归应**明确失败或标记需要重新录制**，不能静默回落到 live（具体失效策略待决，见 §12）。

## 6. Verifier → Optimizer → Regression

```text
Execution Record (Request + Result + Trace + Manifest)
        -> Verifier (Rules / Judge / RCA) -> VerificationReport
        -> Optimizer (triage -> OptimizationSpec)
        -> Isolated worktree (PA_WORKTREE_DIR) -> CodingBackend patch -> scope guards
        -> Evaluation Runner: unit -> integration -> regression -> e2e -> held-out (aggregate only)
        -> Baseline compare -> FAIL: discard | PASS: human review -> merge + tag
```

VerificationReport 分三层：
- **Outcome**：`verdict` 为 passed / failed / inconclusive；
- **Localization**：`failure_span_ids`；
- **Attribution**：`attributions[]`，可以有多个候选，可以是 `unknown`，每个候选都必须引用 span。

**职责划分**：
- **Verifier** 只能提出问题、证据和候选改进模块；
- **Optimizer** 只能生成待评审的版本；
- **Evaluation** 独立做出 Gate 判断；
- **人**保留合并权。

**范围守卫**：`optimization/guards.py` 在编码后端运行结束后，根据实际的 `git diff` 独立检查改动范围，不依赖后端的自述。

**编码后端**：用 `CodingBackend` 协议抽象，首版是 `codex_cli`，以后可以换成 Codex SDK 或 Claude Code。后端进程的环境中不放项目密钥。

## 7. 优化范围与受保护范围（`configs/optimization_scope.yaml`）

| 类别 | 默认处理 |
|---|---|
| `agents/**`（含 prompts、capabilities 声明、tools） | 允许在任务范围内修改 |
| `runtime/{models,tools,context,policies,media}/**` | 可授权修改，但必须跑完整的公共回归 |
| `runtime/tracing/**`、`contracts/**` | 默认保护，需要单独的架构评审 |
| `verification/**`、`evaluation/**`、`optimization/**`、`tests/**`、`benchmarks/**`、`data/**` | 优化任务中禁止修改 |
| `configs/{eval_gates,optimization_scope,models}.yaml`、`.importlinter`、`pyproject.toml` | 禁止修改（属于信任根） |
| `artifacts/**`、`.env*`、主分支、Tag | 禁止自动改写 |

**推论**：Codex 不能修改测试，所以**新能力的回归测试必须由 Owner（人）编写**。Codex 只负责让既有测试通过。

**补充**：可优化的 Harness（规划、工具使用策略、执行控制）与不可在同一轮修改的信任根（Trace 完整性、测试执行器、评测规则、权限边界）必须严格分开。

## 8. CLI（`agent ...`）

| 命令 | 作用 |
|---|---|
| `run <agent> <goal> [-i file]...` | 运行任务，支持附带图片/PDF |
| `trace <run-id>` | 查看调用树 |
| `verify <run-id>` | 运行 Verifier |
| `eval <suite> --version <ref>` | 运行评测 Suite |
| `optimize <report>` | 发起优化 |
| `compare <baseline> <candidate>` | 比较基线与候选 |
| `review <candidate>` | 查看候选，供人工审核 |

骨架已经注册了这些命令，但都会抛出 `NotImplementedError`。按阶段逐步实现即可，不要求 P0 全部完成。

## 9. 并行开发分工

- **P0 共同冻结**：`contracts`（把 DRAFT 定为正式版本）、Trace Schema、模型/工具最小适配协议、Case 标准、回归命名规范、`stages.yaml` 约定。
- **P1**：
  - 开发者 A 负责 `agents/financial`、`benchmarks/financial`、`data/mock/financial` 及对应测试；
  - 开发者 B 负责 health 的同等部分。
- **P2**：集成负责人接入 steward，实现 `verification`、`benchmarks/{cross_agent,injected_faults}`。改动公共协议需要双方评审。
- **P3**：RSI 负责人实现 `optimization`、worktree、编码后端和 Evaluation Gate。

### 9.1 Git 约定

- `main` 是稳定分支，只接受人工合并。
- 优化候选使用分支 `rsi/<iteration>/<candidate>`，对应的 worktree 建在 `PA_WORKTREE_DIR` 下。
- 人工批准并合并后打 tag `rsi-v<n>`。下一轮以最新的 `rsi-v<n>` 为基线，而不是未审核的工作树。
- 被拒绝的候选：删除 worktree 和分支，报告保留在 artifacts。

### 9.2 P1 两人并行约定

- **分支**：`fin/<capability>`、`health/<capability>`、`shared/<topic>`，PR 回 `main`，至少 1 人 review 后合并。
- **目录所有权**见 `.github/CODEOWNERS`：
  - financial / health 各自独占其 Agent 目录，以及对应的 `tests/regression/*`、`benchmarks/*`、`data/mock/*`；
  - 其余路径属于共享层，改动需双方评审。
- **共享层**（`contracts/`、`runtime/`、`agents/base.py`、`agents/registry.py`、`configs/`、`.importlinter`）的改动单独开 `shared/` 分支，尽快合并，不要压在能力分支里。
- **不受约束**：各 sub-agent 的内部实现——Loop 结构、文件划分、Prompt 组织、辅助函数、测试写法——由 Owner 自主决定，本架构不做规定。

## 10. 技术选型（定稿）

| 能力 | 选型 |
|---|---|
| 包管理 | uv + `pyproject.toml` 单包（依赖源为腾讯 PyPI 镜像） |
| Python | 3.12 |
| 契约 | Pydantic v2（支持导出 JSON Schema） |
| CLI | Typer |
| HTTP / 模型 | httpx + 自研 OpenAI 兼容适配器（不绑定特定厂商的 SDK） |
| 测试 | pytest + pytest-asyncio（`asyncio_mode=auto`） |
| 质量 | ruff、import-linter |
| 数据格式 | **运行数据统一用 JSONL**（Trace 事件、Benchmark Case、逐 Case 结果、VerificationReport、cassette），每行一个 Pydantic 对象；**人工编写的配置和声明用 YAML**（configs、capabilities、stages、rubrics），因为需要注释和评审 |
| Trace | 首版只用 JSONL；索引和 OpenTelemetry 以后按需添加 |
| 版本 / 候选 | Git commit + worktree + tag |
| 编码后端 | `codex exec`（首版），通过 `CodingBackend` 可替换 |

不引入消息队列、K8s、微服务或重型 Agent 框架。

## 11. Definition of Done

**一项 Agent 能力算完成**，须满足：
1. 能用 `AgentRequest/AgentResult` 单独调用；
2. 模型、工具、Handoff 和媒体事件都能在 Trace 中看到，span 带有 `stage`；
3. capability yaml 是 `active` 状态，所有 stage 都绑定了回归测试，至少有一个成功 Case 和一个失败/边界 Case，并通过 `check_registry`；
4. 能在 `replay` 模式下重放关键路径，输出符合 Schema；
5. 有 README，没有使用其他 Agent 的私有实现，`lint-imports` 通过。

**一次 RSI 优化算完成**，须满足：
1. 有 Verifier 证据和明确的优化目标；
2. 有可复现的基线 Tag、候选分支和完整 Diff；
3. 通过硬性 Gate，并报告质量和开销的差异；
4. `guards` 检查确认没有触碰受保护范围；
5. 经人工批准后才合并并打 Tag；失败的候选可以安全丢弃。

## 12. 待决问题

来自 PRD §13：
1. 两个领域首期具体的原子能力、Case 和判定规则，以及配套的 Mock 工具和数据。**骨架已经为能力变化留好余地**。
2. 冻结 `contracts` 的字段（当前为 DRAFT），以及全员必须发出的 Trace 事件。
3. Harness 中哪些子模块可以被 Codex 修改（当前划分见 §7）。
4. 候选验收的硬规则、质量阈值、Judge Rubric 和重复次数（`configs/eval_gates.yaml` 中目前是占位值）。
5. 日志保存周期和 Debug 模式的内容留存策略（包括图片/PDF）。

v0.2 新增：

6. 编码后端的最终选型（Codex CLI / SDK / Claude Code），以及在内网环境中能否使用。
7. PDF 的处理方式：转成图片交给 VL 模型，还是抽取文本，还是两者结合；以及按文档类型选择的规则。
8. 媒体大小上限、图片压缩策略，以及它们对成本的影响。
9. cassette 的失效策略：Prompt 或工具 Schema 变更后，自动判定失配还是要求人工重新录制。
10. 何时引入异构 Judge 模型，以及人工校准集的规模。
11. 长期的 Profile/Memory 是否需要写回（目前只读），以及写回如何影响可复现性。
12. Steward 并行委派时，子任务之间的冲突以及部分失败如何处理。
