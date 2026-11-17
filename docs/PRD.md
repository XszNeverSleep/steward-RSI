# Hierarchical Personal Agent — PRD v0.1

**状态**：架构草案 / 待团队评审  
**项目类型**：研究型工程原型（Python + CLI；API 模型；本地/实验服务器；模拟数据）  
**核心路径**：独立 Sub-Agent → Steward + Verifier → Codex Optimizer + 回归验证 → RSI 迭代  
**依据**：项目讨论中的分层 Agent 系统示意图及七项已确认架构决策。

## 1. 项目概述

本项目搭建一个分层 Personal Agent 实验平台。Steward Agent 负责理解用户目标、拆解任务、分派领域任务并综合输出；Financial Agent 和 Health Agent 独立执行领域任务，每个 Agent 拥有自己的完整 Agent Loop；Shared Runtime 提供模型与工具调用、执行上下文、Tracing、状态及版本记录；Verifier 利用规则、LLM Judge 和 Trace 分析对结果质量与失败位置进行判断；Optimizer 基于结构化诊断驱动 Codex 在隔离工作区内修改代码和 Prompt，经过 Regression Suite 验证与人工批准后合并。

**系统不仅需要“做对任务”，更必须“可复盘地解释失败并安全验证改进”。**

## 2. 产品目标与非目标

### 2.1 目标

- **G1 可独立开发**：两个领域 Agent 在没有 Steward 的情况下即可通过 CLI 独立运行、测试和迭代。
- **G2 可组合协作**：Steward 使用统一 Agent 协议调用领域 Agent，支持单领域及跨领域任务。
- **G3 可观测与归因**：保留完整的业务级执行事件链，可定位计划、路由、Handoff、工具、输出整合等问题，并区分“症状”和“可能原因”。
- **G4 可评估、可回归**：每个公开的 Agent 能力/函数都要在 Capability Registry 中声明对应回归测试；优化前后能够重放与比较。
- **G5 可控 RSI**：支持自动提出、修改、测试候选补丁，禁止自动合并稳定分支；保留证据、差异、版本和回滚能力。

### 2.2 首版非目标

- 不做生产级 Personal Agent、Web UI、分布式微服务、复杂实时调度。
- 不接入真实资金交易、真实医疗行为或真实个人隐私数据；全部从 Mock/合成数据开始。
- 不训练/微调底层大模型；所有推理通过可配置的模型 API 完成。
- 不追求无限次自动自修改；先验证有限预算、有限迭代的 RSI 闭环。
- 不要求统一所有 Agent 的内部 Planner/Reflector 具体实现，只统一跨模块协议和可观测要求。

## 3. 用户与典型任务（初始建议，可在 Phase 1 冻结）

**实验用户**：运行 CLI 的开发者/研究人员。**系统用户**：提供目标、偏好和约束的模拟个人用户。

| Agent | 最小业务能力建议 | 示例 Mock 输入 | 可检验输出 |
|---|---|---|---|
| Financial | 账单分类与收支摘要 | 模拟交易记录、分类规则 | 分类表、收入/支出/余额、异常项 |
| Financial | 预算建议与超支解释 | 模拟预算、交易记录、约束 | 超支原因、可执行预算建议、依据 |
| Health | 运动/饮食日志汇总 | 模拟活动、膳食、可用时间 | 结构化统计、缺失项提示 |
| Health | 约束化周计划 | 模拟目标、运动记录、可用器械、时间限制 | 满足约束的训练/生活建议 |
| Steward | 跨领域委派与整合 | “结合本月预算与可用时间安排健身” | 正确委派、无冲突综合建议 |

建议每个领域首期只确定 **2 个高频、可构造 Ground Truth 的能力**。避免为了展示 Agent 灵活性，过早加入过多工具和不确定场景。

## 4. 高层架构与责任边界

### 4.1 Agent 层

- **Steward Agent**：意图解析、约束抽取、任务拆解、选择子 Agent、Handoff 协调、澄清请求、跨结果冲突解决、最终综合。Steward 可拥有自己的 Plan–Act–Reflect Loop，但不嵌入 Financial/Health 的业务规则。
- **Financial Agent**：拥有完整且独立的领域 Loop；解析金融子任务、检索模拟工具/数据、制定计划、执行、自检、返回结构化结果与证据。
- **Health Agent**：同样独立实现 Loop；负责健康生活场景的任务推理与工具使用。不能依赖 Financial 内部实现。
- **Domain Tools**：由对应业务 Agent 拥有；调用执行、超时、权限、Tracing 包装由 Shared Runtime 提供。

### 4.2 Shared Runtime（共享技术底座，不是中央 Loop）

- **Model Gateway**：屏蔽不同 LLM API 差异、统一重试/超时/Token 和成本记录/模型配置。
- **Tool Gateway / Registry**：统一 Tool Schema、参数验证、权限/Mock 执行、错误规范和追踪。
- **Execution Context / State**：管理 task_id、上下文引用、执行预算、Agent 调用关系和会话状态。
- **Trace & Artifact Store**：记录模型/工具/Handoff/反思事件、输出和脱敏后的原始载荷引用。
- **Policy & Configuration**：最大轮数、成本、超时、可调用工具、模型版本、错误处理及版本标识。

### 4.3 评估与自进化层

- **Verifier**：消费任务规范、目标约束、结果和 Trace；执行规则校验、LLM Judge 与异常归因，输出结构化 VerificationReport。Verifier 不负责修改 Agent 代码。
- **Evaluation / Regression Runner**：加载固定数据集，运行 baseline/candidate，判定硬性 Gate 和质量变化；不是 Verifier 的同义词。
- **Optimizer**：把诊断报告转为受限的代码修改任务，调用 Codex/可替换编码 Agent，管理隔离候选版本、补丁、测试结果和人工审批状态。
- **Version & Experiment Registry**：追踪代码 commit、配置、Prompt、模型、Mock 数据、评测集、评测器版本及 RSI 迭代 ID。

### 4.4 三条工作流

**任务执行链**：CLI / User → Steward →（Financial / Health 独立 Loop）→ Steward → 最终结果。共享 Runtime 记录各阶段事件。

**评估诊断链**：Task / Expected Criteria + AgentResult + Trace → 规则校验 → LLM Judge（按需）→ Trace 归因 → VerificationReport。

**优化闭环**：失败 Case/Report → 优先级筛选 → OptimizationSpec → 隔离 Git Worktree → Codex Patch → 静态/单元/集成/回归/端到端评估 → Baseline 对比 → 人工批准 → 合并；失败则丢弃候选并留存报告。

**关键约束**：Phase 2 的 Verifier 可以由 CLI 在任务结束后显式触发，无须首版就以在线守护进程形式运行。Phase 3 的优化器不能直接写主分支。

## 5. 跨模块接口契约（逻辑字段，不是实现代码）

| 契约 | 核心字段 | 责任 |
|---|---|---|
| `AgentRequest` | `task_id`, `trace_id`, `parent_task_id`, `invocation_id`, `capability_id`, `goal`, `constraints`, `context_ref`, `tool_scope`, `budget`, `contract_version` | Steward/CLI → Agent |
| `AgentResult` | `status`, `structured_output`, `summary`, `evidence_refs`, `issues`, `usage`, `trace_id`, `contract_version` | Agent → Steward/CLI |
| `TraceEvent` | `event_id`, `trace_id`, `span_id`, `parent_span_id`, `agent_id`, `event_type`, `timestamp`, `payload_ref`, `status`, `latency`, `model_or_tool`, `version_ref` | Runtime → Trace Store |
| `VerificationReport` | `case_id`, `run_id`, `passed`, `scores`, `constraint_violations`, `failure_tags`, `suspected_owner`, `evidence_span_ids`, `confidence`, `uncertainties`, `optimization_targets` | Verifier → Evaluation/Optimizer |
| `OptimizationSpec` | `source_reports`, `problem_statement`, `target_components`, `editable_paths`, `forbidden_paths`, `acceptance_criteria`, `budget`, `baseline_version` | Optimizer → Coding Backend |
| `PatchEvaluation` | `candidate_version`, `changed_paths`, `test_results`, `baseline_comparison`, `gate_status`, `review_status`, `artifact_refs` | Evaluation → 人工审批 |

**协议原则**：输入输出可序列化并进行 Schema 校验；成功/部分成功/失败/阻断状态显式区分；子 Agent 的 `status=success` 不等于 Verifier 认定任务成功；传递结构化证据与摘要而不是依赖不可控的自然语言格式；关键协议带版本号。

## 6. Tracing、日志和可复现

### 6.1 必须记录的事件

`task_started`、`intent_parsed`、`plan_created`、`agent_handoff`、`agent_started`、`model_request/response`、`tool_call/result`、`reflection_summary`、`agent_finished`、`task_finished`、`verification_finished`、`optimization_started/finished`、`regression_finished`、`approval_decision`。

### 6.2 Trace 树

一个用户任务有一个 `trace_id`；每次 Agent 调用、模型请求、工具执行和 Handoff 都有独立 `span_id`，通过 `parent_span_id` 形成可查询的执行树。跨 Agent Handoff 同时记录父子任务关系、传递的约束和上下文引用，避免“传了什么信息”事后无法追查。

### 6.3 可复现元数据

每次运行绑定：Git commit、Prompt/Config hash、模型提供方与模型 ID、参数、工具/Mock 数据集版本、测试 Case ID、评测器版本、随机种子（适用时）、耗时、Token/估算费用及重试记录。

### 6.4 日志边界

- 记录**可观察决策**：结构化计划、工具选择、参数、返回结果、自检结论与最终输出。不依赖模型不可见的私有思维链。
- Prompt 与工具输出可在本地 Debug 模式保留脱敏快照；默认持久化引用、摘要和必要证据，不持久化 API Key 等敏感信息。
- API 凭证由环境变量/密钥管理机制提供；Trace 中不得保存任何明文凭证。
- 首版可用 JSONL（事件）+ SQLite（索引/运行元数据）+ 本地 Artifact 目录；数据目录不提交 Git。架构要允许以后替换为 OpenTelemetry 后端。

## 7. Verifier 设计

### 7.1 输出应拆成三个层次

1. **Outcome**：目标是否完成、输出是否正确、是否满足约束；区分硬规则与主观质量。
2. **Localization**：失败发生在哪个环节、哪个调用节点，有哪些直接证据。
3. **Attribution**：最可能由哪个组件负责，需要改进哪个部分；支持多个候选和 `unknown`，避免无依据地强行归因。

### 7.2 判定策略

- **规则优先**：Schema、数值、约束、工具参数、必需步骤、明确的 Ground Truth。
- **LLM Judge 补充**：完整性、解释质量、规划合理性、信息冲突等不能纯规则判断的维度；使用明确 Rubric 并保留判定依据。
- **Trace 根因分析**：检索失败前后的工具响应、Handoff 约束、计划更新、错误处理事件。Verifier 必须引用 `span_id` 或结果证据。
- **不确定性处理**：API/工具本身不可用、证据缺失、Judge 分歧时输出 `inconclusive`，不要强行把所有失败归因于 Agent。

### 7.3 故障分类（建议）

`intent_error`、`decomposition_error`、`routing_error`、`handoff_context_loss`、`domain_planning_error`、`tool_selection_error`、`tool_argument_error`、`tool_execution_error`、`reflection_error`、`synthesis_error`、`infra_or_api_error`、`evaluation_uncertain`。

**重要原则**：错误出现位置 ≠ 根因归属。例如 Health Agent 执行失败，可能是 Steward 的 Handoff 丢掉了用户约束，而不是 Health Agent 本身有缺陷。

## 8. Regression Test Suite

采用**两级测试映射**：① `Capability Registry` 登记每个公开能力的 `capability_id`、Owner、输入/输出 Schema、关联 `test_ids`；② `Lifecycle Stage Registry` 将每个 Agent 声明的 Parse、Retrieve、Plan、Execute、Reflect、Return/Handoff 等功能节点分别映射到至少一项回归用例。也就是说，**图中的每个 Agent Function 都有对应测试**，而不是仅测试最终答案；但不强求每个与行为无关的私有 Python Helper 都有独立端到端测试。

| 测试层级 | 检查内容 | 触发场景 |
|---|---|---|
| Unit / Contract | Schema、参数解析、计算、错误码、Mock Tool | 每次提交/每次候选补丁 |
| Agent Regression | Financial/Health 各能力、计划/执行/反思边界情形 | 修改领域 Agent 时 |
| Steward Regression | 任务分解、路由、Handoff、综合输出 | 修改 Steward 时 |
| End-to-End | 跨领域协作、约束传递、最终质量 | 所有候选发布前 |
| Evaluator Tests | Verifier 是否能正确识别预置故障及报告证据 | 修改 Verifier/Rubric 时 |
| Optimizer Safety | 编辑范围、测试篡改、回滚、超时/失败处理 | 修改 Optimizer 时 |

固定 **development set** 用于诊断和生成改进提案；保留 **held-out evaluation set** 检验真实泛化。**Held-out 样本及正确答案应位于独立于 Codex 工作区的私有评测存储，而不只是限制文件改写权限**；优化器只能拿到汇总分数或受控反馈。支持 Mock 确定性测试与真实模型多次运行评估，分别报告结果，避免将模型随机波动误认为稳定提升。

**Candidate 的合并门槛**：必要测试无失败、关键安全约束无违反、核心任务不显著退化，且达到预先设定的改进目标；最终需要人工审核 Diff 与报告。默认不允许 Codex 同时修改 Agent 与其验收测试/基准数据，以防评测污染。

## 9. Codex Optimizer / RSI 闭环

1. 从 Verifier 报告中提取可执行诊断；对不确定根因先补充 Trace 或标记待人工分析。
2. 选择一个受限的改进目标，构造 `OptimizationSpec`：错误 Case、证据节点、修复目标、文件白名单、非目标、验收规则与执行预算。
3. 为 baseline 创建独立 Git Worktree/隔离工作目录；调用 Codex（首版可使用非交互式 CLI，随后可换 SDK）。
4. Codex 仅在允许的 Agent/Harness 代码、Prompt、配置范围内创建补丁；不允许修改测试、Benchmark、Verifier 规则或发布流程来绕过验收。
5. 运行静态检查、单元/集成、相关功能回归、全部核心回归及独立评估；对比 baseline 的任务成功率、约束遵守率、API 费用和时延。
6. 自动生成变更摘要、失败/成功证据和差异报告，创建待审核候选；人工批准后合并，否则保留审计记录并回滚候选。
7. 进入下一轮时使用**上一轮已批准版本**作为新基线，而不是未经审核的临时工作树。

**限制**：最大迭代数、最大 Token/API 费用、单轮修改文件数、超时和失败处理都可配置。隔离执行环境不能暴露真实密钥，尤其不能把带密钥的进程与待执行的候选测试代码共享权限。

## 10. 核心指标

- **业务质量**：任务成功率、约束满足率、完成质量、跨 Agent 协作成功率。
- **可观测性**：关键事件记录完整率、Handoff 上下文可重建率、Trace 可解析率。
- **Verifier**：与人工/合成故障真值相比的错误识别精度、归因准确率、不确定案例比例。
- **RSI**：每轮实际增益、候选接受率、回归破坏率、held-out 增益、单位增益成本。
- **效率**：API Token、推理费用、延时、工具调用次数和失败重试率。

## 11. 阶段、交付物与验收

| 阶段 | 工作重点 | 交付物 | 验收条件 |
|---|---|---|---|
| P0：接口基线 | 确定业务 Case、Contract、Trace Schema、Capability Registry、Mock 数据、最小 CLI | 共用协议 + Smoke Test + 初始基准 | 两个 Agent 使用同一协议独立运行；核心调用可追踪 |
| P1：并行领域 Agent | 两人分别完成 Financial / Health 的 Loop、工具、回归集 | 两个可独立执行的 Agent | 各自至少两种能力，有成功/失败 Case 和对应测试；无 Steward 依赖 |
| P2：Steward + Verifier | 路由、Handoff、最终整合、规则+Judge+Trace 归因 | E2E 演示 + 结构化诊断报告 | 能运行单领域/跨领域任务，能定位预先注入的典型故障 |
| P3：Optimizer | Codex 适配器、隔离修改、回归比较、人工合并 | 单轮可复现优化 Demo | 从失败报告到补丁和评测报告闭环；无人工批准不能合并 |
| P4：RSI 实验 | 多轮迭代、对照实验、成本统计 | 实验报告 | 与固定 baseline 比较，量化成功率、泛化、回归代价与成本 |

## 12. 风险与约束

- **评测器过拟合或奖励劫持**：隔离 held-out cases，禁止优化器修改自己的评分规则；评测器版本独立管理。
- **错误归因失真**：要求证据 Span；允许多因/unknown；增加人工校准集与合成故障注入。
- **Agent 实现差异造成集成摩擦**：先冻结协议、事件规范和测试接口，不规定内部 Loop 细节。
- **回归测试虚假稳定**：Mock 确定性测试与真实 API 重复实验分开统计。
- **无限反思或工具重试**：统一轮数、时间、Token/费用预算和取消策略。
- **执行代码和凭证安全**：候选 Worktree 隔离、文件改写白名单、密钥分离、人工批准。

## 13. 团队需要冻结的后续决策

1. 两个领域首期具体 Case 和判定规则；每个 Case 对应的模拟工具与数据。
2. 最小共同接口的字段，以及全员必须发出的 Trace 事件。
3. 哪些 Harness 子模块可被 Codex 修改、哪些永远属于受保护评测/安全基础设施。
4. 候选验收的硬规则、质量阈值、LLM Judge 的 Rubric 和重复次数。
5. 日志保存周期与 Debug 模式的内容留存策略。

---

**相关工程参考**：
- Codex non-interactive automation: https://learn.chatgpt.com/docs/non-interactive-mode
- Codex Python SDK: https://learn.chatgpt.com/docs/codex-sdk
- OpenTelemetry GenAI agent spans: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-agent-spans.md
