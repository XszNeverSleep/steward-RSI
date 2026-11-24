from pathlib import Path
from typing import Any

from personal_agent.agents.base import load_capabilities, load_stages
from personal_agent.agents.registry import AgentRegistry
from personal_agent.contracts.agent import AgentResult
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.runtime.context.execution_context import ExecutionContext


class StewardAgent:
    """Top-level entry point; delegates to sub-agents discovered through the registry."""

    agent_id = "steward"
    package_dir = Path(__file__).parent

    def __init__(self, registry: AgentRegistry, *, memory: Any = None, clock: Any = None) -> None:
        self.registry = registry
        self.memory = memory
        self.clock = clock

    def capabilities(self) -> list[CapabilitySpec]:
        return load_capabilities(self.package_dir, self.agent_id)

    def stages(self) -> list[StageSpec]:
        return load_stages(self.package_dir, self.agent_id)

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        raise NotImplementedError("Steward turn machine lands on the steward/core branch")
