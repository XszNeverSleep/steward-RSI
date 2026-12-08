import base64
import json
from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError
from test_chat import FakeModel, create, factory, message

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.phone_data import (
    PHONE_METRICS,
    PhoneDataRequest,
    query_phone_health_data,
)
from personal_agent.agents.health.phone_sharing import measurement
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.evaluation.testbench.chat import ChatError, ChatManager
from personal_agent.evaluation.testbench.demo import (
    DEMO_IDENTITIES,
    DemoPhone,
    DemoProfiles,
    demo_owner,
)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", base64.b64encode(b"d" * 32).decode())
    monkeypatch.setenv("HEALTH_DATA_DIR", str(tmp_path / "real-health"))
    monkeypatch.setenv("HEALTH_TESTBENCH_DEMO", "yes")
    return tmp_path


def demo_session(manager, identity_id="demo-active", **kwargs):
    return create(manager, demo_mode=True, identity_id=identity_id, persistent_profile=True, **kwargs)


def test_identity_catalog_has_no_owner_health_values_or_keys(configured):
    manager = ChatManager(configured, context_factory=factory())
    catalog = manager.identities()
    assert len(catalog["identities"]) == 4
    assert len([item for item in catalog["identities"] if not item["synthetic"]]) == 1
    assert not any(key in json.dumps(catalog) for key in ("weight_kg", "owner", "HEALTH_ENCRYPTION_KEY"))


def test_demo_only_entry_cannot_access_real_identity(configured, monkeypatch):
    monkeypatch.setenv("HEALTH_TESTBENCH_DEMO_ONLY", "yes")
    calls = []
    original = factory()

    def context(access):
        calls.append(access)
        return original(access)

    manager = ChatManager(configured, context_factory=context)
    assert all(item["synthetic"] for item in manager.identities()["identities"])
    assert manager.identities()["demo_only"]
    with pytest.raises(ChatError) as error:
        create(manager, read_phone_cache=True, persistent_profile=True)
    assert error.value.status == 403 and calls == []
    assert demo_session(manager)
    manager.close()


def test_demo_switch_can_be_disabled_by_server(configured, monkeypatch):
    monkeypatch.setenv("HEALTH_TESTBENCH_DEMO", "no")
    manager = ChatManager(configured, context_factory=factory())
    assert not manager.identities()["demo_available"]
    assert len(manager.identities()["identities"]) == 1
    with pytest.raises(ChatError):
        demo_session(manager)
    with pytest.raises(ChatError):
        manager.preview_demo({"identity_id": "demo-active", "demo_mode": True})
    assert not (configured / "artifacts/testbench/demo").exists()


@pytest.mark.parametrize("options", [
    {"demo_mode": True, "identity_id": "self", "persistent_profile": True},
    {"demo_mode": True, "identity_id": "demo-active", "persistent_profile": True, "read_phone_cache": True},
    {"demo_mode": False, "identity_id": "demo-active"},
    {"identity_id": "someone-else"},
    {"demo_mode": True, "identity_id": "demo-active"},
])
def test_invalid_identity_or_mixed_data_rejected_before_provider(configured, options):
    calls = []

    def fail(access):
        calls.append(access)
        raise AssertionError("must not create context")

    manager = ChatManager(configured, context_factory=fail)
    with pytest.raises(ChatError):
        create(manager, **options)
    assert not calls and not manager.sessions


@pytest.mark.parametrize("field,value", [("demo_mode", "false"), ("owner", "other"), ("store_path", "/tmp/x")])
def test_identity_request_cannot_inject_owner_or_path(configured, field, value):
    manager = ChatManager(configured, context_factory=factory())
    with pytest.raises(ValidationError):
        create(manager, **{field: value})


def test_demo_never_reads_real_phone_or_real_profile(configured, monkeypatch):
    model = FakeModel()
    calls = []
    original = factory(model)

    def context(access):
        calls.append(access)
        return original(access)

    def fail(*args):
        raise AssertionError("real storage must not be touched")

    monkeypatch.setattr(SQLiteHealthStore, "from_env", fail)
    manager = ChatManager(configured, context_factory=context)
    token = demo_session(manager)
    ctx = manager.sessions[token].context
    assert calls == [False]
    assert ctx.owner == demo_owner("demo-active")
    assert ctx.synthetic_data and not ctx.allow_phone_sync
    assert ctx.health_data.owner == ctx.owner and ctx.phone_metrics == PHONE_METRICS
    assert ctx.profile()[0]["weight_kg"] == 70
    assert not model.requests
    manager.close()


def test_three_demo_profiles_and_real_are_separate_and_survive_recreation(configured):
    real = SQLiteHealthStore.from_env()
    real.save_profile("synthetic-user", {"weight_kg": 83}, 0, 0)
    manager = ChatManager(configured, context_factory=factory())
    active = demo_session(manager)
    office = demo_session(manager, "demo-office")
    balanced = demo_session(manager, "demo-balanced")
    own = create(manager, persistent_profile=True)
    contexts = [manager.sessions[token].context for token in [active, office, balanced, own]]
    assert [ctx.profile()[0]["weight_kg"] for ctx in contexts] == [70, 63, 76, 83]
    ctx = contexts[0]
    ctx.store.save_profile(ctx.owner, {**ctx.profile()[0], "weight_kg": 71}, 1, 0)
    assert contexts[1].profile()[0]["weight_kg"] == 63
    assert contexts[3].profile()[0]["weight_kg"] == 83
    assert ctx.store.path != contexts[3].store.path
    demo_path = ctx.store.path
    for token in [active, office, balanced, own]:
        manager.clear(token)
    another = ChatManager(configured, context_factory=factory())
    again = demo_session(another)
    assert another.sessions[again].context.profile()[0]["weight_kg"] == 71
    assert b"weight_kg" not in demo_path.read_bytes()
    another.close()


def test_demo_seed_is_idempotent_and_deletion_does_not_resurrect(configured):
    profiles = DemoProfiles(configured)
    store = profiles.store()
    owner = demo_owner("demo-active")
    profile, version = store.read_profile(owner)
    store.save_profile(owner, {**profile, "weight_kg": 72}, version, 0)
    assert DemoProfiles(configured).store().read_profile(owner)[0]["weight_kg"] == 72
    assert DemoProfiles(configured).store().read_profile(owner)[1] == 2
    store.delete_all(owner, 0, 2)
    replacement = DemoProfiles(configured).store()
    assert replacement.read_profile(owner) == ({}, 0)
    assert replacement.generation(owner) == 1
    assert replacement.read_profile(demo_owner("demo-office"))[0]["weight_kg"] == 63


@pytest.mark.parametrize("key", ["", "bad-key", base64.b64encode(b"x" * 10).decode()])
def test_demo_store_requires_env_secret_without_silent_fallback(configured, monkeypatch, key):
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", key)
    manager = ChatManager(configured, context_factory=factory())
    with pytest.raises(ChatError) as error:
        demo_session(manager)
    assert error.value.status == 503
    assert not manager.sessions


def test_demo_refuses_real_path_collision(configured, monkeypatch):
    monkeypatch.setenv("HEALTH_DATA_DIR", str(configured / "artifacts/testbench/demo"))
    with pytest.raises(HealthError):
        DemoProfiles(configured).store()


async def test_demo_provider_deterministic_different_identities_and_no_phone():
    day = date.today() - timedelta(days=1)
    args = {"type": "steps", "start": day.isoformat(), "end": day.isoformat(), "limit": 100}
    active = DemoPhone("demo-active")
    a = await active.call("get_health_data", args)
    again = await DemoPhone("demo-active").call("get_health_data", args)
    office = await DemoPhone("demo-office").call("get_health_data", args)
    assert a["samples"] == again["samples"]
    assert a["samples"] != office["samples"]
    assert a["synthetic"] and a["lastSuccessfulSync"] is None
    with pytest.raises(HealthError):
        await active.call("sync_from_iphone", {})


@pytest.mark.parametrize("metric", sorted(PHONE_METRICS))
async def test_all_demo_metrics_have_valid_units_and_bounded_dates(metric):
    provider = DemoPhone("demo-active")
    day = date.today() - timedelta(days=1)
    data = await provider.call("get_health_data", {"type": metric, "start": day.isoformat(),
                                                  "end": day.isoformat(), "limit": 100})
    assert data["samples"] and data["rangeComplete"]
    assert all(measurement(metric, row) is not None for row in data["samples"])
    assert all(datetime.fromisoformat(row["endDate"]) <= datetime.now().astimezone() for row in data["samples"])
    if metric == "sleepAnalysis":
        assert len(data["samples"]) == 3
        assert datetime.fromisoformat(data["samples"][0]["startDate"]).date() == day - timedelta(days=1)


async def test_demo_truncation_old_ranges_and_future_rejected():
    provider = DemoPhone("demo-active")
    today = date.today()
    data = await provider.call("get_health_data", {"type": "sleepAnalysis", "start": (today - timedelta(days=2)).isoformat(),
                                                  "end": (today - timedelta(days=1)).isoformat(), "limit": 1})
    assert data["truncated"] and len(data["samples"]) == 1
    old = (today - timedelta(days=40)).isoformat()
    data = await provider.call("get_health_data", {"type": "steps", "start": old, "end": old, "limit": 10})
    assert not data["rangeComplete"] and not data["samples"]
    tomorrow = (today + timedelta(days=1)).isoformat()
    with pytest.raises(HealthError):
        await provider.call("get_health_data", {"type": "steps", "start": tomorrow, "end": tomorrow, "limit": 10})


async def test_query_demo_labels_source_checks_owner_and_never_syncs(configured):
    manager = ChatManager(configured, context_factory=factory())
    token = demo_session(manager)
    ctx = manager.sessions[token].context
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps", "sleepAnalysis"], sync_mode="sync_now"))
    assert result.status == "success"
    assert result.data["synthetic"] and result.data["source"] == "synthetic_demo"
    assert not result.data["stale"] and not result.data["sync_completed"]
    ctx.owner = "synthetic-user"
    with pytest.raises(HealthError):
        await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps"]))
    manager.close()


def test_demo_phone_values_remain_opt_in_and_replies_label_identity(configured):
    model = FakeModel([{"tool": "health.query_phone_data", "arguments": {"metrics": ["steps"]}}])
    manager = ChatManager(configured, context_factory=factory(model))
    token = demo_session(manager)
    result = message(manager, token, message="看我的步数")
    assert result["synthetic"] and result["identity_id"] == "demo-active"
    assert result["reply"].startswith("【模拟数据")
    assert not result["result"]["data"].get("phone_measurements_authorized")
    assert "measurements" not in json.dumps(result["result"])
    # The synthetic-data rule belongs to the planner prompt, not the request screening call.
    planner = [r for r in model.requests if "规划器" in r.messages[0].content]
    assert "合成数据" in planner[0].messages[0].content
    model.actions.append({"tool": "health.query_phone_data", "arguments": {"metrics": ["steps"]}})
    allowed = demo_session(manager, allow_health_values_to_model=True, health_value_metrics=["steps"])
    result = message(manager, allowed, message="看我的步数", allow_health_values_to_model=True)
    assert result["result"]["data"]["phone_measurements_authorized"]
    assert result["result"]["data"]["metrics"]["steps"]["synthetic"]
    assert "generatedAt" in model.requests[-1].messages[-1].content
    assert "phone" not in json.dumps(manager.preview_demo({"identity_id": "demo-office", "demo_mode": True})["profile"])
    manager.close()


def test_demo_profile_update_needs_confirmation_and_isolated(configured):
    model = FakeModel([{"tool": "health.manage_profile", "arguments": {
        "operation": "preview", "patch": {"weight_kg": 72}}}])
    manager = ChatManager(configured, context_factory=factory(model))
    token = demo_session(manager)
    other = demo_session(manager, "demo-office")
    preview = message(manager, token, message="更新我的体重为72公斤")
    assert preview["pending"] == "confirm"
    assert manager.sessions[token].context.profile()[0]["weight_kg"] == 70
    with pytest.raises(ChatError):
        message(manager, other, action="confirm", message="")
    done = message(manager, token, action="confirm", message="")
    assert done["result"]["data"]["saved"]
    assert manager.sessions[token].context.profile()[0]["weight_kg"] == 72
    assert manager.sessions[other].context.profile()[0]["weight_kg"] == 63
    old_ctx = manager.sessions[token].context
    manager.clear(token)
    assert old_ctx.conversation_history == "" and old_ctx.store is None
    with pytest.raises(ChatError):
        message(manager, token, action="confirm", message="")
    manager.close()


def test_shared_demo_identity_stale_delete_preserves_other_session_update(configured):
    model = FakeModel([
        {"tool": "health.manage_profile", "arguments": {"operation": "delete"}},
        {"tool": "health.manage_profile", "arguments": {"operation": "preview", "patch": {"weight_kg": 71}}},
        {"tool": "health.manage_profile", "arguments": {"operation": "delete"}},
    ])
    manager = ChatManager(configured, context_factory=factory(model))
    a, b = demo_session(manager), demo_session(manager)
    deletion = message(manager, a, message="删除我的演示档案")
    assert deletion["pending"] == "confirm"
    message(manager, b, message="记录体重71")
    assert message(manager, b, action="confirm")["result"]["data"]["saved"]
    failed = message(manager, a, action="confirm", pending_id=deletion["pending_id"])
    assert failed["result"]["status"] == "fail"
    preview = manager.preview_demo({"identity_id": "demo-active", "demo_mode": True})
    assert preview["profile"]["weight_kg"] == 71 and preview["profile_version"] == 2
    message(manager, a, message="重新确认删除更新后的档案")
    assert message(manager, a, action="confirm")["result"]["data"]["deleted"]
    preview = manager.preview_demo({"identity_id": "demo-active", "demo_mode": True})
    assert preview["profile"] == {} and preview["profile_version"] == 0
    manager.close()


def test_preview_is_only_synthetic_and_never_calls_model(configured):
    model = FakeModel()
    manager = ChatManager(configured, context_factory=factory(model))
    for identity_id in DEMO_IDENTITIES:
        preview = manager.preview_demo({"identity_id": identity_id, "demo_mode": True})
        assert preview["synthetic"] and preview["profile_version"] == 1
        assert set(preview["health_data"]["metrics"]) == PHONE_METRICS
    for body in [{"identity_id": "self", "demo_mode": True},
                 {"identity_id": "demo-active", "demo_mode": False}]:
        with pytest.raises(ChatError):
            manager.preview_demo(body)
    assert not model.requests and not manager.sessions
