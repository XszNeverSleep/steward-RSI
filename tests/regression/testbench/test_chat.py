import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.phone_data import PHONE_METRICS
from personal_agent.agents.health.service import HealthService
from personal_agent.contracts.agent import Usage
from personal_agent.evaluation.testbench.adapters import MemoryHealthStore
from personal_agent.evaluation.testbench.chat import CacheOnlyPhone, ChatError, ChatManager
from personal_agent.evaluation.testbench.server import make_handler
from personal_agent.runtime.models.client import ModelResponse


class FakeModel:
    def __init__(self, actions=None):
        self.actions = actions or []
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        if str(request.messages[0].content).startswith("你是一个健康助手的请求审核器"):
            # Free-text requests are screened before planning. These scenarios contain no
            # emergency / boundary / medication request, and the screen must not consume an action.
            text = json.dumps({
                "emergency": False, "emergency_code": "", "medication_question": False, "boundary": "",
                "symptom_present": False, "symptoms": "", "ask_drug": False,
            })
        elif request.response_format:
            action = self.actions.pop(0) if self.actions else {
                "tool": "health.calculate_body_metrics",
                "arguments": {"metrics": ["bmi"], "height_cm": 175, "weight_kg": 70},
            }
            text = json.dumps(action)
        else:
            text = "这是合成模型回复，请参考工具的计算结果。"
        return ModelResponse(content=text, model="synthetic",
                             usage=Usage(model_calls=1, input_tokens=10, output_tokens=10))


def factory(model=None, phone=None):
    def create(phone_access):
        return HealthContext(owner="synthetic-user", task_id="task", model=model or FakeModel(),
                             store=MemoryHealthStore(), allow_model_data=True,
                             health_data=phone if phone_access else None,
                             phone_metrics=frozenset({"steps"}) if phone_access else frozenset())
    return create


def create(manager, **kwargs):
    return manager.create({"allow_model_data": True, **kwargs})["session_id"]


def message(manager, session, **kwargs):
    visible = getattr(manager, "_test_visible_pending", {})
    if kwargs.get("action", "message") != "message":
        kwargs.setdefault("pending_id", visible.get(session))
    response = manager.turn(session, {"allow_model_data": True, "message": "帮我算BMI", **kwargs})
    visible[session] = response.get("pending_id")
    manager._test_visible_pending = visible
    return response


def test_thinking_switches_between_turns_and_preserves_history(tmp_path):
    model = FakeModel()
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager, thinking_enabled=False)
    assert message(manager, token)["thinking_enabled"] is False
    assert all(request.params["reasoning_effort"] == "no_think" for request in model.requests)
    before = len(model.requests)
    assert message(manager, token, thinking_enabled=True)["thinking_enabled"] is True
    assert all(request.params["reasoning_effort"] == "high" for request in model.requests[before:])
    assert "帮我算BMI" in model.requests[before].messages[-1].content
    other = create(manager, thinking_enabled=False)
    assert message(manager, other)["thinking_enabled"] is False
    assert manager.sessions[token].context.thinking_enabled is True
    manager.close()


@pytest.mark.parametrize("action", ["resume", "confirm"])
def test_thinking_switch_preserves_pending_task(tmp_path, action):
    plan = {"tool": "health.calculate_body_metrics", "arguments": {"metrics": ["bmi"]}} if action == "resume" else {
        "tool": "health.manage_profile", "arguments": {"operation": "preview", "patch": {"weight_kg": 70}}}
    model = FakeModel([plan])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager, thinking_enabled=True)
    assert message(manager, token)["pending"] == action
    before = len(model.requests)
    extra = {"answers": {"height_cm": 175, "weight_kg": 70}} if action == "resume" else {}
    done = message(manager, token, action=action, message="", thinking_enabled=False, **extra)
    assert done["result"]["status"] == "success"
    assert done["thinking_enabled"] is False
    assert all(request.params["reasoning_effort"] == "no_think" for request in model.requests[before:])
    manager.close()


@pytest.mark.parametrize("invalid", ["false", 0, 1, {}, []])
def test_thinking_api_requires_strict_boolean(tmp_path, invalid):
    model = FakeModel()
    manager = ChatManager(tmp_path, context_factory=factory(model))
    with pytest.raises(ValidationError):
        create(manager, thinking_enabled=invalid)
    token = create(manager)
    with pytest.raises(ValidationError):
        message(manager, token, thinking_enabled=invalid)
    assert model.requests == []
    manager.close()


def test_explicit_consent_and_input_limits(tmp_path):
    manager = ChatManager(tmp_path, context_factory=factory())
    with pytest.raises(ChatError) as error:
        manager.create({})
    assert error.value.status == 403
    with pytest.raises(ValidationError):
        manager.create({"allow_model_data": "yes"})
    token = create(manager)
    with pytest.raises(ChatError):
        manager.turn(token, {"message": "body"})
    with pytest.raises(ValidationError):
        message(manager, token, message="x" * 4001)
    with pytest.raises(ChatError):
        message(manager, token, message=" ")
    assert manager.sessions[token].turns == 0


def test_conversation_history_and_session_isolation(tmp_path):
    model = FakeModel()
    manager = ChatManager(tmp_path, context_factory=factory(model))
    a, b = create(manager), create(manager)
    first = message(manager, a, message="身高175，体重70")
    assert first["result"]["status"] == "success"
    # Each message is screened (no conversation history in that prompt) and then planned.
    def planner_goals():
        return [r.messages[-1].content for r in model.requests if "规划器" in r.messages[0].content]

    message(manager, a, message="换成72公斤呢")
    assert "身高175，体重70" in planner_goals()[-1]
    message(manager, b, message="计算BMI")
    assert "身高175，体重70" not in planner_goals()[-1]
    manager.clear(a)
    assert a not in manager.sessions
    with pytest.raises(ChatError):
        message(manager, a)


def test_session_capacity_expiry_and_concurrency(tmp_path):
    manager = ChatManager(tmp_path, context_factory=factory(), ttl=1, max_sessions=1)
    token = create(manager)
    with pytest.raises(ChatError) as error:
        create(manager)
    assert error.value.status == 429
    session = manager.sessions[token]
    session.lock.acquire()
    try:
        with pytest.raises(ChatError) as error:
            message(manager, token)
        assert error.value.status == 409
    finally:
        session.lock.release()
    session.touched = time.monotonic() - 2
    create(manager)
    assert token not in manager.sessions
    assert session.history == []
    assert session.context.store is None


def test_confirmation_is_explicit_and_only_in_memory(tmp_path):
    model = FakeModel([{"tool": "health.manage_profile", "arguments": {
        "operation": "preview", "patch": {"weight_kg": 70}}}])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager)
    first = message(manager, token, message="记录我的体重")
    assert first["pending"] == "confirm"
    ctx = manager.sessions[token].context
    assert ctx.profile()[0] == {}
    second = message(manager, token, action="confirm", message="")
    assert second["persistent_profile"] is False
    assert ctx.profile()[0]["weight_kg"] == 70
    assert not ctx.accepted_confirmations
    with pytest.raises(ChatError):
        message(manager, token, action="confirm", message="")


def test_persistent_profile_requires_confirmation_and_survives_clear(tmp_path, monkeypatch):
    import base64

    monkeypatch.setenv("HEALTH_DATA_DIR", str(tmp_path / "private-health"))
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", base64.b64encode(b"s" * 32).decode())
    model = FakeModel([{"tool": "health.manage_profile", "arguments": {
        "operation": "preview", "patch": {"weight_kg": 70}}}])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager, persistent_profile=True)
    first = message(manager, token, message="记录我的体重70公斤")
    assert first["persistent_profile"] is True
    assert first["pending"] == "confirm"
    ctx = manager.sessions[token].context
    store, owner = ctx.store, ctx.owner
    assert store.read_profile(owner) == ({}, 0)
    second = message(manager, token, action="confirm", message="")
    assert second["result"]["data"]["saved"] is True
    assert second["result"]["data"]["profile_storage"] == "persistent"
    assert "临时档案" not in second["reply"]
    assert store.read_profile(owner)[0]["weight_kg"] == 70
    manager.clear(token)
    assert store.read_profile(owner)[0]["weight_kg"] == 70
    again = create(manager, persistent_profile=True)
    assert manager.sessions[again].context.profile()[0]["weight_kg"] == 70
    assert manager.sessions[again].history == []
    manager.close()
    assert b"weight_kg" not in (tmp_path / "private-health" / "health.sqlite3").read_bytes()


def test_persistent_profile_bad_config_fails_without_downgrade(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)
    monkeypatch.delenv("HEALTH_ENCRYPTION_KEY", raising=False)
    manager = ChatManager(tmp_path, context_factory=factory())
    with pytest.raises(ChatError) as error:
        create(manager, persistent_profile=True)
    assert error.value.status == 503
    assert manager.sessions == {}
    with pytest.raises(ValidationError):
        create(manager, persistent_profile="yes")


def test_resume_fields_validated_and_preserve_budget(tmp_path):
    model = FakeModel([{"tool": "health.calculate_body_metrics", "arguments": {"metrics": ["bmi"]}}])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager)
    first = message(manager, token)
    assert first["pending"] == "resume"
    second = message(manager, token, action="resume", message="", answers={"height_cm": 175, "weight_kg": 70})
    assert second["result"]["status"] == "success"
    assert second["usage"]["model_calls"] >= first["usage"]["model_calls"]
    assert manager.sessions[token].model_calls == len(model.requests)


def test_new_question_cancels_pending(tmp_path):
    model = FakeModel([{"tool": "health.manage_profile", "arguments": {
        "operation": "preview", "patch": {"weight_kg": 70}}}])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    token = create(manager)
    message(manager, token)
    message(manager, token, message="算BMI")
    assert manager.sessions[token].context.profile()[0] == {}
    with pytest.raises(ChatError):
        message(manager, token, action="confirm", message="")


@pytest.mark.parametrize("action", ["confirm", "reject", "resume"])
def test_old_visible_pending_cannot_act_on_unseen_new_draft(tmp_path, action):
    tool = "health.calculate_body_metrics" if action == "resume" else "health.manage_profile"
    arguments = {"metrics": ["bmi"]} if action == "resume" else {
        "operation": "preview", "patch": {"weight_kg": 70}}
    model = FakeModel([{"tool": tool, "arguments": arguments}, {"tool": tool, "arguments": arguments}])
    manager = ChatManager(tmp_path, context_factory=factory(model))
    session = create(manager)
    shown = message(manager, session)
    unseen = manager.turn(session, {"allow_model_data": True, "message": "新的问题，响应在网络丢失"})
    assert shown["pending_id"] != unseen["pending_id"]
    before = len(model.requests)
    turns = manager.sessions[session].turns
    for pending_id in (None, shown["pending_id"]):
        with pytest.raises(ChatError) as error:
            manager.turn(session, {"allow_model_data": True, "action": action,
                                  "pending_id": pending_id, "answers": {"height_cm": 175, "weight_kg": 70} if action == "resume" else {}})
        assert error.value.status == 409
    assert len(model.requests) == before
    assert manager.sessions[session].turns == turns
    assert manager.sessions[session].context.profile()[0] == {}
    assert manager.sessions[session].result is not None
    if action == "confirm":
        done = manager.turn(session, {"allow_model_data": True, "action": action,
                                      "pending_id": unseen["pending_id"]})
        assert done["result"]["data"]["saved"]
    manager.close()


def test_pending_id_not_sent_to_model_and_bound_to_session(tmp_path):
    model = FakeModel([{"tool": "health.manage_profile", "arguments": {
        "operation": "preview", "patch": {"weight_kg": 70}}}] * 2)
    manager = ChatManager(tmp_path, context_factory=factory(model))
    a, b = create(manager), create(manager)
    shown_a, shown_b = message(manager, a), message(manager, b)
    assert shown_a["pending_id"] not in json.dumps([r.model_dump(mode="json") for r in model.requests])
    assert "confirmation_id" not in json.dumps(shown_a["result"])
    with pytest.raises(ChatError):
        message(manager, b, action="confirm", pending_id=shown_a["pending_id"])
    assert message(manager, b, action="confirm", pending_id=shown_b["pending_id"])["result"]["data"]["saved"]
    manager.close()


async def test_cache_provider_never_calls_phone_sync():
    provider = SimpleNamespace(owner="user", allowed_metrics=frozenset({"steps"}), env={})
    wrapped = CacheOnlyPhone(provider)
    assert provider.env["HEALTHSYNC_ALLOW_PHONE_SYNC"] == "no"
    with pytest.raises(HealthError):
        await wrapped.call("sync_from_iphone", {"types": ["steps"]})


def test_phone_samples_not_in_model_browser_or_history(tmp_path):
    class Phone:
        owner = "synthetic-user"
        cache_only = True
        delivery_mode = "pull"

        async def call(self, name, args):
            assert name == "get_health_data"
            return {"samples": [{"type": "steps", "value": 1234567, "sourceName": "PRIVATE-SOURCE"}],
                    "count": 1, "returned": 1, "rangeComplete": True,
                    "coverage": {}, "lastSuccessfulSync": "2026-11-24T00:00:00+00:00"}

    model = FakeModel([{"tool": "health.query_phone_data", "arguments": {
        "metrics": ["steps"], "sync_mode": "sync_now"}}])
    manager = ChatManager(tmp_path, context_factory=factory(model, Phone()))
    token = create(manager, read_phone_cache=True)
    response = message(manager, token, message="查询最新步数")
    sent = json.dumps([r.model_dump(mode="json") for r in model.requests])
    assert "1234567" not in sent
    assert "PRIVATE-SOURCE" not in sent
    assert "1234567" not in json.dumps(response)
    assert "1234567" not in manager._history(manager.sessions[token])
    assert "phone_samples_withheld" in json.dumps(response)


def test_health_value_consent_not_inferred_from_model_or_cache(tmp_path):
    manager = ChatManager(tmp_path, context_factory=factory())
    for options in [
        {"allow_health_values_to_model": True, "health_value_metrics": ["steps"]},
        {"read_phone_cache": True, "allow_health_values_to_model": True},
        {"read_phone_cache": True, "health_value_metrics": ["steps"]},
        {"read_phone_cache": True, "allow_health_values_to_model": True, "health_value_metrics": ["private"]},
    ]:
        with pytest.raises(ChatError):
            create(manager, **options)
    assert manager.sessions == {}


def test_all_supported_metrics_can_be_authorized(tmp_path):
    def all_metrics(phone_access):
        ctx = factory()(phone_access)
        ctx.phone_metrics = PHONE_METRICS
        return ctx

    manager = ChatManager(tmp_path, context_factory=all_metrics)
    token = create(manager, read_phone_cache=True, allow_health_values_to_model=True,
                   health_value_metrics=sorted(PHONE_METRICS))
    assert manager.sessions[token].context.model_phone_metrics == PHONE_METRICS
    assert len(manager.sessions[token].context.phone_metrics) == 10
    with pytest.raises(ChatError):
        create(manager, read_phone_cache=True, allow_health_values_to_model=True,
               health_value_metrics=["unsupported_health_type"])


def test_health_values_sent_only_when_explicitly_selected_and_renewed(tmp_path):
    class Phone:
        cache_only = True
        delivery_mode = "pull"
        owner = "synthetic-user"

        async def call(self, name, args):
            assert name == "get_health_data"
            return {"samples": [{"type": "steps", "value": 24680, "unit": "count",
                                "startDate": "2026-11-24T01:00:00Z", "endDate": "2026-11-24T01:01:00Z",
                                "sourceName": "PRIVATE-SOURCE"}],
                    "count": 1, "returned": 1, "rangeComplete": True,
                    "coverage": {}, "lastSuccessfulSync": "2026-11-24T00:00:00+00:00"}

    model = FakeModel([{"tool": "health.query_phone_data", "arguments": {"metrics": ["steps"]}}])
    manager = ChatManager(tmp_path, context_factory=factory(model, Phone()))
    token = create(manager, read_phone_cache=True, allow_health_values_to_model=True,
                   health_value_metrics=["steps"])
    with pytest.raises(ChatError):
        message(manager, token)
    assert model.requests == []
    response = message(manager, token, allow_health_values_to_model=True, message="查看步数")
    assert "24680" in model.requests[-1].messages[-1].content
    assert "PRIVATE-SOURCE" not in model.requests[-1].messages[-1].content
    assert response["result"]["data"]["external_model_sent"] is True
    assert response["result"]["data"]["phone_values_reply_completed"] is True
    assert "24680" in json.dumps(response)
    count = len(model.requests)
    with pytest.raises(ChatError):
        message(manager, token, allow_health_values_to_model=False)
    assert len(model.requests) == count
    ctx = manager.sessions[token].context
    manager.clear(token)
    assert ctx.conversation_history == "" and not ctx.allow_phone_values_to_model
    assert ctx.model_phone_metrics == frozenset()


def test_errors_do_not_leak_private_values(tmp_path, monkeypatch):
    async def fail(*args):
        raise HealthError("PRIVATE-ERROR-DETAIL")
    monkeypatch.setattr(HealthService, "run_goal", fail)
    manager = ChatManager(tmp_path, context_factory=factory())
    token = create(manager)
    with pytest.raises(ChatError) as error:
        message(manager, token)
    assert "PRIVATE-ERROR-DETAIL" not in error.value.message
    assert manager.sessions[token].result is None


def test_http_origin_token_and_chat_routes(tmp_path):
    chat = ChatManager(tmp_path, context_factory=factory())
    manager = SimpleNamespace(repo=tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(manager, port, chat)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, body, extra=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Content-Type": "application/json", "X-Testbench": "1",
                   "Origin": f"http://127.0.0.1:{port}"} | (extra or {})
        connection.request("POST", path, body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    try:
        for route, body in [("/api/chat/identities", {}),
                            ("/api/chat/demo-data", {"identity_id": "demo-active", "demo_mode": True})]:
            status, _ = post(route, body, {"Origin": "https://evil.example"})
            assert status == 403
        status, data = post("/api/chat/identities", {})
        assert status == 200 and data["identities"][0]["id"] == "self"
        status, _ = post("/api/chat/identities", {"owner": "other"})
        assert status == 400
        status, _ = post("/api/chat/demo-data", {"identity_id": "self", "demo_mode": False})
        assert status == 403
        status, _ = post("/api/chat/demo-data", {"identity_id": "demo-active", "demo_mode": True, "owner": "other"})
        assert status == 400
        status, _ = post("/api/chat/create", {"allow_model_data": True}, {"Origin": "https://evil.example"})
        assert status == 403
        status, data = post("/api/chat/create", {"allow_model_data": True})
        assert status == 201
        token = data["session_id"]
        status, _ = post("/api/chat/message", {"allow_model_data": True, "message": "BMI"})
        assert status == 403
        status, data = post("/api/chat/message", {"allow_model_data": True, "message": "BMI"},
                            {"X-Chat-Session": token})
        assert status == 200
        assert data["reply"]
        status, _ = post("/api/chat/clear", {}, {"X-Chat-Session": token})
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        chat.close()
