"""OpenAI-compatible chat completions adapter (tokenlink / hy4 / hy4-flash)."""

from personal_agent.runtime.models.client import ModelClient, ModelRequest, ModelResponse
from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig


class OpenAICompatClient(ModelClient):
    def __init__(self, provider: ProviderConfig, roles: dict[str, ModelRoleConfig]) -> None: ...

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError
