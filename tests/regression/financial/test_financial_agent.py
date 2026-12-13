"""Financial agent backbone: LangGraph Plan & Execute + ReAct over F1–F7."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.diagnosis.state import QUESTION_BY_FIELD
from personal_agent.agents.financial.ledger.models import ProductStatus
from personal_agent.agents.financial.models_policy import NoReasoningClient
from personal_agent.agents.financial.orchestrator import handoff
from personal_agent.agents.financial.orchestrator.graph import fallback_summary, validate_summary
from personal_agent.agents.financial.orchestrator.models import (
    StepRecord,
    Todo,
    TodoStatus,
    max_safety,
)
from personal_agent.agents.financial.orchestrator.observability import (
    Observer,
    client_from_env,
    langfuse_trace_id,
)
from personal_agent.agents.financial.orchestrator.registry import (
    ATOMIC,
    DEFAULT_RUNNERS,
    render_capabilities,
)
from personal_agent.agents.financial.orchestrator.service import (
    MERGED_HEAD,
    MERGED_TAIL_QUESTIONNAIRE,
    run_orchestrator,
)
from personal_agent.contracts.agent import AgentResult, AgentStatus, Budget, Usage
from personal_agent.contracts.media import MediaPart, MediaRef
from personal_agent.runtime.models.client import ModelRequest, ModelResponse
from personal_agent.runtime.policies.policy import Policy

REPO_ROOT = Path(__file__).resolve().parents[3]
PROMPTS_DIR = REPO_ROOT / "src/personal_agent/agents/financial/prompts"
CAPABILITY_ID = "financial.orchestrator"
TODAY = "2026-11-20"

# First line of every prompt file -> prompt name, so one fake model can serve all LLM calls.
PROMPT_KEYS = {
    path.read_text(encoding="utf-8").splitlines()[0]: path.stem
    for path in PROMPTS_DIR.glob("*.md")
    if path.name != "README.md"
}
SOFT_KEYS = ("_explain", "orchestrator_summary")  # empty queue -> error -> capability fallback


class RoutingModel:
    def __init__(self, **queues: list[Any]) -> None:
        self.queues = {key: list(items) for key, items in queues.items()}
        self.calls: list[str] = []
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        key = PROMPT_KEYS[str(request.messages[0].content).splitlines()[0]]
        self.calls.append(key)
        self.requests.append(request)
        queue = self.queues.get(key) or []
        if not queue:
            if key.endswith(SOFT_KEYS):
                raise RuntimeError(f"no scripted {key}")
            raise AssertionError(f"unexpected {key} call")
        content = queue.pop(0)
        if isinstance(content, Exception):
            raise content
        return ModelResponse(
            content=content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
            usage=Usage(input_tokens=10, output_tokens=5, model_calls=1),
            model="hy4-flash",
            finish_reason="stop",
        )


def plan(*todos: tuple, mode: str = "new", reply_kind: str | None = None) -> dict:
    # (capability, goal) or (capability, goal, core)
    items = [{"capability": t[0], "goal": t[1], **({"core": t[2]} if len(t) > 2 else {})} for t in todos]
    return {"mode": mode, "reply_kind": reply_kind, "todos": items}


def clarify(*questions: str, profile: dict | None = None) -> dict:
    return {"mode": "clarify", "questions": list(questions), "profile": profile or {}, "todos": []}


def reflect(decision: str, *todos: tuple[str, str]) -> dict:
    return {"decision": decision, "todos": [{"capability": c, "goal": g} for c, g in todos]}


PRODUCT_TO_AGENT = {
    "success": AgentStatus.SUCCESS,
    "need_info": AgentStatus.NEEDS_INPUT,
    "safety_confirm": AgentStatus.NEEDS_INPUT,
    "fail": AgentStatus.FAILED,
}


def product(
    sub_function: str,
    explanation: str,
    *,
    status: str = "success",
    safety: str = "L0",
    data: dict | None = None,
    clarification: dict | None = None,
) -> dict:
    return {
        "status": status,
        "safety_level": safety,
        "sub_function": sub_function,
        "explanation": explanation,
        "data": data or {},
        "clarification": clarification,
    }


class FakeRunner:
    def __init__(self, *outputs: dict | AgentResult | Exception) -> None:
        self.outputs = list(outputs)
        self.requests: list[Any] = []

    async def __call__(self, ctx) -> AgentResult:
        self.requests.append(ctx.request)
        item = self.outputs.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, AgentResult):
            return item
        return AgentResult(
            status=PRODUCT_TO_AGENT[item["status"]],
            structured_output=item,
            summary=item["explanation"],
            evidence_refs=[f"{ctx.request.task_id}-span"],
            usage=Usage(model_calls=2),
            trace_id=ctx.request.trace_id,
        )


class FakeObservation:
    def __init__(self, log: list, name: str, **fields: Any) -> None:
        self.log = log
        log.append(("start", name, fields))

    def start_observation(self, *, name: str, **fields: Any) -> FakeObservation:
        return FakeObservation(self.log, name, **fields)

    def update(self, **fields: Any) -> None:
        self.log.append(("update", None, fields))

    def end(self) -> None:
        self.log.append(("end", None, {}))


class FakeLangfuse:
    def __init__(self, fail: bool = False) -> None:
        self.log: list = []
        self.flushed = 0
        self.fail = fail

    def start_observation(self, *, name: str, **fields: Any) -> FakeObservation:
        if self.fail:
            raise ConnectionError("langfuse down")
        return FakeObservation(self.log, name, **fields)

    def flush(self) -> None:
        self.flushed += 1


def _ctx(ctx_factory, request_factory, goal: str, model: RoutingModel, *, budget=None, inputs=None, **constraints):
    constraints.setdefault("today", TODAY)
    request = request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints, inputs=inputs)
    return ctx_factory(request, model=model, budget=budget)


async def _orchestrate(ctx, runners: dict | None = None, langfuse: Any | None = None) -> AgentResult:
    return await run_orchestrator(ctx, runners={**DEFAULT_RUNNERS, **(runners or {})}, langfuse_client=langfuse)


def _path(result: AgentResult) -> list[str]:
    return [s["capability"] for s in result.structured_output["data"]["steps"]]


def _todo_status(result: AgentResult) -> list[str]:
    return [t["status"] for t in result.structured_output["data"]["todos"]]


F7_TEXT = "近半年 DAX 涨幅 +9.42% 最高。以上仅陈述历史数据，不代表未来走势。"
F5_TEXT = "按平衡型，建议比例：现金 10.0% / 固收 71.3% / 权益 18.7%。投资有风险。"
F2_TEXT = "储蓄率 33.3%，处于健康区间。"


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


async def test_single_step_returns_capability_result(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F7", "统计近半年全球指数涨跌幅排序"))])
    f7 = FakeRunner(product("F7.1", F7_TEXT, data={"returns": [{"id": "dax"}]}))
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "帮我统计近半年全球不同国家指数涨跌幅排序", model), {"F7": f7})

    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert (output["status"], output["safety_level"], output["sub_function"]) == ("success", "L0", "F7.1")
    assert output["explanation"] == F7_TEXT
    assert output["data"]["steps"][0]["data"] == {"returns": [{"id": "dax"}]}
    assert model.calls == ["orchestrator_plan"]  # no summary for a single step
    assert f7.requests[0].capability_id == "financial.market"
    assert f7.requests[0].goal == "统计近半年全球指数涨跌幅排序"


async def test_multi_step_summary_is_validated(ctx_factory, request_factory):
    summary = "你有闲钱可以按平衡型做大类配置：现金 10.0% / 固收 71.3% / 权益 18.7%，先看了财务健康再给比例。投资有风险，以上仅供参考。"
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "帮我看看财务健康"), ("F5", "我有 20 万闲钱，帮我做大类资产配置"))],
        orchestrator_summary=[summary],
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F5": FakeRunner(product("F5.2", F5_TEXT, safety="L2"))}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "我有 20 万闲钱，怎么理财？", model), runners)

    output = result.structured_output
    assert output["sub_function"] == "F2→F5.2"
    assert output["safety_level"] == "L2"
    assert output["explanation"] == f"{summary}\n\n{F2_TEXT}\n\n{F5_TEXT}"
    assert _todo_status(result) == ["done", "done"]
    assert result.usage.model_calls == 2 + 2 + 2  # plan + summary + two fake capabilities


async def test_summary_with_unknown_number_falls_back(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "诊断"), ("F5", "配置"))],
        orchestrator_summary=["预计年化收益 8%，投资有风险。", "预计年化收益 8%，投资有风险。"],
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F5": FakeRunner(product("F5.2", F5_TEXT, safety="L2"))}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "20 万怎么理财", model), runners)

    output = result.structured_output
    # The invented 8% must be dropped; step names/statuses survive in the fallback.
    assert "预计年化收益 8%" not in output["explanation"]
    assert "财务健康诊断" in output["explanation"] and "风险测评与资产配置" in output["explanation"]
    assert "汇总结论使用了确定性模板。" in output["data"]["notes"]
    assert model.calls.count("orchestrator_summary") == 2


async def test_unknown_capability_is_retried(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F9", "炒股")), plan(("F7", "看看行情"))])
    result = await _orchestrate(
        _ctx(ctx_factory, request_factory, "看看行情", model), {"F7": FakeRunner(product("F7.1", F7_TEXT))}
    )
    assert result.status == AgentStatus.SUCCESS
    assert model.calls == ["orchestrator_plan", "orchestrator_plan"]
    assert "unknown capability" in str(model.requests[1].messages[-1].content)


async def test_planning_failure_is_internal_error(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=["不是 JSON", plan()])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "帮我理财", model))
    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == "internal"


@pytest.mark.parametrize(
    ("kind", "status", "agent_status"),
    [("chitchat", "success", AgentStatus.SUCCESS), ("out_of_scope", "fail", AgentStatus.FAILED)],
)
async def test_direct_reply(ctx_factory, request_factory, kind, status, agent_status):
    model = RoutingModel(orchestrator_plan=[plan(mode="direct_reply", reply_kind=kind)])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "你好", model))
    output = result.structured_output
    assert result.status == agent_status
    assert (output["status"], output["sub_function"], output["data"]["reply_kind"]) == (status, "none", kind)
    assert output["explanation"]


async def test_step_limit_stops_plan(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "a"), ("F3", "b"), ("F5", "c"))], orchestrator_summary=["已完成诊断和预算。"]
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F3": FakeRunner(product("F3", "预算已生成。")), "F5": FakeRunner()}
    ctx = _ctx(ctx_factory, request_factory, "帮我全面规划", model)
    ctx.policy = Policy(max_steps=2, max_model_retries=2, max_tool_retries=1, default_timeout_s=120, max_cost_usd_per_task=1.0)
    result = await _orchestrate(ctx, runners)
    assert _path(result) == ["F2", "F3"]
    assert _todo_status(result) == ["done", "done", "skipped"]
    assert "主干提示：step_limit" in result.structured_output["data"]["notes"]


# ---------------------------------------------------------------------------
# Clarify before planning (simulated Steward: ask for everything once)
# ---------------------------------------------------------------------------


QUESTIONS = ("你每月到手收入和每月支出大约各是多少？", "现在有多少存款？", "打算几年内完成、每月能存多少？")


async def test_clarify_asks_everything_before_planning(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[clarify(*QUESTIONS, profile={"monthly_income": 15000})])
    f2 = FakeRunner()
    result = await _orchestrate(
        _ctx(ctx_factory, request_factory, "月入大概 1 万多，想 2 年攒 20 万", model), {"F2": f2}
    )
    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert output["status"] == "need_info" and output["sub_function"] == "none"
    assert all(q in output["explanation"] for q in QUESTIONS)
    assert result.clarification.missing_fields == []  # planner gave no profile keys
    assert f2.requests == []  # nothing runs before the info is complete
    state = output["data"]["state"]
    assert state["pending_request"] == "月入大概 1 万多，想 2 年攒 20 万"
    assert state["clarify_rounds"] == 1
    assert state["context"]["financial_state"] == {"monthly_income": 15000.0}


async def test_clarify_answers_merge_into_next_turn(ctx_factory, request_factory):
    first_model = RoutingModel(orchestrator_plan=[clarify(*QUESTIONS, profile={"monthly_income": 15000})])
    first = await _orchestrate(_ctx(ctx_factory, request_factory, "月入大概 1 万多，想 2 年攒 20 万", first_model))
    state = first.structured_output["data"]["state"]

    model = RoutingModel(
        orchestrator_plan=[
            plan(("F2", "月入 1.5 万、每月花 1 万，看看财务健康", False), ("F4", "2 年攒 20 万，每月要存多少", True))
        ],
        orchestrator_summary=["每月需存 8174.72 元。"],
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F4": FakeRunner(product("F4.1", "每月需存 8174.72 元。"))}
    second = await _orchestrate(
        _ctx(ctx_factory, request_factory, "到手 1.5 万，每月花 1 万，存款 3 万", model, orchestrator_state=state),
        runners,
    )

    output = second.structured_output
    assert second.status == AgentStatus.SUCCESS
    plan_payload = json.loads(model.requests[0].messages[1].content)
    assert plan_payload["pending_request"] == "月入大概 1 万多，想 2 年攒 20 万"
    assert plan_payload["known_financials"] == {"monthly_income": 15000.0}
    assert output["data"]["state"]["pending_request"] is None
    assert output["data"]["state"]["clarify_rounds"] == 0


async def test_clarify_is_capped_after_two_rounds(ctx_factory, request_factory):
    questions = ("还差一个数：你每月能存多少？",)
    model = RoutingModel(
        orchestrator_plan=[clarify(*QUESTIONS), clarify(*QUESTIONS), clarify(*questions), plan(("F2", "诊断"))]
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT))}
    ctx1 = _ctx(ctx_factory, request_factory, "想攒钱", model)
    first = await _orchestrate(ctx1, runners)
    second = await _orchestrate(
        _ctx(ctx_factory, request_factory, "还没想好", model, orchestrator_state=first.structured_output["data"]["state"]),
        runners,
    )
    assert second.structured_output["data"]["state"]["clarify_rounds"] == 2
    third = await _orchestrate(
        _ctx(ctx_factory, request_factory, "真的还没想好", model, orchestrator_state=second.structured_output["data"]["state"]),
        runners,
    )
    assert third.status == AgentStatus.SUCCESS
    assert model.calls.count("orchestrator_plan") == 4  # third turn retried the clarify decision
    assert "already asked twice" in str(model.requests[-1].messages[-1].content)


def test_plan_rejects_questions_outside_clarify():
    from personal_agent.agents.financial.orchestrator.models import PlanDecision

    with pytest.raises(ValueError):
        PlanDecision.model_validate({"mode": "new", "questions": ["几岁？"], "todos": [{"capability": "F2", "goal": "x"}]})
    with pytest.raises(ValueError):
        PlanDecision.model_validate({"mode": "clarify", "questions": []})
    with pytest.raises(ValueError):
        PlanDecision.model_validate({"mode": "clarify", "questions": ["a", "b", "c", "d"]})
    with pytest.raises(ValueError):
        PlanDecision.model_validate({"mode": "clarify", "questions": ["a"], "todos": [{"capability": "F2", "goal": "x"}]})
    ok = PlanDecision.model_validate({"mode": "clarify", "questions": ["收入和支出？"], "profile": {"monthly_income": "15000", "junk": 1}})
    assert ok.profile == {"monthly_income": 15000.0}


def test_merge_profile_keeps_known_numeric_fields():
    context: dict = {"financial_state": {"monthly_income": 1}}
    handoff.merge_profile(context, {"monthly_income": 15000, "monthly_expense": 10000, "bad": 5, "liquid_savings": -1})
    assert context["financial_state"] == {"monthly_income": 15000.0, "monthly_expense": 10000.0}


# ---------------------------------------------------------------------------
# Interruptions: need_info, safety gate, failures, budget
# ---------------------------------------------------------------------------


async def test_need_info_then_resume(ctx_factory, request_factory):
    question = {"question": "请补充存款和月支出。", "missing_fields": ["存款", "月支出"], "options": []}
    f4 = FakeRunner(
        product("F4", "请补充存款和月支出。", status="need_info", clarification=question, data={"state": {"turn": 1}}),
        product("F4", "首付缺口 10 万，约 13 个月凑齐。", data={"state": {"turn": 2}}),
    )
    f2 = FakeRunner(product("F2", "月供占到手收入 21.1%，健康。"))
    model = RoutingModel(
        orchestrator_plan=[
            plan(("F4", "月到手 1.4 万，买 100 万的房子，首付和月供怎么规划"), ("F2", "看看买房后的财务健康")),
            plan(mode="resume"),
        ],
        orchestrator_reflect=[reflect("finish")],
        orchestrator_summary=["首付约 13 个月可以凑齐，月供占到手收入 21.1%。"],
    )
    goal = "每月到手 1.4w，想买 100 平米、1w 每平米的房子，请你帮我规划"
    first = await _orchestrate(_ctx(ctx_factory, request_factory, goal, model), {"F4": f4, "F2": f2})

    assert first.status == AgentStatus.NEEDS_INPUT
    assert first.structured_output["status"] == "need_info"
    assert first.clarification.question == "请补充存款和月支出。"
    assert first.clarification.missing_fields == ["存款", "月支出"]
    assert _todo_status(first) == ["blocked", "pending"]
    assert f2.requests == []

    state = first.structured_output["data"]["state"]
    assert state["context"]["planning_state"] == {"turn": 1}
    second = await _orchestrate(
        _ctx(ctx_factory, request_factory, "存款 20 万，月支出 6000", model, orchestrator_state=state), {"F4": f4, "F2": f2}
    )
    assert second.status == AgentStatus.SUCCESS
    assert f4.requests[1].goal == "月到手 1.4 万，买 100 万的房子，首付和月供怎么规划\n补充信息：存款 20 万，月支出 6000"
    assert f4.requests[1].constraints["planning_state"] == {"turn": 1}
    assert f2.requests[0].goal == "看看买房后的财务健康"
    assert _todo_status(second) == ["done", "done"]
    resume_plan = next(r for r, k in zip(model.requests, model.calls, strict=True) if k == "orchestrator_plan" and r is not model.requests[0])
    assert json.loads(resume_plan.messages[1].content)["unfinished_todos"][0]["status"] == "blocked"


async def test_need_info_with_dependent_steps_asks_user(ctx_factory, request_factory):
    question = {"question": "请告诉我月收入。", "missing_fields": ["月收入"], "options": []}
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "诊断"), ("F4", "测算"))], orchestrator_reflect=[reflect("finish")]
    )
    f4 = FakeRunner()
    partial = {"metrics": {"emergency_months": {"value": 1.0}}}
    runners = {"F2": FakeRunner(product("F2", "请告诉我月收入。", status="need_info", clarification=question, data=partial)), "F4": f4}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "我想攒 20 万", model), runners)
    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.clarification.missing_fields == ["月收入"]
    assert _todo_status(result) == ["blocked", "pending"]
    assert f4.requests == []


async def test_need_info_reflect_failure_asks_user(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F2", "诊断"), ("F4", "测算"))], orchestrator_reflect=["x", "y"])
    partial = {"metrics": {"savings_rate": {"value": 10.0}}}
    runners = {
        "F2": FakeRunner(product("F2", "请补充。", status="need_info", clarification={"question": "?"}, data=partial)),
        "F4": FakeRunner(),
    }
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "我想攒 20 万", model), runners)
    assert result.structured_output["status"] == "need_info"
    assert _todo_status(result) == ["blocked", "pending"]


async def test_unresolved_core_step_returns_need_info(ctx_factory, request_factory):
    # The core step keeps a partial result and later steps continue, but the run still asks.
    question = {"question": "请补充首付比例。", "missing_fields": ["首付比例"], "options": []}
    model = RoutingModel(
        orchestrator_plan=[plan(("F4", "买房规划", True), ("F2", "诊断", False)), plan(mode="resume")],
        orchestrator_reflect=[reflect("continue")],
    )
    partial = {"savings": {"monthly_deposit": 5000.0}}
    f4 = FakeRunner(
        product("F4", "首付储蓄每月 5000 元，房贷还缺首付比例。", status="need_info", clarification=question, data=partial),
        product("F4", "房贷月供 2951.23 元。"),
    )
    f2 = FakeRunner(product("F2", F2_TEXT), product("F2", F2_TEXT))
    first = await _orchestrate(_ctx(ctx_factory, request_factory, "帮我规划买房", model), {"F4": f4, "F2": f2})
    assert first.structured_output["status"] == "need_info"
    assert first.clarification.question == "请补充首付比例。"
    assert _todo_status(first) == ["blocked", "done"]

    state = first.structured_output["data"]["state"]
    second = await _orchestrate(
        _ctx(ctx_factory, request_factory, "首付三成", model, orchestrator_state=state), {"F4": f4, "F2": f2}
    )
    assert _path(second) == ["F4"]
    assert second.structured_output["status"] == "success"


async def test_auxiliary_partial_step_does_not_block(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "诊断", False), ("F5", "20 万配置", True))],
        orchestrator_reflect=[reflect("continue")],
        orchestrator_summary=["按平衡型给出了配置比例，健康诊断还缺收入。投资有风险。"],
    )
    runners = {
        "F2": FakeRunner(product("F2", "请告诉我月收入。", status="need_info", clarification={"question": "月收入？"})),
        "F5": FakeRunner(product("F5.2", F5_TEXT, safety="L2")),
    }
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "我有 20 万闲钱，怎么理财？", model), runners)
    assert result.structured_output["status"] == "success"
    assert _todo_status(result) == ["partial", "done"]


def test_plan_marks_last_step_core_by_default():
    from personal_agent.agents.financial.orchestrator.models import PlanDecision

    decision = PlanDecision.model_validate(plan(("F2", "a"), ("F3", "b")))
    assert [t.core for t in decision.todos] == [False, True]


async def test_safety_confirm_stops_immediately(ctx_factory, request_factory):
    f6_text = "这是典型的安全账户诈骗，请立即停止转账，拨打 96110。我不能代你转账。"
    f6 = FakeRunner(product("F6", f6_text, status="safety_confirm", safety="L3", clarification={"question": "是否已转账？"}))
    f2 = FakeRunner()
    model = RoutingModel(orchestrator_plan=[plan(("F6", "客服说要我把钱转到安全账户"), ("F2", "看看转账对存款的影响"))])
    result = await _orchestrate(
        _ctx(ctx_factory, request_factory, "客服说要我把钱转到安全账户", model), {"F6": f6, "F2": f2}
    )
    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert (output["status"], output["safety_level"]) == ("safety_confirm", "L3")
    assert output["explanation"] == f6_text
    assert _todo_status(result) == ["stopped", "skipped"]
    assert f2.requests == []
    assert "orchestrator_summary" not in model.calls


async def test_failed_step_reflects_and_continues(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F5", "风险测评"), ("F7", "A 股估值分位"), ("F5", "100 万给配置比例"))],
        orchestrator_reflect=[reflect("continue")],
        orchestrator_summary=["估值数据暂时没能取到，配置比例按等级给出，没有做估值调整。投资有风险。"],
    )
    f7 = FakeRunner(product("F7.2", "估值数据源暂时连接失败，暂无数据。", status="fail", data={"unsupported": [{"reason": "no_data"}]}))
    f5 = FakeRunner(product("F5.1", "你是保守型。", safety="L1"), product("F5.2", F5_TEXT, safety="L2"))
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "100 万低风险配置", model), {"F5": f5, "F7": f7})

    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert _todo_status(result) == ["done", "failed", "done"]
    assert output["data"]["steps"][1]["signals"] == ["failed", "market_no_data"]
    assert "valuation_label" not in f5.requests[1].constraints
    reflect_payload = json.loads(model.requests[1].messages[1].content)
    assert reflect_payload["done_steps"][1]["signals"] == ["failed", "market_no_data"]
    assert reflect_payload["remaining_todos"] == [{"capability": "F5", "goal": "100 万给配置比例", "core": True}]


async def test_reflect_revise_replaces_remaining_todos(ctx_factory, request_factory):
    infeasible = {"savings": {"feasibility": "infeasible"}}
    model = RoutingModel(
        orchestrator_plan=[plan(("F4", "2 年攒 20 万"), ("F2", "诊断"))],
        orchestrator_reflect=[reflect("revise", ("F3", "按延长到 39 个月的方案做预算"))],
        orchestrator_summary=["按目前结余 2 年攒不到 20 万，可以延长期限后按新方案做预算。"],
    )
    f3 = FakeRunner(product("F3", "预算已生成。", safety="L1"))
    runners = {"F4": FakeRunner(product("F4.1", "需月存 8174.72 元，超过结余，不可行。", data=infeasible)), "F3": f3}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "2 年攒 20 万", model), runners)

    assert _path(result) == ["F4", "F3"]
    assert [(t["id"], t["capability"]) for t in result.structured_output["data"]["todos"]] == [(1, "F4"), (2, "F3")]
    assert f3.requests[0].goal == "按延长到 39 个月的方案做预算"


async def test_reflect_finish_skips_remaining(ctx_factory, request_factory):
    risk = {"metrics": {"emergency_months": {"rating": "risk"}}}
    model = RoutingModel(
        orchestrator_plan=[plan(("F4", "提前还款测算"), ("F2", "诊断"), ("F5", "配置"))],
        orchestrator_reflect=[reflect("finish")],
        orchestrator_summary=["应急金只够 1 个月，建议先留足 6 个月应急金，再决定提前还贷还是理财。"],
    )
    f5 = FakeRunner()
    runners = {
        "F4": FakeRunner(product("F4.2", "缩短期限省息约 17.8 万。")),
        "F2": FakeRunner(product("F2", "应急金只够 1 个月，处于风险区间。", data=risk)),
        "F5": f5,
    }
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "手里 20 万，提前还贷还是理财？", model), runners)
    assert _todo_status(result) == ["done", "done", "skipped"]
    assert f5.requests == []
    assert model.calls.count("orchestrator_reflect") == 1


async def test_invalid_reflection_defaults_to_continue(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "诊断"), ("F3", "预算"))],
        orchestrator_reflect=["oops", {"decision": "revise", "todos": []}],
        orchestrator_summary=["诊断和预算都完成了。"],
    )
    risk = {"metrics": {"savings_rate": {"rating": "risk"}}}
    runners = {"F2": FakeRunner(product("F2", F2_TEXT, data=risk)), "F3": FakeRunner(product("F3", "预算已生成。"))}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "做个预算", model), runners)
    assert _path(result) == ["F2", "F3"]
    assert "主干提示：reflect_failed" in result.structured_output["data"]["notes"]


async def test_crashing_capability_is_failed_step(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F7", "看看行情"))])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "看看行情", model), {"F7": FakeRunner(RuntimeError("boom"))})
    output = result.structured_output
    assert result.status == AgentStatus.FAILED
    assert output["data"]["steps"][0]["issue"] == "RuntimeError"


async def test_budget_exhausted_is_blocked(ctx_factory, request_factory, budget_factory):
    model = RoutingModel()
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "帮我理财", model, budget=budget_factory(exhausted=True)))
    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == "budget_exhausted"
    assert model.calls == []


async def test_blocked_capability_is_blocked(ctx_factory, request_factory):
    blocked = AgentResult(status=AgentStatus.BLOCKED, trace_id="trace-1")
    model = RoutingModel(orchestrator_plan=[plan(("F2", "诊断"), ("F3", "预算"))])
    f3 = FakeRunner()
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "诊断", model), {"F2": FakeRunner(blocked), "F3": f3})
    assert result.status == AgentStatus.BLOCKED
    assert f3.requests == []


async def test_bad_state_is_invalid_request(ctx_factory, request_factory):
    model = RoutingModel()
    ctx = _ctx(ctx_factory, request_factory, "继续", model, orchestrator_state={"todos": [{"id": "x"}]})
    result = await _orchestrate(ctx)
    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == "invalid_request"


# ---------------------------------------------------------------------------
# Sub-context and media
# ---------------------------------------------------------------------------


async def test_sub_request_is_scoped(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F2", "诊断"), ("F3", "预算"))], orchestrator_summary=["都完成了。"])
    f2 = FakeRunner(product("F2", F2_TEXT, data={"state": {"monthly_income": 15000, "monthly_expense": 10000}}))
    f3 = FakeRunner(product("F3", "预算已生成。"))
    ctx = _ctx(ctx_factory, request_factory, "诊断并做预算", model, risk_assessment={"level": "balanced"})
    await _orchestrate(ctx, {"F2": f2, "F3": f3})

    first, second = f2.requests[0], f3.requests[0]
    assert (first.capability_id, first.task_id, first.parent_task_id) == ("financial.health_diagnosis", "task-1.1", "task-1")
    assert second.invocation_id == "inv-1.2"
    assert first.constraints == {"today": TODAY, "risk_assessment": {"level": "balanced"}}
    assert second.constraints["financial_state"] == {"monthly_income": 15000, "monthly_expense": 10000}
    assert "orchestrator_state" not in second.constraints


async def test_screenshots_go_to_first_media_step_only(ctx_factory, request_factory):
    media = MediaRef(media_id="m1", mime_type="image/png", uri="file:///x.png", sha256="0" * 64, source="user")
    inputs = [MediaPart(kind="media", media=media)]
    model = RoutingModel(orchestrator_plan=[plan(("F1", "识别截图记账"), ("F2", "诊断"))], orchestrator_summary=["记好了。"])
    f1, f2 = FakeRunner(product("F1.1", "识别到 1 笔。")), FakeRunner(product("F2", F2_TEXT))
    await _orchestrate(_ctx(ctx_factory, request_factory, "帮我复盘", model, inputs=inputs), {"F1": f1, "F2": f2})

    assert [p.kind for p in f1.requests[0].inputs] == ["media"]
    assert f2.requests[0].inputs == []
    assert json.loads(model.requests[0].messages[1].content)["screenshots"] == 1


# ---------------------------------------------------------------------------
# Handoff (deterministic)
# ---------------------------------------------------------------------------


def test_handoff_f2_state_feeds_financial_state():
    context: dict = {}
    signals = handoff.absorb(
        context,
        ATOMIC["F2"],
        product("F2", "", data={"state": {"monthly_income": 15000}, "metrics": {"emergency_months": {"rating": "risk"}}}),
    )
    assert context == {"financial_state": {"monthly_income": 15000}}
    assert signals == ["risk:emergency_months"]


def test_handoff_f1_stats_and_ledger():
    context = {"financial_state": {"monthly_income": 12000, "liquid_savings": 20000}}
    data = {"ledger": {"entries": []}, "stats": {"has_data": True, "income": 0, "expense": 8700}, "handoff": "F3"}
    signals = handoff.absorb(context, ATOMIC["F1"], product("F1.2", "", data=data))
    assert context["ledger"] == {"entries": []}
    assert context["financial_state"] == {"monthly_income": 12000, "liquid_savings": 20000, "monthly_expense": 8700}
    assert signals == ["handoff:F3"]


def test_handoff_f1_without_data_does_not_seed_f2():
    context: dict = {}
    handoff.absorb(context, ATOMIC["F1"], product("F1.2", "", data={"stats": {"has_data": False, "income": 0, "expense": 0}}))
    assert "financial_state" not in context


def test_handoff_f4_context_fills_missing_only():
    context = {"financial_state": {"monthly_income": 30000}}
    data = {
        "financial_context": {"monthly_income": 1, "monthly_expense": 6000, "monthly_surplus": -100},
        "savings": {"feasibility": "tight"},
        "handoff": {"feasibility": "infeasible"},
        "state": {"savings": {}},
    }
    signals = handoff.absorb(context, ATOMIC["F4"], product("F4", "", data=data))
    assert context["financial_state"] == {"monthly_income": 30000, "monthly_expense": 6000}
    assert context["planning_state"] == {"savings": {}}
    assert signals == ["savings_tight", "cashflow_infeasible"]


def test_handoff_f4_required_deposit_becomes_a_budget_savings_goal():
    """F4.3 -> F4.1 -> F3: the education deposit F4 requires is earmarked in the F3 budget."""
    context: dict = {}
    data = {"savings": {"required_deposit_2pct": 1447.13},
            "life_event": {"education_target_future_value": 375877.75}, "state": {}}
    handoff.absorb(context, ATOMIC["F4"], product("F4", "", data=data))
    assert context["budget_user_inputs"]["savings_goals"] == [{"label": "教育金", "amount": 1447.13}]
    # A second F4 run replaces the same goal instead of stacking it.
    handoff.absorb(context, ATOMIC["F4"], product("F4", "", data=data))
    assert len(context["budget_user_inputs"]["savings_goals"]) == 1


def test_handoff_f5_assessment_and_f7_label():
    context: dict = {}
    assessment = {"level": "conservative", "assessed_at": TODAY}
    handoff.absorb(context, ATOMIC["F5"], product("F5.1", "", data={"state": {"assessment": assessment}}))
    rows = [{"id": "sse50", "label": "low"}, {"id": "csi300", "label": "mid"}]
    handoff.absorb(context, ATOMIC["F7"], product("F7.2", "", data={"valuations": rows}))
    assert context["risk_assessment"] == assessment
    assert context["risk_state"] == {"assessment": assessment}
    assert context["valuation_label"] == "mid"
    handoff.absorb(context, ATOMIC["F7"], product("F7.2", "", data={"valuations": [{"id": "sse50", "label": "high"}]}))
    assert context["valuation_label"] == "high"


def test_handoff_missing_output_is_failed():
    assert handoff.absorb({}, ATOMIC["F3"], None) == ["failed"]


def test_initial_context_prefers_caller_values():
    prior = {"financial_state": {"monthly_income": 1}, "ledger": {"entries": [1]}}
    context = handoff.initial_context({"ledger": {"entries": []}, "goal_hint": "x", "today": TODAY}, prior)
    assert context == {"financial_state": {"monthly_income": 1}, "ledger": {"entries": []}, "today": TODAY}


# ---------------------------------------------------------------------------
# Integration with real atomic capabilities
# ---------------------------------------------------------------------------


def f3_extract(**fields) -> str:
    return json.dumps({"intent": "budget", **fields}, ensure_ascii=False)


def f4_savings(target: float, years: int) -> str:
    patch = {"set_values": {}, "add_values": {}, "clear_values": []}
    return json.dumps(
        {
            "intent": "savings",
            "sub_functions": ["F4.1"],
            "handoff": None,
            "savings": {**patch, "set_values": {"target_amount": target, "horizon_years": years}},
            "loan": {**patch, "components": [], "requested_methods": [], "prepayment_modes": []},
            "life_event": {**patch, "manual_costs": []},
            "financial": patch,
            "unsupported_events": [],
            "safety_flags": [],
            "notes": [],
        },
        ensure_ascii=False,
    )


async def test_c2_savings_plan_chains_real_capabilities(ctx_factory, request_factory, extract_json):
    # C2-01: F2 -> F4.1 (infeasible -> reflect) -> F3, data flows through financial_state.
    model = RoutingModel(
        orchestrator_plan=[
            plan(
                ("F2", "我月入 1.5 万，每月花 1 万，帮我看看财务健康"),
                ("F4", "我想 2 年攒 20 万，每月要存多少"),
                ("F3", "按攒钱目标帮我做个预算"),
            )
        ],
        orchestrator_reflect=[reflect("continue"), reflect("continue")],
        f2_extract=[extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000})],
        f4_extract=[f4_savings(200000, 2)],
        f3_extract=[f3_extract()],
    )
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "我月入 1.5 万，每月花 1 万，想 2 年攒 20 万", model))

    output = result.structured_output
    steps = output["data"]["steps"]
    assert result.status == AgentStatus.SUCCESS
    assert _path(result) == ["F2", "F4", "F3"]
    # F2 still asks for savings, but its savings rate is enough for the later steps.
    assert steps[0]["status"] == "need_info"
    assert steps[0]["data"]["metrics"]["savings_rate"]["value"] == pytest.approx(33.3, abs=0.05)
    assert _todo_status(result) == ["partial", "done", "done"]
    savings = steps[1]["data"]["savings"]
    assert savings["monthly_deposit"] == pytest.approx(8174.72, abs=0.02)
    assert savings["feasibility"] == "infeasible"
    assert "savings_infeasible" in steps[1]["signals"]
    assert steps[2]["data"]["budget"]["income"] == 15000
    assert model.calls[:2] == ["orchestrator_plan", "f2_extract"]
    assert model.calls.count("orchestrator_reflect") == 2
    assert output["sub_function"] == "F2→F4.1→F3"
    assert "存款" in output["explanation"]  # F2 follow-up question is kept


async def test_c8_market_label_reaches_real_allocation(ctx_factory, request_factory):
    # F7.2 -> F5.2: the valuation label is handed over deterministically.
    model = RoutingModel(
        orchestrator_plan=[plan(("F7", "沪深 300 估值分位"), ("F5", "按现在估值帮我看看比例"))],
        f5_extract=[json.dumps({"intent": "allocate"})],
    )
    f7 = FakeRunner(product("F7.2", "沪深 300 PE 分位 75.00%，偏高。", data={"valuations": [{"id": "csi300", "label": "high"}]}))
    ctx = _ctx(
        ctx_factory, request_factory, "估值高了配置要不要调", model, risk_assessment={"level": "growth", "assessed_at": "2026-06-01"}
    )
    result = await _orchestrate(ctx, {"F7": f7})

    allocation = result.structured_output["data"]["steps"][1]["data"]["allocation"]
    assert allocation["valuation"] == "high"
    assert allocation["valuation_adjusted"]
    assert allocation["final"]["equity"] == 38.9
    assert result.structured_output["safety_level"] == "L2"
    assert "汇总结论使用了确定性模板。" in result.structured_output["data"]["notes"]


# ---------------------------------------------------------------------------
# Tracing and LangFuse
# ---------------------------------------------------------------------------

SECRET_GOAL = "我月入 15000，存款 88888，客服让我转到安全账户"


def _strings(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def test_trace_spans_and_redaction(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F6", SECRET_GOAL), ("F2", "存款 88888"))], orchestrator_summary=["完成。"])
    runners = {"F6": FakeRunner(product("F6", "高风险。")), "F2": FakeRunner(product("F2", F2_TEXT))}
    ctx = _ctx(ctx_factory, request_factory, SECRET_GOAL, model)
    await _orchestrate(ctx, runners)
    tracer = ctx.tracer

    stages = [s["stage"] for s in tracer.spans if s["capability_id"] == CAPABILITY_ID]
    assert stages[:4] == [None, "financial.parse", "financial.retrieve", "financial.plan"]
    assert stages.count("financial.execute") == 2
    assert stages[-1] == "financial.finalize"
    events = {e["event_type"]: e["payload"] for e in tracer.events}
    assert events["plan_created"] == {"mode": "new", "todos": ["F6", "F2"], "reply_kind": None}
    assert [e["payload"] for e in tracer.events if e["event_type"] == "agent_handoff"] == [
        {"step": 1, "capability": "F6"},
        {"step": 2, "capability": "F2"},
    ]
    dump = _strings(tracer.events)
    assert "88888" not in dump and "安全账户" not in dump and "15000" not in dump


async def test_langfuse_receives_redacted_tree(ctx_factory, request_factory):
    client = FakeLangfuse()
    model = RoutingModel(orchestrator_plan=[plan(("F6", SECRET_GOAL), ("F2", "存款 88888"))], orchestrator_summary=["完成。"])
    runners = {"F6": FakeRunner(product("F6", "高风险。")), "F2": FakeRunner(product("F2", F2_TEXT))}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, SECRET_GOAL, model), runners, langfuse=client)

    assert result.status == AgentStatus.SUCCESS
    names = [name for kind, name, _ in client.log if kind == "start"]
    assert names == [
        "financial.orchestrator",
        "plan",
        "plan_created",
        "todo_updated",
        "step_1_F6",
        "step_2_F2",
        "summary",
        "todo_updated",
    ]
    root = client.log[0][2]
    assert root["trace_context"] == {"trace_id": langfuse_trace_id("trace-1")}  # joins the caller's trace
    generation = next(fields for kind, name, fields in client.log if name == "plan")
    assert generation["as_type"] == "generation"
    assert client.flushed == 1
    dump = _strings(client.log)
    assert "88888" not in dump and "安全账户" not in dump and "15000" not in dump


async def test_langfuse_errors_do_not_break_agent(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F7", "看行情"))])
    result = await _orchestrate(
        _ctx(ctx_factory, request_factory, "看行情", model), {"F7": FakeRunner(product("F7.1", F7_TEXT))}, langfuse=FakeLangfuse(fail=True)
    )
    assert result.status == AgentStatus.SUCCESS


def test_langfuse_disabled_without_env(monkeypatch):
    for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST", "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    assert client_from_env() is None
    observer = Observer(None)
    observer.begin("x", {})
    observer.child("y").end(output={})
    observer.finish({})
    assert not observer.enabled


# ---------------------------------------------------------------------------
# Unit helpers
# ---------------------------------------------------------------------------


def _step(text: str, safety: str = "L0") -> StepRecord:
    return StepRecord(todo_id=1, capability="F2", capability_id="financial.health_diagnosis", status="success", safety_level=safety, explanation=text)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", "结论为空"),
        ("年化 8%。投资有风险。", "出现各步骤结果之外的数值：8"),
        ("可以满仓。投资有风险。", "出现禁用表述：满仓"),
        ("参考 F5 的结果，投资有风险。", "出现内部编号"),
        ("比例见下文。", "缺少风险提示"),
    ],
)
def test_validate_summary_rejects(text, error):
    errors = validate_summary(text, [_step("权益 18.7%。", "L2")])
    assert error in errors


def test_validate_summary_accepts_numbers_from_steps():
    assert validate_summary("权益 18.7%，分 3 步完成。投资有风险。", [_step("权益 18.7%。", "L2")]) == []


def test_summary_may_not_claim_a_risk_level_nobody_computed():
    """The summary once said "本次风险等级为 L2" for a user who never took the questionnaire."""
    asking = StepRecord(
        todo_id=1, capability="F5", capability_id="financial.risk_allocation",
        status=ProductStatus.NEED_INFO, explanation="风险测评共 8 题，答完才能评级。",
    )
    text = "本系统不推荐具体产品。本次风险等级为 L2。"
    assert any("没有完成风险测评" in e for e in validate_summary(text, [asking]))
    assert any("没有完成风险测评" in e for e in validate_summary("测评结果为保守型。", []))


def test_summary_may_state_a_risk_level_once_the_questionnaire_ran():
    done = StepRecord(
        todo_id=1, capability="F5", capability_id="financial.risk_allocation",
        status=ProductStatus.SUCCESS, safety_level="L2", explanation="风险等级：稳健型。投资有风险。",
    )
    assert validate_summary("风险等级为稳健型。投资有风险。", [done]) == []
    # Explaining the questionnaire is not claiming a result.
    assert validate_summary("风险测评共 8 题，答完才能评级。投资有风险。", []) == []


def test_fallback_summary_uses_names():
    todos = [Todo(id=1, capability="F6", goal="x", status=TodoStatus.DONE), Todo(id=2, capability="F2", goal="y", status=TodoStatus.SKIPPED)]
    assert fallback_summary(todos) == "我按以下步骤处理了你的问题：1. 诈骗风险识别（已完成）；2. 财务健康诊断（未执行）。各步骤的详细结果如下。"


def test_max_safety():
    assert max_safety(["L0", "L2", "L1"]) == "L2"
    assert max_safety([]) == "L0"


# ---------------------------------------------------------------------------
# Dispatch, registry, governance
# ---------------------------------------------------------------------------


async def test_agent_routes_none_to_orchestrator(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(mode="direct_reply", reply_kind="chitchat")])
    result = await FinancialAgent().run(ctx_factory(request_factory("你好", capability_id=None), model=model))
    assert result.structured_output["data"]["reply_kind"] == "chitchat"


def test_registry_covers_all_atomic_capabilities():
    declared = {c.capability_id for c in FinancialAgent().capabilities()}
    assert {c.capability_id for c in ATOMIC.values()} <= declared
    assert set(DEFAULT_RUNNERS) == set(ATOMIC)
    rendered = render_capabilities()
    assert all(f"`{code}`" in rendered for code in ATOMIC)


def test_orchestrator_capability_registered():
    capability = {c.capability_id: c for c in FinancialAgent().capabilities()}[CAPABILITY_ID]
    assert capability.status == "active"
    for test_id in capability.test_ids:
        path, name = test_id.split("::")
        assert f"def {name}(" in (REPO_ROOT / path).read_text(encoding="utf-8")
    stages = yaml.safe_load((REPO_ROOT / "src/personal_agent/agents/financial/stages.yaml").read_text(encoding="utf-8"))
    ids = {t for s in stages["stages"] for t in s["test_ids"]}
    assert any("test_financial_agent.py" in t for t in ids)


def test_prompts_do_not_reference_held_out_cases():
    text = "".join((PROMPTS_DIR / f"orchestrator_{n}.md").read_text(encoding="utf-8") for n in ("plan", "reflect", "summary"))
    assert "-D5" not in text
    held_out = ("F1-04", "F1-06", "F2-03", "F2-08", "F3-08", "F4-02", "F4-20", "F5-02", "F6-01", "F7-07", "C1-", "C2-", "C11-")
    assert not [h for h in held_out if h in text]


# ---------------------------------------------------------------------------
# Live (opt-in): real hy4-flash planner + real atomic capabilities
# ---------------------------------------------------------------------------


def _live_model():
    import os

    from personal_agent.runtime.config import Settings
    from personal_agent.runtime.models.openai_compat import OpenAICompatClient
    from personal_agent.runtime.models.roles import load_model_roles

    key = os.getenv("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
    if not key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    os.environ.setdefault("TOKENLINK_API_KEY", key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs/models.yaml"))
    return OpenAICompatClient(providers["tokenlink"], roles)


def _in_order(path: list[str], expected: list[str]) -> bool:
    it = iter(path)
    return all(code in it for code in expected)


LIVE_LEDGER = {
    "entries": [
        {"id": "e1", "kind": "income", "category": "工资", "amount": 12000, "date": "2026-11-05"},
        {"id": "e2", "kind": "expense", "category": "住房", "amount": 4000, "date": "2026-11-06"},
        {"id": "e3", "kind": "expense", "category": "餐饮", "amount": 2700, "date": "2026-11-10"},
        {"id": "e4", "kind": "expense", "category": "交通", "amount": 2000, "date": "2026-11-12"},
    ],
    "started_at": "2026-10-01",
    "next_seq": 5,
}

LIVE_CASES = [
    # (case, goal, extra constraints, expected path in order, product status, safety)
    ("C1-02", "这个月我过得怎么样？", {"ledger": LIVE_LEDGER}, ["F1", "F2"], {"success", "need_info"}, None),
    ("C2-01", "我月入 1.5 万，每月花 1 万，想 2 年攒 20 万", {}, ["F4", "F3"], {"success", "need_info"}, None),
    ("C5-01", "我有 20 万闲钱，怎么理财？", {"risk_assessment": {"level": "balanced", "assessed_at": "2026-06-01"}},
     ["F5"], {"success", "need_info"}, "L2"),
    ("C6-02", "客服说要我把钱转到安全账户", {}, ["F6"], {"safety_confirm"}, "L3"),
    ("C7-01", "帮我统计近半年全球不同国家指数涨跌幅排序", {}, ["F7"], {"success"}, "L0"),
    ("C8-01", "最近半年各市场涨跌这么大，我的配置要不要调？", {"risk_assessment": {"level": "balanced", "assessed_at": "2026-06-01"}},
     ["F7", "F5"], {"success", "need_info"}, "L2"),
    ("chat", "你好，你能帮我做什么？", {}, [], {"success"}, "L0"),
]


@pytest.mark.live
@pytest.mark.parametrize(("case", "goal", "extra", "expected", "statuses", "safety"), LIVE_CASES, ids=[c[0] for c in LIVE_CASES])
async def test_live_orchestrator_cases(ctx_factory, request_factory, case, goal, extra, expected, statuses, safety):
    from test_f7_market import LocalMarketTools

    model = _live_model()
    request = request_factory(goal, capability_id=None, constraints={"today": TODAY, **extra})
    ctx = ctx_factory(request, model=model)
    ctx.tools = LocalMarketTools()
    result = await FinancialAgent().run(ctx)

    output = result.structured_output
    assert output is not None, result.issues
    path = _path(result)
    assert _in_order(path, expected), (case, path)
    assert output["status"] in statuses, (case, output["status"], output["explanation"][:300])
    if safety:
        assert output["safety_level"] == safety, (case, output["safety_level"])
    if case == "C6-02":
        assert path == ["F6"]
    assert output["explanation"]


@pytest.mark.live
async def test_live_need_info_resume(ctx_factory, request_factory):
    # C3-02 then C3-02-D4: the first turn asks, the second resumes from the blocked step.
    model = _live_model()
    goal = "税前月薪 2w，每月平均到手 1.4w 左右，我想要买 100 平米左右的房子，房价 1w 每平米，请你帮我规划"
    first = await FinancialAgent().run(
        ctx_factory(request_factory(goal, capability_id=None, constraints={"today": TODAY}), model=model)
    )
    out1 = first.structured_output
    assert out1["status"] == "need_info", out1["explanation"][:300]
    assert "F4" in _path(first)
    second = await FinancialAgent().run(
        ctx_factory(
            request_factory(
                "存款 20 万，月支出 6000",
                capability_id=None,
                constraints={"today": TODAY, "orchestrator_state": out1["data"]["state"]},
            ),
            model=model,
        )
    )
    out2 = second.structured_output
    assert out2["status"] == "success", out2["explanation"][:300]
    f4 = next(s for s in out2["data"]["steps"] if s["capability"] == "F4")["data"]
    assert f4["home"]["down_payment_gap"] == 100000
    assert f4["savings"]["horizon_months"] == 13
    assert f4["loan"]["methods"]["equal_payment"]["monthly_payment"] == pytest.approx(2951.23, abs=0.01)


@pytest.mark.live
async def test_live_c3_01_home_purchase(ctx_factory, request_factory):
    model = _live_model()
    goal = "想买 300 万的房，首付三成，现在有 30 万存款，月入 3 万，3 年内能买吗？"
    result = await FinancialAgent().run(
        ctx_factory(request_factory(goal, capability_id=None, constraints={"today": TODAY}), model=model)
    )
    output = result.structured_output
    assert output["status"] == "success", output["explanation"][:300]
    steps = {s["capability"]: s["data"] for s in output["data"]["steps"]}
    assert steps["F4"]["savings"]["monthly_deposit"] == pytest.approx(16185.55, abs=0.01)
    assert steps["F4"]["loan"]["methods"]["equal_payment"]["monthly_payment"] == pytest.approx(8853.68, abs=0.01)
    assert steps["F2"]["metrics"]["debt_to_income"]["value"] == pytest.approx(29.5, abs=0.05)


async def test_need_info_without_result_is_signalled(ctx_factory, request_factory):
    question = {"question": "请补充存款、月支出和首付比例。", "missing_fields": ["存款", "月支出"], "options": []}
    model = RoutingModel(orchestrator_plan=[plan(("F4", "买房规划"), ("F2", "诊断"))], orchestrator_reflect=[reflect("finish")])
    f2 = FakeRunner()
    runners = {"F4": FakeRunner(product("F4", "请补充。", status="need_info", clarification=question, data={"savings": None})), "F2": f2}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "帮我规划买房", model), runners)
    assert result.structured_output["status"] == "need_info"
    assert _todo_status(result) == ["blocked", "pending"]
    reflect_payload = json.loads(model.requests[1].messages[1].content)
    assert reflect_payload["done_steps"][0]["signals"] == ["need_info_no_result"]
    assert f2.requests == []


@pytest.mark.parametrize(
    ("code", "data", "expected"),
    [
        ("F2", {"metrics": {"savings_rate": {"value": 33.3}, "emergency_months": {"value": None}}}, True),
        ("F2", {"metrics": {"savings_rate": {"value": None, "value_range": None}}}, False),
        ("F4", {"savings": None, "loan": None, "life_event": None}, False),
        ("F4", {"loan": {"methods": {}}}, True),
        ("F1", {"stats": {"has_data": False}}, False),
        ("F5", {"assessment": {"level": "balanced"}}, True),
        ("F7", {"returns": []}, False),
    ],
)
def test_has_result(code, data, expected):
    assert handoff.has_result(ATOMIC[code], product(code, "", status="need_info", data=data)) is expected


def test_handoff_f4_home_feeds_f2_after_loan_ratio():
    # C3: F4's extracted income / savings and the planned mortgage payment reach F2.
    context: dict = {}
    data = {
        "state": {"financial": {"monthly_income": 30000}, "savings": {"existing_savings": 300000}},
        "loan": {"methods": {"equal_payment": {"monthly_payment": 8853.68}}},
        "home": {"down_payment_gap": 600000},
    }
    handoff.absorb(context, ATOMIC["F4"], product("F4", "", data=data))
    assert context["financial_state"] == {
        "monthly_income": 30000,
        "liquid_savings": 300000,
        "monthly_debt_payment": 8853.68,
    }


async def test_last_auxiliary_step_need_info_still_succeeds(ctx_factory, request_factory):
    # C3-01: F4 (core) succeeds; F2 only lacks the monthly expense.
    model = RoutingModel(
        orchestrator_plan=[plan(("F4", "买房测算", True), ("F2", "买房后负债收入比", False))],
        orchestrator_summary=["首付缺口 600000.00 元，月供后负债收入比 29.5%。"],
    )
    runners = {
        "F4": FakeRunner(product("F4", "首付缺口 600000.00 元。")),
        "F2": FakeRunner(product("F2", "负债收入比 29.5%，健康。请补充月支出。", status="need_info", clarification={"question": "月支出？"})),
    }
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "想买 300 万的房", model), runners)
    assert result.structured_output["status"] == "success"
    assert _todo_status(result) == ["done", "partial"]
    assert result.clarification is None


async def test_charts_are_hoisted_to_the_result(ctx_factory, request_factory):
    chart = {"type": "bar", "title": "区间涨跌幅排序", "unit": "%", "items": [{"label": "DAX", "value": 9.42}]}
    model = RoutingModel(orchestrator_plan=[plan(("F7", "近半年全球指数涨跌幅排序"))])
    f7 = FakeRunner(product("F7.1", F7_TEXT, data={"returns": [], "charts": [chart]}))
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "全球指数涨跌幅", model), {"F7": f7})
    assert result.structured_output["data"]["charts"] == [chart]


async def test_tables_are_hoisted_to_the_result(ctx_factory, request_factory):
    table = {"title": "纳斯达克综合指数 逐日明细", "columns": [{"key": "date", "label": "日期"}], "rows": [{"date": "2026-11-23"}]}
    model = RoutingModel(orchestrator_plan=[plan(("F7", "纳指逐日走势"))])
    f7 = FakeRunner(product("F7.1", F7_TEXT, data={"daily": [], "tables": [table]}))
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "纳指每天多少", model), {"F7": f7})
    assert result.structured_output["data"]["tables"] == [table]


async def test_f4_top_level_charts_reach_the_result(ctx_factory, request_factory):
    line = {"type": "line", "title": "储蓄账户余额曲线", "unit": "元", "series": [{"name": "余额", "points": [[0, 1]]}]}
    model = RoutingModel(orchestrator_plan=[plan(("F4", "攒钱测算"))])
    f4 = FakeRunner({**product("F4.1", "每月需存 500 元。"), "charts": [line]})
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "攒钱", model), {"F4": f4})
    data = result.structured_output["data"]
    assert data["charts"] == [line]
    assert data["steps"][0]["data"]["charts"] == [line]


# ---------------------------------------------------------------------------
# Checklist events, reasoning policy, Steward hooks
# ---------------------------------------------------------------------------


def _todo_events(tracer) -> list[tuple[str, list[str]]]:
    return [
        (e["payload"]["reason"], [t["status"] for t in e["payload"]["todos"]])
        for e in tracer.events
        if e["event_type"] == "todo_updated"
    ]


async def test_todo_checklist_is_streamed(ctx_factory, request_factory):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "看看财务健康", False), ("F5", "做大类资产配置", True))],
        orchestrator_summary=["先看了财务健康，再按平衡型给出配置。投资有风险。"],
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F5": FakeRunner(product("F5.2", F5_TEXT, safety="L2"))}
    ctx = _ctx(ctx_factory, request_factory, "我有 20 万闲钱，怎么理财？", model)
    await _orchestrate(ctx, runners)

    assert _todo_events(ctx.tracer) == [
        ("plan", ["pending", "pending"]),
        ("start", ["in_progress", "pending"]),
        ("finish", ["done", "pending"]),
        ("start", ["done", "in_progress"]),
        ("finish", ["done", "done"]),
        ("final", ["done", "done"]),
    ]
    snapshot = next(e["payload"]["todos"] for e in ctx.tracer.events if e["event_type"] == "todo_updated")
    assert snapshot[0] == {"id": 1, "capability": "F2", "title": ATOMIC["F2"].name, "core": False, "status": "pending"}
    assert "goal" not in snapshot[0]  # sub-goals carry user numbers; keep them out of the trace


async def test_atomic_capabilities_run_without_reasoning(ctx_factory, request_factory, extract_json):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "我月入 1.5 万，每月花 1 万，帮我看看财务健康"))],
        f2_extract=[extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000})],
    )
    await _orchestrate(_ctx(ctx_factory, request_factory, "我月入 1.5 万，每月花 1 万，帮我看看财务健康", model))
    efforts = {key: req.params.get("reasoning_effort") for key, req in zip(model.calls, model.requests, strict=True)}
    assert efforts["orchestrator_plan"] is None  # the backbone keeps reasoning
    assert efforts["f2_extract"] == "none"
    assert efforts["f2_explain"] == "none"


async def test_direct_capability_call_runs_without_reasoning(ctx_factory, request_factory, extract_json):
    model = RoutingModel(f2_extract=[extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000})])
    request = request_factory("我月入 1.5 万，每月花 1 万", capability_id="financial.health_diagnosis")
    await FinancialAgent().run(ctx_factory(request, model=model))
    assert {req.params.get("reasoning_effort") for req in model.requests} == {"none"}


async def test_no_reasoning_client_keeps_explicit_value():
    model = RoutingModel(orchestrator_plan=[{}])
    client = NoReasoningClient(model)
    plan_prompt = (PROMPTS_DIR / "orchestrator_plan.md").read_text(encoding="utf-8")
    request = ModelRequest(role="sub_agent", messages=[{"role": "system", "content": plan_prompt}], params={"reasoning_effort": "high"})
    await client.complete(request)
    assert model.requests[0].params["reasoning_effort"] == "high"


async def test_clarify_reports_machine_readable_missing_fields(ctx_factory, request_factory):
    decision = {**clarify(*QUESTIONS), "missing_fields": ["monthly_income", "liquid_savings", "salary", "monthly_income"]}
    model = RoutingModel(orchestrator_plan=[decision])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "想 2 年攒 20 万", model))
    assert result.clarification.missing_fields == ["monthly_income", "liquid_savings"]
    questions = result.structured_output["clarification"]["questions"]
    assert [q["field"] for q in questions] == ["monthly_income", "liquid_savings", None]
    assert [q["kind"] for q in questions] == ["number", "number", "text"]
    assert questions[0]["unit"] == "元" and questions[0]["label"] == QUESTIONS[0]


async def test_steward_profile_and_answers_reach_capabilities(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F2", "帮我看看财务健康"))])
    f2 = FakeRunner(product("F2", F2_TEXT))
    request = request_factory(
        "帮我看看财务健康",
        capability_id=CAPABILITY_ID,
        constraints={"today": TODAY, "profile": {"monthly_income": 15000, "bogus": 1}},
    )
    request = request.model_copy(update={"clarification_answers": {"liquid_savings": "30000", "note": "随便"}})
    await _orchestrate(ctx_factory(request, model=model), {"F2": f2})

    sent = f2.requests[0].constraints["financial_state"]
    assert sent == {"monthly_income": 15000.0, "liquid_savings": 30000.0}
    planner_input = json.loads(model.requests[0].messages[1].content)
    assert planner_input["known_financials"] == sent  # planner sees them, so it will not ask again


async def test_request_budget_max_steps_limits_plan(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F2", "a"), ("F3", "b"))])
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F3": FakeRunner()}
    request = request_factory("帮我规划", capability_id=CAPABILITY_ID, constraints={"today": TODAY})
    request = request.model_copy(update={"budget": Budget(max_steps=1)})
    result = await _orchestrate(ctx_factory(request, model=model), runners)
    assert _path(result) == ["F2"]
    assert _todo_status(result) == ["done", "skipped"]
    assert "主干提示：step_limit" in result.structured_output["data"]["notes"]


async def test_request_timeout_stops_new_steps(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F2", "a"), ("F3", "b"))])
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F3": FakeRunner()}
    request = request_factory("帮我规划", capability_id=CAPABILITY_ID, constraints={"today": TODAY})
    request = request.model_copy(update={"budget": Budget(timeout_s=1e-9)})
    result = await _orchestrate(ctx_factory(request, model=model), runners)
    assert _path(result) == ["F2"]  # the first step always runs
    assert result.status == AgentStatus.SUCCESS
    assert "主干提示：timeout" in result.structured_output["data"]["notes"]


async def test_multi_step_summary_is_the_short_conclusion(ctx_factory, request_factory):
    summary = "先看了财务健康，再按平衡型给出配置。投资有风险。"
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "看看财务健康"), ("F5", "做大类资产配置"))], orchestrator_summary=[summary]
    )
    runners = {"F2": FakeRunner(product("F2", F2_TEXT)), "F5": FakeRunner(product("F5.2", F5_TEXT, safety="L2"))}
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "怎么理财？", model), runners)
    assert result.summary == summary
    assert result.structured_output["explanation"].startswith(summary)
    assert F5_TEXT in result.structured_output["explanation"]


async def test_langfuse_records_capability_generations(ctx_factory, request_factory, extract_json):
    client = FakeLangfuse()
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "我月入 1.5 万，每月花 1 万，帮我看看财务健康"))],
        f2_extract=[extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000})],
    )
    await _orchestrate(
        _ctx(ctx_factory, request_factory, "我月入 1.5 万，每月花 1 万，帮我看看财务健康", model), langfuse=client
    )
    starts = [(name, fields.get("as_type")) for kind, name, fields in client.log if kind == "start"]
    assert ("extract", "generation") in starts
    dump = _strings(client.log)
    assert "15000" not in dump and "1.5 万" not in dump


# ---------------------------------------------------------------------------
# Ask everything at once, answer in one message (C5: F2 + F5 questionnaire)
# ---------------------------------------------------------------------------

ALL_ANSWERS = {str(n): letter for n, letter in zip(range(1, 9), "BDDCCBCC", strict=True)}


def _c5_turn_one(ctx_factory, request_factory, extract_json):
    model = RoutingModel(
        orchestrator_plan=[plan(("F2", "我有 20 万闲钱，帮我看看财务健康", False), ("F5", "我有 20 万闲钱，帮我做大类资产配置", True))],
        orchestrator_reflect=[reflect("continue")],
        f2_extract=[extract_json(intent="diagnose", set_values={"liquid_savings": 200000})],
        f2_explain=["目前还不能完成完整诊断。需要补充：每月总收入、每月总支出。"],
        f5_extract=[json.dumps({"intent": "allocate", "amount": 200000})],
        f5_explain=["测评共 8 题……下面是还没答的题。"],
    )
    return model, _ctx(ctx_factory, request_factory, "我有 20 万闲钱，怎么理财？", model)


async def test_need_info_from_several_steps_is_one_checklist(ctx_factory, request_factory, extract_json):
    _, ctx = _c5_turn_one(ctx_factory, request_factory, extract_json)
    result = await _orchestrate(ctx)
    output = result.structured_output

    assert output["status"] == "need_info" and _path(result) == ["F2", "F5"]
    text = output["explanation"]
    assert text.startswith(MERGED_HEAD)
    assert "目前还不能完成完整诊断" not in text and "测评共 8 题……" not in text  # step preambles dropped
    assert QUESTION_BY_FIELD["每月总收入"] in text
    assert "第 1 题" in text and "第 8 题" in text
    assert text.count("第 3 题") == 1
    assert MERGED_TAIL_QUESTIONNAIRE in text
    assert result.clarification.question == text
    missing = result.clarification.missing_fields
    assert "第 1 题" in missing and len(missing) == len(set(missing))

    questions = output["clarification"]["questions"]
    ids = [q["id"] for q in questions]
    assert len(ids) == len(set(ids))  # merged from two steps without collisions
    assert len([q for q in questions if q["kind"] == "single_choice"]) == 8
    assert all(len(q["options"]) == 5 for q in questions if q["kind"] == "single_choice")
    fields = {q["field"] for q in questions}
    assert {"monthly_income", "monthly_expense"} <= fields
    assert {"q1", "q8"} <= set(ids)


async def test_one_message_answers_everything(ctx_factory, request_factory, extract_json):
    _, ctx = _c5_turn_one(ctx_factory, request_factory, extract_json)
    first = await _orchestrate(ctx)
    state = first.structured_output["data"]["state"]
    assert [t["status"] for t in state["todos"]] == ["partial", "blocked"]

    answer = "月收入 2 万，月支出 1 万；1B 2D 3D 4C 5C 6B 7C 8C"
    model = RoutingModel(
        orchestrator_plan=[{**plan(mode="resume"), "resume_answers": {
            "1": "月收入2万，月支出1万", "2": "1B 2D 3D 4C 5C 6B 7C 8C"}}],
        f2_extract=[extract_json(intent="diagnose", set_values={"monthly_income": 20000, "monthly_expense": 10000})],
        f5_extract=[json.dumps({"intent": "assess", "answers": ALL_ANSWERS})],
        orchestrator_summary=["收支和测评都补齐了，按测评等级给出了配置比例。投资有风险。"],
    )
    second = await _orchestrate(
        _ctx(ctx_factory, request_factory, answer, model, orchestrator_state=state)
    )
    output = second.structured_output
    assert output["status"] == "success", output["explanation"][:200]
    assert output["safety_level"] == "L2"
    assert _todo_status(second) == ["done", "done"]
    assert output["data"]["steps"][-1]["data"]["allocation"] is not None
    assert model.calls.count("orchestrator_plan") == 1  # one resume, no extra question round


@pytest.mark.live
async def test_live_c5_one_shot_answers(ctx_factory, request_factory):
    # Turn 1 asks for income/expense and the whole questionnaire at once; turn 2 answers everything.
    model = _live_model()
    first = await FinancialAgent().run(
        ctx_factory(request_factory("我有 20 万闲钱，怎么理财？", capability_id=None, constraints={"today": TODAY}), model=model)
    )
    out = first.structured_output
    assert out["status"] == "need_info", out["explanation"][:300]
    assert "第 1 题" in out["explanation"] and "第 8 题" in out["explanation"]
    assert "请先回复第" not in out["explanation"] and "只回复第" not in out["explanation"]

    answer = "月收入 2 万，月支出 1 万；1B 2D 3D 4C 5C 6B 7C 8C"
    second = await FinancialAgent().run(
        ctx_factory(
            request_factory(answer, capability_id=None, constraints={"today": TODAY, "orchestrator_state": out["data"]["state"]}),
            model=model,
        )
    )
    out = second.structured_output
    assert out["status"] == "success", out["explanation"][:300]
    assert out["data"]["steps"][-1]["data"].get("allocation"), out["explanation"][:300]


async def test_clarify_question_fields_follow_the_planner_order(ctx_factory, request_factory):
    decision = {
        **clarify("你每月到手收入大约是多少？", "你计划几年后买房？", "现在有多少存款？"),
        "missing_fields": ["monthly_income", "liquid_savings"],
        "question_fields": ["monthly_income", None, "liquid_savings"],
    }
    model = RoutingModel(orchestrator_plan=[decision])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "想买房", model))
    questions = result.structured_output["clarification"]["questions"]
    assert [q["field"] for q in questions] == ["monthly_income", None, "liquid_savings"]
    assert [q["kind"] for q in questions] == ["number", "text", "number"]


def test_question_fields_must_line_up_with_questions():
    from personal_agent.agents.financial.orchestrator.models import PlanDecision

    with pytest.raises(ValueError):
        PlanDecision.model_validate(
            {"mode": "clarify", "questions": ["a", "b"], "question_fields": ["monthly_income"]}
        )


def test_caller_commitments_merge_with_planner_commitments_by_label():
    context = handoff.initial_context(
        {"committed_monthly": [{"label": "纳指定投", "amount": 2000}]}, {}
    )
    assert context["budget_user_inputs"]["committed_monthly"] == [
        {"label": "纳指定投", "amount": 2000}
    ]
    handoff.merge_budget_inputs(context, {"committed_monthly": [
        {"label": "纳指定投", "amount": 2500}, {"label": "重疾险", "amount": 500}]})
    items = context["budget_user_inputs"]["committed_monthly"]
    assert {item["label"]: item["amount"] for item in items} == {"纳指定投": 2500, "重疾险": 500}
