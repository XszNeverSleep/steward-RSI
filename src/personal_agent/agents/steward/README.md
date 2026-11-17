# Steward Agent

**负责**：意图解析、约束抽取、任务拆解、路由、Handoff、澄清（`needs_input`）、跨结果冲突解决、最终综合。

**禁止**：内嵌金融/健康业务规则；导入 `agents.financial` / `agents.health`（只能通过 `AgentRegistry` 发现子 Agent）。

**Handoff 必须显式传递**：`goal`、`constraints`、`context_ref`、`tool_scope`、`media_scope`、切分后的 `budget`、`parent_task_id/parent_span_id`。
