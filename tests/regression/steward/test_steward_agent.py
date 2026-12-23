import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.agents.steward.memory import JsonMemoryStore
from personal_agent.agents.steward.models import MemoryDoc, MemoryEvent, MemoryFact
from personal_agent.contracts.agent import (
    AgentRequest,
    AgentResult,
    AgentStatus,
    Budget,
    ClarificationRequest,
    Usage,
)
from personal_agent.contracts.capability import CapabilitySpec
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.media import MediaPart
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.client import ModelResponse
from personal_agent.runtime.tracing.tracer import EventTracer

ROUTE_MARK = "路由器"
COORD_MARK = "跨领域的关系"
ANSWER_MARK = "像一个了解他情况的助理在说话"  # prompts/answer.md: the fused reply
CHAT_MARK = "日常闲聊"
SUMMARY_MARK = "对话摘要器"
MEMORY_SUMMARY_MARK = "长期记忆用简体中文总结"


def _echo_sections(prompt: str) -> str:
    """Default fused answer: the section texts as they came in, so a test can still find them."""
    titles = {"financial": "【金融】", "health": "【健康】"}
    blocks, current = [], None
    body = prompt.split("各领域结果：", 1)[-1].split("\n\n用户这一轮的原话：", 1)[0]
    for line in body.split("\n"):
        if line.startswith("[") and line.endswith("]"):
            current = titles.get(line[1:-1])  # other blocks (e.g. the cross-domain note) are not the reply
            if current is not None:
                blocks.append(current)
        elif current is not None:
            blocks[-1] = blocks[-1] + line.strip()
    return "\n\n".join(b for b in blocks if b)


# -- fakes ---------------------------------------------------------------


class FakeModel:
    def __init__(
        self,
        routes: list[dict] | None = None,
        coordinations: list[str] | None = None,
        chats: list[str] | None = None,
        answers: list[str] | None = None,
        summaries: list[str] | None = None,
        memory_summaries: list[str] | None = None,
    ) -> None:
        self.routes = list(routes or [])
        self.coordinations = list(coordinations or [])
        self.chats = list(chats or [])
        self.answers = list(answers or [])
        self.summaries = list(summaries or [])
        self.memory_summaries = list(memory_summaries or [])
        self.requests: list[Any] = []

    async def complete(self, request):
        self.requests.append(request)
        text = request.messages[0].content if request.messages else ""
        if ROUTE_MARK in text:
            content = json.dumps(self.routes.pop(0), ensure_ascii=False)
        elif MEMORY_SUMMARY_MARK in text:
            content = self.memory_summaries.pop(0) if self.memory_summaries else "记忆总结。"
        elif ANSWER_MARK in text:  # the fused reply: one answer, streamed in prod
            content = self.answers.pop(0) if self.answers else _echo_sections(text)
            if request.on_delta is not None:
                request.on_delta(content)
        elif COORD_MARK in text:
            note = self.coordinations.pop(0) if self.coordinations else ""
            content = json.dumps({"note": note}, ensure_ascii=False)
        elif CHAT_MARK in text:
            content = self.chats.pop(0) if self.chats else "我在。"
        elif SUMMARY_MARK in text:
            content = self.summaries.pop(0) if self.summaries else "摘要"
        else:  # pragma: no cover - unexpected prompt
            raise AssertionError(f"unexpected prompt: {text[:80]}")
        return ModelResponse(
            content=content, model="fake", usage=Usage(model_calls=1, input_tokens=10, output_tokens=5)
        )


class FakeAgent:
    def __init__(
        self, agent_id: str, responses: list[AgentResult], *, delay: float = 0.0, timeline: list[str] | None = None
    ) -> None:
        self.agent_id = agent_id
        self.package_dir = Path(".")
        self.responses = list(responses)
        self.delay = delay
        self.requests: list[AgentRequest] = []
        self.events: list[str] = []
        self.timeline = timeline if timeline is not None else []

    def capabilities(self) -> list[CapabilitySpec]:
        return [CapabilitySpec(capability_id=f"{self.agent_id}.x", owner_agent=self.agent_id, owner="t", description="d")]

    def stages(self) -> list:
        return []

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        self.requests.append(ctx.request)
        self.events.append("start")
        self.timeline.append(f"{self.agent_id}:start")
        if self.delay:
            await asyncio.sleep(self.delay)
        self.events.append("end")
        self.timeline.append(f"{self.agent_id}:end")
        if not self.responses:
            raise AssertionError(f"{self.agent_id}: no scripted response left")
        return self.responses.pop(0)


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[Any, Any]] = []

    def write(self, event, payload=None) -> None:
        self.events.append((event, payload))


def product(
    status: str = "success",
    explanation: str = "结果如下。",
    safety: str = "L0",
    *,
    clarification: dict | None = None,
    data: dict | None = None,
    summary: str | None = None,
    issues: list[Issue] | None = None,
    agent_status: AgentStatus = AgentStatus.SUCCESS,
) -> AgentResult:
    return AgentResult(
        status=agent_status,
        structured_output={
            "status": status,
            "safety_level": safety,
            "sub_function": "x",
            "explanation": explanation,
            "data": data or {},
            "clarification": clarification,
        },
        summary=summary if summary is not None else explanation,
        issues=issues or [],
        trace_id="trace",
        clarification=(
            ClarificationRequest(
                question=clarification.get("question", ""),
                missing_fields=clarification.get("missing_fields", []),
                options=clarification.get("options", []),
                resume_token=clarification.get("resume_token", ""),
            )
            if clarification
            else None
        ),
    )


def needs_input(questions: list[dict], *, missing: list[str] | None = None, token: str = "tok") -> AgentResult:
    clarification = {
        "question": "还缺信息",
        "missing_fields": missing or [q.get("field") or q["id"] for q in questions],
        "options": [],
        "resume_token": token,
        "questions": questions,
    }
    return product("need_info", "还需要补充。", "L1", clarification=clarification, agent_status=AgentStatus.NEEDS_INPUT)


def plan(*steps: dict) -> dict:
    return {"intent": "task", "steps": list(steps), "answers": {}, "mentioned_facts": []}


def step(step_id: str, domain: str, goal: str, **extra) -> dict:
    return {"id": step_id, "domain": domain, "goal": goal, **extra}


def make_ctx(
    goal: str,
    model: FakeModel,
    *,
    constraints: dict | None = None,
    answers: dict | None = None,
    sinks: list[Any] | None = None,
    inputs: list[Any] | None = None,
    media_scope: list[str] | None = None,
    media=None,
) -> ExecutionContext:
    request = AgentRequest(
        task_id="parent",
        trace_id="trace",
        invocation_id="inv",
        goal=goal,
        inputs=inputs or [],
        constraints=constraints or {},
        media_scope=media_scope or [],
        budget=Budget(max_steps=20, timeout_s=30),
        clarification_answers=answers or {},
    )
    return ExecutionContext(
        request=request,
        models=model,
        tools=None,
        tracer=EventTracer("trace", sinks=sinks),
        budget=BudgetTracker(request.budget),
        media=media,
        profiles=None,
        policy=None,
    )


def build(tmp_path: Path, model: FakeModel, financial=None, health=None):
    registry = AgentRegistry()
    if financial is not None:
        registry.register(financial)
    if health is not None:
        registry.register(health)
    steward = StewardAgent(registry, memory=JsonMemoryStore(tmp_path, owner="tester"))
    registry.register(steward)
    return registry, steward


async def turn(steward: StewardAgent, ctx: ExecutionContext) -> AgentResult:
    return await steward.run(ctx)


# -- routing -------------------------------------------------------------


async def test_explicit_bmi_switch_does_not_complete_pending_profile(tmp_path):
    model = FakeModel(routes=[
        plan(step("s1", "health", "记录用户的身高体重")),
        plan(step("s1", "health", "按身高 172cm、体重 60kg 计算 BMI")),
    ])
    health = FakeAgent("health", [
        needs_input([], missing=["patch.height_cm", "patch.weight_kg"]),
        product(explanation="BMI 为 20.3。"),
    ])
    _, steward = build(tmp_path, model, health=health)
    first = await turn(steward, make_ctx("记住我的身高体重", model))
    result = await turn(steward, make_ctx(
        "身高172cm，体重60公斤，先算 BMI", model,
        constraints={"steward_session": first.structured_output["session"]},
    ))
    assert result.structured_output["explanation"] == "BMI 为 20.3。"
    assert health.requests[0].capability_id is None
    assert health.requests[1].capability_id is None and not health.requests[1].clarification_answers
    assert "待记录到健康档案" in model.requests[1].messages[0].content


async def test_health_handoff_carries_event_memory_body_values(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "算一下我的BMI"))])
    health = FakeAgent("health", [product(explanation="BMI 21.3。")])
    _, steward = build(tmp_path, model, health=health)
    steward.memory.remember_events([MemoryEvent(
        domain="health", kind="fact", text="用户自述身高 168cm、体重 60kg",
        fields={"height_cm": 168, "weight_kg": 60}, quote="我身高168 体重60KG",
    )])

    await turn(steward, make_ctx("算一下我的BMI", model))

    assert "[用户提供：身高 168cm、体重 60kg]" in health.requests[0].goal


async def test_saved_health_profile_updates_memory_fields(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "记录身高体重"))])
    health = FakeAgent("health", [product(
        explanation="已记录。",
        data={"saved": True, "profile": {"height_cm": 168.0, "weight_kg": 60.0}},
    )])
    _, steward = build(tmp_path, model, health=health)

    await turn(steward, make_ctx("记录一下身高体重", model))

    fields = steward.memory.load().domain_state["health"]["fields"]
    assert (fields["height_cm"], fields["weight_kg"]) == (168.0, 60.0)


async def test_routes_financial_task(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算一下我的储蓄率"))])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    _, steward = build(tmp_path, model, financial)

    result = await turn(steward, make_ctx("帮我看看储蓄率", model))
    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["explanation"] == "储蓄率 40%。"
    assert financial.requests[0].goal == "算一下我的储蓄率"
    assert financial.requests[0].parent_task_id == "parent"
    # the router must know today's date so it never rewrites "最近一个月" into concrete dates
    route_prompt = model.requests[0].messages[0].content
    assert date.today().isoformat() in route_prompt
    assert "不要换算成具体日期" in route_prompt


async def test_routes_health_task_with_history(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "算一下 BMI"))])
    health = FakeAgent("health", [product(explanation="BMI 24.2。")])
    _, steward = build(tmp_path, model, health)
    session = {
        "messages": [{"role": "user", "domain": "health", "text": "我身高 175"}, {"role": "steward", "domain": "health", "text": "好的"}]
    }

    result = await turn(steward, make_ctx("算下 BMI", model, constraints={"steward_session": session}))
    assert result.structured_output["status"] == "success"
    assert "[上文：" in health.requests[0].goal and "身高 175" in health.requests[0].goal


async def test_financial_handoff_carries_recent_dialogue_without_health_lines(tmp_path):
    """"那我的应急钱够不够？" only makes sense with the numbers the user gave earlier."""
    model = FakeModel(routes=[plan(step("s1", "financial", "诊断应急金和储蓄率"))])
    financial = FakeAgent("financial", [product(explanation="应急金 2.31 个月。")])
    _, steward = build(tmp_path, model, financial)
    session = {"messages": [
        {"role": "user", "domain": "health", "text": "我有高血压"},
        {"role": "user", "domain": None, "text": "本月支出 8650，月入 12000、存款 20000"},
        {"role": "steward", "domain": "financial+health", "text": "血压偏高，预算已生成"},
    ]}

    await turn(steward, make_ctx("那我的应急钱够不够用？", model, constraints={"steward_session": session}))
    goal = financial.requests[0].goal
    assert goal.startswith("诊断应急金和储蓄率")
    assert "[上文：" in goal and "存款 20000" in goal
    assert "高血压" not in goal and "血压偏高" not in goal


async def test_health_handoff_carries_the_users_own_words(tmp_path):
    """The router restates the request; the health agent must still see what the user said."""
    restated = "说明不能确诊，并给出就医建议"  # softens a boundary request into advice
    model = FakeModel(routes=[plan(step("s1", "health", restated))])
    health = FakeAgent("health", [product(explanation="已处理。")])
    _, steward = build(tmp_path, model, health)
    user_text = "我心跳97，是不是有心脏病，给我确诊一下"

    await turn(steward, make_ctx(user_text, model))
    goal = health.requests[0].goal
    assert goal.startswith(restated) and f"[用户原话：{user_text}]" in goal


async def test_multi_domain_plan_runs_in_parallel(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "算预算"), step("s2", "health", "给饮食方案"))],
        coordinations=["两者都指向少点外卖。"],
    )
    timeline: list[str] = []
    financial = FakeAgent("financial", [product(explanation="餐饮预算 900 元。")], delay=0.05, timeline=timeline)
    health = FakeAgent("health", [product(explanation="建议自己做饭。")], delay=0.05, timeline=timeline)
    _, steward = build(tmp_path, model, financial, health)

    result = await turn(steward, make_ctx("预算 900，想减脂", model))
    # both sub-agents must be in flight before either returns
    assert set(timeline[:2]) == {"financial:start", "health:start"}
    assert "餐饮预算 900 元。" in result.structured_output["explanation"]
    assert "建议自己做饭。" in result.structured_output["explanation"]


async def test_parallel_wave_is_visible_in_the_trace(tmp_path):
    sink = RecordingSink()
    model = FakeModel(routes=[plan(
        step("s1", "financial", "算预算"),
        step("s2", "health", "给饮食方案"),
    )])
    _, steward = build(
        tmp_path, model,
        FakeAgent("financial", [product(explanation="餐饮预算 900 元。")]),
        FakeAgent("health", [product(explanation="建议自己做饭。")]),
    )

    await turn(steward, make_ctx("预算 900，想减脂", model, sinks=[sink]))
    _, wave = next(
        (event, payload) for event, payload in sink.events if event.event_type == "steward_wave"
    )
    assert wave["parallel"] is True
    assert wave["domains"] == ["financial", "health"]


async def test_health_handoff_uses_only_its_own_clause(tmp_path):
    financial_text = "帮我算下储蓄率"
    health_text = "另外最近血压有点高，饮食要注意什么"
    user_text = f"我月收入 2 万，{financial_text}；{health_text}"
    model = FakeModel(routes=[plan(
        step("s1", "financial", "算储蓄率", user_text=financial_text),
        step("s2", "health", "给血压偏高者的饮食建议", user_text=health_text),
    )], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    health = FakeAgent("health", [product(explanation="少盐少油。")])
    _, steward = build(tmp_path, model, financial, health)

    await turn(steward, make_ctx(user_text, model))
    goal = health.requests[0].goal
    assert f"[用户原话：{health_text}]" in goal
    assert financial_text not in goal


async def test_media_reaches_only_the_step_that_requests_it(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "financial", "判断私教课是否买得起", media=True),
        step("s2", "health", "评估身体状态是否适合课程"),
    )], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="可以负担。")])
    health = FakeAgent("health", [product(explanation="身体状态适合。")])
    _, steward = build(tmp_path, model, financial, health)
    store = InMemoryMediaStore()
    ref = store.put(b"poster-bytes", "image/png", source="user")
    store.policy.grant("steward", [ref.media_id])
    poster = MediaPart(kind="media", media=ref)

    await turn(
        steward,
        make_ctx(
            "这个课适不适合买？顺便看下我的身体状态",
            model,
            inputs=[poster],
            media_scope=[ref.media_id],
            media=store,
        ),
    )
    assert financial.requests[0].media_scope == [ref.media_id]
    assert financial.requests[0].inputs
    assert health.requests[0].media_scope == []
    assert health.requests[0].inputs == []


async def test_mixed_plan_without_quote_falls_back_to_the_health_goal(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "financial", "算储蓄率"),
        step("s2", "health", "给血压偏高者的饮食建议"),
    )], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    health = FakeAgent("health", [product(explanation="少盐少油。")])
    _, steward = build(tmp_path, model, financial, health)

    await turn(steward, make_ctx("帮我算储蓄率；另外血压有点高，饮食要注意什么", model))
    goal = health.requests[0].goal
    assert "帮我算储蓄率" not in goal
    assert "[用户原话：给血压偏高者的饮食建议]" in goal


async def test_multi_domain_sections_and_coordination(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "a"), step("s2", "health", "b"))],
        coordinations=["预算 900 元和饮食方案可以一起执行。"],
    )
    _, steward = build(
        tmp_path, model,
        FakeAgent("financial", [product(explanation="餐饮预算 900 元。")]),
        FakeAgent("health", [product(explanation="建议自己做饭。")]),
    )
    result = await turn(steward, make_ctx("预算 900，想减脂", model))
    explanation = result.structured_output["explanation"]
    # The visible text is one thing only: without a fused reply it is the reports themselves.
    assert explanation.startswith("【金融】") and "【健康】" in explanation
    assert result.structured_output["answer"] == ""
    assert "可以一起执行" in result.structured_output["note"]
    assert result.structured_output["sub_function"] == "financial+health"


async def test_coordination_with_invented_number_is_dropped(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "a"), step("s2", "health", "b"))],
        coordinations=["每天控制在 42 元以内。"],  # 42 never appears in the results
    )
    _, steward = build(
        tmp_path, model,
        FakeAgent("financial", [product(explanation="餐饮预算 30 元。")]),
        FakeAgent("health", [product(explanation="建议自己做饭。")]),
    )
    result = await turn(steward, make_ctx("预算 30，想减脂", model))
    assert "42" not in result.structured_output["explanation"]


async def test_dependent_step_runs_after_and_receives_the_value(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "financial", "算餐饮预算"),
        step("s2", "health", "按预算给饮食方案", after=["s1"], pass_from=[{"from_step": "s1", "kind": "constraint", "label": "餐饮预算"}]),
    )])
    financial = FakeAgent("financial", [product(explanation="每天 30 元。")])
    health = FakeAgent("health", [product(explanation="方案如下。")])
    _, steward = build(tmp_path, model, financial, health)

    await turn(steward, make_ctx("预算内减脂", model))
    assert financial.events == ["start", "end"]
    assert "餐饮预算：每天 30 元。" in health.requests[0].goal


async def test_step_failure_does_not_block_the_other_domain(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "a"), step("s2", "health", "b"))],
        coordinations=[""],
    )
    failed = product(
        "fail", "算不出来。", "L0", agent_status=AgentStatus.FAILED,
        issues=[Issue(code=ErrorCode.MODEL_API_ERROR, message="boom", retryable=True)],
    )
    financial = FakeAgent("financial", [failed, failed, failed])
    health = FakeAgent("health", [product(explanation="健康结果。")])
    _, steward = build(tmp_path, model, financial, health)

    result = await turn(steward, make_ctx("两件事", model))
    assert "健康结果。" in result.structured_output["explanation"]
    assert result.status == AgentStatus.SUCCESS


async def test_s5_redo_stops_at_two(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "a"))])
    failed = product(
        "fail", "算不出来。", "L0", agent_status=AgentStatus.FAILED,
        issues=[Issue(code=ErrorCode.MODEL_API_ERROR, message="boom", retryable=True)],
    )
    financial = FakeAgent("financial", [failed, failed, failed, failed])
    _, steward = build(tmp_path, model, financial)

    result = await turn(steward, make_ctx("算点东西", model))
    assert len(financial.requests) == 3  # first try + 2 redos
    assert result.status == AgentStatus.FAILED


async def test_l2_answer_without_risk_notice_gets_one_appended(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "a"))])
    _, steward = build(
        tmp_path, model,
        FakeAgent("financial", [product("success", "建议把权益比例提到 30%。", "L2")]),
    )
    result = await turn(steward, make_ctx("怎么配置", model))
    assert "请结合自身情况谨慎判断" in result.structured_output["explanation"]


async def test_chitchat_is_answered_by_the_steward_and_out_of_scope_still_refuses(tmp_path):
    model = FakeModel(
        routes=[{"intent": "chitchat"}, {"intent": "out_of_scope"}],
        chats=["你好，今天想先处理哪件事？"],
    )
    _, steward = build(tmp_path, model)
    chat = await turn(steward, make_ctx("帮我写首诗", model))
    assert chat.status == AgentStatus.SUCCESS
    assert chat.structured_output["explanation"] == "你好，今天想先处理哪件事？"
    assert chat.usage.model_calls == 2  # route + self-answer
    outside = await turn(steward, make_ctx("帮我看看这份劳动合同", model))
    assert outside.status == AgentStatus.FAILED
    assert "超出" in outside.structured_output["explanation"]


# -- questions -----------------------------------------------------------


FINANCIAL_ASK = [
    {"id": "f1", "label": "月收入", "kind": "number", "field": "monthly_income", "unit": "元", "options": []},
    {
        "id": "q2",
        "label": "第 2 题：年龄？",
        "kind": "single_choice",
        "field": "question_2",
        "options": [{"value": "C", "label": "C. 40–49 岁"}],
    },
]


async def test_financial_need_info_becomes_one_ask(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算配置"))])
    financial = FakeAgent("financial", [needs_input(FINANCIAL_ASK)])
    _, steward = build(tmp_path, model, financial)

    result = await turn(steward, make_ctx("帮我配置", model))
    assert result.status == AgentStatus.NEEDS_INPUT
    ask = result.structured_output["ask"]
    assert [q["id"] for q in ask["questions"]] == ["f1", "q2"]
    assert ask["source"]["kind"] == "questionnaire"
    assert result.clarification.resume_token == ask["ask_id"]
    assert result.structured_output["session"]["pending"][0]["agent_id"] == "financial"


async def test_financial_answers_become_clarification_answers(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算配置"))])
    financial = FakeAgent("financial", [needs_input(FINANCIAL_ASK), product(explanation="配置好了。")])
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我配置", model))
    state = first.structured_output["session"]

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": state},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"f1": 20000, "q2": "C"}},
        ),
    )
    assert second.structured_output["status"] == "success"
    resumed = financial.requests[1]
    assert resumed.clarification_answers == {"monthly_income": 20000, "question_answers": {"f1": 20000, "q2": "C"}}
    assert "第 2 题 C" in resumed.goal
    assert resumed.task_id == financial.requests[0].task_id


async def test_stale_ask_id_asks_again(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算配置"))])
    financial = FakeAgent("financial", [needs_input(FINANCIAL_ASK)])
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我配置", model))

    again = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": "ask_outdated", "answers": {"f1": 1}},
        ),
    )
    assert again.status == AgentStatus.NEEDS_INPUT
    assert again.structured_output["ask"]["ask_id"] == first.structured_output["ask"]["ask_id"]
    assert len(financial.requests) == 1  # nothing was resumed


async def test_cancel_drops_the_pending_question(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算配置")), {"intent": "cancel"}])
    _, steward = build(tmp_path, model, FakeAgent("financial", [needs_input(FINANCIAL_ASK)]))
    first = await turn(steward, make_ctx("帮我配置", model))

    second = await turn(steward, make_ctx("算了", model, constraints={"steward_session": first.structured_output["session"]}))
    assert second.structured_output["status"] == "success"
    assert second.structured_output["session"]["pending"] == []


HEALTH_FIELDS_ASK = [
    {"id": "h1", "label": "weight_kg", "kind": "text", "field": "weight_kg", "options": []},
]


async def test_health_fields_resume_uses_token_and_same_task(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "算 BMI"))])
    health = FakeAgent("health", [needs_input(HEALTH_FIELDS_ASK, missing=["weight_kg"], token="rt1"), product(explanation="BMI 24.2。")])
    _, steward = build(tmp_path, model, None, health)
    first = await turn(steward, make_ctx("算 BMI", model))
    assert first.structured_output["ask"]["source"]["kind"] == "fields"
    question = first.structured_output["ask"]["questions"][0]
    assert question["field"] == "weight_kg" and "体重" in question["label"]

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"h1": 80}},
        ),
    )
    assert second.structured_output["status"] == "success"
    resumed = health.requests[1]
    assert resumed.clarification_answers == {"resume_token": "rt1", "weight_kg": 80}
    assert resumed.task_id == health.requests[0].task_id


async def test_health_consent_requires_explicit_approval(tmp_path):
    consent_ask = product(
        "need_info", "要把档案存下来吗？", "L1",
        clarification={"question": "要把档案存下来吗？", "missing_fields": [], "options": ["确认", "拒绝"], "resume_token": "cid"},
        agent_status=AgentStatus.NEEDS_INPUT,
    )
    model = FakeModel(routes=[plan(step("s1", "health", "存档案"))])
    health = FakeAgent("health", [consent_ask, product(explanation="已保存。"), product(explanation="已保存。")])
    _, steward = build(tmp_path, model, None, health)
    first = await turn(steward, make_ctx("把体重记到档案", model))
    session = first.structured_output["session"]
    ask_id = first.structured_output["ask"]["ask_id"]

    vague = await turn(steward, make_ctx("", model, constraints={"steward_session": session}, answers={"ask_id": ask_id, "answers": {"confirm": "嗯"}}))
    assert vague.status == AgentStatus.SUCCESS
    assert health.requests[1].clarification_answers["approved"] is False

    clear = await turn(steward, make_ctx("", model, constraints={"steward_session": session}, answers={"ask_id": ask_id, "answers": {"confirm": "确认"}}))
    assert clear.structured_output["status"] == "success"
    assert health.requests[2].clarification_answers == {"confirmation_id": "cid", "approved": True}


async def test_health_freeform_ask_starts_a_new_task(tmp_path):
    freeform = product(
        "need_info", "能再说说症状吗？", "L1",
        clarification={"question": "能再说说症状吗？", "missing_fields": [], "options": [], "resume_token": ""},
        data={"questions": ["哪里不舒服？"]},
        agent_status=AgentStatus.NEEDS_INPUT,
    )
    model = FakeModel(routes=[plan(step("s1", "health", "看看症状"))])
    health = FakeAgent("health", [freeform, product(explanation="建议休息。")])
    _, steward = build(tmp_path, model, None, health)
    first = await turn(steward, make_ctx("我不舒服", model))

    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"h1": "头疼两天"}},
        ),
    )
    resumed = health.requests[1]
    assert "头疼两天" in resumed.goal
    assert resumed.task_id != health.requests[0].task_id


async def test_health_freeform_reask_stops_after_two_rounds(tmp_path):
    def freeform():
        return product(
            "need_info", "还无法确定要调用的能力", "L1",
            clarification={
                "question": "请确认要获取哪类健康数据", "missing_fields": [],
                "options": [], "resume_token": "",
            },
            data={"questions": ["请确认获取哪类健康数据"]},
            agent_status=AgentStatus.NEEDS_INPUT,
        )

    model = FakeModel(routes=[plan(step("s1", "health", "获取我的健康数据"))])
    health = FakeAgent("health", [freeform(), freeform()])
    _, steward = build(tmp_path, model, health=health)
    first = await turn(steward, make_ctx("获取我的健康数据", model))
    assert first.structured_output["ask"] is not None
    assert first.structured_output["session"]["freeform_asks"] == 1

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"h1": "手机步数"}},
        ),
    )
    assert second.structured_output["status"] == "fail"
    assert second.structured_output["ask"] is None
    assert "不再继续向你补问信息" in second.structured_output["explanation"]
    assert second.structured_output["session"]["freeform_asks"] == 0

    # A genuinely new user task starts with a fresh re-ask budget.
    health.responses.append(product(explanation="BMI 正常。"))
    model.routes.append(plan(step("s2", "health", "算 BMI")))
    third = await turn(steward, make_ctx("算 BMI", model))
    assert third.structured_output["session"]["freeform_asks"] == 0


async def test_l3_result_goes_first_and_has_no_form(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "看看转账"), step("s2", "health", "算 BMI"))])
    danger = product("safety_confirm", "请立即拨打 120。", "L3", agent_status=AgentStatus.NEEDS_INPUT)
    _, steward = build(tmp_path, model, FakeAgent("financial", [danger]), FakeAgent("health", [product(explanation="BMI 正常。")]))

    result = await turn(steward, make_ctx("我胸痛，顺便算 BMI", model))
    assert result.structured_output["status"] == "safety_confirm"
    explanation = result.structured_output["explanation"]
    assert explanation.index("请立即拨打 120。") < explanation.index("BMI 正常。")
    assert result.structured_output["ask"] is None


async def test_cross_domain_health_pass_needs_consent(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "health", "看体检报告"),
        step("s2", "financial", "配保险预算", after=["s1"], pass_from=[{"from_step": "s1", "kind": "fact", "label": "健康结果"}]),
    )])
    health = FakeAgent("health", [product(explanation="血压偏高。")])
    financial = FakeAgent("financial", [product(explanation="预算建议。")])
    _, steward = build(tmp_path, model, financial, health)

    first = await turn(steward, make_ctx("体检异常，怎么配保险", model))
    assert first.status == AgentStatus.NEEDS_INPUT
    assert ask_kind(first) == "cross_domain_consent"
    assert health.requests == [] and financial.requests == []  # nothing dispatched yet

    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"confirm": "确认"}},
        ),
    )
    assert "血压偏高。" in financial.requests[0].goal


def ask_kind(result: AgentResult) -> str:
    return result.structured_output["ask"]["source"]["kind"]


async def test_cross_domain_pass_is_dropped_when_refused(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "health", "看体检报告"),
        step("s2", "financial", "配保险预算", after=["s1"], pass_from=[{"from_step": "s1", "kind": "fact", "label": "健康结果"}]),
    )])
    health = FakeAgent("health", [product(explanation="血压偏高。")])
    financial = FakeAgent("financial", [product(explanation="预算建议。")])
    _, steward = build(tmp_path, model, financial, health)
    first = await turn(steward, make_ctx("体检异常，怎么配保险", model))

    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"confirm": "拒绝"}},
        ),
    )
    assert "血压偏高" not in financial.requests[0].goal


# -- memory --------------------------------------------------------------


async def test_memory_only_saves_facts_the_user_actually_said(tmp_path):
    model = FakeModel(routes=[
        {"intent": "task", "steps": [step("s1", "financial", "算储蓄")], "mentioned_facts": [
            {"key": "monthly_income", "value": 20000, "quote": "月收入 2 万"},
            {"key": "monthly_expense", "value": 5000, "quote": "每月花 5000"},  # not in the text
        ]},
        plan(step("s1", "financial", "算储蓄")),
    ])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。"), product(explanation="还是 40%。")])
    _, steward = build(tmp_path, model, financial)

    first = await turn(steward, make_ctx("月收入 2 万，帮我算储蓄率", model))
    assert [card["key"] for card in first.structured_output["memory"]["saved"]] == ["monthly_income"]

    await turn(steward, make_ctx("再算一次", model))
    assert financial.requests[1].constraints["profile"] == {"monthly_income": 20000.0}


async def test_memory_autofill_answers_once_without_asking(tmp_path):
    ask = [{"id": "f1", "label": "月收入", "kind": "number", "field": "monthly_income", "options": []}]
    model = FakeModel(routes=[plan(step("s1", "financial", "算储蓄"))])
    financial = FakeAgent("financial", [needs_input(ask), product(explanation="储蓄率 40%。")])
    _, steward = build(tmp_path, model, financial)
    JsonMemoryStore(tmp_path, owner="tester").remember(
        [MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")]
    )

    result = await turn(steward, make_ctx("算储蓄率", model))
    assert result.structured_output["status"] == "success"
    assert len(financial.requests) == 2
    assert financial.requests[1].clarification_answers == {"monthly_income": 20000.0, "question_answers": {"f1": 20000.0}}
    assert [card["key"] for card in result.structured_output["memory"]["used"]] == ["monthly_income"]


async def test_memory_used_is_scoped_to_the_domain_that_ran(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    store.set_domain_state(
        "health", {"fields": {"height_cm": 168, "weight_kg": 60}, "updated_at": "2026-12-01"}
    )
    model = FakeModel(routes=[
        plan(step("s1", "financial", "算储蓄率")),
        plan(step("s1", "health", "算 BMI")),
    ])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    health = FakeAgent("health", [product(explanation="BMI 21.3。")])
    _, steward = build(tmp_path, model, financial, health)

    first = await turn(steward, make_ctx("算储蓄率", model))
    assert {card["key"] for card in first.structured_output["memory"]["used"]} == {"monthly_income"}

    second = await turn(steward, make_ctx("算 BMI", model))
    assert {card["key"] for card in second.structured_output["memory"]["used"]} == {"height_cm", "weight_kg"}


async def test_router_memories_become_chinese_events(tmp_path):
    model = FakeModel(
        routes=[{
            "intent": "chitchat", "steps": [], "answers": {}, "mentioned_facts": [],
            "memories": [
                {"domain": "life", "kind": "event", "text": "用户最近换了工作，并开始每天跑步",
                 "fields": {}, "quote": "最近换工作了，开始每天跑步", "confidence": 0.9},
                {"domain": "health", "kind": "concern", "text": "用户提到最近失眠",
                 "fields": {"height_cm": 168}, "quote": "最近失眠", "confidence": 0.8},
                {"domain": "life", "kind": "event", "text": "用户的朋友也换工作了",
                 "fields": {}, "quote": "我朋友也换工作了", "confidence": 0.9},
                {"domain": "other", "kind": "fact", "text": "用户密码是 123456",
                 "fields": {}, "quote": "密码是 123456", "confidence": 1.0},
                {"domain": "life", "kind": "event", "text": "User changed jobs",
                 "fields": {}, "quote": "最近换工作了", "confidence": 0.9},
            ],
        }],
        chats=["换工作挺好的。"],
    )
    _, steward = build(tmp_path, model)
    await turn(steward, make_ctx("最近换工作了，开始每天跑步，最近失眠", model))

    doc = JsonMemoryStore(tmp_path, owner="tester").load()
    assert [event.text for event in doc.events] == [
        "用户最近换了工作，并开始每天跑步",
        "用户提到最近失眠",
    ]
    assert doc.events[1].fields == {"height_cm": 168}
    assert "密码" not in json.dumps([event.model_dump() for event in doc.events], ensure_ascii=False)


REMEMBER_THIS = "请你记住我的信息：月均到手收入 20000 元，每半月定投 1000 元到纳指"
REMEMBERED = {
    "mentioned_facts": [{"key": "monthly_income", "value": 20000, "quote": "月均到手收入 20000 元"}],
    "memories": [{"domain": "financial", "kind": "commitment", "text": "用户每半月定投 1000 元到纳指",
                  "fields": {"label": "纳指定投", "amount": 1000, "period": "half_month"},
                  "quote": "每半月定投 1000 元到纳指", "confidence": 0.9}],
}


async def test_remember_this_read_as_a_memory_view_still_keeps_what_the_user_said(tmp_path):
    """A "请你记住…" message misrouted to a memory view must not silently drop the content."""
    model = FakeModel(
        routes=[{"intent": "memory", "memory_op": "view", "memory_scope": "all", **REMEMBERED}],
        memory_summaries=["已记住：月收入 20000 元、纳指定投。"],
    )
    _, steward = build(tmp_path, model)
    await turn(steward, make_ctx(REMEMBER_THIS, model))

    doc = JsonMemoryStore(tmp_path, owner="tester").load()
    assert doc.facts["monthly_income"].value == 20000
    assert [event.text for event in doc.events] == ["用户每半月定投 1000 元到纳指"]


async def test_restated_commitment_replaces_the_old_event_instead_of_stacking(tmp_path):
    """Two events for one 纳指定投 would be deducted twice; the router points at the old id."""
    store = JsonMemoryStore(tmp_path, owner="tester")
    old = store.remember_events([MemoryEvent(
        domain="financial", kind="commitment", text="用户每半月定投 1000 元到纳指",
        fields={"label": "纳指定投", "amount": 1000, "period": "half_month"}, quote="每半月定投 1000 元到纳指")])[0]
    model = FakeModel(routes=[{"intent": "chitchat", "memories": [{
        "domain": "financial", "kind": "commitment", "text": "用户每半月投资 1000 元至纳斯达克相关标的",
        "fields": {"label": "纳斯达克定投", "amount": 1000, "period": "half_month"},
        "quote": "每半月投资 1,000 元至纳斯达克相关投资标的", "confidence": 0.9, "replaces": old.id}]}],
        chats=["记下了。"])
    _, steward = build(tmp_path, model)
    await turn(steward, make_ctx("投资计划：每半月投资 1,000 元至纳斯达克相关投资标的", model))

    events = JsonMemoryStore(tmp_path, owner="tester").load().events
    assert [e.fields["label"] for e in events if e.kind == "commitment"] == ["纳斯达克定投"]
    assert "replaces" not in json.dumps([e.model_dump() for e in events], ensure_ascii=False)


async def test_forget_turn_does_not_store_what_it_deletes(tmp_path):
    model = FakeModel(routes=[
        {"intent": "memory", "memory_op": "forget", "memory_key": "monthly_income", **REMEMBERED},
    ])
    _, steward = build(tmp_path, model)
    await turn(steward, make_ctx(REMEMBER_THIS, model))

    doc = JsonMemoryStore(tmp_path, owner="tester").load()
    assert "monthly_income" not in doc.facts and not doc.events


async def test_remember_reply_is_told_exactly_what_was_saved(tmp_path):
    model = FakeModel(routes=[{"intent": "chitchat", **REMEMBERED}], chats=["好的，记下了。"])
    _, steward = build(tmp_path, model)
    await turn(steward, make_ctx(REMEMBER_THIS, model))

    chat = next(r for r in model.requests if CHAT_MARK in r.messages[0].content)
    saved = next(m.content for m in chat.messages if str(m.content).startswith("本轮已写入长期记忆"))
    assert "月收入 20000元" in saved and "用户每半月定投 1000 元到纳指" in saved


def test_memory_text_labels_events_in_chinese():
    from personal_agent.agents.steward.agent import _memory_text

    doc = MemoryDoc(events=[
        MemoryEvent(
            domain="health", kind="event", text="用户身高 168cm、体重 60kg",
            fields={"height_cm": 168, "weight_kg": 60}, at="2026-12-14T09:00:00+08:00",
        )
    ])
    text = _memory_text(doc)
    assert "2026-12-14" in text and "健康" in text and "用户身高" in text
    assert "身高：168" in text and "height_cm" not in text


async def test_memory_view_and_forget(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    model = FakeModel(
        routes=[
            {"intent": "memory", "memory_op": "view"},
            {"intent": "memory", "memory_op": "forget", "memory_key": "monthly_income"},
        ],
        memory_summaries=["你记住的收入是月收入 2 万元。更多历史可以在记忆面板查看。"],
    )
    _, steward = build(tmp_path, model)
    steward.memory = store

    viewed = await turn(steward, make_ctx("你记住了什么", model))
    assert viewed.structured_output["memory"].get("action") is None
    assert "月收入" in viewed.structured_output["explanation"]
    forgotten = await turn(steward, make_ctx("别记我的收入", model))
    assert "已删除" in forgotten.structured_output["explanation"]
    assert store.load().facts == {}


async def test_memory_summary_reads_health_without_writing(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    store.remember_events([MemoryEvent(
        domain="health", kind="fact", text="用户身高 168cm、体重 60kg",
        fields={"height_cm": 168, "weight_kg": 60}, at="2026-12-14T09:00:00+08:00",
    )])
    model = FakeModel(
        routes=[{"intent": "memory", "memory_op": "view", "memory_scope": "all"}],
        memory_summaries=["金融：月收入 2 万元。健康：身高 168cm，最近有步数记录。更多历史可以在记忆面板查看。"],
    )
    health = FakeAgent("health", [product(explanation="健康记录：身高 168cm，最近步数 8000。")])
    _, steward = build(tmp_path, model, health=health)
    steward.memory = store

    result = await turn(steward, make_ctx("把记忆总结一下发给我", model))

    assert result.status == AgentStatus.SUCCESS
    assert "月收入" in result.structured_output["explanation"]
    assert result.structured_output["memory"].get("action") is None
    assert health.requests[0].constraints["readonly"] is True
    assert "[只读汇总]" in health.requests[0].goal
    assert "步数 8000" in model.requests[-1].messages[1].content
    # a summary never writes
    assert set(store.load().facts) == {"monthly_income"}
    assert len(store.load().events) == 1


async def test_health_scoped_memory_summary_omits_financial(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    store.remember_events([MemoryEvent(
        domain="health", kind="fact", text="用户身高 168cm、体重 60kg",
        fields={"height_cm": 168, "weight_kg": 60}, at="2026-12-14T09:00:00+08:00",
    )])
    model = FakeModel(
        routes=[{"intent": "memory", "memory_op": "view", "memory_scope": "health"}],
        memory_summaries=["健康：身高 168cm、体重 60kg。更多历史可以在记忆面板查看。"],
    )
    health = FakeAgent("health", [product(explanation="健康记录：身高 168cm。")])
    _, steward = build(tmp_path, model, health=health)
    steward.memory = store

    await turn(steward, make_ctx("帮我补上健康的记忆", model))

    payload = json.loads(model.requests[-1].messages[1].content)
    assert payload["scope"] == "health"
    assert "月收入" not in payload["memory"]
    assert "身高 168" in payload["memory"]


async def test_declined_facts_are_not_offered_again(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="x")])
    store.forget("monthly_income")
    stored = store.remember([MemoryFact(key="monthly_income", value=30000, quote="y")])
    assert stored == []
    assert store.load().facts == {}


async def test_financial_tables_and_charts_reach_the_steward_output(tmp_path):
    table = {"title": "纳斯达克综合指数 逐日明细", "columns": [{"key": "date", "label": "日期"}], "rows": [{"date": "2026-11-23"}]}
    chart = {"type": "line", "title": "纳指 日收盘", "unit": "点", "series": [{"id": "ixic", "points": [["2026-11-23", 24089.56]]}]}
    model = FakeModel(routes=[plan(step("s1", "financial", "纳指逐日走势"))])
    financial = FakeAgent("financial", [product(explanation="逐日明细见表格。", data={"tables": [table], "charts": [chart]})])
    _, steward = build(tmp_path, model, financial)

    result = await turn(steward, make_ctx("纳指最近一个月每天多少", model))
    output = result.structured_output
    assert output["tables"] == [table]
    assert output["charts"] == [chart]


MEMORY_ASK = [
    {"id": "f1", "label": "月收入", "kind": "number", "field": "monthly_income", "unit": "元"},
    {"id": "f2", "label": "存款", "kind": "number", "field": "liquid_savings", "unit": "元"},
]


async def test_form_answers_are_promoted_to_memory(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "做财务健康诊断"))])
    financial = FakeAgent("financial", [needs_input(MEMORY_ASK), product(explanation="诊断完成。")])
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我做财务健康诊断", model))

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={
                "ask_id": first.structured_output["ask"]["ask_id"],
                "answers": {"f1": "20000", "f2": 150000},
            },
        ),
    )

    store = JsonMemoryStore(tmp_path, owner="tester")
    assert store.load().facts["monthly_income"].value == 20000
    assert store.load().facts["liquid_savings"].value == 150000
    assert store.load().facts["monthly_income"].source == "user_answer"
    assert {card["key"] for card in second.structured_output["memory"]["saved"]} == {
        "monthly_income", "liquid_savings",
    }


async def test_unsuccessful_or_health_answers_are_not_promoted(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "做财务健康诊断"))])
    financial = FakeAgent(
        "financial",
        [needs_input(MEMORY_ASK), product("fail", "算不了。", agent_status=AgentStatus.FAILED)],
    )
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我做财务健康诊断", model))
    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"f1": 20000}},
        ),
    )
    assert JsonMemoryStore(tmp_path, owner="tester").load().facts == {}

    model = FakeModel(routes=[plan(step("s1", "health", "算 BMI"))])
    health = FakeAgent(
        "health",
        [
            needs_input([{"id": "h1", "label": "体重", "kind": "number", "field": "weight_kg"}]),
            product(explanation="BMI 26。"),
        ],
    )
    _, steward = build(tmp_path, model, health=health)
    first = await turn(steward, make_ctx("算 BMI", model))
    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"h1": 80}},
        ),
    )
    assert JsonMemoryStore(tmp_path, owner="tester").load().facts == {}


async def test_typed_answers_on_the_answer_branch_remember_facts(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "做财务健康诊断"))])
    financial = FakeAgent("financial", [needs_input(MEMORY_ASK), product(explanation="诊断完成。")])
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我做财务健康诊断", model))
    state = first.structured_output["session"]
    model.routes.append(
        {
            "intent": "answer",
            "answers": {"f1": 30000},
            "mentioned_facts": [
                {"key": "monthly_income", "value": 30000, "quote": "月收入 3 万"},
            ],
        }
    )

    second = await turn(
        steward,
        make_ctx("我月收入 3 万", model, constraints={"steward_session": state}),
    )

    assert second.structured_output["status"] == "success"
    fact = JsonMemoryStore(tmp_path, owner="tester").load().facts["monthly_income"]
    assert fact.value == 30000 and fact.source == "user_said"


async def test_merged_ask_from_two_domains_can_be_answered(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "诊断"), step("s2", "health", "算 BMI"))]
    )
    financial = FakeAgent("financial", [needs_input(MEMORY_ASK), product(explanation="诊断完成。")])
    health = FakeAgent(
        "health",
        [
            needs_input([{"id": "h1", "label": "体重", "kind": "number", "field": "weight_kg"}]),
            product(explanation="BMI 26。"),
        ],
    )
    _, steward = build(tmp_path, model, financial, health)

    first = await turn(steward, make_ctx("同时看财务和体重", model))
    ask = first.structured_output["ask"]
    assert ask["source"]["agent_id"] == "financial+health"

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": ask["ask_id"], "answers": {"f1": 20000, "h1": 80}},
        ),
    )

    assert second.structured_output["status"] == "success"
    assert len(financial.requests) == 2 and len(health.requests) == 2


async def test_f2_success_is_stored_as_an_insight_not_a_profile_fact(tmp_path):
    diagnosis = {
        "steps": [
            {
                "capability": "F2",
                "status": "success",
                "data": {
                    "income_basis": "monthly",
                    "short_board": ["负债收入比"],
                    "metrics": {
                        "savings_rate": {
                            "key": "savings_rate",
                            "label": "储蓄率",
                            "value": 35.0,
                            "unit": "percent",
                            "rating": "healthy",
                        },
                        "debt_to_income": {
                            "key": "debt_to_income",
                            "label": "负债收入比",
                            "value": 45.0,
                            "unit": "percent",
                            "rating": "watch",
                        },
                    },
                },
            }
        ]
    }
    model = FakeModel(routes=[
        plan(step("s1", "financial", "做财务健康诊断")),
        plan(step("s2", "financial", "看看我还能贷多少")),
    ])
    financial = FakeAgent(
        "financial",
        [product(explanation="诊断完成。", data=diagnosis), product(explanation="可以。")],
    )
    _, steward = build(tmp_path, model, financial)

    first = await turn(steward, make_ctx("帮我做财务健康诊断", model))
    store = JsonMemoryStore(tmp_path, owner="tester")
    summary = store.load().domain_state["financial"]["last_diagnosis"]
    assert summary["short_board"] == ["负债收入比"]
    assert summary["metrics"][0]["value"] == 35.0
    assert first.structured_output["memory"]["insights"]["last_diagnosis"]["at"]
    assert store.load().facts == {}

    await turn(
        steward,
        make_ctx("看看我还能贷多少", model, constraints={"steward_session": first.structured_output["session"]}),
    )
    assert "profile" not in financial.requests[1].constraints


async def test_route_prompt_includes_memory_catalog_and_pending(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    model = FakeModel(routes=[{"intent": "chitchat"}])
    _, steward = build(tmp_path, model)
    steward.memory = store

    await turn(steward, make_ctx("你好", model))
    prompt = model.requests[0].messages[0].content
    assert "月收入" in prompt and "20000" in prompt
    assert "financial" in prompt and "可用能力目录" in prompt
    assert "{{memory}}" not in prompt and "{{catalog}}" not in prompt


async def test_answers_accumulate_across_rounds_before_promotion(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "做财务健康诊断"))])
    financial = FakeAgent(
        "financial",
        [
            needs_input(MEMORY_ASK),
            needs_input([{"id": "f3", "label": "月支出", "kind": "number", "field": "monthly_expense"}]),
            product(explanation="诊断完成。"),
        ],
    )
    _, steward = build(tmp_path, model, financial)
    first = await turn(steward, make_ctx("帮我做财务健康诊断", model))
    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"f1": 20000, "f2": 150000}},
        ),
    )
    assert JsonMemoryStore(tmp_path, owner="tester").load().facts == {}

    await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": second.structured_output["session"]},
            answers={"ask_id": second.structured_output["ask"]["ask_id"], "answers": {"f3": 8000}},
        ),
    )

    facts = JsonMemoryStore(tmp_path, owner="tester").load().facts
    assert facts["monthly_income"].value == 20000
    assert facts["liquid_savings"].value == 150000
    assert facts["monthly_expense"].value == 8000


async def test_steward_model_calls_disable_reasoning(tmp_path):
    model = FakeModel(
        routes=[plan(step("s1", "financial", "诊断"), step("s2", "health", "BMI")), {"intent": "chitchat"}],
        coordinations=["两项都完成了。"],
        chats=["好。"],
    )
    financial = FakeAgent("financial", [product(explanation="诊断完成。")])
    health = FakeAgent("health", [product(explanation="BMI 26。")])
    _, steward = build(tmp_path, model, financial, health)

    await turn(steward, make_ctx("同时看财务和体重", model))
    await turn(steward, make_ctx("你好", model))

    assert model.requests
    assert all(request.params.get("reasoning_effort") == "none" for request in model.requests)


HEALTH_BODY_ASK = [
    {"id": "h1", "label": "身高", "field": "height_cm"},
    {"id": "h2", "label": "体重", "field": "weight_kg"},
]


async def test_health_numeric_answers_are_normalized_and_kept(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "算 BMI"))])
    health = FakeAgent(
        "health",
        [
            needs_input(HEALTH_BODY_ASK, missing=["height_cm", "weight_kg"], token="rt2"),
            product(explanation="按身高 175cm、体重 67kg 计算，你的 BMI 为 21.9，属于正常。"),
        ],
    )
    _, steward = build(tmp_path, model, None, health)

    first = await turn(steward, make_ctx("算一下我的BMI", model))
    questions = {q["field"]: q for q in first.structured_output["ask"]["questions"]}
    assert questions["height_cm"]["kind"] == "number" and questions["height_cm"]["unit"] == "cm"
    assert questions["weight_kg"]["kind"] == "number" and questions["weight_kg"]["unit"] == "kg"

    second = await turn(
        steward,
        make_ctx(
            "", model,
            constraints={"steward_session": first.structured_output["session"]},
            answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"h1": "175CM", "h2": "67KG"}},
        ),
    )
    assert health.requests[1].clarification_answers == {
        "resume_token": "rt2", "height_cm": 175.0, "weight_kg": 67.0,
    }
    fields = JsonMemoryStore(tmp_path, owner="tester").load().domain_state["health"]["fields"]
    assert fields == {"height_cm": 175.0, "weight_kg": 67.0}
    user_lines = [m["text"] for m in second.structured_output["session"]["messages"] if m["role"] == "user"]
    assert any("身高 175" in line and "体重 67" in line for line in user_lines)


async def test_health_memory_reaches_followup_health_goals_only(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.set_domain_state("health", {"fields": {"height_cm": 175.0, "weight_kg": 67.0}})
    model = FakeModel(
        routes=[
            plan(step("s1", "health", "之前胖十斤时的 BMI")),
            plan(step("s2", "financial", "做个预算")),
        ]
    )
    health = FakeAgent("health", [product(explanation="BMI 23.5。")])
    financial = FakeAgent("financial", [product(explanation="预算 900 元。")])
    _, steward = build(tmp_path, model, financial, health)
    steward.memory = store

    await turn(steward, make_ctx("我之前比现在胖10斤，那时候的BMI呢", model))
    assert "[用户提供：" in health.requests[0].goal
    assert "身高 175" in health.requests[0].goal and "体重 67" in health.requests[0].goal

    await turn(steward, make_ctx("帮我做个预算", model))
    assert "身高" not in financial.requests[0].goal and "体重" not in financial.requests[0].goal


async def test_health_memory_can_be_cleared_from_the_drawer(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.set_domain_state("health", {"fields": {"height_cm": 175.0, "weight_kg": 67.0}})
    _, steward = build(tmp_path, FakeModel([]))
    steward.memory = store
    idle = FakeModel([])

    await turn(steward, make_ctx("", idle, constraints={"ui_action": {"action": "forget_health"}}))

    assert store.load().domain_state["health"]["fields"] == {}


async def test_short_confirmation_replays_the_failed_health_task(tmp_path):
    """「现在可以了」after a sync failure must retry the same goal, not start small talk."""
    model = FakeModel(routes=[plan(step("s1", "health", "前一周我的睡眠怎么样"))])
    health = FakeAgent("health", [
        product("fail", "这次需要先同步你的手机数据才能回答，但没同步成功。",
                agent_status=AgentStatus.FAILED),
        product(explanation="上周平均睡眠 7 小时。"),
    ])
    _, steward = build(tmp_path, model, health=health)

    failed = await turn(steward, make_ctx("前一周我的睡眠怎么样", model))
    session = failed.structured_output["session"]
    assert failed.structured_output["status"] == "fail"
    assert session["last_failed"]["domain"] == "health"
    assert session["last_failed"]["goal"] == "前一周我的睡眠怎么样"

    calls_before = len(model.requests)
    retried = await turn(steward, make_ctx("现在可以了", model,
                                          constraints={"steward_session": session}))
    assert retried.structured_output["status"] == "success"
    assert "上周平均睡眠" in retried.structured_output["explanation"]
    assert "前一周我的睡眠怎么样" in health.requests[-1].goal
    assert len(model.requests) == calls_before       # deterministic replay, no router call
    assert retried.structured_output["session"]["last_failed"] is None


async def test_review_followup_reuses_last_health_query(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "前一周我的睡眠质量怎么样")),
                             plan(step("s1", "health", "这睡眠ok吗"))])
    health = FakeAgent("health", [
        product(explanation="只有 2 天有记录：12-03 睡 7小时37分，12-05 睡 4小时29分。",
                data={"available_days": ["2026-12-03", "2026-12-05"],
                      "missing_days": ["2026-12-01"],
                      "inferred_summary": "只能就已有记录的日子做描述性说明",
                      "coverage_by_day": {"2026-12-03": {}, "2026-12-05": {}}}),
        product(explanation="从这两天看，12-03 尚可，12-05 明显偏短。"),
    ])
    _, steward = build(tmp_path, model, health=health)
    first = await turn(steward, make_ctx("前一周我的睡眠质量怎么样", model))
    session = first.structured_output["session"]
    assert session["last_health_query"]["start"] == "2026-12-03"
    assert session["last_health_query"]["answer"]
    second = await turn(steward, make_ctx("这睡眠ok吗", model,
                                          constraints={"steward_session": session}))
    assert second.structured_output["status"] == "success"
    assert "[已知健康数据：" in health.requests[-1].goal
    assert "inferred_summary" in health.requests[-1].goal


async def test_chitchat_sees_recent_history(tmp_path):
    model = FakeModel(routes=[{"intent": "chitchat"}], chats=["好的，我记着呢。"])
    _, steward = build(tmp_path, model)
    session = {"messages": [{"role": "user", "domain": "health", "text": "昨天我的睡眠怎么样"},
                            {"role": "steward", "domain": "health", "text": "没找到有效记录"}]}
    done = await turn(steward, make_ctx("嗯", model, constraints={"steward_session": session}))
    assert done.structured_output["explanation"] == "好的，我记着呢。"
    assert "昨天我的睡眠怎么样" in model.requests[-1].messages[-2].content


RISK_ASSESSMENT_DATA = {
    "steps": [{
        "capability": "F5",
        "status": "need_info",
        "data": {
            "assessment": {"level": "balanced", "level_cn": "平衡型", "total_score": 24,
                           "assessed_at": "2026-12-08", "expires_on": "2027-12-08"},
            "state": {"answers": {"1": "B", "2": "E", "3": "C"}},
        },
    }]
}


async def test_completed_risk_assessment_is_remembered_and_reused(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "我有 20 万闲钱怎么理财")),
                              plan(step("s1", "financial", "我有 20 万闲钱怎么理财"))])
    financial = FakeAgent("financial", [product(data=RISK_ASSESSMENT_DATA), product(explanation="配置如下。")])
    _, steward = build(tmp_path, model, financial=financial)

    await turn(steward, make_ctx("我有 20 万闲钱怎么理财", model))
    store = JsonMemoryStore(tmp_path, owner="tester")
    saved = store.load().domain_state["financial"]["risk_assessment"]
    assert saved["level"] == "balanced" and saved["score"] == 24
    assert saved["level_cn"] == "平衡型" and saved["answers"] == {"1": "B", "2": "E", "3": "C"}

    await turn(steward, make_ctx("我有 20 万闲钱怎么理财", model))
    seeded = financial.requests[1].constraints["risk_assessment"]
    assert seeded["level"] == "balanced" and seeded["assessed_at"] == "2026-12-08"
    assert seeded["answers"] == {"1": "B", "2": "E", "3": "C"}


async def test_risk_assessment_can_be_cleared_from_the_drawer(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.set_domain_state("financial", {"risk_assessment": {"level": "balanced", "assessed_at": "2026-12-08"}})
    model = FakeModel()
    _, steward = build(tmp_path, model, financial=FakeAgent("financial", []))

    await turn(steward, make_ctx("", model, constraints={"ui_action": {"action": "forget_risk"}}))
    assert store.load().domain_state["financial"]["risk_assessment"] is None


def test_history_text_keeps_the_whole_window_verbatim():
    from personal_agent.agents.steward.agent import _history_text
    from personal_agent.agents.steward.models import SessionState

    session = SessionState()
    for index in range(45):
        session.remember("user", f"第 {index} 轮问题")
        session.remember("steward", f"第 {index} 轮回答")

    assert len(session.messages) == 90
    assert not session.history_digest
    text = _history_text(session)
    assert "[更早对话摘要]" not in text
    assert "第 0 轮问题" in text and "第 44 轮回答" in text


async def test_one_hundred_messages_are_summarized_once_and_the_window_resets(tmp_path):
    from personal_agent.agents.steward.models import SessionState

    model = FakeModel(
        routes=[{"intent": "chitchat"}], chats=["在。"],
        summaries=["用户在做财务规划；已确认月收入 15000 元。"],
    )
    _, steward = build(tmp_path, model)
    session = SessionState()
    for index in range(50):
        session.remember("user", f"第 {index} 轮问题")
        session.remember("steward", f"第 {index} 轮回答")

    result = await turn(steward, make_ctx(
        "继续", model, constraints={"steward_session": session.model_dump(mode="json")},
    ))
    out = result.structured_output["session"]
    assert out["history_summary"] == "用户在做财务规划；已确认月收入 15000 元。"
    assert len(out["messages"]) == 2  # only the turn that triggered the summary remains

    summaries = [r for r in model.requests if SUMMARY_MARK in r.messages[0].content]
    assert len(summaries) == 1
    route = next(r for r in model.requests if ROUTE_MARK in r.messages[0].content)
    assert "用户在做财务规划" in route.messages[0].content


def test_health_symptom_fields_are_asked_in_chinese():
    from personal_agent.agents.steward.adapters import _health_question

    labels = [_health_question(f"h{i}", f).label for i, f in enumerate(["symptoms", "duration", "accompanying"])]
    assert labels == ["哪里不舒服", "持续多久", "其他伴随症状"]


def test_risk_assessment_line_surfaces_the_saved_level():
    from personal_agent.agents.steward.agent import _risk_assessment_line

    view = {"domain_state": {"financial": {"risk_assessment": {
        "level": "balanced", "level_cn": "平衡型",
        "assessed_at": "2026-12-08", "expires_on": "2027-12-08",
    }}}}
    assert _risk_assessment_line(view) == "风险测评：平衡型（2026-12-08，有效期至 2027-12-08）"
    assert _risk_assessment_line({"domain_state": {}}) == ""


async def test_chitchat_sees_the_long_term_memory(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.set_domain_state("financial", {"risk_assessment": {
        "level": "balanced", "level_cn": "平衡型",
        "assessed_at": "2026-12-08", "expires_on": "2027-12-08",
    }})
    model = FakeModel(routes=[{"intent": "chitchat"}], chats=["你是平衡型。"])
    _, steward = build(tmp_path, model)
    result = await turn(steward, make_ctx("我的风险等级是什么", model))

    chat = next(r for r in model.requests if CHAT_MARK in r.messages[0].content)
    joined = "\n".join(m.content or "" for m in chat.messages if isinstance(m.content, str))
    assert "已记录的长期记忆" in joined and "平衡型" in joined
    assert result.structured_output["memory"]["risk_assessment"] == (
        "风险测评：平衡型（2026-12-08，有效期至 2027-12-08）"
    )


def test_a_blocked_child_is_not_re_run():
    from types import SimpleNamespace

    from personal_agent.agents.steward import review
    from personal_agent.contracts.agent import AgentStatus

    blocked = SimpleNamespace(status=AgentStatus.BLOCKED, structured_output=None, summary="预算已耗尽", issues=[])
    assert review.check(blocked, "health")[0] is False


def test_health_ask_uses_field_specs_from_the_health_agent():
    from personal_agent.agents.steward import adapters
    from personal_agent.agents.steward.models import PendingAsk, PlanStep
    from personal_agent.contracts.agent import ClarificationRequest

    result = AgentResult(
        status=AgentStatus.NEEDS_INPUT,
        trace_id="t",
        structured_output={"data": {"field_specs": {
            "venue": {"label": "运动场地", "kind": "single_choice", "options": [
                {"value": "home", "label": "居家"}, {"value": "gym", "label": "健身房"}]},
            "sessions_per_week": {"label": "每周运动次数", "kind": "number", "unit": "次/周"},
        }}},
        clarification=ClarificationRequest(
            question="q", missing_fields=["venue", "sessions_per_week"], resume_token="tok"
        ),
    )
    step = PlanStep(id="s1", domain="health", goal="g")
    pending, ask = adapters.classify_needs_input("health", result, step, "task")
    venue, sessions = ask.questions
    assert venue.label == "运动场地" and venue.kind == "single_choice"
    assert [o.label for o in venue.options] == ["居家", "健身房"]
    assert sessions.kind == "number" and sessions.unit == "次/周"
    _, clar = adapters.answers_to_resume(pending, {venue.id: "gym", sessions.id: "3"})
    assert clar["venue"] == "gym" and clar["sessions_per_week"] == 3
    assert isinstance(pending, PendingAsk)


def _events_store(tmp_path: Path) -> JsonMemoryStore:
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember_events([
        MemoryEvent(id="ev-goal", domain="financial", kind="goal", text="现金储蓄目标每月8000元，可上下浮动10%",
                    quote="储蓄目标每月8000", at="2026-12-01T10:00:00"),
        MemoryEvent(id="ev-kid", domain="life", kind="event", text="孩子明年上小学",
                    quote="孩子明年上小学", at="2026-12-02T10:00:00"),
        MemoryEvent(id="ev-bp", domain="health", kind="event", text="用户最近血压有点高",
                    quote="血压有点高", at="2026-12-03T10:00:00"),
    ])
    return store


async def test_steward_hands_over_remembered_events_not_router_copies(tmp_path):
    _events_store(tmp_path)
    model = FakeModel(routes=[plan(
        step("s1", "financial", "判断能否负担课程", memory_refs=["ev-kid", "ev-missing"]),
        step("s2", "health", "评估是否适合课程", user_text="适合上课吗"),
    )], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="可以负担。")])
    health = FakeAgent("health", [product(explanation="适合。")])
    _, steward = build(tmp_path, model, financial, health)

    result = await turn(steward, make_ctx("按我的计划买得起吗？适合上课吗", model))
    fin_goal, health_goal = financial.requests[0].goal, health.requests[0].goal
    assert "现金储蓄目标每月8000元" in fin_goal  # same-domain baseline, no ref needed
    assert "孩子明年上小学" in fin_goal  # cross-domain via ref
    assert "血压" not in fin_goal  # health never crosses without consent
    assert "用户最近血压有点高" in health_goal and "储蓄目标" not in health_goal
    used = {card["key"] for card in result.structured_output["memory"]["used"]}
    assert {"ev-goal", "ev-kid", "ev-bp"} <= used
    route_prompt = model.requests[0].messages[0].content
    assert "#ev-goal" in route_prompt


async def test_referencing_a_health_event_from_finance_needs_consent(tmp_path):
    _events_store(tmp_path)
    model = FakeModel(routes=[plan(step("s1", "financial", "配保险预算", memory_refs=["ev-bp"]))])
    financial = FakeAgent("financial", [product(explanation="预算建议。")])
    _, steward = build(tmp_path, model, financial)

    first = await turn(steward, make_ctx("按我的身体情况配保险预算", model))
    assert ask_kind(first) == "cross_domain_consent" and financial.requests == []
    await turn(steward, make_ctx(
        "", model,
        constraints={"steward_session": first.structured_output["session"]},
        answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"confirm": "确认"}},
    ))
    assert "用户最近血压有点高" in financial.requests[0].goal


async def test_resumed_task_keeps_its_memory(tmp_path):
    _events_store(tmp_path)
    model = FakeModel(routes=[plan(step("s1", "financial", "判断能否负担", memory_refs=["ev-kid"]))])
    financial = FakeAgent("financial", [
        needs_input([{"id": "q1", "field": "monthly_income", "label": "月收入", "kind": "number"}]),
        product(explanation="可以负担。"),
    ])
    _, steward = build(tmp_path, model, financial)

    first = await turn(steward, make_ctx("买得起吗", model))
    await turn(steward, make_ctx(
        "", model,
        constraints={"steward_session": first.structured_output["session"]},
        answers={"ask_id": first.structured_output["ask"]["ask_id"], "answers": {"q1": 20000}},
    ))
    assert "孩子明年上小学" in financial.requests[1].goal
    assert "现金储蓄目标每月8000元" in financial.requests[1].goal


async def test_router_retries_when_a_quote_is_not_in_the_message(tmp_path):
    model = FakeModel(routes=[
        plan(step("s1", "financial", "算储蓄率", user_text="帮我算储蓄率吧"),
             step("s2", "health", "血压饮食", user_text="血压高吃什么")),
        plan(step("s1", "financial", "算储蓄率", user_text="算下储蓄率"),
             step("s2", "health", "血压饮食", user_text="血压高吃什么")),
    ], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    health = FakeAgent("health", [product(explanation="少盐。")])
    _, steward = build(tmp_path, model, financial, health)

    await turn(steward, make_ctx("算下储蓄率，血压高吃什么", model))
    routes = [r for r in model.requests if ROUTE_MARK in r.messages[0].content]
    assert len(routes) == 2
    assert "user_text" in routes[1].messages[-1].content
    assert "[用户原话：血压高吃什么]" in health.requests[0].goal


async def test_unassigned_image_goes_to_every_step(tmp_path):
    model = FakeModel(routes=[plan(
        step("s1", "financial", "判断能否负担"),
        step("s2", "health", "评估是否适合"),
    )], coordinations=[""])
    financial = FakeAgent("financial", [product(explanation="可以负担。")])
    health = FakeAgent("health", [product(explanation="适合。")])
    _, steward = build(tmp_path, model, financial, health)
    store = InMemoryMediaStore()
    ref = store.put(b"poster-bytes", "image/png", source="user")
    store.policy.grant("steward", [ref.media_id])

    await turn(steward, make_ctx(
        "这个课怎么样", model, inputs=[MediaPart(kind="media", media=ref)],
        media_scope=[ref.media_id], media=store,
    ))
    assert financial.requests[0].media_scope == [ref.media_id]
    assert health.requests[0].media_scope == [ref.media_id]


async def test_a_field_is_never_asked_on_a_third_card(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "做运动计划"))])
    venue = [{"id": "h1", "field": "venue"}]
    health = FakeAgent("health", [needs_input(venue, token="t1"), needs_input(venue, token="t2"),
                                  needs_input(venue, token="t3")])
    _, steward = build(tmp_path, model, health=health)

    result = await turn(steward, make_ctx("给我做个运动计划", model))
    for _ in range(2):
        assert result.structured_output["ask"] is not None
        result = await turn(steward, make_ctx(
            "", model,
            constraints={"steward_session": result.structured_output["session"]},
            answers={"ask_id": result.structured_output["ask"]["ask_id"],
                     "answers": {result.structured_output["ask"]["questions"][0]["id"]: "随便"}},
        ))
    assert result.structured_output["ask"] is None
    assert "不再追问" in result.structured_output["explanation"]


async def test_coordination_prose_outside_the_json_never_reaches_the_user(tmp_path):
    class ProseModel(FakeModel):
        async def complete(self, request):
            if COORD_MARK in (request.messages[0].content if request.messages else ""):
                self.requests.append(request)
                return ModelResponse(content="两段结果互不相关，按要求只输出空字符串。", model="fake",
                                     usage=Usage(model_calls=1))
            return await super().complete(request)

    model = ProseModel(routes=[plan(step("s1", "financial", "算储蓄率"), step("s2", "health", "算 BMI"))])
    financial = FakeAgent("financial", [product(explanation="储蓄率 40%。")])
    health = FakeAgent("health", [product(explanation="BMI 21.3。")])
    _, steward = build(tmp_path, model, financial, health)

    result = await turn(steward, make_ctx("算储蓄率和 BMI", model))
    assert "空字符串" not in result.structured_output["explanation"]


async def test_multi_domain_output_keeps_the_note_apart_for_columns(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "financial", "算预算"), step("s2", "health", "饮食建议"))],
                      coordinations=["预算 900 元和饮食方案可以一起执行。"])
    financial = FakeAgent("financial", [product(explanation="预算 900 元。")])
    health = FakeAgent("health", [product(explanation="少油少盐。")])
    _, steward = build(tmp_path, model, financial, health)

    out = (await turn(steward, make_ctx("预算和饮食", model))).structured_output
    assert [s["title"] for s in out["sections"]] == ["金融", "健康"]
    assert out["note"] == "预算 900 元和饮食方案可以一起执行。"
    # Each report keeps its own section; the visible text is the reply, not the two reports.
    assert [s["text"] for s in out["sections"]] == ["预算 900 元。", "少油少盐。"]
    assert "【健康】" not in out["explanation"] or out["answer"] == ""


async def test_chitchat_still_stores_numbers_the_user_asks_to_remember(tmp_path):
    model = FakeModel(
        routes=[{"intent": "chitchat", "steps": [], "answers": {},
                 "mentioned_facts": [{"key": "monthly_income", "value": 20000, "quote": "月收入 2 万"}],
                 "memories": []}],
        chats=["好的，记住了。"],
    )
    _, steward = build(tmp_path, model)
    result = await turn(steward, make_ctx("记住：我月收入 2 万", model))
    assert result.status == AgentStatus.SUCCESS
    doc = JsonMemoryStore(tmp_path, owner="tester").load()
    assert doc.facts["monthly_income"].value == 20000
    assert [c["key"] for c in result.structured_output["memory"]["saved"]] == ["monthly_income"]


async def test_remembered_commitment_reaches_the_financial_agent_as_data(tmp_path):
    store = JsonMemoryStore(tmp_path, owner="tester")
    store.remember_events([MemoryEvent(
        domain="financial", kind="commitment", text="用户每半月定投 1000 元到纳指",
        fields={"label": "纳指定投", "amount_monthly": 2000},
        quote="每半月定投 1000 元到纳指", at="2026-12-14T09:00:00",
    )])
    model = FakeModel(routes=[plan(step("s1", "financial", "判断买不买得起"))])
    financial = FakeAgent("financial", [product(explanation="可以负担。")])
    _, steward = build(tmp_path, model, financial)

    await turn(steward, make_ctx("买得起吗", model))
    assert financial.requests[0].constraints["committed_monthly"] == [
        {"label": "纳指定投", "amount": 2000}
    ]


def test_commitment_memory_keeps_structured_amount(tmp_path):
    from personal_agent.agents.steward.adapters import memory_events
    from personal_agent.agents.steward.models import RouteDecision

    decision = RouteDecision.model_validate({
        "intent": "chitchat", "steps": [], "answers": {}, "mentioned_facts": [],
        "memories": [{"domain": "financial", "kind": "commitment", "text": "用户每半月定投 1000 元到纳指",
                      "fields": {"label": "纳指定投", "amount_monthly": 2000},
                      "quote": "每半月定投 1000 元到纳指", "confidence": 0.95}],
    })
    events = memory_events(decision, "我每半月定投 1000 元到纳指")
    assert events[0].kind == "commitment"
    assert events[0].fields["amount_monthly"] == 2000
    assert events[0].fields["label"] == "纳指定投"


def test_commitment_amount_is_monthized_in_code():
    from personal_agent.agents.steward.agent import _commitments

    half = MemoryEvent(domain="financial", kind="commitment", text="每半月定投 1000",
                       fields={"label": "纳指定投", "amount": 1000, "period": "half_month"})
    year = MemoryEvent(domain="financial", kind="commitment", text="年缴保费 12000",
                       fields={"label": "重疾险", "amount": 12000, "period": "year"})
    month = MemoryEvent(domain="financial", kind="commitment", text="房租 3000",
                        fields={"label": "房租", "amount": 3000, "period": "month"})
    goal = MemoryEvent(domain="financial", kind="goal", text="每月存 8000 元",
                       fields={"amount": 8000, "period": "month"})  # a goal is not money spent
    items = {item["label"]: item["amount"] for item in _commitments([half, year, month, goal])}
    assert items == {"纳指定投": 2000.0, "重疾险": 1000.0, "房租": 3000.0}


async def test_approximate_number_is_remembered_with_the_stated_value(tmp_path):
    model = FakeModel(
        routes=[{"intent": "chitchat", "steps": [], "answers": {},
                 "mentioned_facts": [
                     {"key": "monthly_income", "value": 20000, "quote": "每月2w的收入"},
                     {"key": "monthly_surplus", "value": 10000, "quote": "月盈余1w左右", "approx": True}],
                 "memories": []}],
        chats=["好的，记下了。"],
    )
    _, steward = build(tmp_path, model)
    result = await turn(steward, make_ctx("我每月2w的收入，月盈余1w左右", model))
    doc = JsonMemoryStore(tmp_path, owner="tester").load()
    assert doc.facts["monthly_surplus"].value == 10000
    assert doc.facts["monthly_surplus"].approx is True
    assert doc.facts["monthly_income"].approx is False
    cards = {c["key"]: c for c in result.structured_output["memory"]["saved"]}
    assert cards["monthly_surplus"]["approx"] is True


async def test_multi_domain_reply_is_one_answer_and_the_reports_stay_as_process(tmp_path):
    """The user gets a reply, not two reports: sections/note stay for the process view."""
    reply = "建议先买一个月试课：BMI 21.3 属于正常，每月结余 7400 元也没超出储蓄目标。先测血压，避开 BODYCOMBAT。"
    model = FakeModel(
        routes=[plan(step("s1", "financial", "算预算"), step("s2", "health", "给建议"))],
        coordinations=["两边都指向先试一个月。"], answers=[reply],
    )
    _, steward = build(tmp_path, model,
                       FakeAgent("financial", [product(explanation="每月结余 7400 元。")]),
                       FakeAgent("health", [product(explanation="BMI 21.3，正常。")]))
    out = (await turn(steward, make_ctx("适不适合先买一个月", model))).structured_output

    assert out["explanation"] == reply and out["answer"] == reply
    assert "【金融】" not in out["explanation"] and "健康侧" not in out["answer"]
    # the material the answer was built from is still there for the folded process view
    assert [s["title"] for s in out["sections"]] == ["金融", "健康"]
    assert out["note"] == "两边都指向先试一个月。"


async def test_numbered_fused_answer_is_kept_and_the_reports_ride_along(tmp_path):
    """ "1. 2. 3." are list markers, not claimed numbers; the unaired reports stay in `reports`."""
    reply = "建议先买一个月。\n1. BMI 21.3 属于正常。\n2. 每月结余 7400 元。\n3. 先测血压。"
    model = FakeModel(
        routes=[plan(step("s1", "financial", "算预算"), step("s2", "health", "给建议"))],
        answers=[reply],
    )
    _, steward = build(tmp_path, model,
                       FakeAgent("financial", [product(explanation="每月结余 7400 元。")]),
                       FakeAgent("health", [product(explanation="BMI 21.3，正常。")]))
    out = (await turn(steward, make_ctx("适不适合先买一个月", model))).structured_output

    assert out["explanation"] == reply and out["answer"] == reply
    # The reports the reply was fused from stay available as the folded process material.
    assert [s["title"] for s in out["sections"]] == ["金融", "健康"]


async def test_single_domain_keeps_its_own_text_and_needs_no_fusion_call(tmp_path):
    model = FakeModel(routes=[plan(step("s1", "health", "算 BMI"))])
    _, steward = build(tmp_path, model, FakeAgent("health", [product(explanation="BMI 21.3，正常。")]))
    out = (await turn(steward, make_ctx("我 BMI 多少", model))).structured_output

    assert out["answer"] == "" and out["explanation"] == "BMI 21.3，正常。"
    assert not any(ANSWER_MARK in r.messages[0].content for r in model.requests)


async def test_the_answer_streams_and_an_invented_number_retracts_it(tmp_path):
    deltas: list[str] = []
    model = FakeModel(
        routes=[plan(step("s1", "financial", "算预算"), step("s2", "health", "给建议"))],
        answers=["每月能省 99999 元，建议先买。"],
    )
    _, steward = build(tmp_path, model,
                       FakeAgent("financial", [product(explanation="每月结余 7400 元。")]),
                       FakeAgent("health", [product(explanation="BMI 21.3。")]))
    ctx = make_ctx("适不适合", model)
    ctx.stream = deltas.append
    out = (await turn(steward, ctx)).structured_output

    assert deltas and "99999" in "".join(deltas)  # streamed as written
    assert deltas[-1] == ""  # ...then retracted: the UI drops what it showed
    assert "99999" not in out["explanation"] and out["answer"] == ""
    assert "【金融】" in out["explanation"]  # falls back to the reports


def test_goal_text_does_not_repeat_the_user_words():
    from types import SimpleNamespace

    from personal_agent.agents.steward.agent import _goal_text

    request = SimpleNamespace(goal="适不适合先买一个月", inputs=[
        SimpleNamespace(kind="text", text="适不适合先买一个月"),
        SimpleNamespace(kind="text", text="课程 600 元一个月"),
        SimpleNamespace(kind="image", text=None),
    ])
    assert _goal_text(request) == "适不适合先买一个月\n课程 600 元一个月"
