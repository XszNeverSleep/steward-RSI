from pathlib import Path

import pytest

from personal_agent.agents.registry import AgentRegistry
from personal_agent.contracts.agent import AgentResult
from personal_agent.contracts.capability import CapabilitySpec


class FakeAgent:
    def __init__(self, agent_id: str, *caps: str) -> None:
        self.agent_id = agent_id
        self.package_dir = Path(".")
        self._caps = [
            CapabilitySpec(capability_id=cap, owner_agent=agent_id, owner="t", description="d") for cap in caps
        ]

    def capabilities(self) -> list[CapabilitySpec]:
        return self._caps

    def stages(self) -> list:
        return []

    async def run(self, ctx) -> AgentResult:  # pragma: no cover - protocol filler
        raise NotImplementedError


def test_register_get_and_lookup_by_capability():
    registry = AgentRegistry()
    registry.register(FakeAgent("financial", "financial.ledger"))
    registry.register(FakeAgent("health", "health.manage_profile"))

    assert registry.get("financial").agent_id == "financial"
    assert registry.find_by_capability("health.manage_profile").agent_id == "health"
    with pytest.raises(KeyError):
        registry.get("steward")
    with pytest.raises(KeyError):
        registry.find_by_capability("financial.nope")


def test_catalog_skips_excluded_agents_and_bindings_are_returned():
    registry = AgentRegistry()
    registry.register(FakeAgent("financial", "financial.ledger", "financial.budget"))
    registry.register(FakeAgent("health", "health.manage_diet"))
    registry.register(FakeAgent("steward", "steward.chat"), bindings={"policy": None})

    catalog = registry.catalog(exclude={"steward"})
    assert {c.capability_id for c in catalog} == {"financial.ledger", "financial.budget", "health.manage_diet"}
    assert registry.bindings("steward") == {"policy": None}
    assert registry.bindings("financial") == {}
    assert registry.has("health") and not registry.has("nurse")
