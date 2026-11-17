"""Composition root: the only place that knows concrete agents, runtime impls, verifier and optimizer."""

from personal_agent.agents.registry import AgentRegistry


def build_agent_registry() -> AgentRegistry:
    raise NotImplementedError
