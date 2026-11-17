# steward-RSI — Hierarchical Personal Agent

分层 Personal Agent 研究平台：Steward + Financial/Health 子 Agent + Verifier + Codex RSI Optimizer。

> 当前状态：**骨架阶段**。只有接口签名和占位，没有业务实现；`contracts/` 是 DRAFT。

## 文档

- [PRD](docs/PRD.md)
- [Architecture v0.2](docs/ARCHITECTURE.md)：目录职责、依赖方向、协议、多模态、待决问题
- [ADR 0001](docs/adr/0001-initial-decisions.md)

## 快速开始

```bash
# 本机：uv 装在 conda env-3.12.11 中
export PATH=/data/miniconda3/envs/env-3.12.11/bin:$PATH
uv sync
cp .env.example .env   # 填写 TOKENLINK_API_KEY
uv run agent --help
```

## 检查

```bash
uv run pytest            # tests
uv run lint-imports      # dependency direction (ARCHITECTURE.md §3)
uv run ruff check .
```

## 添加一个原子能力

1. 复制 `src/personal_agent/agents/<agent>/capabilities/_TEMPLATE.yaml`，改名为 `<name>.yaml` 并填写字段。
2. 在 `agents/<agent>/tools/` 中用 `@tool(...)` 声明需要的工具。
3. 在 `tests/regression/<agent>/` 中编写测试，并把测试 id 填入 capability 和 `stages.yaml` 的 `test_ids`。
4. 运行 `scripts/check_registry.py`（待实现）。
