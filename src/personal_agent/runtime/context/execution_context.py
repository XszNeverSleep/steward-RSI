from dataclasses import dataclass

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

    def child(self, request: AgentRequest) -> "ExecutionContext":
        """Context for a delegated sub-task: new span, carved budget, scoped tools/media."""
        raise NotImplementedError
