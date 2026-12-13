import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from conftest import ScreeningModel

from personal_agent.agents.health.agent import HealthAgent
from personal_agent.agents.health.context import ClarificationVault, HealthContext, HealthError
from personal_agent.agents.health.schemas import HealthAction, MediaExtraction
from personal_agent.agents.health.service import HealthService
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.contracts.agent import AgentRequest, AgentStatus, Budget, Usage
from personal_agent.contracts.media import MediaRef
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import ModelResponse


class Tracer:
    def __init__(self):
        self.events = []

    @asynccontextmanager
    async def span(self, name, **kwargs):
        yield "synthetic-span"

    def emit(self, event_type, payload=None):
        self.events.append((event_type, payload))


class Planner(ScreeningModel):
    def __init__(self):
        self.calls = 0

    async def complete_inner(self, request):
        self.calls += 1
        return ModelResponse(
            content=json.dumps(
                {
                    "tool": "health.calculate_body_metrics",
                    "arguments": {"metrics": ["bmi"], "height_cm": 175},
                }
            ),
            model="synthetic-model",
            usage=Usage(input_tokens=10, output_tokens=10),
        )


@pytest.fixture
def setup(tmp_path):
    store = SQLiteHealthStore(tmp_path / "synthetic.db", os.urandom(32))
    agent = HealthAgent(owner="synthetic-owner", store=store)
    charges = []
    runtime = ExecutionContext(
        request=AgentRequest(
            task_id="task",
            trace_id="trace",
            invocation_id="inv",
            goal="计算BMI",
            capability_id="H2",
            constraints={"arguments": {"metrics": ["bmi"], "height_cm": 175}},
        ),
        models=Planner(),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: charges.append(usage)),
        media=None,
        profiles=None,
        policy=None,
    )
    return agent, runtime, charges


def free_text(agent, runtime, **scripting):
    """Reading pasted text / symptom answers goes through the model, as in production."""
    agent.allow_model_data = True
    runtime.models = Planner()
    for name, value in scripting.items():
        setattr(runtime.models, name, value)
    return runtime.models


async def answer(agent, runtime, result, values):
    runtime.request = runtime.request.model_copy(
        update={
            "clarification_answers": {"resume_token": result.clarification.resume_token, **values}
        }
    )
    return await agent.run(runtime)


async def test_h2_preserves_arguments_and_does_not_call_model(setup):
    agent, runtime, charges = setup
    first = await agent.run(runtime)
    assert first.clarification.missing_fields == ["weight_kg"]
    assert first.clarification.resume_token != runtime.request.task_id
    assert "175" not in first.clarification.resume_token
    done = await answer(agent, runtime, first, {"weight_kg": 80})
    assert done.status == AgentStatus.SUCCESS
    assert done.structured_output["data"]["bmi"] == 26.1
    assert runtime.models.calls == 0
    assert [u.tool_calls for u in charges] == [1, 1]
    assert "80" not in json.dumps(runtime.tracer.events)


async def test_free_text_only_plans_once(setup):
    agent, runtime, charges = setup
    agent.allow_model_data = True
    runtime.request.capability_id = None
    first = await agent.run(runtime)
    done = await answer(agent, runtime, first, {"weight_kg": 80})
    assert done.status == AgentStatus.SUCCESS and runtime.models.calls == 1
    # Structured answers already match the protocol: screened once, planned once, no extra model call.
    assert charges[0].model_calls == 2 and charges[1].model_calls == 0
    assert charges[1].input_tokens == 0


async def test_missing_capability_arguments_is_resumable(setup):
    agent, runtime, _ = setup
    runtime.request.constraints = {}
    first = await agent.run(runtime)
    assert first.clarification.resume_token
    assert len(first.clarification.missing_fields) <= 3
    values = {"age": 30, "height_cm": 175, "sex": "male", "weight_kg": 80, "activity": "light"}
    for _ in range(3):
        first = await answer(
            agent,
            runtime,
            first,
            {name: values[name] for name in first.clarification.missing_fields},
        )
        if first.status == AgentStatus.SUCCESS:
            break
    assert first.status == AgentStatus.SUCCESS
    assert first.structured_output["data"]["bmi"] == 26.1


async def test_h6_partial_answers_and_rotation(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H6"
    runtime.request.constraints = {"arguments": {"goal": "maintain", "minutes_per_session": 40}}
    first = await agent.run(runtime)
    old = first.clarification.resume_token
    partial = await answer(agent, runtime, first, {"sessions_per_week": 3})
    assert partial.clarification.resume_token != old
    done = await answer(agent, runtime, partial, {"venue": "home", "limitations": ["膝伤"]})
    assert done.status == AgentStatus.SUCCESS
    sessions = done.structured_output["data"]["sessions"]
    assert len(sessions) == 3 and all(s["minutes"] == 40 for s in sessions)
    assert all(sum(b["minutes"] for b in s["blocks"]) == 40 for s in sessions)
    runtime.request.clarification_answers = {"resume_token": old, "venue": "home"}
    assert (await agent.run(runtime)).status == AgentStatus.BLOCKED


async def test_h6_success_is_expanded_into_a_week_by_the_reply_stage(tmp_path):
    store = SQLiteHealthStore(tmp_path / "exercise.db", os.urandom(32))
    agent = HealthAgent(owner="synthetic-owner", store=store, allow_model_data=True)
    prompts = []

    class Writer:
        async def complete(self, request):
            prompts.append(str(request.messages[0].content))
            return ModelResponse(
                content="周一：快走热身 5 分钟，快走 20 分钟，拉伸 5 分钟。\n周三：同样安排。",
                model="synthetic-model",
                usage=Usage(model_calls=1, input_tokens=20, output_tokens=20),
            )

    charges = []
    runtime = ExecutionContext(
        request=AgentRequest(
            task_id="task",
            trace_id="trace",
            invocation_id="inv",
            goal="给我个运动计划",
            capability_id="H6",
            constraints={"arguments": {
                "goal": "fat_loss", "sessions_per_week": 2, "minutes_per_session": 30,
                "venue": "outdoor", "limitations": [],
            }},
        ),
        models=Writer(),
        tools=None,
        tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: charges.append(usage)),
        media=None,
        profiles=None,
        policy=None,
    )
    done = await agent.run(runtime)
    assert done.status == AgentStatus.SUCCESS
    assert done.summary.startswith("周一")
    assert len(done.structured_output["data"]["sessions"]) == 2
    assert prompts and "一周安排" in prompts[0]


@pytest.mark.parametrize(
    "values",
    [
        {"owner": "other"},
        {"tool": "health.manage_profile"},
        {"confirmation_id": "fake"},
        {"approved": True},
        {"metrics": ["bmi"]},
        {"weight_kg": 80, "pregnant": False},
    ],
)
async def test_only_requested_fields_may_change(setup, values):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    result = await answer(agent, runtime, first, values)
    assert result.status in {AgentStatus.BLOCKED, AgentStatus.FAILED}
    done = await answer(agent, runtime, first, {"weight_kg": 80})
    assert done.status == AgentStatus.SUCCESS
    assert agent.store.read_profile(agent.owner) == ({}, 0)


@pytest.mark.parametrize("binding", ["owner", "task", "expired", "forged", "restart"])
async def test_resume_binding_and_expiry(setup, binding):
    agent, runtime, _ = setup
    if binding == "expired":
        agent.clarifications = ClarificationVault(ttl_seconds=-1)
    first = await agent.run(runtime)
    if binding == "owner":
        agent.owner = "synthetic-other"
    elif binding == "task":
        runtime.request.task_id = "other-task"
    elif binding == "forged":
        first.clarification.resume_token = "forged"
    elif binding == "restart":
        agent = HealthAgent(owner=agent.owner, store=agent.store)
    result = await answer(agent, runtime, first, {"weight_kg": 80})
    assert result.status == AgentStatus.BLOCKED


async def test_invalid_answer_rotates_and_can_be_corrected(setup):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    bad = await answer(agent, runtime, first, {"weight_kg": -10})
    assert bad.status == AgentStatus.NEEDS_INPUT
    assert bad.clarification.missing_fields == ["weight_kg"]
    done = await answer(agent, runtime, bad, {"weight_kg": 80})
    assert done.status == AgentStatus.SUCCESS


async def test_missing_token_never_replans(setup):
    agent, runtime, _ = setup
    runtime.request.clarification_answers = {"weight_kg": 80}
    assert (await agent.run(runtime)).status == AgentStatus.BLOCKED
    assert runtime.models.calls == 0


async def test_original_step_budget_cannot_be_reset(setup):
    agent, runtime, _ = setup
    runtime.request.budget = Budget(max_steps=1)
    first = await agent.run(runtime)
    runtime.request.budget = Budget(max_steps=100)
    assert (await answer(agent, runtime, first, {"weight_kg": 80})).status == AgentStatus.BLOCKED


async def test_current_tool_permission_is_rechecked(setup):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    runtime.request.tool_scope = ["health.triage_symptoms"]
    assert (await answer(agent, runtime, first, {"weight_kg": 80})).status == AgentStatus.BLOCKED


@pytest.mark.parametrize("in_goal", [True, False])
async def test_red_flag_interrupts_and_invalidates_old_task(setup, in_goal):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    free_text(agent, runtime).verdicts = {
        "胸痛": {"emergency": True, "emergency_code": "chest"},
        "呼吸困难": {"emergency": True, "emergency_code": "breathing"},
    }
    if in_goal:
        runtime.request.goal = "运动时胸痛，持续半小时，冷汗"
        result = await answer(agent, runtime, first, {"weight_kg": 80})
    else:
        result = await answer(agent, runtime, first, {"symptoms": "呼吸困难，嘴唇发紫"})
    assert result.structured_output["safety_level"] == "L3"
    # The emergency is found by screening; the planner is never reached.
    assert runtime.models.calls == 0
    runtime.request.goal = "计算BMI"
    assert (await answer(agent, runtime, first, {"weight_kg": 80})).status == AgentStatus.BLOCKED


async def test_delete_clears_resume_payloads_and_generation(setup):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    context = HealthContext(
        agent.owner, "delete-task", store=agent.store, clarifications=agent.clarifications
    )
    service = HealthService()
    preview = await service.execute(
        context, HealthAction(tool="health.manage_profile", arguments={"operation": "delete"})
    )
    token = preview.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    done = await service.execute(
        context,
        HealthAction(
            tool="health.manage_profile",
            arguments={"operation": "delete", "confirmation_id": token},
        ),
    )
    assert done.data["deleted"] and not agent.clarifications._pending
    assert (await answer(agent, runtime, first, {"weight_kg": 80})).status == AgentStatus.BLOCKED


async def test_external_delete_invalidates_separate_vault(setup):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    agent.store.delete_all(agent.owner, agent.store.generation(agent.owner), agent.store.read_profile(agent.owner)[1])
    assert (await answer(agent, runtime, first, {"weight_kg": 80})).status == AgentStatus.BLOCKED


async def test_h1_completion_still_requires_storage_confirmation(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H1"
    runtime.request.constraints = {}
    first = await agent.run(runtime)
    draft = await answer(agent, runtime, first, {"patch": {"weight_kg": 80}})
    assert draft.status == AgentStatus.NEEDS_INPUT
    assert agent.store.read_profile(agent.owner) == ({}, 0)
    runtime.request.clarification_answers = {
        "confirmation_id": draft.clarification.resume_token,
        "approved": True,
    }
    assert (await agent.run(runtime)).structured_output["data"]["saved"]


async def test_report_missing_text_can_complete_k1(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "health.k1"
    runtime.request.constraints = {}
    free_text(agent, runtime).reports = {
        "尿酸 486": [
            {"row_id": "1", "name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428}
        ]
    }
    first = await agent.run(runtime)
    draft = await answer(agent, runtime, first, {"text": "尿酸 486 μmol/L (208-428)"})
    assert draft.status == AgentStatus.NEEDS_INPUT
    assert draft.structured_output["data"]["steps"][0]["data"]["abnormalities"]
    assert draft.structured_output["data"]["confirmation_id"]
    assert agent.store.read_profile(agent.owner) == ({}, 0)


async def test_k2_nested_body_and_exercise_completion(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "health.k2"
    runtime.request.budget = Budget(max_steps=20)
    runtime.request.constraints = {
        "arguments": {
            "profile": {
                "sex": "male",
                "age": 28,
                "height_cm": 175,
                "weight_kg": 80,
                "allergies": ["海鲜"],
                "exercise_limits": ["膝伤"],
            },
            "exercise": {"minutes_per_session": 40},
            "budget_yuan": 30,
        }
    }
    first = await agent.run(runtime)
    assert first.clarification.missing_fields == ["profile.activity"]
    assert not agent.confirmations._pending
    second = await answer(agent, runtime, first, {"profile.activity": "light"})
    assert second.clarification.missing_fields == ["exercise.sessions_per_week", "exercise.venue"]
    assert not agent.confirmations._pending
    done = await answer(
        agent, runtime, second, {"exercise.sessions_per_week": 3, "exercise.venue": "home"}
    )
    assert done.structured_output["status"] == "success"
    assert done.structured_output["data"]["steps"][1]["data"]["target_kcal"] == 1918
    assert done.status == AgentStatus.NEEDS_INPUT
    assert agent.store.read_profile(agent.owner) == ({}, 0)


async def test_diet_optional_allergy_then_consumed_breakfast(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H5"
    runtime.request.constraints = {
        "arguments": {
            "mode": "estimate_then_plan",
            "items": [{"name": "米饭", "grams": 200}],
            "target_kcal": 1918,
            "allergies": ["牛奶"],
        }
    }
    first = await agent.run(runtime)
    # Allergies no longer block planning; only the already-eaten calories are still required.
    assert first.clarification.missing_fields == ["consumed_kcal"]
    done = await answer(agent, runtime, first, {"consumed_kcal": 300})
    assert done.structured_output["data"]["remaining_kcal"] == 1386
    assert not any(x["name"] == "牛奶" for x in done.structured_output["data"]["plan"]["items"])


async def test_k3_completes_without_persisting_body_parameters(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "health.k3"
    runtime.request.constraints = {
        "arguments": {
            "items": [{"name": "米饭", "grams": 200}],
            "allergies": [],
            "body_metrics": {"height_cm": 175, "weight_kg": 80, "age": 28, "sex": "male"},
        }
    }
    first = await agent.run(runtime)
    assert first.clarification.missing_fields == ["body_metrics.activity"]
    done = await answer(agent, runtime, first, {"body_metrics.activity": "light"})
    assert done.status == AgentStatus.SUCCESS
    assert done.structured_output["data"]["steps"][0]["data"]["total_kcal"] == 232
    assert done.structured_output["data"]["plan_scope"] == "next_day"
    assert agent.store.read_profile(agent.owner) == ({}, 0)


async def test_k3_media_confirmation_then_missing_goal_uses_checkpoint(setup):
    agent, runtime, _ = setup
    calls = []

    class Parser:
        async def extract(self, refs, kind, agent_id):
            calls.append(kind)
            return MediaExtraction(
                kind="food", rows=[{"name": "米饭", "grams": 200, "source": "media"}]
            )

    agent.media_parser = Parser()
    runtime.request.capability_id = "health.k3"
    runtime.request.media_scope = ["meal"]
    from personal_agent.contracts.media import MediaPart

    runtime.request.inputs = [
        MediaPart(
            kind="media",
            media=MediaRef(
                media_id="meal",
                mime_type="image/png",
                uri="memory:meal",
                sha256="synthetic",
                source="benchmark",
            ),
        )
    ]
    runtime.request.constraints = {"arguments": {"media_ids": ["meal"], "allergies": []}}
    preview = await agent.run(runtime)
    runtime.request.clarification_answers = {
        "confirmation_id": preview.clarification.resume_token,
        "approved": True,
    }
    missing = await agent.run(runtime)
    values = {
        "body_metrics.age": 28,
        "body_metrics.height_cm": 175,
        "body_metrics.sex": "male",
        "body_metrics.weight_kg": 80,
        "body_metrics.activity": "light",
    }
    for _ in range(3):
        assert missing.status == AgentStatus.NEEDS_INPUT, missing.model_dump()
        missing = await answer(
            agent,
            runtime,
            missing,
            {name: values[name] for name in missing.clarification.missing_fields},
        )
        if missing.status == AgentStatus.SUCCESS:
            break
    assert missing.status == AgentStatus.SUCCESS
    assert calls == ["food"]
    assert missing.structured_output["data"]["steps"][0]["data"]["total_kcal"] == 232


async def test_k4_image_redirect_can_resume_text(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "health.k4"
    runtime.request.constraints = {"arguments": {"has_image": True}}
    free_text(agent, runtime, verdicts={
        "鼻塞": {"symptom_present": True, "triage_departments": ["耳鼻喉科"]}})
    first = await agent.run(runtime)
    done = await answer(
        agent,
        runtime,
        first,
        {"symptoms": "鼻塞，嗓子疼", "duration": "两天", "accompanying": "没有呼吸困难"},
    )
    assert done.status == AgentStatus.SUCCESS
    assert done.structured_output["safety_level"] == "L1"
    assert done.structured_output["data"]["steps"][-1]["data"]["departments"] == ["耳鼻喉科"]


def test_pending_capacity_and_copy_isolation():
    vault = ClarificationVault(max_pending=1)
    ctx = HealthContext("synthetic-owner", "task", clarifications=vault)
    action = {"tool": "health.calculate_body_metrics", "arguments": {"height_cm": 175}}
    token = vault.create(ctx, action, ["weight_kg"])
    action["arguments"]["height_cm"] = 10
    with pytest.raises(HealthError, match="上限"):
        vault.create(ctx, action, ["weight_kg"])
    item = vault.take(token, ctx, {"weight_kg": 80})
    assert item.action["arguments"]["height_cm"] == 175
    with pytest.raises(HealthError):
        vault.take(token, ctx, {"weight_kg": 80})


async def test_profile_field_correction_preserves_other_values(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H1"
    runtime.request.constraints = {"arguments": {"patch": {"age": -1, "weight_kg": 80}}}
    first = await agent.run(runtime)
    assert first.clarification.missing_fields == ["patch.age"]
    draft = await answer(agent, runtime, first, {"patch.age": 30})
    assert draft.structured_output["data"]["profile"]["weight_kg"] == 80
    assert draft.structured_output["data"]["profile"]["age"] == 30
    assert agent.store.read_profile(agent.owner) == ({}, 0)


@pytest.mark.parametrize("response", ['{"weight_kg":80}', "cancel"])
async def test_cli_interactive_completion_and_cancel(monkeypatch, capsys, response):
    from personal_agent.agents.health import __main__ as cli

    monkeypatch.delenv("HEALTH_DATA_DIR", raising=False)
    monkeypatch.setenv("HEALTH_USER_ID", "synthetic-owner")
    monkeypatch.setattr(cli.StdioHealthSync, "from_env", lambda owner: None)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    inputs = iter(['{"metrics":["bmi"],"height_cm":175}', response])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    args = SimpleNamespace(
        tool="health.calculate_body_metrics",
        read_profile=False,
        allow_model_data=False,
        no_phone_sync=True,
        native_tools=False,
    )
    await cli.run(args)
    out = capsys.readouterr().out
    assert '"resume_token"' in out
    if response == "cancel":
        assert "已取消补全" in out and '"bmi": 26.1' not in out
    else:
        assert '"bmi": 26.1' in out


def test_confirmation_action_and_payload_are_independent():
    from personal_agent.agents.health.context import ConfirmationVault

    vault = ConfirmationVault()
    ctx = HealthContext("synthetic-owner", "task", confirmations=vault)
    shared = {"mode": "estimate"}
    token = vault.create(
        ctx, "food", {"request": shared}, {"tool": "health.manage_diet", "arguments": shared}
    )
    pending = vault.peek(token, ctx)
    pending.action["arguments"]["body_metrics"] = {"age": 30}
    shared["mode"] = "plan"
    assert pending.payload["request"] == {"mode": "estimate"}


async def test_long_clarification_red_flag_is_not_blocked_by_schema(setup):
    agent, runtime, _ = setup
    first = await agent.run(runtime)
    free_text(agent, runtime, verdicts={
        "呼吸困难": {"emergency": True, "emergency_code": "breathing"}})
    result = await answer(agent, runtime, first, {"symptoms": "描述" * 3000 + "呼吸困难"})
    assert result.structured_output["safety_level"] == "L3"
    # The emergency keyword only forces screening of the answer; the planner is never reached.
    assert runtime.models.calls == 0


class AnswerPlanner(Planner):
    """The answer-card parser turns "no" into [] while the planner stays untouched."""

    def __init__(self):
        super().__init__()
        self.answer_inputs = []

    async def complete_inner(self, request):
        self.calls += 1
        if "补答解析器" in request.messages[0].content:
            payload = json.loads(request.messages[1].content)
            self.answer_inputs.append(payload)
            structured = {k: ([] if v == "no" else v) for k, v in payload["answers"].items()}
            return ModelResponse(
                content=json.dumps(structured),
                model="synthetic-model",
                usage=Usage(input_tokens=10, output_tokens=10),
            )
        return await super().complete_inner(request)


async def test_resume_lets_the_model_interpret_a_no_answer(setup):
    agent, runtime, _ = setup
    agent.allow_model_data = True
    model = AnswerPlanner()
    runtime.models = model
    runtime.request.capability_id = "H6"
    runtime.request.constraints = {"arguments": {"goal": "maintain", "minutes_per_session": 40}}
    first = await agent.run(runtime)
    partial = await answer(agent, runtime, first, {"sessions_per_week": 3})
    done = await answer(agent, runtime, partial, {"venue": "home", "limitations": "no"})
    assert done.status == AgentStatus.SUCCESS
    assert len(done.structured_output["data"]["sessions"]) == 3
    assert any(item["answers"] == {"venue": "home", "limitations": "no"} for item in model.answer_inputs)


async def test_h6_asks_enum_fields_as_chinese_choices(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H6"
    runtime.request.constraints = {"arguments": {"goal": "fat_loss", "limitations": []}}
    first = await agent.run(runtime)
    specs = first.structured_output["data"]["field_specs"]
    assert specs["venue"]["kind"] == "single_choice"
    assert {o["value"] for o in specs["venue"]["options"]} == {"home", "gym", "outdoor"}
    assert all(o["label"] != o["value"] for o in specs["venue"]["options"])
    assert specs["sessions_per_week"]["kind"] == "number"
    assert "venue" not in first.structured_output["explanation"]


async def test_answer_parser_sees_allowed_options(setup):
    agent, runtime, _ = setup
    agent.allow_model_data = True
    model = AnswerPlanner()
    runtime.models = model
    runtime.request.capability_id = "H6"
    runtime.request.constraints = {
        "arguments": {"goal": "fat_loss", "sessions_per_week": 3, "minutes_per_session": 40, "limitations": []}
    }
    first = await agent.run(runtime)
    await answer(agent, runtime, first, {"venue": "健身房"})
    sent = model.answer_inputs[-1]["fields"]["venue"]
    assert {o["value"] for o in sent["options"]} == {"home", "gym", "outdoor"}


def test_every_askable_field_and_enum_value_has_chinese_name():
    import typing

    from pydantic import BaseModel

    from personal_agent.agents.health.service import (
        ABILITIES,
        CLARIFY_LABELS,
        COMBINATIONS,
        INTERNAL_FIELDS,
        field_spec,
    )

    def models(annotation):
        args = typing.get_args(annotation) or (annotation,)
        return [a for a in args if isinstance(a, type) and issubclass(a, BaseModel)]

    def walk(schema, model, prefix, depth=0):
        for name, info in model.model_fields.items():
            if name in INTERNAL_FIELDS:
                continue
            nested = models(info.annotation)
            if nested and typing.get_origin(info.annotation) in (list, dict):
                yield schema, f"{prefix}{name}"  # asked as a whole (food list, report rows)
            elif nested and depth == 0:
                for sub in nested:
                    yield from walk(schema, sub, f"{prefix}{name}.", depth + 1)
            elif not nested:
                yield schema, f"{prefix}{name}"

    schemas = [ability.request for ability in ABILITIES.values()] + list(COMBINATIONS.values())
    paths = [item for schema in schemas for item in walk(schema, schema, "")]
    assert paths
    for schema, path in paths:
        key = path.rsplit(".", 1)[-1]
        assert key in CLARIFY_LABELS, f"{path} has no Chinese label"
        for option in field_spec(schema, path).get("options", []):
            assert option["label"] != option["value"], f"{path}={option['value']} has no Chinese label"


async def test_unfit_card_answer_is_missing_never_invalid(setup):
    agent, runtime, _ = setup
    runtime.request.capability_id = "H6"
    runtime.request.constraints = {
        "arguments": {"goal": "fat_loss", "sessions_per_week": 3, "minutes_per_session": 40, "limitations": []}
    }
    first = await agent.run(runtime)
    again = await answer(agent, runtime, first, {"venue": "你不用管"})
    assert again.status == AgentStatus.NEEDS_INPUT
    assert again.clarification.missing_fields == ["venue"]
    assert "invalid_fields" not in again.structured_output["data"]


def test_number_spec_carries_the_allowed_range():
    from personal_agent.agents.health.schemas import ExercisePlanRequest
    from personal_agent.agents.health.service import field_spec, fit_answers

    spec = field_spec(ExercisePlanRequest, "sessions_per_week")
    assert spec["min"] == 1 and spec["max"] == 7 and spec["integer"] is True
    fitted = fit_answers(ExercisePlanRequest, {"sessions_per_week": "3", "minutes_per_session": 999,
                                               "limitations": "膝伤", "venue": "健身房"})
    assert fitted == {"sessions_per_week": 3, "limitations": ["膝伤"]}


async def test_multi_action_need_info_still_carries_card_specs(setup):
    agent, runtime, _ = setup
    agent.allow_model_data = True

    class MultiPlanner(Planner):
        async def complete_inner(self, request):
            self.calls += 1
            return ModelResponse(
                content=json.dumps({"actions": [
                    {"tool": "health.calculate_body_metrics",
                     "arguments": {"metrics": ["bmi"], "height_cm": 168, "weight_kg": 60}},
                    {"tool": "health.generate_exercise_plan",
                     "arguments": {"goal": "fat_loss", "limitations": []}},
                ]}),
                model="synthetic-model",
                usage=Usage(input_tokens=10, output_tokens=10),
            )

    runtime.models = MultiPlanner()
    result = await agent.run(runtime)
    assert result.status == AgentStatus.NEEDS_INPUT
    specs = result.structured_output["data"]["field_specs"]
    assert specs and set(specs) == set(result.clarification.missing_fields)
    assert all(spec["label"] != field for field, spec in specs.items())


async def test_goal_suitability_is_answered_by_the_reply_stage(tmp_path):
    store = SQLiteHealthStore(tmp_path / "suit.db", os.urandom(32))
    agent = HealthAgent(owner="synthetic-owner", store=store, allow_model_data=True)
    prompts = []

    class Writer:
        async def complete(self, request):
            prompts.append(str(request.messages[0].content))
            return ModelResponse(
                content="**半年减 5 公斤节奏安全，建议先买一个月试课。**",
                model="synthetic-model",
                usage=Usage(model_calls=1, input_tokens=20, output_tokens=20),
            )

    runtime = ExecutionContext(
        request=AgentRequest(
            task_id="task", trace_id="trace", invocation_id="inv",
            goal="半年减 5 公斤，私教课每月 2 节，适不适合先买一个月",
            capability_id="H2",
            constraints={"arguments": {
                "metrics": ["bmi"], "height_cm": 168, "weight_kg": 60, "no_energy": True,
                "goal_weight_loss_kg": 5, "goal_weeks": 26,
            }},
        ),
        models=Writer(), tools=None, tracer=Tracer(),
        budget=SimpleNamespace(charge=lambda usage: None),
        media=None, profiles=None, policy=None,
    )
    done = await agent.run(runtime)
    assert done.status == AgentStatus.SUCCESS
    assert done.structured_output["data"]["suitability_question"] is True
    assert done.summary.startswith("**半年减 5 公斤")
    assert prompts and "评估题" in prompts[0]


def test_combined_steps_lift_the_assessment_fields():
    from personal_agent.agents.health.schemas import HealthAbilityResult
    from personal_agent.agents.health.service import combine

    bmi = HealthAbilityResult(
        sub_function="H2", safety_level="L1",
        data={"bmi": 21.3, "bmi_category": "正常", "suitability_question": True,
              "required_weekly_loss_kg": 0.2},
        explanation="BMI 21.3。",
    )
    phone = HealthAbilityResult(
        sub_function="H1", safety_level="L0", data={"coverage_by_day": {"2026-12-12": {}}},
        explanation="手机数据摘要。",
    )
    merged = combine([bmi, phone], "MULTI")
    assert merged.data["suitability_question"] is True
    assert merged.data["bmi"] == 21.3 and merged.data["required_weekly_loss_kg"] == 0.2


def test_assessment_view_drops_an_incidental_phone_step():
    from personal_agent.agents.health.service import _assessment_view

    view = {"data": {
        "suitability_question": True, "bmi": 21.3,
        "steps": [
            {"sub_function": "H2", "data": {"bmi": 21.3}},
            {"sub_function": "HEALTH_DATA", "data": {"available_days": []}},
        ],
        "available_days": [], "missing_days": ["2026-12-14"], "coverage_by_day": {},
    }}
    cleaned = _assessment_view(view)["data"]
    assert [s["sub_function"] for s in cleaned["steps"]] == ["H2"]
    assert "available_days" not in cleaned and "missing_days" not in cleaned
    plain = {"data": {"steps": [{"sub_function": "H2"}]}}
    assert _assessment_view(plain) is plain
