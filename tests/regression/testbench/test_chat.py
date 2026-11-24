import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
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
        if request.response_format:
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
    return manager.turn(session, {"allow_model_data": True, "message": "帮我算BMI", **kwargs})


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
    message(manager, a, message="换成72公斤呢")
    assert "身高175，体重70" in model.requests[2].messages[-1].content
    message(manager, b, message="计算BMI")
    assert "身高175，体重70" not in model.requests[4].messages[-1].content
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
