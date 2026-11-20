"""Deterministic tests for the local dev console (no network calls)."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request

import pytest

from personal_agent.agents.financial.devtools.budget import SimpleBudget
from personal_agent.agents.financial.devtools.runtime import ChatTurn, DevRuntime, build_media_parts
from personal_agent.agents.financial.devtools.server import make_server
from personal_agent.agents.financial.devtools.tools import LocalToolExecutor
from personal_agent.agents.financial.devtools.tracer import StreamingTracer
from personal_agent.contracts.agent import AgentResult, AgentStatus, Budget, Usage
from personal_agent.runtime.media.errors import ModalityUnsupportedError
from personal_agent.runtime.media.store import InMemoryMediaStore

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00"
    b"\x00IEND\xaeB`\x82"
)
PRODUCT = {
    "status": "success",
    "safety_level": "L0",
    "sub_function": "F2",
    "explanation": "储蓄率 33.3%，健康。",
    "data": {"state": {"monthly_income": 15000}, "steps": [], "todos": []},
}


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------


def test_budget_accumulates_and_exhausts():
    budget = SimpleBudget(Budget(max_tokens=100, max_cost_usd=1.0))
    assert not budget.exhausted()
    budget.charge(Usage(input_tokens=60, output_tokens=30))
    assert not budget.exhausted()
    assert budget.remaining().max_tokens == 10
    budget.charge(Usage(input_tokens=10))
    assert budget.exhausted()
    child = budget.carve(Budget(max_tokens=5))
    assert not child.exhausted() and child.remaining().max_tokens == 5


def test_budget_cost_ceiling():
    budget = SimpleBudget(Budget(max_cost_usd=0.5))
    budget.charge(Usage(cost_usd=0.5))
    assert budget.exhausted()
    assert budget.remaining().max_cost_usd == 0


def test_tracer_span_and_event_order():
    items: list[dict] = []
    tracer = StreamingTracer(items.append)

    async def run() -> None:
        async with tracer.span("plan", agent_id="financial", capability_id="financial.orchestrator", stage="financial.plan") as a:
            tracer.emit("plan_created", {"mode": "new"}, stage="financial.plan", status="ok")
            async with tracer.span("execute") as b:
                assert a != b
        assert a == "s1" and b == "s2"

    asyncio.run(run())
    assert [i["type"] for i in items] == ["span", "event", "span", "span", "span"]
    assert [i.get("phase") for i in items if i["type"] == "span"] == ["start", "start", "end", "end"]
    assert items[1]["event_type"] == "plan_created" and items[1]["payload"] == {"mode": "new"}
    assert items[0]["stage"] == "financial.plan"
    assert all("latency_ms" in i for i in items if i["type"] == "span" and i["phase"] == "end")


def test_tracer_is_thread_safe():
    items: list[dict] = []
    tracer = StreamingTracer(items.append)

    def worker() -> None:
        for _ in range(50):
            tracer.emit("ping", {"ok": True})

    async def run() -> None:
        async def spans() -> None:
            async with tracer.span("work"):
                await asyncio.sleep(0)

        await asyncio.gather(*(spans() for _ in range(20)))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    asyncio.run(run())
    for thread in threads:
        thread.join()
    span_ids = [i["span_id"] for i in items if i["type"] == "span" and i["phase"] == "start"]
    assert len(span_ids) == len(set(span_ids)) == 20


async def test_tool_executor_success_and_failures():
    executor = LocalToolExecutor({"demo.ok": lambda x: {"value": x}, "demo.boom": _boom})
    ok = await executor.call("demo.ok", {"x": 3})
    assert ok.ok and ok.output == {"value": 3}
    bad = await executor.call("demo.boom", {})
    assert not bad.ok and bad.issue.code == "tool_execution_failed"
    unknown = await executor.call("demo.missing", {})
    assert not unknown.ok and unknown.issue.code == "tool_not_permitted"
    assert executor.calls == [("demo.ok", {"x": 3}), ("demo.boom", {}), ("demo.missing", {})]


def _boom() -> None:
    raise RuntimeError("boom")


def test_build_media_parts_stores_and_grants():
    store = InMemoryMediaStore()
    parts = build_media_parts([("image/png", PNG_BYTES)], store)
    assert len(parts) == 1 and parts[0].kind == "media"
    assert store.open(parts[0].media.media_id, agent_id="financial") == PNG_BYTES
    with pytest.raises(ModalityUnsupportedError):
        build_media_parts([("application/pdf", b"%PDF")], store)


# ---------------------------------------------------------------------------
# Runtime: streaming and session state (fake agent, no model)
# ---------------------------------------------------------------------------


def noop(item: dict) -> None:
    _ = item


class FakeAgent:
    def __init__(self) -> None:
        self.requests = []

    async def run(self, ctx):
        self.requests.append(ctx.request)
        assert ctx.budget.exhausted() is False
        async with ctx.tracer.span("parse", agent_id="financial", capability_id="financial.orchestrator"):
            pass
        ctx.tracer.emit("plan_created", {"mode": "new", "todos": ["F2"]}, stage="financial.plan")
        ctx.budget.charge(Usage(input_tokens=10, output_tokens=5, model_calls=1))
        ctx.tracer.emit(
            "step_finished",
            {"capability": "F2", "status": "success", "safety_level": "L0", "signals": []},
            stage="financial.execute",
        )
        return AgentResult(
            status=AgentStatus.SUCCESS,
            structured_output=PRODUCT,
            summary=PRODUCT["explanation"],
            usage=Usage(input_tokens=10, output_tokens=5, model_calls=1),
            trace_id=ctx.request.trace_id,
        )


def _runtime() -> tuple[DevRuntime, FakeAgent]:
    agent = FakeAgent()
    return DevRuntime(model=object(), agent=agent), agent


def test_runtime_streams_events_and_keeps_state():
    runtime, agent = _runtime()
    first: list[dict] = []
    final = asyncio.run(runtime.run_turn(ChatTurn("s1", "我财务健康吗"), first.append))

    assert final["type"] == "final" and final["product"] == PRODUCT
    assert [i["type"] for i in first].count("span") == 2
    assert any(i.get("event_type") == "plan_created" for i in first)
    assert final["state_saved"] is True
    assert runtime.sessions["s1"].constraints["orchestrator_state"] == {"monthly_income": 15000}

    asyncio.run(runtime.run_turn(ChatTurn("s1", "那存款呢"), noop))
    assert agent.requests[1].constraints["orchestrator_state"] == {"monthly_income": 15000}
    assert agent.requests[0].capability_id is None


def test_runtime_single_capability_saves_its_state_key():
    runtime, agent = _runtime()
    asyncio.run(runtime.run_turn(ChatTurn("s2", "财务健康", capability_id="financial.health_diagnosis"), noop))
    assert agent.requests[0].capability_id == "financial.health_diagnosis"
    assert runtime.sessions["s2"].constraints["financial_state"] == {"monthly_income": 15000}
    assert runtime.sessions["s2"].messages[1]["status"] == "success"


def test_runtime_passes_today_and_media():
    runtime, _ = _runtime()
    turn = ChatTurn("s3", "看看这张图", images=[("image/png", PNG_BYTES)], today="2026-11-20")
    asyncio.run(runtime.run_turn(turn, noop))
    assert runtime.sessions["s3"].constraints["orchestrator_state"] == {"monthly_income": 15000}
    stored = runtime.sessions["s3"].messages[0]
    assert stored == {"role": "user", "text": "看看这张图", "images": 1}


# ---------------------------------------------------------------------------
# HTTP layer and SSE
# ---------------------------------------------------------------------------


def _post(url: str, payload: dict) -> tuple[int, dict]:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read())


def _read_stream(url: str) -> list[dict]:
    items: list[dict] = []
    with urllib.request.urlopen(url, timeout=10) as response:
        for line in response:
            text = line.decode().strip()
            if not text.startswith("data: "):
                continue
            item = json.loads(text[6:])
            items.append(item)
            if item["type"] in ("done", "error"):
                return items
    return items


def test_http_chat_streams_to_completion():
    runtime, _ = _runtime()
    server = make_server("127.0.0.1", 0, runtime)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/", timeout=5) as response:
            assert b"<title>" in response.read()
        status, body = _post(base + "/api/chat", {"session_id": "http", "text": "我财务健康吗"})
        assert status == 202 and len(body["request_id"]) == 12
        items = _read_stream(base + f"/api/events/{body['request_id']}")
        assert items[-1] == {"type": "done"}
        assert any(i["type"] == "final" for i in items)
        assert any(i["type"] == "step" and i["capability"] == "F2" for i in items)
        assert any(i["type"] == "event" and i.get("event_type") == "plan_created" for i in items)

        with urllib.request.urlopen(base + "/api/sessions/http", timeout=5) as response:
            session = json.loads(response.read())
        assert len(session["messages"]) == 2 and session["has_state"] is True

        _post(base + "/api/reset", {"session_id": "http"})
        with urllib.request.urlopen(base + "/api/sessions/http", timeout=5) as response:
            assert json.loads(response.read())["messages"] == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_rejects_bad_requests():
    runtime, _ = _runtime()
    server = make_server("127.0.0.1", 0, runtime)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with pytest.raises(urllib.error.HTTPError) as missing_session:
            _post(base + "/api/chat", {"text": "hi"})
        assert missing_session.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as empty:
            _post(base + "/api/chat", {"session_id": "x", "text": ""})
        assert empty.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
