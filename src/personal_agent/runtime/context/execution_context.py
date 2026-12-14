from dataclasses import dataclass, replace
from typing import Any

from personal_agent.contracts.agent import AgentRequest
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.profile import UserProfileStore
from personal_agent.runtime.media.store import MediaStore
from personal_agent.runtime.models.client import ModelClient
from personal_agent.runtime.policies.policy import Policy
from personal_agent.runtime.tools.executor import ToolExecutor
from personal_agent.runtime.tracing.tracer import Tracer


@dataclass
class ExecutionContext:
    """Everything an agent may touch at runtime. Injected by cli/wiring or the Steward."""

    request: AgentRequest
    models: ModelClient
    tools: ToolExecutor
    tracer: Tracer
    budget: BudgetTracker
    media: MediaStore
    profiles: UserProfileStore
    policy: Policy
    # Optional sink for the user-facing answer as it is written, so a UI can show it streaming.
    # None everywhere else (CLI, tests, sub-agents): callers must not assume text arrives in pieces.
    stream: Any = None

    def child(self, request: AgentRequest, **overrides: Any) -> "ExecutionContext":
        """Context for a delegated sub-task: new request, carved budget, scoped tools/media.

        Overrides let the delegator narrow the context further (e.g. `policy=None` for an
        agent that must run without a cost cap). The request itself carries `tool_scope`
        and `media_scope`, so scoping is data, not code, here.
        """
        budget = self.budget.carve(request.budget)
        return replace(self, request=request, budget=budget, **overrides)
