"""Change report built from the *actual* diff + evaluation, not from the Optimizer's self-report.

Produces the machine-readable change list, a Chinese summary, before/after mermaid flowcharts
and a consistency check (claimed vs. real changes) that blocks approval on mismatch.
"""

from __future__ import annotations

import re

from personal_agent.optimization.guards import added_lines

FUNC_RE = re.compile(r"^@@[^@]*@@\s*(?:async\s+)?(?:def|class)\s+(\w+)")
HUNK_DEF = re.compile(r"^@@[^@]*@@\s*(.*)$")


def module_of_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 4 and parts[2] == "agents":
        agent = parts[3]
        if path.endswith("memory.py") or "/tools/profile" in path or "storage" in path:
            return f"{agent}:memory"
        if "/prompts/" in path:
            return f"{agent}:prompt"
        return agent
    if len(parts) >= 3 and parts[2] == "runtime":
        return "runtime"
    return "other"


def kind_of_path(path: str) -> str:
    if path.endswith(".md"):
        return "提示词模板"
    if path.endswith((".yaml", ".yml", ".json")):
        return "配置/能力声明"
    return "代码"


def file_changes(diff: str) -> list[dict]:
    lines = added_lines(diff)
    hunks: dict[str, list[str]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            hunks.setdefault(current, [])
        elif current and line.startswith("@@"):
            m = HUNK_DEF.match(line)
            context = (m.group(1).strip() if m else "")[:80]
            if context and context not in hunks[current]:
                hunks[current].append(context)
    out = []
    for path, changed in lines.items():
        out.append(
            {
                "path": path,
                "module": module_of_path(path),
                "kind": kind_of_path(path),
                "added": sum(1 for x in changed if x.startswith("+")),
                "removed": sum(1 for x in changed if x.startswith("-")),
                "functions": hunks.get(path, [])[:10],
            }
        )
    return sorted(out, key=lambda c: c["path"])


def consistency(claimed: list[dict], actual_paths: list[str]) -> dict:
    claimed_paths = {c.get("path") for c in claimed if c.get("path")}
    actual = set(actual_paths)
    return {
        "claimed_not_changed": sorted(claimed_paths - actual),
        "changed_not_claimed": sorted(actual - claimed_paths),
        "consistent": actual <= claimed_paths,
    }


def _node(name: str, label: str, changed: bool) -> str:
    return f'    {name}["{label}{"（已修改）" if changed else ""}"]' + (":::changed" if changed else "")


MEMORY_FLOW = """flowchart LR
    A["用户明确事实"] --> B["事实提取与来源"]
    B --> C["单位校验/置信度"]
    C --> D["冲突·新旧·临时性判断"]
    D --> E["必要确认"]
    E --> F["健康档案/长期记忆"]
    F --> G["按任务最小召回"]
    G --> H["Steward 与子 Agent 使用"]
""".strip()


def flowcharts(changes: list[dict], memory_policy: str = "") -> dict:
    touched = {c["module"] for c in changes}

    def has(*mods: str) -> bool:
        return any(m in touched for m in mods)

    def chart(after: bool) -> str:
        mark = (lambda *m: has(*m)) if after else (lambda *m: False)
        lines = [
            "flowchart LR",
            _node("U", "用户", False),
            _node("S", "Steward 路由/汇总", mark("steward", "steward:prompt")),
            _node("H", "Health Agent", mark("health", "health:prompt")),
            _node("F", "Financial Agent", mark("financial", "financial:prompt")),
            _node("M", "健康档案/长期记忆", mark("steward:memory", "health:memory")),
            _node("R", "共享运行时", mark("runtime")),
            "    U --> S",
            "    S -->|委派| H",
            "    S -->|委派| F",
            "    H --> M",
            "    S --> M",
            "    H -.-> R",
            "    F -.-> R",
            "    H -->|结果| S",
            "    F -->|结果| S",
            "    S -->|回复/追问| U",
        ]
        if after:
            lines.append("    classDef changed fill:#fff4e5,stroke:#f59e0b,stroke-width:2px")
        return "\n".join(lines)

    memory = None
    if has("steward:memory", "health:memory") or memory_policy:
        memory = MEMORY_FLOW
    return {"before": chart(False), "after": chart(True), "memory": memory}


def summary_text(changes: list[dict], evaluation: dict, proposal: dict) -> str:
    by_module: dict[str, list[str]] = {}
    for change in changes:
        by_module.setdefault(change["module"], []).append(
            f"{change['path'].split('/')[-1]}（{change['kind']}，+{change['added']}/-{change['removed']}）"
        )
    parts = [f"假设：{proposal.get('hypothesis') or '（未提供）'}"]
    for module, files in sorted(by_module.items()):
        parts.append(f"{module}：" + "、".join(files))
    targeted = evaluation.get("targeted") or {}
    if targeted:
        parts.append(
            f"定向回归：修复 {len(targeted.get('fixed', []))}，仍失败 {len(targeted.get('still_failing', []))}，"
            f"新增失败 {len(targeted.get('regressed', []))}"
        )
    full = evaluation.get("full_train") or {}
    if full:
        parts.append(f"完整训练回归：{full.get('decision_text') or full.get('state', '')}")
    tests = evaluation.get("tests") or {}
    if tests:
        parts.append("自动测试：" + "；".join(f"{k}={'通过' if v.get('ok') else '失败'}" for k, v in tests.items()))
    if proposal.get("memory_policy_change"):
        parts.append(f"记忆/档案策略：{proposal['memory_policy_change']}")
    return "\n".join(parts)
