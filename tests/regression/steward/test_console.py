import asyncio
import base64
import json
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.agents.steward.memory import JsonMemoryStore
from personal_agent.cli.console.server import STATIC_DIR, make_server
from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.conversation_log import ConversationLog
from personal_agent.contracts.agent import AgentResult, AgentStatus, Usage
from personal_agent.contracts.capability import CapabilitySpec
from personal_agent.runtime.models.client import ModelResponse


class RouteModel:
    def __init__(self, routes: list[dict]) -> None:
        self.routes = list(routes)

    async def complete(self, request):
        system = request.messages[0].content
        if "长期记忆用简体中文总结" in system:
            return ModelResponse(
                content="你记住的内容如下。更多历史可在记忆面板查看。",
                model="fake",
                usage=Usage(model_calls=1),
            )
        return ModelResponse(
            content=json.dumps(self.routes.pop(0), ensure_ascii=False),
            model="fake",
            usage=Usage(model_calls=1),
        )


class FakeAgent:
    agent_id = "financial"
    package_dir = Path(".")

    def __init__(self) -> None:
        self.requests = []

    def capabilities(self) -> list[CapabilitySpec]:
        return [CapabilitySpec(capability_id="financial.x", owner_agent=self.agent_id, owner="t", description="d")]

    def stages(self) -> list:
        return []

    async def run(self, ctx):
        self.requests.append(ctx.request)
        return AgentResult(
            status=AgentStatus.SUCCESS,
            structured_output={"status": "success", "safety_level": "L0", "explanation": "预算 900 元。"},
            summary="预算 900 元。",
            trace_id=ctx.request.trace_id,
        )


def _components(tmp_path: Path):
    model = RouteModel([
        {"intent": "task", "steps": [{"id": "s1", "domain": "financial", "goal": "算预算"}]},
        {"intent": "memory", "memory_op": "view"},
    ])
    registry = AgentRegistry()
    registry.register(FakeAgent())
    steward = StewardAgent(registry, memory=JsonMemoryStore(tmp_path, owner="local"))
    registry.register(steward)
    return model, registry


def _serve(tmp_path: Path, *, record_models: bool = True, store=None, transcript=None):
    model, registry = _components(tmp_path)
    server = make_server(
        "127.0.0.1", 0,
        ConsoleRuntime(models=model, registry=registry, store=store, record_models=record_models,
                       transcript=transcript),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _post(port: int, path: str, payload: dict) -> dict:
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", path, body=json.dumps(payload), headers={"Content-Type": "application/json"})
    return json.loads(conn.getresponse().read())


def _stream(port: int, request_id: str) -> list[dict]:
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", f"/api/events/{request_id}")
    response = conn.getresponse()
    items = []
    for raw in response:
        line = raw.decode("utf-8").strip()
        if line.startswith("data: "):
            item = json.loads(line[6:])
            if item.get("type") == "done":
                break
            items.append(item)
    return items


def test_console_runs_a_turn_and_streams_the_trace(tmp_path):
    server = _serve(tmp_path)
    port = server.server_address[1]
    try:
        accepted = _post(port, "/api/chat", {"session_id": "s1", "text": "帮我算预算"})
        assert "request_id" in accepted
        items = _stream(port, accepted["request_id"])

        assert any(item["type"] == "span" for item in items)
        result = next(item for item in items if item["type"] == "result")["payload"]
        assert result["status"] == "success"
        assert result["text"] == "预算 900 元。"
        assert "session" in result or result.get("sections") is not None

        # prompts and raw model output are written next to the event trace
        calls_file = result.get("calls_file")
        assert calls_file and Path(calls_file).exists()
        entries = [json.loads(line) for line in Path(calls_file).read_text().splitlines()]
        assert any(entry["type"] == "model_call" for entry in entries)
        assert entries[0]["request"]["messages"][0]["content"]

        memory = _post(port, "/api/memory", {"session_id": "s1", "action": "view"})
        assert memory["view"]["owner"] == "local"
        assert "facts" in memory["view"]
    finally:
        server.shutdown()
        server.server_close()


def test_console_rejects_a_second_turn_while_busy(tmp_path):
    server = _serve(tmp_path)
    port = server.server_address[1]
    try:
        runtime = server.RequestHandlerClass.app.runtime
        runtime.session("s2").busy = True
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/api/chat", body=json.dumps({"session_id": "s2", "text": "hi"}), headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 409
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("record_models", [True, False])
def test_console_thinking_applies_to_steward_and_child_and_answer(tmp_path, monkeypatch, enabled, record_models):
    import personal_agent.cli.console.session as session_module
    from personal_agent.agents.financial.models_policy import without_reasoning
    from personal_agent.runtime.models.client import Message, ModelRequest

    monkeypatch.setattr(session_module, "TRACE_DIR", tmp_path / "traces")
    server = _serve(tmp_path, record_models=record_models)
    runtime = server.RequestHandlerClass.app.runtime
    model = runtime.models
    captured = []
    original = model.complete

    async def record(request):
        captured.append(request)
        if request.role == "sub_agent":
            return ModelResponse(content="合成子模型回复", model="fake")
        return await original(request)

    async def child(ctx):
        from personal_agent.contracts.agent import ClarificationRequest

        await without_reasoning(ctx.models).complete(ModelRequest(
            role="sub_agent", messages=[Message(role="user", content="合成预算说明")], params={"reasoning_effort": "none"}
        ))
        if not ctx.request.clarification_answers:
            clarification = {"question": "需要月收入", "missing_fields": ["monthly_income"], "resume_token": "synthetic-resume",
                             "questions": [{"id": "f1", "field": "monthly_income", "label": "月收入", "kind": "number"}]}
            return AgentResult(status=AgentStatus.NEEDS_INPUT, summary="请补充收入", trace_id=ctx.request.trace_id,
                               structured_output={"status": "need_info", "safety_level": "L1", "clarification": clarification},
                               clarification=ClarificationRequest.model_validate(clarification))
        return AgentResult(status=AgentStatus.SUCCESS, summary="合成子任务", trace_id=ctx.request.trace_id)

    monkeypatch.setattr(model, "complete", record)
    monkeypatch.setattr(runtime.registry.get("financial"), "run", child)
    port = server.server_address[1]
    try:
        accepted = _post(port, "/api/chat", {"session_id": "thinking", "text": "帮我算预算", "thinking_enabled": enabled})
        result = next(item["payload"] for item in _stream(port, accepted["request_id"]) if item["type"] == "result")
        assert result["thinking_enabled"] is enabled
        assert {r.role for r in captured} == {"steward", "sub_agent"}
        effort = "high" if enabled else "no_think"
        assert all(r.params["reasoning_effort"] == effort for r in captured)
        if record_models:
            entries = [json.loads(line) for line in Path(result["calls_file"]).read_text().splitlines()]
            calls = [e for e in entries if e["type"] == "model_call"]
            assert {e["role"] for e in calls} == {"steward", "sub_agent"}
            assert all(e["request"]["params"]["reasoning_effort"] == effort for e in calls)
        else:
            assert result["calls_file"] is None
        captured.clear()
        accepted = _post(port, "/api/answer", {"session_id": "thinking", "ask_id": result["ask"]["ask_id"],
                          "answers": {"f1": 20000}, "thinking_enabled": not enabled})
        answered = next(item["payload"] for item in _stream(port, accepted["request_id"]) if item["type"] == "result")
        assert answered["thinking_enabled"] is not enabled and answered["status"] == "success"
        assert captured and all(r.params["reasoning_effort"] == ("no_think" if enabled else "high") for r in captured)
        captured.clear()
        _post(port, "/api/memory", {"session_id": "thinking", "action": "view", "thinking_enabled": not enabled})
        accepted = _post(port, "/api/chat", {"session_id": "thinking", "text": "查看记忆", "thinking_enabled": not enabled})
        following = next(item["payload"] for item in _stream(port, accepted["request_id"]) if item["type"] == "result")
        assert following["thinking_enabled"] is not enabled
        assert all(r.params["reasoning_effort"] == ("no_think" if enabled else "high") for r in captured)
        assert len(runtime.session("thinking").messages) == 6
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("path", ["/api/chat", "/api/answer", "/api/memory"])
@pytest.mark.parametrize("invalid", ["false", 0, 1, None])
def test_console_rejects_invalid_thinking_before_start(tmp_path, path, invalid):
    server = _serve(tmp_path)
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request("POST", path, body=json.dumps({"session_id": "bad", "text": "test", "thinking_enabled": invalid}),
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 400
        response.read()
        assert server.RequestHandlerClass.app.runtime.sessions == {}
    finally:
        server.shutdown()
        server.server_close()


async def test_console_parallel_turns_have_independent_fixed_thinking(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import FrozenInstanceError

    import personal_agent.cli.console.session as session_module
    from personal_agent.cli.console.session import Turn
    from personal_agent.runtime.models.client import Message, ModelRequest

    monkeypatch.setattr(session_module, "TRACE_DIR", tmp_path / "traces")
    barrier = asyncio.Event()
    arrived = 0
    captured = []

    class Model:
        async def complete(self, request):
            nonlocal arrived
            captured.append((request.messages[0].content, request.params["reasoning_effort"]))
            arrived += 1
            if arrived == 2:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), 2)
            return ModelResponse(content="合成回复", model="fake")

    class Steward:
        agent_id = "steward"

        def capabilities(self):
            return []

        async def run(self, ctx):
            for role in ["steward", "sub_agent"]:
                await ctx.models.complete(ModelRequest(role=role, messages=[Message(role="user", content=ctx.request.goal)]))
            return AgentResult(status=AgentStatus.SUCCESS, summary="合成结果", trace_id=ctx.request.trace_id)

    registry = AgentRegistry()
    registry.register(Steward())
    runtime = ConsoleRuntime(models=Model(), registry=registry, record_models=False)
    a, b = Turn("a", text="a", thinking_enabled=True), Turn("b", text="b", thinking_enabled=False)
    with pytest.raises(FrozenInstanceError):
        a.thinking_enabled = False
    results = await asyncio.gather(runtime.run_turn(a, lambda _: None), runtime.run_turn(b, lambda _: None))
    assert results[0]["thinking_enabled"] is True and results[1]["thinking_enabled"] is False
    assert [effort for identity, effort in captured if identity == "a"] == ["high", "high"]
    assert [effort for identity, effort in captured if identity == "b"] == ["no_think", "no_think"]


def test_console_can_turn_off_model_logging(tmp_path):
    server = _serve(tmp_path, record_models=False)
    port = server.server_address[1]
    try:
        accepted = _post(port, "/api/chat", {"session_id": "off", "text": "帮我算预算"})
        items = _stream(port, accepted["request_id"])
        result = next(item for item in items if item["type"] == "result")["payload"]
        assert result["calls_file"] is None and result["model_calls"] >= 0
    finally:
        server.shutdown()
        server.server_close()


def test_console_memory_drawer_includes_diagnosis_and_health(tmp_path):
    from personal_agent.evaluation.testbench.adapters import MemoryHealthStore

    JsonMemoryStore(tmp_path, owner="local").set_domain_state(
        "financial",
        {
            "last_diagnosis": {
                "at": "2026-11-25",
                "short_board": ["负债收入比"],
                "metrics": [
                    {"key": "savings_rate", "label": "储蓄率", "value": 35.0, "unit": "percent", "rating": "healthy"}
                ],
            }
        },
    )
    store = MemoryHealthStore()
    store.save_profile(
        "local",
        {"height_cm": 175, "weight_kg": 80, "goal": "fat_loss", "allergies": ["海鲜"]},
        0,
        store.generation("local"),
    )
    server = _serve(tmp_path, store=store)
    port = server.server_address[1]
    try:
        memory = _post(port, "/api/memory", {"session_id": "s1", "action": "view"})
        assert memory["view"]["domain_state"]["financial"]["last_diagnosis"]["short_board"] == ["负债收入比"]
        health = memory["health"]
        assert health["storage"] == "ephemeral" and health["has_profile"]
        fields = {item["label"]: item.get("value") for item in health["fields"]}
        assert fields["身高"] == "175 cm"
        assert fields["体重"] == "80 kg"
        assert fields["目标"] == "减脂"
        assert fields["过敏"] == "海鲜"
    finally:
        server.shutdown()
        server.server_close()


def test_console_can_clear_health_memory(tmp_path):
    JsonMemoryStore(tmp_path, owner="local").set_domain_state(
        "health", {"fields": {"height_cm": 175.0, "weight_kg": 67.0}}
    )
    server = _serve(tmp_path)
    port = server.server_address[1]
    try:
        before = _post(port, "/api/memory", {"session_id": "s1", "action": "view"})
        assert before["view"]["domain_state"]["health"]["fields"]["height_cm"] == 175.0
        _post(port, "/api/memory", {"session_id": "s1", "action": "forget_health"})
        after = _post(port, "/api/memory", {"session_id": "s1", "action": "view"})
        assert after["view"]["domain_state"]["health"]["fields"] == {}
    finally:
        server.shutdown()
        server.server_close()


def test_console_memory_view_is_allowed_while_a_turn_is_busy(tmp_path):
    server = _serve(tmp_path)
    port = server.server_address[1]
    runtime = server.RequestHandlerClass.app.runtime
    session = runtime.session("s-busy")
    session.busy = True
    before = len(session.messages)
    try:
        viewed = _post(port, "/api/memory", {"session_id": "s-busy", "action": "view"})
        assert "view" in viewed
        assert len(session.messages) == before  # drawer requests stay out of chat history

        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST", "/api/memory",
            body=json.dumps({"session_id": "s-busy", "action": "forget", "key": "monthly_income"}),
            headers={"Content-Type": "application/json"},
        )
        assert conn.getresponse().status == 409
    finally:
        server.shutdown()
        server.server_close()


async def test_isolated_console_injects_market_tools(tmp_path, monkeypatch):
    import personal_agent.cli.console.session as session_module
    from personal_agent.agents.financial.tools.market import TOOLS
    from personal_agent.cli.console.session import Turn

    monkeypatch.setattr(session_module, "TRACE_DIR", tmp_path / "traces")
    captured = []
    build = session_module.build_context

    def record(request, **kwargs):
        captured.append(kwargs["tools"])
        return build(request, **kwargs)

    monkeypatch.setattr(session_module, "build_context", record)

    class Steward:
        agent_id = "steward"

        def capabilities(self):
            return []

        async def run(self, ctx):
            return AgentResult(status=AgentStatus.SUCCESS, summary="ok", trace_id=ctx.request.trace_id)

    registry = AgentRegistry()
    registry.register(Steward())
    runtime = ConsoleRuntime(models=object(), registry=registry, persist_traces=False)
    await runtime.run_turn(Turn("account", text="最近半年全球主要指数涨幅排序"), lambda _: None)
    assert len(captured) == 1
    assert set(TOOLS).issubset(captured[0].tools)


def test_save_consent_dialog_is_wired_to_the_answer_endpoint():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="consentDialog"' in html and 'id="consentApprove"' in html
    assert "确认保存到健康档案？" in html
    assert "syncConsentDialog(payload.ask)" in html
    assert 'answers: { confirm: approved ? "确认" : "拒绝" }' in html
    assert 'post("/api/answer", { ask_id: ask.ask_id' in html


def test_sessions_survive_a_console_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", base64.b64encode(b"a" * 32).decode())
    log = ConversationLog.open_default(tmp_path / "log.sqlite3")
    assert log is not None

    model, registry = _components(tmp_path)
    runtime = ConsoleRuntime(models=model, registry=registry, store=None, record_models=False,
                             persist_traces=False, transcript=log)
    asyncio.run(runtime.run_turn(Turn(session_id="s1", text="帮我算预算"), lambda item: None))

    model, registry = _components(tmp_path)
    restarted = ConsoleRuntime(models=model, registry=registry, store=None, record_models=False,
                               persist_traces=False, transcript=log)
    restored = restarted.session("s1")
    assert [m["text"] for m in restored.messages] == ["帮我算预算", "预算 900 元。"]
    items = restarted.list_sessions()
    assert items[0]["session_id"] == "s1"
    assert items[0]["last_user"] == "帮我算预算"
    assert items[0]["messages"] == 2


def test_charts_and_tables_survive_a_console_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", base64.b64encode(b"a" * 32).decode())
    log = ConversationLog.open_default(tmp_path / "log.sqlite3")
    assert log is not None
    charts = [{"type": "bar", "title": "区间涨跌幅", "unit": "%", "items": [{"label": "沪深300", "value": 3.2}]}]
    tables = [{"title": "明细", "columns": [{"key": "name", "label": "指数"}], "rows": [{"name": "沪深300"}]}]

    class StewardWithVisuals:
        agent_id = "steward"

        def capabilities(self):
            return []

        async def run(self, ctx):
            return AgentResult(status=AgentStatus.SUCCESS, summary="行情如下", trace_id=ctx.request.trace_id,
                               structured_output={"explanation": "行情如下", "charts": charts, "tables": tables})

    def runtime():
        registry = AgentRegistry()
        registry.register(StewardWithVisuals())
        return ConsoleRuntime(models=object(), registry=registry, record_models=False,
                              persist_traces=False, transcript=log)

    asyncio.run(runtime().run_turn(Turn(session_id="s-charts", text="看看指数"), lambda _: None))
    restored = runtime().session("s-charts")
    assert "visuals" not in restored.messages[0]
    assert restored.messages[-1]["visuals"] == {"charts": charts, "tables": tables}
    assert "renderVisuals(m.visuals)" in (STATIC_DIR / "index.html").read_text(encoding="utf-8")


def test_testbench_opens_in_a_new_tab():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'window.open("/testbench/", "_blank", "noopener")' in html
    assert 'window.open("/testbench/#review/" + result.id, "_blank", "noopener")' in html
    assert 'location.assign("/testbench' not in html


def test_console_restart_requires_same_origin_and_refuses_a_busy_turn(tmp_path, monkeypatch):
    from personal_agent.cli.console import server as console_server

    server = _serve(tmp_path)
    port = server.server_address[1]
    restarted = threading.Event()
    monkeypatch.setattr(console_server, "RESTART_DELAY_S", 0.01)
    monkeypatch.setattr(console_server, "_reexec_console", restarted.set)

    def restart(headers):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", "/api/restart", body="{}",
                         headers={"Content-Type": "application/json", **headers})
            response = conn.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            conn.close()

    try:
        assert restart({})[0] == 403  # no Origin: a cross-site form cannot restart the console
        runtime = server.RequestHandlerClass.app.runtime
        session = runtime.session("busy-session")
        session.busy = True
        assert restart({"Origin": f"http://127.0.0.1:{port}"})[0] == 409
        session.busy = False
        status, payload = restart({"Origin": f"http://127.0.0.1:{port}"})
        assert status == 200 and payload["restarting"] is True
        assert restarted.wait(1)  # the process re-exec is scheduled, not done inline
    finally:
        server.shutdown()
        server.server_close()


class _DualAgent:
    """Health + finance both answerable, so the Steward has to fuse their reports."""

    package_dir = Path(".")

    def __init__(self, agent_id: str, text: str) -> None:
        self.agent_id = agent_id
        self.text = text

    def capabilities(self) -> list[CapabilitySpec]:
        return [CapabilitySpec(capability_id=f"{self.agent_id}.x", owner_agent=self.agent_id,
                               owner="t", description="d")]

    def stages(self) -> list:
        return []

    async def run(self, ctx):
        return AgentResult(status=AgentStatus.SUCCESS,
                           structured_output={"status": "success", "safety_level": "L0", "explanation": self.text},
                           summary=self.text, trace_id=ctx.request.trace_id)


class _FusingModel:
    """Streams the fused answer the way the real client does: through request.on_delta."""

    ANSWER = "建议先买一个月：BMI 21.3 正常，每月结余 7400 元也在储蓄目标内。先测血压再开课。"

    def __init__(self) -> None:
        self.routes = [{"intent": "task", "steps": [
            {"id": "s1", "domain": "financial", "goal": "算预算"},
            {"id": "s2", "domain": "health", "goal": "给建议"},
        ]}]

    async def complete(self, request):
        system = request.messages[0].content
        if "路由器" in system:
            return ModelResponse(content=json.dumps(self.routes.pop(0), ensure_ascii=False),
                                 model="fake", usage=Usage(model_calls=1))
        if "跨领域的关系" in system:
            return ModelResponse(content=json.dumps({"note": "两边都指向先试一个月。"}, ensure_ascii=False),
                                 model="fake", usage=Usage(model_calls=1))
        assert "像一个了解他情况的助理在说话" in system
        for piece in (self.ANSWER[:6], self.ANSWER[6:]):
            request.on_delta(piece)
        return ModelResponse(content=self.ANSWER, model="fake", usage=Usage(model_calls=1))


def test_console_streams_the_fused_answer_and_keeps_reports_for_the_process_view(tmp_path):
    registry = AgentRegistry()
    registry.register(_DualAgent("financial", "每月结余 7400 元。"))
    registry.register(_DualAgent("health", "BMI 21.3，正常。"))
    registry.register(StewardAgent(registry, memory=JsonMemoryStore(tmp_path, owner="local")))
    server = make_server("127.0.0.1", 0, ConsoleRuntime(models=_FusingModel(), registry=registry,
                                                       record_models=False))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        accepted = _post(port, "/api/chat", {"session_id": "s1", "text": "适不适合先买一个月"})
        items = _stream(port, accepted["request_id"])

        deltas = [i for i in items if i["type"] == "answer_delta"]
        assert len(deltas) >= 2 and deltas[0]["text"][:2] == _FusingModel.ANSWER[:2]
        payload = next(i for i in items if i["type"] == "result")["payload"]
        assert payload["text"] == _FusingModel.ANSWER and payload["answer"] == _FusingModel.ANSWER
        assert [s["domain"] for s in payload["sections"]] == ["financial", "health"]

        # what a reload redraws: the reply plus the folded process, not the two reports as text
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/sessions/s1")
        reply = json.loads(conn.getresponse().read())["messages"][-1]
        assert reply["text"] == _FusingModel.ANSWER
        assert [s["domain"] for s in reply["sections"]] == ["financial", "health"]
    finally:
        server.shutdown()
        server.server_close()
