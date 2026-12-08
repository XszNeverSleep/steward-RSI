import os
from pathlib import Path

import pytest

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.steward.memory import EncryptedMemoryStore, JsonMemoryStore
from personal_agent.cli import wiring
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore


def test_flash_provider_reuses_the_tokenlink_key_when_its_own_is_missing(monkeypatch, tmp_path):
    # Isolate .env so the flash key is genuinely absent everywhere (the repo .env may define it).
    monkeypatch.setattr(wiring, "REPO_ROOT", tmp_path)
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
    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)
    monkeypatch.delenv("HEALTH_ENCRYPTION_KEY", raising=False)
    models = wiring.build_models(models_path=wiring.ROLES_PATH)
    registry = wiring.build_agent_registry(owner="tester", models=models)
    assert {registry.get("financial").agent_id, registry.get("health").agent_id} == {"financial", "health"}
    assert registry.bindings("health") == {"policy": None}
    assert registry.get("steward").agent_id == "steward"
    catalog = registry.catalog(exclude={"steward"})
    assert any(c.capability_id == "financial.orchestrator" for c in catalog)
    assert any(c.owner_agent == "health" for c in catalog)


def test_health_and_steward_share_one_encrypted_store(tmp_path):
    store = EncryptedJsonStore(tmp_path / "store.db", os.urandom(32))
    registry = wiring.build_agent_registry(owner="tester", store=store)

    assert registry.get("health").store is store
    memory = registry.get("steward")._store(
        wiring.AgentRequest(task_id="t", trace_id="tr", invocation_id="i", goal="g", constraints={"owner": "tester"})
    )
    assert isinstance(memory, EncryptedMemoryStore) and memory.store is store


def test_registry_falls_back_to_json_memory_without_a_key(monkeypatch):
    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)
    monkeypatch.delenv("HEALTH_ENCRYPTION_KEY", raising=False)
    registry = wiring.build_agent_registry(owner="tester")
    memory = registry.get("steward")._store(
        wiring.AgentRequest(task_id="t", trace_id="tr", invocation_id="i", goal="g")
    )
    assert isinstance(memory, JsonMemoryStore)


def test_build_health_store_requires_both_env_vars(monkeypatch):
    monkeypatch.setenv("HEALTH_DATA_DIR", "artifacts/health")
    monkeypatch.delenv("HEALTH_ENCRYPTION_KEY", raising=False)
    with pytest.raises(HealthError):
        wiring.build_health_store()


def test_build_health_store_rejects_a_wrong_key(monkeypatch, tmp_path):
    path = tmp_path / "health.sqlite3"
    SQLiteHealthStore(path, os.urandom(32))
    monkeypatch.setenv("HEALTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", _b64(os.urandom(32)))
    with pytest.raises(HealthError):
        wiring.build_health_store()


def test_load_local_env_sets_missing_values_only(monkeypatch, tmp_path):
    env_file = Path(tmp_path) / ".env"
    env_file.write_text(
        "HEALTH_DATA_DIR=artifacts/health\nHEALTH_ENCRYPTION_KEY=abc\nUNRELATED=1\n", encoding="utf-8"
    )
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", "already-set")
    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)

    wiring.load_local_env(env_file)

    assert os.environ["HEALTH_ENCRYPTION_KEY"] == "already-set"
    assert os.environ["HEALTH_DATA_DIR"] == "artifacts/health"
    assert "UNRELATED" not in os.environ


def _phone_env(monkeypatch, tmp_path):
    script = tmp_path / "healthsync_server.py"
    script.write_text("# local MCP stub\n", encoding="utf-8")
    monkeypatch.setenv("HEALTHSYNC_MCP_SCRIPT", str(script))
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", "finhe-local")
    monkeypatch.setenv("HEALTHSYNC_CACHE_CONSENT", "yes")
    monkeypatch.setenv("HEALTHSYNC_ALLOWED_TYPES", "steps,heartRate")
    monkeypatch.setenv("HEALTHSYNC_DELIVERY_MODE", "pull")
    monkeypatch.setenv("HEALTHSYNC_ALLOW_PHONE_SYNC", "yes")


def test_phone_provider_is_bound_to_the_configured_cache_owner(monkeypatch, tmp_path):
    _phone_env(monkeypatch, tmp_path)
    provider = wiring.build_phone_provider("finhe-local")
    assert provider is not None and provider.owner == "finhe-local"
    assert provider.allowed_metrics == frozenset({"steps", "heartRate"})
    assert wiring.build_phone_provider("another-account") is None
    monkeypatch.setenv("HEALTHSYNC_CACHE_CONSENT", "no")
    assert wiring.build_phone_provider("finhe-local") is None


def test_console_registry_gets_phone_cache_but_other_owners_do_not(monkeypatch, tmp_path):
    _phone_env(monkeypatch, tmp_path)
    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)
    monkeypatch.delenv("HEALTH_ENCRYPTION_KEY", raising=False)
    health = wiring.build_agent_registry(owner="finhe-local").get("health")
    assert health.health_data is not None
    assert health.phone_metrics == frozenset({"steps", "heartRate"})
    assert health.allow_phone_sync is True
    other = wiring.build_agent_registry(owner="account-42").get("health")
    assert other.health_data is None and other.phone_metrics == frozenset()


def _b64(raw: bytes) -> str:
    import base64

    return base64.b64encode(raw).decode()


def test_build_context_installs_a_tool_executor(monkeypatch):
    from personal_agent.cli import wiring
    from personal_agent.contracts.agent import AgentRequest, Budget

    monkeypatch.setenv("TOKENLINK_API_KEY", "test-key")
    request = AgentRequest(task_id="t", trace_id="tr", invocation_id="i", goal="g", budget=Budget())
    ctx = wiring.build_context(request, models=object())
    # F7 calls ctx.tools; without an executor every quote would silently be "no data".
    assert ctx.tools is not None and hasattr(ctx.tools, "call")
