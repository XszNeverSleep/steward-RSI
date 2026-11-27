import json
import threading
from http.client import HTTPConnection
from pathlib import Path

from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.agents.steward.memory import JsonMemoryStore
from personal_agent.cli.console.server import make_server
from personal_agent.cli.console.session import ConsoleRuntime
from personal_agent.contracts.agent import AgentResult, AgentStatus, Usage
from personal_agent.contracts.capability import CapabilitySpec
from personal_agent.runtime.models.client import ModelResponse


class RouteModel:
    def __init__(self, routes: list[dict]) -> None:
        self.routes = list(routes)

    async def complete(self, request):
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


def _serve(tmp_path: Path, *, record_models: bool = True, store=None):
    model = RouteModel([
        {"intent": "task", "steps": [{"id": "s1", "domain": "financial", "goal": "算预算"}]},
        {"intent": "memory", "memory_op": "view"},
    ])
    registry = AgentRegistry()
    registry.register(FakeAgent())
    steward = StewardAgent(registry, memory=JsonMemoryStore(tmp_path, owner="local"))
    registry.register(steward)
    server = make_server(
        "127.0.0.1", 0,
        ConsoleRuntime(models=model, registry=registry, store=store, record_models=record_models),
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
