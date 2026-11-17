from pathlib import Path
from typing import Protocol

from personal_agent.contracts.agent import AgentResult
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.runtime.context.execution_context import ExecutionContext


class Agent(Protocol):
    """Uniform external contract. Internal loop (Parse/Plan/Act/Reflect/Finalize) is free-form."""

    agent_id: str
    package_dir: Path  # holds capabilities/, stages.yaml, prompts/, tools/

    def capabilities(self) -> list[CapabilitySpec]: ...

    def stages(self) -> list[StageSpec]: ...

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        """ctx.request is the AgentRequest."""
        ...


def load_capabilities(package_dir: Path, agent_id: str) -> list[CapabilitySpec]:
    """Load capabilities/*.yaml (files starting with '_' are templates and skipped)."""
    raise NotImplementedError


def load_stages(package_dir: Path, agent_id: str) -> list[StageSpec]:
    raise NotImplementedError
