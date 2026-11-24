"""Model-call policy for atomic capabilities: no reasoning inside them.

Atomic capabilities only extract parameters and write explanations from Python-computed
facts, so hidden reasoning tokens only add latency. The orchestrator's own plan / reflect /
summary calls keep the model default.
"""

from __future__ import annotations

from personal_agent.runtime.models.client import ModelClient, ModelRequest, ModelResponse

REASONING_PARAM = "reasoning_effort"
NO_REASONING = "none"  # the only value tokenlink hy4-flash honours to switch reasoning off


class NoReasoningClient:
    """Wraps a ModelClient and adds reasoning_effort="none" unless the caller set one."""

    def __init__(self, inner: ModelClient) -> None:
        self.inner = inner

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if REASONING_PARAM not in request.params:
            request = request.model_copy(update={"params": {**request.params, REASONING_PARAM: NO_REASONING}})
        return await self.inner.complete(request)


def without_reasoning(models: ModelClient) -> ModelClient:
    return models if isinstance(models, NoReasoningClient) else NoReasoningClient(models)
