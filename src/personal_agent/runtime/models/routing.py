"""A model client that picks the provider by the request's role.

The Steward runs on the `steward` role (hy4) while delegating atomic work to `sub_agent`
(hy4-flash); both live behind different providers with their own API keys.
"""

from __future__ import annotations

from personal_agent.runtime.media.store import MediaStore
from personal_agent.runtime.models.client import ModelRequest, ModelResponse
from personal_agent.runtime.models.openai_compat import OpenAICompatClient
from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig


class RoleRoutedClient:
    def __init__(self, providers: dict[str, ProviderConfig], roles: dict[str, ModelRoleConfig], **client_kwargs) -> None:
        self.roles = roles
        self._clients: dict[str, OpenAICompatClient] = {
            name: OpenAICompatClient(provider, roles, **client_kwargs) for name, provider in providers.items()
        }

    def with_media(self, media: MediaStore) -> RoleRoutedClient:
        bound = RoleRoutedClient({}, self.roles)
        bound._clients = {name: client.with_media(media) for name, client in self._clients.items()}
        return bound

    def provider_for(self, role: str) -> str:
        if role not in self.roles:
            raise KeyError(f"unknown model role: {role}")
        return self.roles[role].provider

    async def complete(self, request: ModelRequest) -> ModelResponse:
        name = self.provider_for(request.role)
        if name not in self._clients:
            raise KeyError(f"provider not configured: {name}")
        return await self._clients[name].complete(request)
