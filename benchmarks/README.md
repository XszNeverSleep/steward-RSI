# benchmarks/

评测数据集在 `datasets/`，格式为 JSONL（每行一个 Case），每个版本配 `*.meta.json`（来源与统计）和 `*.audit.json`（审计清单），图片在 `datasets/media/`。

| 版本 | 状态 | 说明 |
|---|---|---|
| `cases_v5` | **当前** | 由 v4 经审定表生成；1458 训练（`optimizer_visible`）+ 352 验收（`acceptance_only`）。RSI 与测试台默认使用 |
| `cases_v4` | 已冻结，留档 | 第一个经逐 ID 审定的版本 |
| `cases_v2` | 原始导入，留档 | 从 Excel 原样导入，`python -m personal_agent.evaluation.testbench repair` 的默认来源 |

数据修复只能通过 `evaluation/testbench/audit.py` 生成新的不可变版本，不要直接改已有文件。验收样本不得出现在 prompt、测试或 Optimizer 证据里。
