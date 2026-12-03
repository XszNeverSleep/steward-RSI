"""Composition for the testbench: production Steward wiring with isolated per-sample stores.

Lives in ``cli`` (the composition root) because it knows concrete agents. Used both in-process
(workspace code) and inside a version worker (that version's code).
"""

from __future__ import annotations

from pathlib import Path

from personal_agent.cli.wiring import REPO_ROOT, build_agent_registry, build_context, build_models
from personal_agent.evaluation.testbench.steward_adapter import OWNER, StewardAdapter
from personal_agent.runtime.models.client import ThinkingModelClient


def models_factory(thinking_enabled: bool):
    def make():
        base = build_models()
        roles = getattr(base, "roles", None)
        return ThinkingModelClient(
            base,
            thinking_enabled,
            models_by_role={n: r.model for n, r in roles.items()} if roles is not None else None,
        )

    return make


def registry_factory(health_store, memory_store):
    return build_agent_registry(owner=OWNER, store=health_store, memory=memory_store)


def context_factory(request, *, models, tracer):
    return build_context(request, models=models, tracer=tracer)


def steward_adapter(*, thinking_enabled: bool = True, media_mode: str = "simulated") -> StewardAdapter:
    return StewardAdapter(
        registry_factory=registry_factory,
        models_factory=models_factory(thinking_enabled),
        context_factory=context_factory,
        media_mode=media_mode,
    )


def code_root() -> Path:
    return REPO_ROOT
