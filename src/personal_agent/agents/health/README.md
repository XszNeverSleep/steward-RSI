# Health Agent

**负责**：完整、独立的领域 Loop，以及领域工具、Prompt 和自检。

**禁止**：导入 `agents.steward` 或 `agents.financial`。

**能力声明**：放在 `capabilities/*.yaml`（模板见 `_TEMPLATE.yaml`）。工具放在 `tools/`，用 `@tool` 注册。生命周期阶段声明在 `stages.yaml`。

**候选能力**（来自 PRD §3，**尚未冻结**）：运动/饮食日志汇总、约束化周计划、餐食图片/体检 PDF 抽取。

**完成标准（DoD）**：见 docs/ARCHITECTURE.md §11。
