# Steward Agent

**负责**：意图解析、约束抽取、任务拆解、路由、Handoff、澄清（`needs_input`）、跨结果冲突解决、最终综合。

**禁止**：内嵌金融/健康业务规则；导入 `agents.financial` / `agents.health`（只能通过 `AgentRegistry` 发现子 Agent）。

**Handoff 必须显式传递**：`goal`、`constraints`、`context_ref`、`tool_scope`、`media_scope`、切分后的 `budget`、`parent_task_id/parent_span_id`。

## 实现（第一版）

| 文件 | 职责 |
|---|---|
| `agent.py` | `StewardAgent(registry, memory=JsonMemoryStore)`；`run(ctx)` 与回合状态机、多域调度 |
| `models.py` | `RouteDecision`/`PlanStep`、`AskPayload`/`AskQuestion`、`PendingAsk`、`SessionState`、`MemoryDoc`/`MemoryFact`、`StewardOutput` |
| `adapters.py` | 按 `agent_id` 分支的握手/追问/答案映射；不 import 任何领域包 |
| `memory.py` | `EncryptedMemoryStore`（生产，与健康共用 `artifacts/health/health.sqlite3`，`kind=memory`）与 `JsonMemoryStore`（测试/无密钥回退）；共享 `remember/forget/set_domain_state`，旧 JSON 首次启动自动迁移并删除明文 |
| `review.py` | S5 验收（确定性）与最终拼装 |
| `prompts/route.md`、`coordinate.md` | 路由 JSON（含计划、答题、记忆抽取）、跨域协调结论 |

### 一轮怎么走

1. 加载 `constraints["steward_session"]`（上一轮由 `structured_output.session` 带回）与长期记忆。
2. 有待答问题时：表单提交（`clarification_answers={ask_id, answers}`）直接续跑；自由文本由路由模型判断是回答、换话题、取消还是闲聊。
   - `chitchat`（寒暄、写诗、笑话等简单创作）不调子 Agent，用 `prompts/chat.md` 再调一次 hy4 直接回答；`out_of_scope`（法律、医疗诊断/用药、投资指令）回固定拒答并标 `fail`。
3. `task`：路由模型输出 1–3 个步骤。互不依赖的步骤用 `asyncio.gather` 并行；`after` 指定一步依赖，`pass_from` 把上游结论以 `[上文：…]` 交给下游（Steward 不换算、不计算）。
4. 子 Agent 返回 `NEEDS_INPUT`：先查长期记忆补财务字段（每条问题只自动补一次），补不齐就合并成一张 `AskPayload`。金融的问题卡直接用它自己的 `clarification.questions`（问卷 8 题带 A–E，画像字段带“元”）；健康的按四种情况推导（补字段 / 用户确认 / L3 / 规划器追问）。
5. 续跑：金融 → `clarification_answers`（profile 键），问卷答案拼进 goal（`第 2 题 C`）；健康 → 同一 `task_id` 上带 `resume_token` + 被问字段，确认类 `{confirmation_id, approved}`（只认界面点击或明确肯定），无令牌的追问作为新任务重发。
6. L3：子 Agent 的解释原样置顶，不出表单，不重写。
7. 结束：按域分段展示原文；多域时让 `coordinate.md` 写 2–4 句协调结论，句中数字必须出现在子结果里，否则整段丢弃；L2 缺风险提示时追加一行。

### 长期记忆

- 位置：`artifacts/health/health.sqlite3`（AES-GCM，与健康档案同一个库，按 `owner + kind` 分区：`kind=memory` 是 Steward，`kind=profile` 是健康）。`HEALTH_DATA_DIR` / `HEALTH_ENCRYPTION_KEY` 同时配置才启用；只有其中一个或密钥错误时启动直接报错，不静默回退。无配置时测试/开发用 `artifacts/memory/<owner>.json`（0600），控制台会提示"临时存储"。
- 健康答题卡成功提交后：只把稳定身体字段（`height_cm` / `weight_kg` / `age` / `sex` / `activity` / `goal`）写进 `domain_state.health`（同一加密库，可在记忆面板“清除健康记忆”）；症状、用药、报告指标不自动入记忆。健康追问时这些值以 `[用户提供：…]` 注入健康 goal，不会传给金融。答案同时写一条本会话用户历史；`67KG` / `175cm` 这类输入在续跑前归一化成数字。
- 旧明文 `artifacts/memory/<owner>.json` 在首次启动时写入加密库、读回校验后删除；`live-test` 等测试 owner 不受影响。
- 入库来源有三条：用户原话里的 `mentioned_facts`（`quote` 逐字校验）、答题卡成功提交的 6 个财务槽位（按 `task_id` 跨轮累积、F2 整体 success 后入库，`source=user_answer`）、以及 `intent=answer` 分支上的 `mentioned_facts`。
- 子 Agent 推导出来的数字（储蓄率、月供、结余）不入 `facts`；F2 结论以 `domain_state.financial.last_diagnosis` 保存（日期、短板、最多 6 个指标），只用于记忆抽屉和"你记得什么"的展示，永不进入 `constraints.profile`。
- 健康答案只把稳定身体字段写进 `domain_state.health`（见上）；完整的健康档案仍由健康助手在同一个加密库里管理，删除档案只删 `profile`/`history`，不动 Steward 的记忆行。
- 对话里不再展示"我记住了…"或记忆卡片；记忆只通过「记忆」面板查看和删除（`memory.action="view"` 时前端自动打开面板，不生成聊天气泡）。删除进 `declined`，之后不再提供。`constraints["ui_action"]`（`view` / `forget`）供测试台直接读写记忆，不需要模型。

### 与子 Agent 的约定

| 子 Agent | 记忆注入 | 续跑 | 注意 |
|---|---|---|---|
| financial | `constraints.profile`（记忆里的 6 个数字）+ `orchestrator_state` | `clarification_answers` / goal 里补答案 | 主干自己的状态通过 `structured_output.data.state` 往返 |
| health | 只在 goal 里拼 `[上文：…]`，不传档案副本 | `{resume_token, field}` 或 `{confirmation_id, approved}`，同一 `task_id` | 令牌 15 分钟、单次、绑定 owner + task；自由文本要求 `allow_model_data=True` 且**不能带费用上限**（wiring 里给它的绑定是 `policy=None`） |

### 输入 / 输出

- 入：`goal`、`inputs`、`constraints{steward_session, owner, ui_action}`、`clarification_answers{ask_id, answers}`、`budget`。
- 出：`structured_output{status, safety_level, sub_function, explanation, sections, steps, ask, memory, session}`；`AgentResult.summary` 同 explanation；`clarification` 仅在有待答问题时给出（`resume_token` = `ask_id`）。

### 已知限制

- 健康的待答令牌只在内存：测试台必须单进程长跑，重启后按“重发一次”处理。
- 跨域依赖只支持一层（`after` 单级）；健康结果传给其他域前必须用户同意，未同意时下游不含健康内容。
- 数字单位固定“元”，万/元的换算交给模型在抽取时完成，Steward 不做领域计算。
- 每轮 1 次路由模型调用（含记忆抽取），多域再多 1 次协调结论，单步最多 2 次打回。
- 跨会话记忆只有 6 个财务数字；风险测评、账本、其余能力状态都在金融自己的 `orchestrator_state` 里按会话往返，Steward 不再存一份（避免和金融的状态不一致）。
