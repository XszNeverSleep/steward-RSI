import os

from personal_agent.cli import wiring


def test_flash_provider_reuses_the_tokenlink_key_when_its_own_is_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENLINK_API_KEY", "test-key")
    monkeypatch.delenv("TOKENLINK_hy4_flash_API_KEY", raising=False)
    models = wiring.build_models(models_path=wiring.ROLES_PATH)
    providers = {name: client.provider for name, client in models._clients.items()}
    assert providers["tokenlink_hy4_flash"].api_key_env == "TOKENLINK_API_KEY"
    assert providers["tokenlink"].api_key_env == "TOKENLINK_API_KEY"
    assert "test-key" not in repr(models)


def test_flash_provider_keeps_its_own_key_when_configured(monkeypatch):
    monkeypatch.setenv("TOKENLINK_API_KEY", "a")
    monkeypatch.setenv("TOKENLINK_hy4_flash_API_KEY", "b")
    models = wiring.build_models(models_path=wiring.ROLES_PATH)
    assert models._clients["tokenlink_hy4_flash"].provider.api_key_env == "TOKENLINK_hy4_flash_API_KEY"


def test_registry_registers_both_sub_agents_and_health_has_no_policy(monkeypatch):
    monkeypatch.setenv("TOKENLINK_API_KEY", "test-key")
    os.environ.pop("HEALTH_DATA_DIR", None)
    models = wiring.build_models(models_path=wiring.ROLES_PATH)
    registry = wiring.build_agent_registry(owner="tester", models=models)
    assert {registry.get("financial").agent_id, registry.get("health").agent_id} == {"financial", "health"}
    assert registry.bindings("health") == {"policy": None}
    assert registry.get("steward").agent_id == "steward"
    catalog = registry.catalog(exclude={"steward"})
    assert any(c.capability_id == "financial.orchestrator" for c in catalog)
    assert any(c.owner_agent == "health" for c in catalog)
