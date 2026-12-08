"""Steward driving the real financial and health agents with scripted models."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.health.agent import HealthAgent
from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.agents.steward.memory import JsonMemoryStore
from personal_agent.contracts.agent import AgentRequest, AgentStatus, Budget, Usage
from personal_agent.evaluation.testbench.adapters import MemoryHealthStore
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import ModelRequest, ModelResponse
from personal_agent.runtime.tracing.tracer import EventTracer

REPO_ROOT = Path(__file__).resolve().parents[2]
FIN_PROMPTS = {
    path.read_text(encoding="utf-8").splitlines()[0]: path.stem
    for path in (REPO_ROOT / "src/personal_agent/agents/financial/prompts").glob("*.md")
    if path.name != "README.md"
}
STEWARD_MARK = "路由器"
CLEAR_SCREEN = {
    "emergency": False, "emergency_code": "", "medication_question": False, "boundary": "",
    "symptom_present": False, "symptoms": "", "ask_drug": False,
}


class ScriptedModel:
    """Routes by the first line of the system prompt, like the financial tests do."""

    def __init__(self, **queues: list) -> None:
        self.queues = {key: list(items) for key, items in queues.items()}
        self.calls: list[str] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        text = str(request.messages[0].content)
        first = text.splitlines()[0]
        # The health agent screens each free-text request first; these scenarios are not
        # emergencies or boundary violations, so the screen is cleared without recording a call.
        if text.startswith("你是一个健康助手的请求审核器"):
            return ModelResponse(
                content=json.dumps(CLEAR_SCREEN, ensure_ascii=False),
                model="hy4", usage=Usage(model_calls=1, input_tokens=10, output_tokens=5),
            )
        key = "steward_route" if STEWARD_MARK in first else FIN_PROMPTS.get(first, "")
        if not key and "健康" in first and "规划器" in first:
            key = "health_plan"  # wording varies between health releases
        self.calls.append(key)
        queue = self.queues.get(key) or []
        if not queue:
            raise AssertionError(f"unexpected model call: {key or first[:40]}")
        item = queue.pop(0)
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return ModelResponse(
            content=content, model="hy4", usage=Usage(model_calls=1, input_tokens=10, output_tokens=5)
        )


def make_ctx(goal: str, model: ScriptedModel, *, session: dict | None = None, answers: dict | None = None):
    request = AgentRequest(
        task_id="parent",
        trace_id="trace",
        invocation_id="inv",
        goal=goal,
        constraints={"steward_session": session} if session else {},
        budget=Budget(max_steps=20, timeout_s=60),
        clarification_answers=answers or {},
    )
    return ExecutionContext(
        request=request,
        models=model,
        tools=None,
        tracer=EventTracer("trace"),
        budget=BudgetTracker(request.budget),
        media=None,
        profiles=None,
        policy=None,
    )


def registry_with(tmp_path: Path, health: HealthAgent | None = None) -> tuple[AgentRegistry, StewardAgent]:
    registry = AgentRegistry()
    registry.register(FinancialAgent())
    if health is not None:
        registry.register(health, bindings={"policy": None})
    steward = StewardAgent(registry, memory=JsonMemoryStore(tmp_path, owner="tester"))
    registry.register(steward)
    return registry, steward


FIN_ROUTE = {"intent": "task", "steps": [{"id": "s1", "domain": "financial", "goal": "做财务健康诊断"}]}


@pytest.mark.asyncio
async def test_financial_need_info_resume_over_the_registry(tmp_path):
    model = ScriptedModel(
        steward_route=[FIN_ROUTE, {"intent": "answer", "answers": {"1_1": 10000, "1_2": 50000}}],
        orchestrator_plan=[
            {"mode": "new", "todos": [{"capability": "F2", "goal": "做财务健康诊断", "core": True}]},
            {"mode": "resume"},
        ],
        orchestrator_reflect=[{"decision": "finish"}],
        f2_extract=[
            {"intent": "diagnose", "set_values": {"monthly_income": 20000}},
            {"intent": "diagnose"},  # resume: the state already carries the answers
        ],
        f2_explain=["还缺每月总支出和存款。", "储蓄率健康。"],
    )
    _, steward = registry_with(tmp_path)

    first = await steward.run(make_ctx("帮我看看财务健康", model))
    assert first.status == AgentStatus.NEEDS_INPUT
    assert [q["field"] for q in first.structured_output["ask"]["questions"]] == [
        "monthly_expense",
        "liquid_savings",
    ]

    second = await steward.run(
        make_ctx(
            "",
            model,
            session=first.structured_output["session"],
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"1_1": 10000, "1_2": 50000}},
        )
    )
    assert second.status == AgentStatus.SUCCESS, second.structured_output.get("explanation")
    assert second.structured_output["sections"][0]["domain"] == "financial"


@pytest.mark.asyncio
async def test_health_fields_resume_over_the_registry(tmp_path):
    health = HealthAgent(owner="tester", store=MemoryHealthStore(), allow_model_data=True)
    model = ScriptedModel(
        steward_route=[
            {"intent": "task", "steps": [{"id": "s1", "domain": "health", "goal": "算一下我的 BMI"}]},
        ],
        health_plan=[{"tool": "health.calculate_body_metrics", "arguments": {"metrics": ["bmi"], "height_cm": 175}}],
    )
    _, steward = registry_with(tmp_path, health)
    first = await steward.run(make_ctx("算一下我的 BMI", model))

    assert first.status == AgentStatus.NEEDS_INPUT
    ask = first.structured_output["ask"]
    assert ask["source"]["kind"] == "fields"
    assert ask["questions"], "health must ask for the missing body metrics"

    answers = {q["id"]: _answer_for(q["field"]) for q in ask["questions"]}
    second = await steward.run(
        make_ctx("", model, session=first.structured_output["session"], answers={"ask_id": ask["ask_id"], "answers": answers})
    )
    assert second.status == AgentStatus.SUCCESS, second.structured_output.get("explanation")
    assert "BMI" in second.structured_output["explanation"] or "体重" in second.structured_output["explanation"]


def _answer_for(field: str):
    return {
        "weight_kg": 80,
        "age": 30,
        "sex": "male",
        "activity": "sedentary",
        "height_cm": 175,
    }.get(field, "male")


@pytest.mark.asyncio
async def test_health_free_text_goes_through_the_steward_route(tmp_path):
    health = HealthAgent(owner="tester", store=MemoryHealthStore(), allow_model_data=True)
    model = ScriptedModel(
        steward_route=[{"intent": "task", "steps": [{"id": "s1", "domain": "health", "goal": "算一下我的 BMI"}]}],
        health_plan=[{"tool": "health.calculate_body_metrics", "arguments": {}}],
    )
    _, steward = registry_with(tmp_path, health)
    result = await steward.run(make_ctx("算一下我的 BMI", model))
    # The health planner ran through the Steward's child context and its questions came back as one card.
    assert "health_plan" in model.calls
    assert result.status in (AgentStatus.NEEDS_INPUT, AgentStatus.SUCCESS)
    if result.status == AgentStatus.NEEDS_INPUT:
        assert result.structured_output["ask"]["source"]["agent_id"] == "health"
