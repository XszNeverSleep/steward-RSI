"""Atomic capabilities the orchestrator can call, treated as plain async functions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml

from personal_agent.agents.financial.allocation.service import run_risk_allocation
from personal_agent.agents.financial.budget.service import run_budget
from personal_agent.agents.financial.diagnosis.service import run_health_diagnosis
from personal_agent.agents.financial.fraud.service import run_fraud
from personal_agent.agents.financial.ledger.service import run_ledger
from personal_agent.agents.financial.market.service import run_market
from personal_agent.agents.financial.planning.service import run_planning_calculator
from personal_agent.contracts.agent import AgentResult
from personal_agent.runtime.context.execution_context import ExecutionContext

Runner = Callable[[ExecutionContext], Awaitable[AgentResult]]

CAPABILITIES_DIR = Path(__file__).resolve().parents[1] / "capabilities"


@dataclass(frozen=True)
class AtomicCapability:
    code: str
    name: str
    capability_id: str
    yaml_file: str
    accepts_media: bool
    state_key: str  # constraint key holding this capability's own multi-turn state


ATOMIC = {
    c.code: c
    for c in (
        AtomicCapability("F1", "账本管理", "financial.ledger", "ledger.yaml", True, "ledger_state"),
        AtomicCapability("F2", "财务健康诊断", "financial.health_diagnosis", "health_diagnosis.yaml", False, "financial_state"),
        AtomicCapability("F3", "预算生成", "financial.budget", "budget.yaml", False, "budget_state"),
        AtomicCapability(
            "F4", "财务规划计算器", "financial.planning_calculator", "planning_calculator.yaml", True, "planning_state"
        ),
        AtomicCapability("F5", "风险测评与资产配置", "financial.risk_allocation", "risk_allocation.yaml", False, "risk_state"),
        AtomicCapability("F6", "诈骗风险识别", "financial.fraud", "fraud_detection.yaml", True, "fraud_state"),
        AtomicCapability("F7", "市场行情与估值", "financial.market", "market.yaml", False, "market_state"),
    )
}

DEFAULT_RUNNERS: dict[str, Runner] = {
    "F1": run_ledger,
    "F2": run_health_diagnosis,
    "F3": run_budget,
    "F4": run_planning_calculator,
    "F5": run_risk_allocation,
    "F6": run_fraud,
    "F7": run_market,
}


@cache
def render_capabilities() -> str:
    lines = []
    for cap in ATOMIC.values():
        spec = yaml.safe_load((CAPABILITIES_DIR / cap.yaml_file).read_text(encoding="utf-8"))
        description = " ".join(str(spec["description"]).split())
        media = "（可接收截图）" if cap.accepts_media else ""
        lines.append(f"- `{cap.code}` {cap.name}{media}：{description}")
    return "\n".join(lines)
