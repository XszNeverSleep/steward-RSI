"""Verifier summary → OptimizationSpec + an evidence pack the Optimizer (tclaude on HY4) may see.

The pack contains only optimizer-visible material (training / authorised user samples): the
cluster evidence, the relevant source files of the targeted modules and the scope rules.
Acceptance (352) material, reference answers of acceptance cases and raw user logs never enter.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.contracts.verification import VerificationReport

MODULE_PATHS = {
    "steward": ["src/personal_agent/agents/steward"],
    "health": ["src/personal_agent/agents/health"],
    "financial": ["src/personal_agent/agents/financial"],
    "collaboration": ["src/personal_agent/agents/steward", "src/personal_agent/agents/health",
                      "src/personal_agent/agents/financial"],
    "safety": ["src/personal_agent/agents/health", "src/personal_agent/agents/steward"],
    "interface": ["src/personal_agent/agents/health/tools", "src/personal_agent/agents/financial/tools"],
    "clarification": ["src/personal_agent/agents/steward", "src/personal_agent/agents/health"],
    "memory": ["src/personal_agent/agents/steward/memory.py", "src/personal_agent/agents/health/tools"],
    "expression": ["src/personal_agent/agents/steward/prompts", "src/personal_agent/agents/health/prompts"],
}
ABILITY_FILES = {
    "H": "src/personal_agent/agents/health",
    "K": "src/personal_agent/agents/health",
    "M0": "src/personal_agent/agents/health",
    "F": "src/personal_agent/agents/financial",
    "C": "src/personal_agent/agents/financial",
    "R": "src/personal_agent/agents/financial",
}
# A narrow capability wins over the whole domain: the F7 question belongs in market/, not f1/f2.
ABILITY_DIRS = {
    "F1": "src/personal_agent/agents/financial/ledger",
    "F2": "src/personal_agent/agents/financial/diagnosis",
    "F3": "src/personal_agent/agents/financial/budget",
    "F4": "src/personal_agent/agents/financial/planning",
    "F5": "src/personal_agent/agents/financial/allocation",
    "F6": "src/personal_agent/agents/financial/fraud",
    "F7": "src/personal_agent/agents/financial/market",
}
MAX_CONTEXT_FILES = 8
MAX_FILE_BYTES = 60_000
NON_GOALS = [
    "不修改模型 ID、温度、top_p、reasoning 等推理参数，不做训练/微调",
    "不修改 Verifier、Evaluation、Gate、测试、数据集或参考答案",
    "不降低或绕过身份、授权、加密、删除保护和安全分级（L3 必须优先就医/止损）",
    "不把具体样本的答案、用户隐私或数值硬编码为 few-shot 或特判",
    "不改写真实健康档案或记忆事实；只能优化提取/更新/合并/召回机制",
]


def build_spec(reports: list[VerificationReport], scope_config: dict, baseline_version: str) -> OptimizationSpec:
    tags = sorted({t for r in reports for t in r.failure_tags})
    owners = sorted({a.suspected_owner for r in reports for a in r.attributions})
    digest = hashlib.sha1("|".join(r.run_id + (r.case_id or "") for r in reports).encode()).hexdigest()
    return OptimizationSpec(
        spec_id=f"spec-{digest[:10]}",
        rsi_iteration_id=f"iter-{digest[:6]}",
        source_reports=[f"{r.run_id}:{r.case_id}" for r in reports],
        problem_statement="；".join(tags) or "Verifier 报告的失败",
        evidence_span_ids=[s for r in reports for s in r.failure_span_ids][:50],
        target_components=owners or ["unknown"],
        editable_paths=list(scope_config.get("editable") or []),
        forbidden_paths=list(scope_config.get("forbidden") or []),
        non_goals=NON_GOALS,
        acceptance_criteria=["目标失败样本通过", "训练集无新增失败", "安全/禁止项零失败"],
        budget=dict(scope_config.get("limits") or {}),
        baseline_version=baseline_version,
    )


def spec_from_clusters(
    clusters: list[dict], *, run_id: str, scope_config: dict, baseline_version: str, task_id: str
) -> OptimizationSpec:
    targets = sorted({c["module"] for c in clusters})
    case_ids = [cid for c in clusters for cid in c["case_ids"]]
    return OptimizationSpec(
        spec_id=f"spec-{task_id}",
        rsi_iteration_id=task_id,
        source_reports=[f"{run_id}:{c['cluster_id']}" for c in clusters],
        problem_statement="；".join(
            f"[{c['module_label']}/{c['dimension']}/{c['ability'] or '-'}] {c['count']} 条失败"
            for c in clusters
        ),
        evidence_span_ids=case_ids[:200],
        target_components=targets,
        editable_paths=list(scope_config.get("editable") or [])
        + list(scope_config.get("editable_with_full_regression") or []),
        forbidden_paths=list(scope_config.get("forbidden") or []),
        non_goals=NON_GOALS,
        acceptance_criteria=[
            f"定向回归：{len(case_ids)} 条目标样本中修复数 > 0，且无新增失败",
            "完整训练回归：无新增硬性/安全/禁止项失败，逐能力不退化",
            "unit / regression / import-linter 全部通过",
        ],
        budget=dict(scope_config.get("limits") or {}),
        baseline_version=baseline_version,
    )


def _ability_prefixes(clusters: list[dict]) -> set[str]:
    """能力簇的短前缀（F4 → "f4"），用于把该能力自己的模板排到上下文前面。"""
    prefixes: set[str] = set()
    for cluster in clusters:
        head = re.split(r"[^a-z0-9]+", str(cluster.get("ability") or "").lower())[0]
        if head:
            prefixes.add(head)
    return prefixes


def _preferred(name: str, prefixes: set[str]) -> bool:
    lowered = name.lower()
    return any(lowered.startswith(prefix) for prefix in prefixes)


def context_files(root: Path, clusters: list[dict]) -> list[str]:
    """Pick the few source files most relevant to the clusters (prompts first, then code)."""
    prefixes = _ability_prefixes(clusters)
    dirs: list[str] = []
    for cluster in clusters:
        ability = cluster.get("ability") or ""
        for code, path in ABILITY_DIRS.items():
            if ability.startswith(code):
                dirs.append(path)
        dirs += MODULE_PATHS.get(cluster["module"], [])
        for prefix, path in ABILITY_FILES.items():
            if ability.startswith(prefix):
                dirs.append(path)
    seen: list[str] = []
    for d in dict.fromkeys(dirs):
        base = root / d
        candidates = [base] if base.is_file() else (
            sorted(base.glob("prompts/*.md")) + sorted(base.glob("*.md")) + sorted(base.glob("*.py"))
            if base.is_dir() else []
        )
        for path in candidates:
            rel = str(path.relative_to(root))
            if path.name in {"README.md", "__init__.py"} or rel in seen:
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            seen.append(rel)
    prompts = [p for p in seen if p.endswith(".md")]
    code = [p for p in seen if p.endswith(".py")]
    # 字母序会让 f1/f2 占满名额，目标簇（如 F4）的模板反而进不来：先按能力前缀分组。
    prompts.sort(key=lambda rel: (not _preferred(Path(rel).name, prefixes), rel))
    return (prompts[:4] + code)[:MAX_CONTEXT_FILES]


def evidence_pack(clusters: list[dict], summary: dict) -> dict:
    """What the Optimizer may see: deterministic cluster evidence + success contrast."""
    selected = {c["cluster_id"] for c in clusters}
    abilities = {c["ability"] for c in clusters}
    contrast = sorted(summary.get("contrast", []),
                      key=lambda sample: sample["ability"].split(".")[0] not in abilities)
    return {
        "source": summary.get("source"),
        "stats": summary.get("stats"),
        "clusters": [
            {k: c.get(k) for k in ("cluster_id", "module_label", "dimension", "ability", "severity",
                                   "count", "families", "top_checks", "batch_ids")}
            | {"examples": c.get("examples", [])[:2]}
            for c in clusters
        ],
        "narrative": [issue for issue in (summary.get("narrative") or {}).get("issues", [])
                      if issue.get("cluster") in selected][:3],
        "contrast": contrast[:3],
    }
