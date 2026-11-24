import pytest

from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig
from personal_agent.runtime.models.routing import RoleRoutedClient


def _provider(name: str, env: str) -> ProviderConfig:
    return ProviderConfig(name=name, kind="openai_compat", base_url="https://example.test/v1", api_key_env=env)


ROLES = {
    "steward": ModelRoleConfig(role="steward", provider="heavy", model="hy4"),
    "sub_agent": ModelRoleConfig(role="sub_agent", provider="flash", model="hy4-flash"),
}
PROVIDERS = {"heavy": _provider("heavy", "KEY_HEAVY"), "flash": _provider("flash", "KEY_FLASH")}


def test_routes_each_role_to_its_own_provider(monkeypatch):
    seen: list[str] = []

    async def fake_complete(self, request):
        seen.append(self.provider.name)

    monkeypatch.setattr("personal_agent.runtime.models.openai_compat.OpenAICompatClient.complete", fake_complete)
    client = RoleRoutedClient(PROVIDERS, ROLES)
    assert client.provider_for("steward") == "heavy"
    assert client.provider_for("sub_agent") == "flash"

    import asyncio

    asyncio.run(client.complete(ModelRequest(role="steward", messages=[Message(role="user", content="hi")])))
    asyncio.run(client.complete(ModelRequest(role="sub_agent", messages=[Message(role="user", content="hi")])))
    assert seen == ["heavy", "flash"]


def test_unknown_role_is_rejected():
    client = RoleRoutedClient(PROVIDERS, ROLES)
    with pytest.raises(KeyError):
        client.provider_for("judge")
