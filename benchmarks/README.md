# benchmarks/

Development 集的 Case、Ground Truth 和规则，**格式为 JSONL（每行一个 Case）**。**Held-out 集不放在这里**，见 `PA_HELDOUT_DIR`。

- `financial/`, `health/`：领域能力 Case。
- `cross_agent/`：Steward 路由、Handoff 和综合输出的场景。
- `injected_faults/`：预置故障的 Trace/Case，用来测试 Verifier 能否定位和归因（对应 PRD P2 验收）。
- `eval_specs/`：评测定义和脱敏的公开元数据。

Case 可以通过相对路径引用 `data/mock/**/media` 下的媒体。需要澄清的 Case 要提供 `clarification_answers`，用来模拟用户回答。
