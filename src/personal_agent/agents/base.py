from pathlib import Path
from typing import Protocol

import yaml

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
    specs: list[CapabilitySpec] = []
    for path in sorted((package_dir / "capabilities").glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError(f"malformed capability file: {path}")
        data.setdefault("owner_agent", agent_id)
        specs.append(CapabilitySpec.model_validate(data))
    return specs


def load_stages(package_dir: Path, agent_id: str) -> list[StageSpec]:
    path = package_dir / "stages.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("stages"), list):
        raise TypeError(f"malformed stages file: {path}")
    specs: list[StageSpec] = []
    for item in data["stages"]:
        if not isinstance(item, dict):
            raise TypeError(f"malformed stage entry in {path}")
        item = dict(item)
        item.setdefault("owner_agent", agent_id)
        specs.append(StageSpec.model_validate(item))
    return specs
