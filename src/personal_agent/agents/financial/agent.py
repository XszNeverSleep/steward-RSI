from pathlib import Path

from personal_agent.contracts.agent import AgentResult
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.runtime.context.execution_context import ExecutionContext


class FinancialAgent:
    agent_id = "financial"
    package_dir = Path(__file__).parent

    def capabilities(self) -> list[CapabilitySpec]:
        raise NotImplementedError

    def stages(self) -> list[StageSpec]:
        raise NotImplementedError

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        raise NotImplementedError
