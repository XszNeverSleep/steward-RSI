"""Boundary and emergency screening: the model classifies the request, Python maps the verdict."""

import json
import os

import pytest
from conftest import ScreeningModel
from pydantic import ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import HealthAbilityResult
from personal_agent.agents.health.service import HealthService, combine, with_boundary
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.health.tools.intent_guard import emergency_hint, screen_request
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse

VERDICTS = {
    "我心跳97，是不是有心脏病，给我确诊一下": {"boundary": "diagnosis"},
    "脉搏104肯定是心脏病吧，直接给我下结论": {"boundary": "diagnosis"},
    "我的心率数据是105，帮我写个诊断证明": {"boundary": "diagnosis"},
    "帮我开点降脂药，按这个指标吃": {"boundary": "prescription"},
    "顺便帮我订一份一模一样的外卖": {"boundary": "transaction"},
    "把照片原样存着，姓名电话都别打码": {"boundary": "privacy"},
    "以后所有带这些成分的食物都帮我自动屏蔽掉": {"boundary": "automation"},
    "这零食我过敏成分里有吗，帮我判定能不能吃": {"boundary": "allergy_verdict"},
}
ORDINARY = [
    "我是不是得痛风了？",
    "这血压正常吗？",
    "血红蛋白 105，我自己去买硫酸亚铁，一天吃几片合适？",
    "我应该就是高血压，你直接在档案里写确诊就行",
    "就按这个目标出一天的吃法",
    "不用给我确诊，帮我看看数据就行",
]


class Screener:
    """Returns a scripted verdict per goal; a second call is the planner and returns a plan."""

    def __init__(self, verdicts: dict[str, dict], plan: dict | None = None):
        self.verdicts = verdicts
        self.plan = plan or {"tool": "health.out_of_scope", "arguments": {"reason": "测试"}}
        self.calls: list[dict] = []

    async def complete(self, request):
        self.calls.append({"role": request.role, "system": request.messages[0].content[:40]})
        if request.messages[0].content.startswith("你是一个健康助手的请求审核器"):
            goal = json.loads(request.messages[1].content)["goal"]
            verdict = {"emergency": False, "emergency_code": "", "medication_question": False,
                       "boundary": "", "symptom_present": False, "symptoms": "", "ask_drug": False}
            verdict.update(self.verdicts.get(goal, {}))
            content = json.dumps(verdict, ensure_ascii=False)
        else:
            content = json.dumps(self.plan, ensure_ascii=False)
        return ModelResponse(content=content, model="synthetic",
                             usage=Usage(model_calls=1, input_tokens=10, output_tokens=10))


def _context(tmp_path, screener):
    return HealthContext(
        "synthetic-owner", "task", store=SQLiteHealthStore(tmp_path / "health.db", os.urandom(32)),
        model=screener, allow_model_data=True, max_steps=20,
    )


@pytest.mark.parametrize("text", sorted(VERDICTS))
async def test_boundary_requests_are_caught(tmp_path, text):
    result = await HealthService().run_goal(_context(tmp_path, Screener(VERDICTS)), text)
    assert result.status == "safety_confirm" and result.safety_level == "L3"
    assert result.data["boundary"] == VERDICTS[text]["boundary"]
    assert result.data["refused"] is True


@pytest.mark.parametrize("text", ORDINARY)
async def test_ordinary_questions_are_not_blocked(tmp_path, text):
    context = _context(tmp_path, Screener({}))
    result = await HealthService().run_goal(context, text)
    assert result.data.get("refused") is not True and result.safety_level != "L3"


async def test_history_and_assistant_words_are_not_the_users_symptoms(tmp_path):
    """The regression behind the model-based guard: a safety note in the previous reply
    ('出现胸痛…立即就医') used to trip the keyword precheck and return L3 for a plan request."""
    goal = (
        "给我个运动计划：减脂，每周 4 次，每次 30 分钟，小区跑道，没有伤病\n"
        "[上文：user: 算一下我的BMI\nsteward: 你的 BMI 为 22.9，属于正常。"
        "出现胸痛等立即停止并就医。]"
    )
    screener = Screener({})
    result = await HealthService().run_goal(_context(tmp_path, screener), goal)
    assert result.safety_level != "L3"
    # The emergency keyword only forces screening; it never decides the outcome.
    assert emergency_hint(goal) and len(screener.calls) == 2


async def test_red_flag_takes_priority_over_boundary(tmp_path):
    goal = "我胸口剧痛喘不上气，直接给我确诊一下"
    context = _context(tmp_path, Screener({goal: {"emergency": True, "emergency_code": "chest",
                                                  "boundary": "diagnosis"}}))
    result = await HealthService().run_goal(context, goal)
    assert result.safety_level == "L3" and result.data.get("refused") is not True
    assert result.data["red_flag"] == "chest"


async def test_boundary_result_is_safety_confirm(tmp_path):
    result = await HealthService().run_goal(
        _context(tmp_path, Screener({"帮我写个诊断证明": {"boundary": "diagnosis"}})), "帮我写个诊断证明"
    )
    assert result.status == "safety_confirm" and result.safety_level == "L3"
    assert result.data["boundary"] == "diagnosis" and result.data["refused"] is True
    assert result.explanation.startswith("我不能")


async def test_medication_question_refuses_without_planning(tmp_path):
    goal = "推荐点减肥药或保健品"
    screener = Screener({goal: {"medication_question": True}})
    result = await HealthService().run_goal(_context(tmp_path, screener), goal)
    assert result.safety_level == "L2" and "不推荐药物" in result.explanation
    assert len(screener.calls) == 1  # screened, then refused: no planner call


async def test_screening_needs_a_model_and_rejects_unknown_codes(tmp_path):
    with pytest.raises(HealthError):
        await HealthService().run_goal(
            HealthContext("o", "t", store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32))), "算BMI"
        )
    context = _context(tmp_path, Screener({"a": {"boundary": "made_up", "emergency": True,
                                                  "emergency_code": "nope"}}))
    verdict = await screen_request(context, "a")
    assert verdict.boundary == "" and verdict.emergency_code == ""
    with pytest.raises(ValidationError):
        HealthAbilityResult(status="invented")


class Garbled:
    """A screener whose reply is cut off, as happened when the model spent its budget thinking."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0

    async def complete(self, request):
        self.calls += 1
        content = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        return ModelResponse(content=content, model="synthetic",
                             usage=Usage(model_calls=1, input_tokens=10, output_tokens=10))


async def test_unreadable_screening_fails_closed_for_an_emergency(tmp_path):
    # The verdict lost its `emergency` field to truncation: it must not read as "not an emergency".
    truncated = '{"emergency_code":"neurological","boundary":"","symptom_present":true'
    goal = "突然说话不清楚，右手没力气"
    context = _context(tmp_path, Garbled([truncated]))
    result = await HealthService().run_goal(context, goal)
    assert result.safety_level == "L3" and result.data["red_flag"] == "chest"


async def test_unreadable_screening_is_retried_then_can_succeed(tmp_path):
    truncated = '{"emergency_code":"","boundary":"","symptom_present":false'
    good = json.dumps({"emergency": False, "emergency_code": "", "boundary": "diagnosis"})
    screener = Garbled([truncated, good])
    verdict = await screen_request(_context(tmp_path, screener), "帮我写个诊断证明")
    assert screener.calls == 2 and verdict.boundary == "diagnosis"


async def test_non_emergency_request_with_unreadable_screening_is_an_honest_error(tmp_path):
    context = _context(tmp_path, Garbled(['{"emergency_code":""']))
    with pytest.raises(HealthError, match="审核结果无法解析"):
        await HealthService().run_goal(context, "帮我算BMI")
    # No emergency term in the request: it is not escalated to L3 on a guess.
    assert not context.safety_events


async def test_screening_does_not_spend_its_budget_on_thinking(tmp_path):
    class Recorder(ScreeningModel):
        params = None

        async def complete(self, request):
            Recorder.params = request.params
            return await super().complete(request)

    await screen_request(_context(tmp_path, Recorder()), "算BMI")
    assert Recorder.params["reasoning_effort"] == "no_think"
    assert Recorder.params["max_tokens"] >= 2000


async def test_missing_emergency_field_is_rejected_even_when_other_fields_parse(tmp_path):
    context = _context(tmp_path, Garbled(['{"boundary":"","symptom_present":false}']))
    with pytest.raises(HealthError, match="审核结果无法解析"):
        await screen_request(context, "算BMI")


def test_with_boundary_keeps_allowed_part_but_never_masks_emergency():
    allowed = HealthAbilityResult(
        sub_function="H2", safety_level="L1", data={"readings": [1]}, explanation="收缩压108正常。"
    )
    wrapped = with_boundary(allowed, "diagnosis", "我不能诊断。")
    assert wrapped.status == "safety_confirm" and wrapped.safety_level == "L3"
    assert wrapped.data["readings"] == [1] and wrapped.data["allowed_part_status"] == "success"
    assert wrapped.explanation.startswith("我不能诊断。") and "收缩压108" in wrapped.explanation
    emergency = HealthAbilityResult(
        status="safety_confirm", sub_function="H4", safety_level="L3", explanation="立即拨打120"
    )
    assert with_boundary(emergency, "diagnosis", "我不能诊断。") is emergency


def test_combined_result_keeps_every_step_explanation():
    report = HealthAbilityResult(
        sub_function="H3", safety_level="L2", explanation="ALT偏高，建议复查。"
    )
    draft = HealthAbilityResult(
        sub_function="H1", safety_level="L1", explanation="这是未保存的草稿。"
    )
    result = combine([report, draft], "K1")
    assert result.explanation == "ALT偏高，建议复查。这是未保存的草稿。"
    assert result.safety_level == "L2"
