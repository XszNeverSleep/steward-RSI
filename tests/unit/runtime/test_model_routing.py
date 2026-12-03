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


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("role", ["steward", "sub_agent"])
async def test_thinking_mode_reaches_http_and_recording_without_mutating_request(tmp_path, monkeypatch, enabled, role):
    import json

    import httpx

    from personal_agent.agents.financial.models_policy import without_reasoning
    from personal_agent.runtime.models.client import ThinkingModelClient
    from personal_agent.runtime.models.recording import JsonlCallRecorder, RecordingModelClient

    monkeypatch.setenv("KEY_HEAVY", "synthetic-heavy")
    monkeypatch.setenv("KEY_FLASH", "synthetic-flash")
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "合成响应"}, "finish_reason": "stop"}]})

    routed = RoleRoutedClient(PROVIDERS, ROLES, transport=httpx.MockTransport(handler))
    path = tmp_path / "calls.jsonl"
    recorded = RecordingModelClient(routed, JsonlCallRecorder(path, trace_id="synthetic"))
    client = without_reasoning(ThinkingModelClient(
        recorded, enabled, models_by_role={name: config.model for name, config in ROLES.items()}
    ))
    params = {"temperature": 0, "max_tokens": 1234, "reasoning_effort": "none"}
    request = ModelRequest(role=role, messages=[Message(role="user", content="合成测试")],
                           params=params, response_format={"type": "json_object"})
    await client.complete(request)
    assert request.params == params
    assert bodies[0]["model"] == ROLES[role].model
    assert bodies[0]["reasoning_effort"] == ("high" if enabled else "no_think")
    assert bodies[0]["temperature"] == 0 and bodies[0]["max_tokens"] == 1234
    assert bodies[0]["response_format"] == {"type": "json_object"}
    record = json.loads(path.read_text().splitlines()[0])
    assert record["request"]["params"]["reasoning_effort"] == bodies[0]["reasoning_effort"]
    assert all("reasoning_effort" not in config.params for config in routed.roles.values())


@pytest.mark.parametrize("invalid", ["false", None, 1, 0])
def test_thinking_policy_rejects_non_boolean(invalid):
    from personal_agent.runtime.models.client import ThinkingModelClient

    with pytest.raises(ValueError):
        ThinkingModelClient(None, invalid)


async def test_thinking_policy_rejects_unverified_model_before_call():
    from personal_agent.runtime.models.client import ThinkingModelClient

    class Inner:
        async def complete(self, request):
            raise AssertionError("must not call unverified model")

    client = ThinkingModelClient(Inner(), True, models_by_role={"steward": "unverified"})
    with pytest.raises(ValueError):
        await client.complete(ModelRequest(role="steward", messages=[]))


def test_unknown_role_is_rejected():
    client = RoleRoutedClient(PROVIDERS, ROLES)
    with pytest.raises(KeyError):
        client.provider_for("judge")
