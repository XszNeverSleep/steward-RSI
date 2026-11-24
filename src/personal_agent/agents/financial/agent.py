import dataclasses
from pathlib import Path

from personal_agent.agents.base import load_capabilities, load_stages
from personal_agent.agents.financial.allocation.service import run_risk_allocation
from personal_agent.agents.financial.budget.service import run_budget
from personal_agent.agents.financial.diagnosis.service import run_health_diagnosis
from personal_agent.agents.financial.fraud.service import run_fraud
from personal_agent.agents.financial.ledger.service import run_ledger
from personal_agent.agents.financial.market.service import run_market
from personal_agent.agents.financial.models_policy import without_reasoning
from personal_agent.agents.financial.orchestrator.service import run_orchestrator
from personal_agent.agents.financial.planning.service import run_planning_calculator
from personal_agent.contracts.agent import AgentResult
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.runtime.context.execution_context import ExecutionContext


class FinancialAgent:
    agent_id = "financial"
    package_dir = Path(__file__).parent

    def capabilities(self) -> list[CapabilitySpec]:
        return load_capabilities(self.package_dir, self.agent_id)

    def stages(self) -> list[StageSpec]:
        return load_stages(self.package_dir, self.agent_id)

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        if ctx.request.capability_id in (None, "financial.orchestrator"):
            return await run_orchestrator(ctx)
        # Atomic capabilities run without model reasoning; only the backbone plans with it.
        ctx = dataclasses.replace(ctx, models=without_reasoning(ctx.models))
        if ctx.request.capability_id == "financial.planning_calculator":
            return await run_planning_calculator(ctx)
        if ctx.request.capability_id == "financial.risk_allocation":
            return await run_risk_allocation(ctx)
        if ctx.request.capability_id == "financial.ledger":
            return await run_ledger(ctx)
        if ctx.request.capability_id == "financial.budget":
            return await run_budget(ctx)
        if ctx.request.capability_id == "financial.fraud":
            return await run_fraud(ctx)
        if ctx.request.capability_id == "financial.market":
            return await run_market(ctx)
        return await run_health_diagnosis(ctx)
