"""Isolated/account consoles must not call phone tools that were never wired."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import HealthAction
from personal_agent.agents.health.service import HealthService
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse

OWNER = "isolated-owner"


class Provider:
    owner = OWNER
    delivery_mode = "pull"

    async def call(self, name, arguments):
        return {
            "samples": [], "lastSuccessfulSync": datetime.now(UTC).isoformat(),
            "rangeComplete": True, "truncated": False, "byDay": {},
        }


class CaptureModel:
    def __init__(self):
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            content=json.dumps({"tool": "health.out_of_scope", "arguments": {}}),
            model="fake", usage=Usage(model_calls=1, input_tokens=10, output_tokens=10),
        )


def make_ctx(health_data=None):
    return HealthContext(
        owner=OWNER, task_id="no-phone", health_data=health_data,
        phone_metrics=frozenset({"steps"}), max_steps=20,
    )


def phone_action(tool="health.query_phone_data"):
    return HealthAction(tool=tool, arguments={"metrics": ["steps"]})


async def test_planned_phone_action_fails_with_actionable_message():
    service = HealthService()
    result = await service._execute_planned_action(make_ctx(), phone_action())
    assert result.status == "fail"
    assert result.data["phone_cache_unavailable"] is True
    assert "当前入口未接入手机健康数据" in result.explanation
    assert "本机控制台" in result.explanation


async def test_sync_phone_action_is_guarded_too():
    result = await HealthService()._execute_planned_action(
        make_ctx(), HealthAction(tool="health.sync_phone_data", arguments={"metrics": ["steps"]})
    )
    assert result.status == "fail" and result.sub_function == "PHONE_SYNC"


async def test_no_phone_prompt_is_added_to_planner_system():
    ctx = make_ctx()
    model = CaptureModel()
    ctx.model, ctx.allow_model_data = model, True
    await HealthService()._plan_and_run(ctx, "我昨天睡眠怎么样", SimpleNamespace(medication_question=False))
    system = model.requests[0].messages[0].content
    assert "当前入口未接入手机健康数据能力" in system
    assert "不要编造步数、心率或睡眠数值" in system


async def test_wired_provider_still_executes_phone_action():
    result = await HealthService()._execute_planned_action(make_ctx(Provider()), phone_action())
    assert result.status == "success"
    assert result.sub_function == "HEALTH_DATA"


def test_unavailable_entry_uses_dedicated_control_ability():
    result = HealthService()._control(
        HealthAction(tool="health.phone_data_unavailable", arguments={})
    )
    assert result.status == "fail" and result.sub_function == "HEALTH_DATA"
    assert "这不是缺少权限或医疗问题" in result.explanation
    assert "咨询相应专业人士" not in result.explanation


async def test_no_phone_prompt_points_at_dedicated_ability():
    ctx = make_ctx()
    model = CaptureModel()
    ctx.model, ctx.allow_model_data = model, True
    await HealthService()._plan_and_run(ctx, "我昨天睡眠数据是多少", SimpleNamespace(medication_question=False))
    system = model.requests[0].messages[0].content
    assert "health.phone_data_unavailable" in system
    assert "不要用health.out_of_scope" in system
    assert '"health.query_phone_data":' not in system  # removed from the rendered catalog


async def test_wired_entry_does_not_offer_unavailable_ability():
    ctx = make_ctx(Provider())
    model = CaptureModel()
    ctx.model, ctx.allow_model_data = model, True
    await HealthService()._plan_and_run(ctx, "查一下步数", SimpleNamespace(medication_question=False))
    assert "health.phone_data_unavailable" not in model.requests[0].messages[0].content
