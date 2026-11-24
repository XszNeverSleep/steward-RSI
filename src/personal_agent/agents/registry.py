from typing import Any

from personal_agent.agents.base import Agent
from personal_agent.contracts.capability import CapabilitySpec


class AgentRegistry:
    """Populated by cli/wiring. Steward discovers sub-agents only through this."""

    def __init__(self) -> None:
        self._agents: dict[str, Agent] = {}
        self._bindings: dict[str, dict[str, Any]] = {}

    def register(self, agent: Agent, *, bindings: dict[str, Any] | None = None) -> None:
        """Bindings are per-agent context overrides applied on handoff, e.g. {"policy": None}."""
        self._agents[agent.agent_id] = agent
        self._bindings[agent.agent_id] = dict(bindings or {})

    def get(self, agent_id: str) -> Agent:
        if agent_id not in self._agents:
            raise KeyError(f"agent not registered: {agent_id}")
        return self._agents[agent_id]

    def has(self, agent_id: str) -> bool:
        return agent_id in self._agents

    def find_by_capability(self, capability_id: str) -> Agent:
        for agent in self._agents.values():
            for spec in agent.capabilities():
                if spec.capability_id == capability_id:
                    return agent
        raise KeyError(f"capability not registered: {capability_id}")

    def bindings(self, agent_id: str) -> dict[str, Any]:
        return dict(self._bindings.get(agent_id, {}))

    def catalog(self, exclude: set[str] | None = None) -> list[CapabilitySpec]:
        """Capability list the Steward exposes to its router/planner."""
        skipped = exclude or set()
        specs: list[CapabilitySpec] = []
        for agent_id, agent in self._agents.items():
            if agent_id in skipped:
                continue
            specs.extend(agent.capabilities())
        return specs
