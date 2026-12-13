import base64
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from conftest import ScreeningModel

from personal_agent.agents.health.agent import HealthAgent
from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.model_adapter import TokenlinkHealthClient
from personal_agent.agents.health.schemas import HealthAbilityResult, HealthAction, MediaExtraction
from personal_agent.agents.health.service import HealthService, combine
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.contracts.agent import AgentRequest, AgentStatus, Budget, Usage
from personal_agent.contracts.media import MediaRef
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import ModelResponse


class Model(ScreeningModel):
    def __init__(self, action, *, emergency=False):
        self.action = action
        self.emergency = emergency
        self.calls = 0

    async def complete_inner(self, request):
        self.calls += 1
        assert request.role == "sub_agent"
        return ModelResponse(
            content=json.dumps(self.action),
            model="synthetic-hy4-flash",
            usage=Usage(model_calls=1, input_tokens=10, output_tokens=10),
        )

    async def complete(self, request):
        if self.emergency and request.messages[0].content.startswith("你是一个健康助手的请求审核器"):
            self.emergency_seen = True
            from personal_agent.contracts.agent import Usage as U

            return ModelResponse(
                content=json.dumps({"emergency": True, "emergency_code": "chest"}),
                model="synthetic",
                usage=U(model_calls=1, input_tokens=10, output_tokens=10),
            )
        return await super().complete(request)


class Tracer:
    def __init__(self):
        self.events = []

    @asynccontextmanager
    async def span(self, name, **kwargs):
        yield "synthetic-span"

    def emit(self, event_type, payload=None):
        self.events.append((event_type, payload))


@pytest.fixture
def context(tmp_path):
    return HealthContext(
        "synthetic-owner", "task", store=SQLiteHealthStore(tmp_path / "health.db", os.urandom(32))
    )


async def test_model_dispatch_and_invalid_action(context):
    context.model = Model(
        {
            "tool": "health.calculate_body_metrics",
            "arguments": {"metrics": ["bmi"], "height_cm": 175, "weight_kg": 80},
        }
    )
    context.allow_model_data = True
    result = await HealthService().run_goal(context, "帮我算BMI")
    assert result.data["bmi"] == 26.1
    context.model = Model(
        {"tool": "health.manage_profile", "arguments": {"confirmation_id": "fake"}}
    )
    with pytest.raises(HealthError):
        await HealthService().run_goal(context, "保存")


async def test_multi_question_plan_returns_all_completed_results(context):
    context.allow_model_data = True
    context.model = Model({"actions": [
        {"tool": "health.calculate_body_metrics", "arguments": {
            "metrics": ["bmi"], "height_cm": 175, "weight_kg": 80}},
        {"tool": "health.manage_profile", "arguments": {"operation": "read"}},
    ]})
    result = await HealthService().run_goal(context, "算BMI，并查看档案")
    assert len(result.data["steps"]) == 2
    assert result.data["steps"][0]["data"]["bmi"] == 26.1
    assert result.data["unprocessed_tasks"] == 0


async def test_null_confirmation_id_from_a_plan_is_not_a_forgery(context):
    context.allow_model_data = True
    context.model = Model({
        "tool": "health.manage_profile",
        "arguments": {"operation": "read", "confirmation_id": None},
    })
    result = await HealthService().run_goal(context, "查看我的健康档案")
    assert result.data["operation"] == "read"


async def test_multi_plan_drops_another_domains_out_of_scope_action(context):
    context.allow_model_data = True
    context.model = Model({"actions": [
        {"tool": "health.out_of_scope", "arguments": {"reason": "理财不属于健康"}},
        {"tool": "health.calculate_body_metrics", "arguments": {
            "metrics": ["bmi"], "height_cm": 175, "weight_kg": 80}},
    ]})

    result = await HealthService().run_goal(
        context, "算BMI\n[用户原话：帮我算储蓄率；算BMI]"
    )
    assert result.data["bmi"] == 26.1


async def test_combination_action_can_share_a_multi_task_plan(context):
    context.allow_model_data = True
    context.model = Model({"actions": [
        {"tool": "health.k4", "arguments": {"symptoms": "头痛", "duration": "两天"}},
        {"tool": "health.calculate_body_metrics", "arguments": {
            "metrics": ["bmi"], "height_cm": 175, "weight_kg": 80}},
    ]})

    result = await HealthService().run_goal(context, "头痛两天，顺便算BMI")
    assert result.data["steps"][0]["sub_function"] == "K4"


async def test_multi_plan_stops_at_missing_fields_and_preserves_resume(context):
    context.allow_model_data = True
    context.model = Model({"actions": [
        {"tool": "health.calculate_body_metrics", "arguments": {"metrics": ["bmi"]}},
        {"tool": "health.manage_profile", "arguments": {"operation": "read"}},
    ]})
    result = await HealthService().run_goal(context, "算BMI，并查看档案")
    assert result.status == "need_info"
    assert result.data["unprocessed_tasks"] == 1
    assert result.data["resume_token"]


@pytest.mark.parametrize("actions", [
    [{"tool": "health.manage_profile", "arguments": {"operation": "preview", "patch": {"weight_kg": 70}}},
     {"tool": "health.calculate_body_metrics", "arguments": {}}],
    [{"tool": "health.manage_profile", "arguments": {"confirmation_id": "forged"}}],
    [{"tool": "health.calculate_body_metrics", "arguments": {}}] * 4,
    [],
])
async def test_invalid_multi_plans_do_not_execute_any_actions(context, actions):
    context.allow_model_data = True
    context.model = Model({"actions": actions})
    service = HealthService()
    with pytest.raises(HealthError):
        await service.run_goal(context, "处理多个健康问题")
    assert context.profile()[0] == {}
    assert context.steps_used == 2  # request screening + the rejected plan


async def test_model_data_consent_and_safety_shortcut(context):
    context.model = Model({})
    with pytest.raises(HealthError):
        await HealthService().run_goal(context, "算热量")
    # Screening is a model call: without data authorisation nothing is judged, not even an
    # emergency, so the user gets an error instead of an unverified verdict.
    with pytest.raises(HealthError):
        await HealthService().run_goal(context, "胸口疼，冷汗，半小时了")
    context.allow_model_data = True
    context.model = Model({}, emergency=True)
    result = await HealthService().run_goal(context, "胸口疼，冷汗，半小时了")
    assert result.safety_level == "L3" and result.data["red_flag"] == "chest"
    assert context.model.calls == 0  # an emergency verdict never reaches the planner


async def test_k2_pipeline(context):
    service = HealthService()
    result = await service.execute(
        context,
        HealthAction(
            tool="health.k2",
            arguments={
                "profile": {
                    "sex": "male",
                    "age": 28,
                    "height_cm": 175,
                    "weight_kg": 80,
                    "activity": "light",
                    "allergies": ["海鲜"],
                    "exercise_limits": ["膝伤"],
                },
                "exercise": {"sessions_per_week": 3, "minutes_per_session": 40, "venue": "home"},
                "budget_yuan": 30,
            },
        ),
    )
    assert result.status == "success"
    assert [x["tool"] for x in service.trace] == [
        "health.k2",
        "health.manage_profile",
        "health.calculate_body_metrics",
        "health.manage_diet",
        "health.generate_exercise_plan",
    ]
    assert result.data["steps"][1]["data"]["target_kcal"] == 1918
    assert context.store.read_profile(context.owner) == ({}, 0)


async def test_k2_restricted_plan_still_offers_confirmable_draft(context):
    """A BMI-restricted K2 must not ask for consent without a usable confirm token."""
    service = HealthService()
    result = await service.execute(
        context,
        HealthAction(
            tool="health.k2",
            arguments={"profile": {"height_cm": 168.0, "weight_kg": 52.0}, "budget_yuan": 900},
        ),
    )
    assert "草稿" in result.explanation
    token = result.data.get("confirmation_id")
    assert token and token == result.data.get("profile_confirmation_id")
    pending = context.confirmations.peek(token, context)
    assert pending.purpose == "profile"
    assert pending.action == {"tool": "health.manage_profile",
                              "arguments": {"operation": "commit"}}
    assert context.store.read_profile(context.owner) == ({}, 0)


async def test_k2_child_stops(context):
    service = HealthService()
    result = await service.execute(
        context, HealthAction(tool="health.k2", arguments={"profile": {"age": 14}})
    )
    assert result.safety_level == "L2"
    assert "health.manage_diet" not in [x["tool"] for x in service.trace]


async def test_auto_profile_writes_new_fields_without_confirmation(context):
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "patch": {"height_cm": 168, "weight_kg": 60}},
        ),
    )
    assert result.status == "success" and result.data["auto_saved"] is True
    profile, version = context.store.read_profile(context.owner)
    assert (profile["height_cm"], profile["weight_kg"], version) == (168.0, 60.0, 1)


async def test_auto_profile_answers_from_existing_values_without_asking(context):
    context.store.save_profile(
        context.owner, {"height_cm": 168.0, "weight_kg": 60.0}, 0, context.generation()
    )
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "requested_fields": ["height_cm", "weight_kg"]},
        ),
    )
    assert result.status == "success"
    assert result.data["already_saved"] is True
    assert "身高 168cm" in result.explanation and "体重 60kg" in result.explanation
    assert context.store.read_profile(context.owner)[1] == 1


async def test_auto_profile_identical_values_do_not_bump_version(context):
    context.store.save_profile(
        context.owner, {"height_cm": 168.0, "weight_kg": 60.0}, 0, context.generation()
    )
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "patch": {"height_cm": 168, "weight_kg": 60}},
        ),
    )
    assert result.status == "success"
    assert result.data["already_saved"] is True
    assert context.store.read_profile(context.owner)[1] == 1


async def test_readonly_summary_never_writes_the_profile(context):
    context.allow_model_data = True
    context.readonly = True
    context.model = Model({
        "tool": "health.manage_profile",
        "arguments": {"operation": "auto", "patch": {"height_cm": 168, "weight_kg": 60}},
    })
    result = await HealthService().run_goal(context, "[只读汇总] 汇总健康记忆")
    assert result.status == "success"
    assert context.store.read_profile(context.owner) == ({}, 0)


async def test_readonly_profile_tool_rejects_writes(context):
    context.readonly = True
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "patch": {"height_cm": 168}},
        ),
    )
    assert result.status == "fail"
    assert context.store.read_profile(context.owner) == ({}, 0)


async def test_auto_profile_asks_only_for_values_still_missing(context):
    context.store.save_profile(context.owner, {"height_cm": 168.0}, 0, context.generation())
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "requested_fields": ["height_cm", "weight_kg"]},
        ),
    )
    assert result.status == "need_info"
    assert result.data["missing_fields"] == ["patch.weight_kg"]
    assert context.store.read_profile(context.owner)[0] == {"height_cm": 168.0}


async def test_auto_profile_overwrite_requires_confirmation(context):
    context.store.save_profile(
        context.owner, {"height_cm": 168.0, "weight_kg": 60.0}, 0, context.generation()
    )
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "auto", "patch": {"weight_kg": 58}},
        ),
    )
    assert result.status == "need_info" and result.data.get("confirmation_id")
    assert context.store.read_profile(context.owner)[0]["weight_kg"] == 60.0
    context.accepted_confirmations = frozenset({result.data["confirmation_id"]})
    committed = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "commit", "confirmation_id": result.data["confirmation_id"]},
        ),
    )
    assert committed.data["saved"] is True
    assert context.store.read_profile(context.owner)[0]["weight_kg"] == 58.0


async def test_auto_profile_saves_sensitive_fields_and_list_additions(context):
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={
                "operation": "auto",
                "patch": {"conditions": ["高血压"], "medications": ["氨氯地平"], "allergies": ["海鲜"]},
            },
        ),
    )
    assert result.status == "success" and result.data["auto_saved"] is True
    profile = context.store.read_profile(context.owner)[0]
    assert profile["conditions"] == ["疑似高血压（用户自述）"]
    assert profile["medications"] == ["氨氯地平"]
    assert profile["allergies"] == ["海鲜"]


async def test_plan_can_calculate_bmi_and_auto_save_height_weight(context):
    context.allow_model_data = True
    context.model = Model({"actions": [
        {"tool": "health.calculate_body_metrics", "arguments": {
            "metrics": ["bmi"], "height_cm": 168, "weight_kg": 60}},
        {"tool": "health.manage_profile", "arguments": {
            "operation": "auto", "patch": {"height_cm": 168, "weight_kg": 60}}},
    ]})
    result = await HealthService().run_goal(context, "我身高168 体重60，我的BMI是多少")
    assert result.status == "success"
    profile, _version = context.store.read_profile(context.owner)
    assert (profile["height_cm"], profile["weight_kg"]) == (168.0, 60.0)


async def test_k1_text_does_not_write_without_consent(context):
    context.model, context.allow_model_data = _ReaderModel(), True
    result = await HealthService().execute(
        context, HealthAction(tool="health.k1", arguments={"text": "尿酸 486 μmol/L (208-428)"})
    )
    assert result.data["steps"][0]["data"]["abnormalities"]
    assert result.data["confirmation_id"]
    assert context.store.read_profile(context.owner) == ({}, 0)


class _ReaderModel(ScreeningModel):
    """Reads the one pasted report these tests use; clears every other screening request."""

    reports: ClassVar[dict] = {
        "尿酸 486": [
            {"row_id": "1", "name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428}
        ],
    }
    verdicts: ClassVar[dict] = {"喘不上气": {"emergency": True, "emergency_code": "breathing"}}


async def test_k3_and_k4(context):
    context.model, context.allow_model_data = _ReaderModel(), True
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.k3",
            arguments={
                "items": [{"name": "牛肉面"}, {"name": "卤蛋"}],
                "target_kcal": 1918,
                "consumed_kcal": 300,
                "allergies": [],
            },
        ),
    )
    assert result.status == "success"
    assert result.data["steps"][-1]["data"]["remaining_kcal"] == 988
    assert (
        await HealthService().execute(
            context, HealthAction(tool="health.k4", arguments={"symptoms": "喘不上气，嘴唇发紫"})
        )
    ).safety_level == "L3"


def test_combine_drops_internal_status_lines():
    internal = HealthAbilityResult(sub_function="H1", explanation="仅返回当前用户的档案。")
    answer = HealthAbilityResult(sub_function="H4", explanation="建议挂神经内科，择期门诊就诊。")
    assert combine([internal, answer], "K4").explanation == "建议挂神经内科，择期门诊就诊。"
    assert combine([internal, HealthAbilityResult(
        sub_function="H1", explanation="尚无已保存的健康档案。")], "K4").explanation == ""


async def test_k4_keeps_internal_profile_read_out_of_the_reply(context):
    class HeadacheModel(ScreeningModel):
        def __init__(self):
            self.verdicts = {"头痛": {"symptom_present": True,
                                      "triage_departments": ["神经内科"],
                                      "triage_urgency": "择期门诊"}}

    context.model, context.allow_model_data = HeadacheModel(), True
    context.store.save_profile(context.owner, {"height_cm": 168.0, "weight_kg": 52.0},
                               0, context.generation())
    result = await HealthService().execute(
        context, HealthAction(tool="health.k4", arguments={"symptoms": "头痛得厉害"})
    )
    assert result.status == "success"
    assert "档案" not in result.explanation
    assert result.data["steps"][0]["sub_function"] == "H1"
    assert result.data["steps"][0]["explanation"] == ""
    assert result.explanation == result.data["steps"][-1]["explanation"]


async def test_scope_and_step_budget(context):
    context.tool_scope = frozenset({"health.triage_symptoms"})
    with pytest.raises(HealthError):
        await HealthService().execute(context, HealthAction(tool="health.manage_profile"))
    context = HealthContext(
        context.owner, "budget-task", store=context.store, max_steps=2,
        model=ScreeningModel(), allow_model_data=True,
    )
    service = HealthService()
    # One triage call spends one step on screening; the second call exhausts the budget.
    await service.execute(context, HealthAction(tool="health.triage_symptoms"))
    with pytest.raises(HealthError):
        await service.execute(context, HealthAction(tool="health.triage_symptoms"))


async def test_runtime_entry(context):
    request = AgentRequest(
        task_id="task",
        trace_id="trace",
        invocation_id="invocation",
        goal="算BMI",
        capability_id="H2",
        constraints={"arguments": {"metrics": ["bmi"], "height_cm": 175, "weight_kg": 80}},
    )
    tracer = Tracer()
    runtime = ExecutionContext(
        request=request,
        models=Model({}),
        tools=None,
        tracer=tracer,
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None,
        profiles=None,
        policy=None,
    )
    result = await HealthAgent(owner=context.owner, store=context.store).run(runtime)
    assert result.status == AgentStatus.SUCCESS and result.structured_output["data"]["bmi"] == 26.1
    assert "26.1" not in json.dumps(tracer.events)
    assert (await HealthAgent().run(runtime)).status == AgentStatus.BLOCKED


async def test_runtime_profile_confirmation(context):
    request = AgentRequest(
        task_id="task",
        trace_id="trace",
        invocation_id="inv",
        goal="档案",
        capability_id="H1",
        constraints={"arguments": {"patch": {"weight_kg": 80}}},
    )
    runtime = ExecutionContext(
        request=request,
        models=Model({}),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None,
        profiles=None,
        policy=None,
    )
    agent = HealthAgent(owner=context.owner, store=context.store)
    preview = await agent.run(runtime)
    token = preview.clarification.resume_token
    runtime.request = request.model_copy(
        update={"clarification_answers": {"confirmation_id": token, "approved": True}}
    )
    result = await agent.run(runtime)
    assert result.status == AgentStatus.SUCCESS and result.structured_output["data"]["saved"]


async def test_runtime_profile_read_gets_a_user_facing_reply(context):
    context.store.save_profile(
        context.owner, {"height_cm": 168.0, "weight_kg": 60.0}, 0, context.generation()
    )

    class ProfileReplyModel(ScreeningModel):
        async def complete_inner(self, request):
            payload = json.loads(request.messages[1].content)
            assert payload["result"]["data"]["operation"] == "read"
            assert "仅返回当前用户的档案" not in payload["result"].get("explanation", "")
            return "档案里有身高 168 cm、体重 60 kg；没有其他已保存字段。"

    request = AgentRequest(
        task_id="task",
        trace_id="trace",
        invocation_id="inv",
        goal="我的健康档案里有什么",
        capability_id="H1",
        constraints={"arguments": {"operation": "read"}},
    )
    runtime = ExecutionContext(
        request=request,
        models=ProfileReplyModel(),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None,
        profiles=None,
        policy=None,
    )
    result = await HealthAgent(
        owner=context.owner, store=context.store, allow_model_data=True
    ).run(runtime)
    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["explanation"] == "档案里有身高 168 cm、体重 60 kg；没有其他已保存字段。"
    assert "仅返回当前用户的档案" not in result.structured_output["explanation"]


async def test_runtime_readonly_summary_gets_reply_and_never_writes(context):
    context.store.save_profile(
        context.owner, {"height_cm": 168.0, "weight_kg": 60.0}, 0, context.generation()
    )

    class SummaryModel(ScreeningModel):
        async def complete_inner(self, request):
            system = request.messages[0].content
            if system.startswith("你是健康顾问的规划器"):
                return json.dumps({"actions": [
                    {"tool": "health.phone_data_unavailable", "arguments": {"reason": "未接入手机数据"}},
                    {"tool": "health.manage_profile", "arguments": {
                        "operation": "auto", "patch": {"weight_kg": 70},
                    }},
                ]}, ensure_ascii=False)
            payload = json.loads(request.messages[1].content)
            assert payload["result"]["data"]["profile"]["weight_kg"] == 60.0
            return "档案里有身高 168 cm、体重 60 kg，没有写入任何新内容。"

    request = AgentRequest(
        task_id="task",
        trace_id="trace",
        invocation_id="inv",
        goal="[只读汇总] 汇总健康记忆",
        constraints={"readonly": True},
        budget=Budget(max_steps=8, timeout_s=30),
    )
    runtime = ExecutionContext(
        request=request,
        models=SummaryModel(),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None,
        profiles=None,
        policy=None,
    )
    result = await HealthAgent(
        owner=context.owner, store=context.store, allow_model_data=True
    ).run(runtime)
    assert result.status == AgentStatus.SUCCESS
    assert "身高" in result.structured_output["explanation"]
    assert context.store.read_profile(context.owner)[0]["weight_kg"] == 60.0


async def test_runtime_empty_profile_read_says_no_saved_content(context):
    class EmptyReplyModel(ScreeningModel):
        async def complete_inner(self, request):
            payload = json.loads(request.messages[1].content)
            assert payload["result"]["data"]["version"] == 0
            return "健康档案暂时还没有保存任何内容。"

    request = AgentRequest(
        task_id="task",
        trace_id="trace",
        invocation_id="inv",
        goal="我的健康档案里有什么",
        capability_id="H1",
        constraints={"arguments": {"operation": "read"}},
    )
    runtime = ExecutionContext(
        request=request,
        models=EmptyReplyModel(),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None,
        profiles=None,
        policy=None,
    )
    result = await HealthAgent(
        owner=context.owner, store=context.store, allow_model_data=True
    ).run(runtime)
    assert result.status == AgentStatus.SUCCESS
    assert result.structured_output["explanation"] == "健康档案暂时还没有保存任何内容。"
    assert "仅返回当前用户的档案" not in result.structured_output["explanation"]


class FoodParser:
    async def extract(self, refs, kind, agent_id):
        return MediaExtraction(
            kind="food", rows=[{"name": "米饭", "servings": 1, "source": "media"}]
        )


async def test_food_media_confirmation(context):
    context.media_parser = FoodParser()
    context.media_scope = frozenset({"food"})
    context.media = {
        "food": MediaRef(
            media_id="food",
            mime_type="image/png",
            uri="memory:food",
            sha256="synthetic",
            source="benchmark",
        )
    }
    service = HealthService()
    preview = await service.execute(
        context, HealthAction(tool="health.manage_diet", arguments={"media_ids": ["food"]})
    )
    token = preview.data["confirmation_id"]
    pending = context.confirmations.peek(token, context)
    action = HealthAction.model_validate(pending.action)
    action.arguments["confirmation_id"] = token
    context.accepted_confirmations = frozenset({token})
    result = await HealthService().execute(context, action)
    assert result.status == "success" and result.data["total_kcal"] == 232


def test_cross_process_profile_read(context):
    context.store.save_profile(context.owner, {"weight_kg": 80}, 0, 0)
    env = os.environ.copy()
    code = "import sys; from personal_agent.agents.health.storage import SQLiteHealthStore; import base64,os; from pathlib import Path; s=SQLiteHealthStore(Path(sys.argv[1]),base64.b64decode(os.environ['SYNTHETIC_KEY'])); print(s.read_profile('synthetic-owner')[0]['weight_kg'])"
    key = os.urandom(32)
    path = context.store.path.parent / "process.db"
    SQLiteHealthStore(path, key).save_profile(context.owner, {"weight_kg": 77.5}, 0, 0)
    env["SYNTHETIC_KEY"] = base64.b64encode(key).decode()
    result = subprocess.run(
        [sys.executable, "-c", code, str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert result.stdout.strip() == "77.5"


@pytest.mark.parametrize("configured,expected", [(None, 30), (120, 45), (0.1, 1), (12.5, 12.5)])
def test_tokenlink_adapter_bounded_timeout(tmp_path, configured, expected):
    provider = {"base_url": "https://tokenlink.woa.com/v1", "api_key_env": "SYNTHETIC_KEY"}
    if configured is not None:
        provider["timeout_s"] = configured
    config = tmp_path / "models.yaml"
    config.write_text(json.dumps({
        "roles": {"sub_agent": {"provider": "synthetic", "model": "hy4-flash"}},
        "providers": {"synthetic": provider},
    }))
    assert TokenlinkHealthClient(config).timeout_seconds == expected


@pytest.mark.parametrize("configured,expected", [(None, 30), (120, 45), (0.1, 1), (12.5, 12.5)])
async def test_health_context_uses_bounded_client_timeout(monkeypatch, configured, expected):
    import asyncio

    from personal_agent.runtime.models.client import Message, ModelRequest

    recorded = []
    original_timeout = asyncio.timeout

    def record_timeout(seconds):
        recorded.append(seconds)
        return original_timeout(seconds)

    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    model = Model({})
    if configured is not None:
        model.timeout_seconds = configured
    ctx = HealthContext("synthetic", "task", model=model, allow_model_data=True)
    await ctx.complete_model(ModelRequest(role="sub_agent", messages=[Message(role="user", content="合成测试")]))
    assert recorded == [expected]


@pytest.mark.parametrize("model,params,enabled", [
    ("hy4-flash", {"reasoning_effort": "low"}, None),
    ("hy4-flash", {"reasoning_effort": {}}, None),
    ("hy4-flash", {}, "false"),
    ("unsupported-model", {}, True),
])
def test_thinking_parameters_reject_invalid_mode_and_unverified_models(model, params, enabled):
    from personal_agent.runtime.models.client import completion_params

    with pytest.raises(ValueError):
        completion_params(model, params, thinking_enabled=enabled)


@pytest.mark.parametrize("enabled,effort", [(None, None), (True, "high"), (False, "no_think")])
async def test_tokenlink_adapter_mock(monkeypatch, enabled, effort):
    monkeypatch.setenv("TOKENLINK_hy4_flash_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("TOKENLINK_API_KEY", "synthetic-other-model-key")

    def handler(request):
        assert request.url.host == "tokenlink.woa.com"
        body = json.loads(request.content)
        assert body["model"] == "hy4-flash"
        assert body.get("reasoning_effort") == effort
        assert request.headers["Authorization"] == "Bearer synthetic-test-key"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "model": "hy4-flash",
            },
        )

    client = TokenlinkHealthClient(
        Path(__file__).resolve().parents[3] / "configs/models.yaml",
        transport=httpx.MockTransport(handler),
        thinking_enabled=enabled,
    )
    from personal_agent.runtime.models.client import Message, ModelRequest

    response = await client.complete(
        ModelRequest(role="sub_agent", messages=[Message(role="user", content="合成测试")])
    )
    assert response.model == "hy4-flash" and response.usage.model_calls == 1
    assert client.key_env == "TOKENLINK_hy4_flash_API_KEY"
    monkeypatch.delenv("TOKENLINK_hy4_flash_API_KEY")
    with pytest.raises(HealthError, match="TOKENLINK_hy4_flash_API_KEY"):
        await client.complete(
            ModelRequest(role="sub_agent", messages=[Message(role="user", content="合成测试")])
        )


async def test_unknown_food_model_estimate(context):
    context.allow_model_data = True
    context.model = Model(
        {"kcal": 800, "protein_g": 25, "assumptions": "一份标准套餐，配料存在误差"}
    )
    result = await HealthService().execute(
        context,
        HealthAction(tool="health.manage_diet", arguments={"items": [{"name": "未知套餐"}]}),
    )
    assert result.status == "success" and result.data["total_kcal"] == 800
    assert result.data["items"][0]["source"] == "model_estimate_not_food_table"
    assert context.usage.model_calls == 1


async def test_partial_confirmation_revises_token(context):
    rows = [
        {"row_id": "r1", "name": "尿酸", "value": 486, "unit": "μmol/L"},
        {"row_id": "r2", "name": "ALT", "value": 65, "unit": "U/L"},
    ]
    token = context.confirmations.create(
        context,
        "report",
        {"rows": rows, "mode": "full"},
        {"tool": "health.analyze_report", "arguments": {"mode": "full"}},
    )
    revised = context.confirmations.revise_rows(token, context, [rows[1]])
    with pytest.raises(HealthError):
        context.confirmations.peek(token, context)
    context.accepted_confirmations = frozenset({revised})
    result = await HealthService().execute(
        context, HealthAction(tool="health.analyze_report", arguments={"confirmation_id": revised})
    )
    assert len(result.data["indicators"]) == 1
    assert result.data["indicators"][0]["name"] == "ALT"


async def test_model_cannot_bypass_media_gate(context):
    context.allow_model_data = True
    context.media_scope = frozenset({"image"})
    context.model = Model({"tool": "health.analyze_report", "arguments": {"text": "血糖18 mmol/L"}})
    events = []
    result = await HealthService(observer=events.append).run_goal(context, "请解释图片")
    assert result.status != "success" and "indicators" not in result.data
    assert result.safety_level != "L3"
    sanitized = next(e for e in events if e["type"] == "plan_sanitized")
    assert sanitized["dropped"] == ["text"]
    call = next(e for e in events if e["type"] == "tool_call")
    assert "text" not in call["arguments"] or not call["arguments"]["text"]


async def test_unrelated_image_does_not_block_body_metrics(context):
    context.allow_model_data = True
    context.media_scope = frozenset({"poster"})
    context.media_kinds = {"poster": "other"}
    context.model = Model({"tool": "health.calculate_body_metrics", "arguments": {
        "metrics": ["bmi"], "height_cm": 168, "weight_kg": 60,
    }})

    result = await HealthService().run_goal(context, "算BMI")
    assert result.data["bmi"] == 21.3


async def test_unclassified_image_does_not_block_body_metrics(context):
    context.allow_model_data = True
    context.media_scope = frozenset({"poster"})
    context.model = Model({"tool": "health.calculate_body_metrics", "arguments": {
        "metrics": ["bmi"], "height_cm": 168, "weight_kg": 60,
    }})

    result = await HealthService().run_goal(context, "算BMI")
    assert result.data["bmi"] == 21.3


async def test_medical_image_still_blocks_body_metrics(context):
    context.allow_model_data = True
    context.media_scope = frozenset({"report"})
    context.media_kinds = {"report": "report"}
    context.model = Model({"tool": "health.calculate_body_metrics", "arguments": {
        "metrics": ["bmi"], "height_cm": 168, "weight_kg": 60,
    }})

    with pytest.raises(HealthError):
        await HealthService().run_goal(context, "按图片算BMI")


async def test_saved_safety_constraints_not_overridden(context):
    context.store.save_profile(
        context.owner, {"pregnant": True, "allergies": ["牛奶", "鸡蛋"]}, 0, 0
    )
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.calculate_body_metrics",
            arguments={"pregnant": False, "age": 30, "goal": "fat_loss"},
        ),
    )
    assert result.safety_level == "L2" and "target_kcal" not in result.data
    context.store.save_profile(context.owner, {"allergies": ["牛奶", "鸡蛋"]}, 1, 0)
    result = await HealthService().execute(
        context,
        HealthAction(
            tool="health.manage_diet",
            arguments={"mode": "plan", "target_kcal": 1918, "allergies": []},
        ),
    )
    assert result.status == "success"
    assert not any(row["name"] in {"牛奶", "鸡蛋"} for row in result.data["plan"]["items"])


async def test_k1_profile_draft_records_every_indicator_not_only_the_abnormal_ones(context):
    """The profile is a record of the report: a value within range is a reading worth keeping."""
    from personal_agent.agents.health.schemas import HealthAction

    result = await HealthService().execute(
        context,
        HealthAction(tool="health.k1", arguments={"mode": "full", "indicators": [
            {"row_id": "1", "name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428},
            {"row_id": "2", "name": "血糖", "value": 5.2, "unit": "mmol/L", "lower": 3.9, "upper": 6.1},
        ]}),
    )
    draft = next(s for s in result.data["steps"] if s["sub_function"] == "H1")["data"]["profile"]
    observations = {o["name"]: o for o in draft["observations"]}
    assert set(observations) == {"尿酸", "血糖"}  # the normal reading is kept too
    assert observations["尿酸"]["report_flag"] == "↑"
    assert observations["血糖"].get("report_flag", "") == ""  # 正常 is not an arrow


async def test_k1_reply_is_written_out_and_still_asks_to_save(tmp_path):
    """The interpretation is composed in detail, and the pending save question is not lost."""
    class Writer(ScreeningModel):
        async def complete_inner(self, request):
            return "共解读 2 项指标，其中 1 项超出参考范围：尿酸 486 μmol/L ↑，建议内科就诊。"

    agent = HealthAgent(
        owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)), allow_model_data=True
    )
    runtime = ExecutionContext(
        request=AgentRequest(
            task_id="t", trace_id="tr", invocation_id="i", goal="解读这份报告", capability_id="health.k1",
            constraints={"arguments": {"mode": "full", "indicators": [
                {"row_id": "1", "name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428},
                {"row_id": "2", "name": "血糖", "value": 5.2, "unit": "mmol/L", "lower": 3.9, "upper": 6.1},
            ]}},
        ),
        models=Writer(), tools=None, tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None), media=None, profiles=None, policy=None,
    )
    done = await agent.run(runtime)
    assert done.status == AgentStatus.NEEDS_INPUT  # the draft still needs consent
    assert "建议内科就诊" in done.summary           # the composed interpretation is the reply
    assert done.summary.count("草稿") == 1           # the save question appears once, not twice
    assert done.summary.count("共解读") == 1         # the deterministic block is not appended again


async def test_phone_query_is_rewritten_into_a_human_reply_with_values(tmp_path):
    """A phone query must answer with values via the writer, not the tool's internal note."""
    from datetime import UTC, datetime

    class Phone:
        owner = "o"
        allowed_metrics = frozenset({"height"})

        async def call(self, name, arguments):
            stamp = datetime.now(UTC).isoformat()
            return {
                "samples": [{"id": "1", "type": arguments["type"], "value": 1.75,
                             "unit": "m", "startDate": stamp, "endDate": stamp}],
                "lastSuccessfulSync": stamp, "rangeComplete": True, "truncated": False,
            }

    class Writer(ScreeningModel):
        seen: ClassVar[list] = []

        async def complete_inner(self, request):
            type(self).seen.append(request.messages[-1].content)
            return "你的身高是 **1.75 米**，来自手机最近一次同步。"

    agent = HealthAgent(
        owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)),
        allow_model_data=True, health_data=Phone(), phone_metrics=frozenset({"height"}),
        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"height"}),
    )
    runtime = ExecutionContext(
        request=AgentRequest(
            task_id="t", trace_id="tr", invocation_id="i", goal="我的身高是多少",
            capability_id="health.query_phone_data",
            constraints={"arguments": {"metrics": ["height"]}},
        ),
        models=Writer(), tools=None, tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None), media=None, profiles=None, policy=None,
    )
    done = await agent.run(runtime)
    assert done.status == AgentStatus.SUCCESS
    # The user sees the composed answer, never the internal note or its jargon.
    assert done.summary == "你的身高是 **1.75 米**，来自手机最近一次同步。"
    for jargon in ("已读取你手机", "未发送到外部模型", "未归档", "过期/截断"):
        assert jargon not in done.summary
    # Values were authorised by default, so the writer actually received measurements.
    assert "phone_measurements_authorized" in Writer.seen[-1]


class Consultant(ScreeningModel):
    """Planner picks health.consult; the reply stage writes the advice."""

    verdicts: ClassVar[dict[str, dict]] = {"帮我确诊": {"boundary": "diagnosis"}}
    seen: ClassVar[list] = []

    async def complete_inner(self, request):
        system = request.messages[0].content
        type(self).seen.append((system, request.messages[-1].content))
        if system.startswith("你是健康顾问的规划器"):
            return json.dumps({"tool": "health.consult", "arguments": {"topic": "脾虚怎么调理"}}, ensure_ascii=False)
        assert system.startswith("你是健康助手，正在回答用户的一般健康问题"), system[:40]
        return "脾虚多和饮食不规律有关：\n1. **规律三餐**：少吃生冷。"


def _consult_runtime(goal):
    return ExecutionContext(
        request=AgentRequest(task_id="t", trace_id="tr", invocation_id="i", goal=goal),
        models=Consultant(), tools=None, tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None), media=None, profiles=None, policy=None,
    )


async def test_general_health_question_is_answered_not_asked_back(tmp_path):
    """A question no specialised ability fits gets advice, not a form or an internal note."""
    Consultant.seen.clear()
    store = SQLiteHealthStore(tmp_path / "h.db", os.urandom(32))
    store.save_profile("o", {"allergies": ["山药"], "medications": ["某药"]}, 0, store.generation("o"))
    done = await HealthAgent(owner="o", store=store, allow_model_data=True).run(_consult_runtime("我比较脾虚，有什么建议"))
    assert done.status == AgentStatus.SUCCESS
    assert done.clarification is None
    assert done.summary.startswith("脾虚多和饮食不规律有关")
    assert done.structured_output["sub_function"] == "CONSULT"
    reply_payload = json.loads(Consultant.seen[-1][1])
    assert reply_payload["result"]["data"]["profile"]["allergies"] == ["山药"]  # advice can respect the profile
    assert "medications" not in reply_payload["result"]["data"]["profile"]


async def test_consult_after_a_refused_part_still_answers_the_rest(tmp_path):
    Consultant.seen.clear()
    agent = HealthAgent(owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)), allow_model_data=True)
    done = await agent.run(_consult_runtime("我是不是脾虚，帮我确诊"))
    assert "规律三餐" in done.summary
    assert "这次没能生成建议" not in done.summary
    assert json.loads(Consultant.seen[-1][1])["result"]["data"]["refused"] is True


def test_planner_offers_consult_and_keeps_clarify_user_facing():
    from personal_agent.agents.health.service import health_prompt

    plan = health_prompt("plan.md", catalog="{}", today="2026-12-13")
    assert "health.consult" in plan
    assert "不写内部判断" in plan


class Triager(ScreeningModel):
    """Planner picks health.k4; the reply stage must answer the user's actual question."""

    verdicts: ClassVar[dict[str, dict]] = {
        "拉伤": {"symptom_present": True, "triage_departments": ["骨科"], "triage_urgency": "择期门诊"},
        "胸口压": {"emergency": True, "emergency_code": "chest"},
    }
    seen: ClassVar[list] = []
    reply: ClassVar[str] = "拉伤急性期**先别做力量训练**，等不痛后再循序渐进；可挂骨科择期门诊。"

    async def complete_inner(self, request):
        system = request.messages[0].content
        type(self).seen.append((system, request.messages[-1].content, request.params))
        if system.startswith("你是健康顾问的规划器"):
            return json.dumps({"tool": "health.k4", "arguments": {"symptoms": "肌肉拉伤"}}, ensure_ascii=False)
        assert system.startswith("你是健康Agent的回复撰写器"), system[:40]
        return type(self).reply


def _triage_runtime(goal):
    return ExecutionContext(
        request=AgentRequest(task_id="t", trace_id="tr", invocation_id="i", goal=goal),
        models=Triager(), tools=None, tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None), media=None, profiles=None, policy=None,
    )


async def test_triage_reply_answers_the_question_not_only_the_department(tmp_path):
    """'肌肉拉伤适合做力量训练吗' used to get only '建议挂骨科，择期门诊就诊。'."""
    Triager.seen.clear()
    agent = HealthAgent(owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)), allow_model_data=True)
    done = await agent.run(_triage_runtime("肌肉拉伤适合做力量训练吗"))
    assert done.status == AgentStatus.SUCCESS
    assert done.structured_output["sub_function"] == "K4"
    assert done.summary == Triager.reply
    system, payload, params = Triager.seen[-1]
    assert "症状分诊结果的写法" in system
    reply_payload = json.loads(payload)
    assert "力量训练" in reply_payload["user_request"]
    assert reply_payload["result"]["data"]["departments"] == ["骨科"]
    assert params.get("reasoning_effort") == "no_think"


async def test_triage_keeps_template_when_reply_is_empty(tmp_path, monkeypatch):
    Triager.seen.clear()
    monkeypatch.setattr(Triager, "reply", "")
    agent = HealthAgent(owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)), allow_model_data=True)
    done = await agent.run(_triage_runtime("肌肉拉伤适合做力量训练吗"))
    assert done.status == AgentStatus.SUCCESS
    assert "骨科" in done.summary


async def test_emergency_is_not_rewritten_by_the_reply_stage(tmp_path):
    Triager.seen.clear()
    agent = HealthAgent(owner="o", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)), allow_model_data=True)
    done = await agent.run(_triage_runtime("现在胸口压着疼，还能练吗"))
    assert done.structured_output["safety_level"] == "L3"
    assert not any(system.startswith("你是健康Agent的回复撰写器") for system, _, _ in Triager.seen)


def test_planner_sends_known_injury_questions_to_consult():
    from personal_agent.agents.health.service import health_prompt

    plan = health_prompt("plan.md", catalog="{}", today="2026-12-13")
    assert "伤病+具体问题" in plan
    history = health_prompt("plan_history.md")
    assert "我问的是" in history
