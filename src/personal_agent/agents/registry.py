from personal_agent.agents.base import Agent
from personal_agent.contracts.capability import CapabilitySpec


class AgentRegistry:
    """Populated by cli/wiring. Steward discovers sub-agents only through this."""

    def register(self, agent: Agent) -> None: ...

    def get(self, agent_id: str) -> Agent: ...

    def find_by_capability(self, capability_id: str) -> Agent: ...

    def catalog(self, exclude: set[str] | None = None) -> list[CapabilitySpec]:
        """Capability list the Steward exposes to its router/planner."""
