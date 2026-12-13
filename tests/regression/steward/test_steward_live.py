import os

import pytest

from personal_agent.cli.wiring import (
    build_agent_registry,
    build_context,
    build_models,
    ensure_api_key,
)
from personal_agent.contracts.agent import AgentRequest, AgentStatus, Budget

pytestmark = pytest.mark.live

REPO_BUDGET = Budget(max_steps=20, timeout_s=300)


LIVE_OWNER = "live-test"


def _request(goal: str) -> AgentRequest:
    return AgentRequest(
        task_id="live",
        trace_id="livetrace",
        invocation_id="inv",
        goal=goal,
        constraints={"owner": LIVE_OWNER},  # keep live runs out of the user's own memory file
        budget=REPO_BUDGET,
    )


def _runtime():
    if not ensure_api_key() and not os.getenv("TOKENLINK_API_KEY"):
        pytest.skip("TOKENLINK_API_KEY is not configured")
    models = build_models()
    return models, build_agent_registry(owner="live", models=models)


async def _turn(goal: str, *, session: dict | None = None, answers: dict | None = None):
    models, registry = _runtime()
    request = _request(goal)
    if session:
        request = request.model_copy(update={"constraints": {**request.constraints, "steward_session": session}})
    if answers:
        request = request.model_copy(update={"clarification_answers": answers})
    ctx = build_context(request, models=models)
    return await registry.get("steward").run(ctx)


async def test_live_steward_routes_finance():
    result = await _turn("我有 20 万闲钱，怎么理财？")
    assert result.status in (AgentStatus.SUCCESS, AgentStatus.NEEDS_INPUT)
    assert "financial" in result.structured_output["sub_function"]
    assert result.structured_output["explanation"].strip()


async def test_live_steward_answers_health_question():
    result = await _turn("算一下我的 BMI，身高 175 体重 80")
    assert result.status in (AgentStatus.SUCCESS, AgentStatus.NEEDS_INPUT)
    assert "health" in result.structured_output["sub_function"] or result.structured_output["ask"] is not None


async def test_live_steward_chitchat():
    result = await _turn("你好，你能做什么？")
    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["explanation"].strip()
    assert result.usage.model_calls >= 2  # route + self-answer


@pytest.mark.parametrize("text, domain", [("最近两天我的步数是", "health"), ("这个月我花了", "financial")])
async def test_live_router_reads_unfinished_questions_about_own_data(text, domain):
    """A colloquial question that trails off is still a request to look at the user's own data."""
    from personal_agent.agents.steward.models import MemoryDoc, SessionState
    from personal_agent.runtime.models.client import Message

    models, registry = _runtime()
    ctx = build_context(_request(text), models=models)
    decision, _ = await registry.get("steward")._route(
        ctx, text, SessionState(), MemoryDoc(), message=Message(role="user", content=text)
    )
    assert decision.intent == "task", decision.understanding
    assert [s.domain for s in decision.steps] == [domain]
