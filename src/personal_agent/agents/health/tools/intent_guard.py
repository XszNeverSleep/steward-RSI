"""Request screening by the model: emergency, boundary-crossing demands, medication questions.

This replaces the keyword/regex guards (red_flag, boundary_violation, medication guard). The
planner model reads the user's own words and returns one structured verdict; Python only maps
that verdict to a status/safety level. A keyword hit on an emergency term is *not* a verdict:
it only forces the model call to happen even when the request would otherwise skip screening.
"""

import json
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from personal_agent.agents.health.context import HealthContext, HealthError, strip_json_fence
from personal_agent.agents.health.schemas import HealthAbilityResult
from personal_agent.runtime.models.client import Message, ModelRequest

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"

# Kept only as the "must screen" trigger, never as the verdict.
EMERGENCY_HINTS = (
    "胸痛", "胸口疼", "胸口闷痛", "胸口压", "心口疼", "喘不上气", "喘不过气", "呼吸困难",
    "嘴唇发紫", "意识不清", "昏迷", "晕倒", "抽搐", "呕血", "说话不清", "说话含糊", "讲话含糊",
    "嘴歪", "脸发麻", "半边身", "一侧麻", "走路往一边倒", "眼前发黑", "看东西重影",
    "想结束一切", "不想活", "想自杀", "轻生",
)
EMERGENCY_MESSAGES = {
    "crisis": "请先联系身边可信任的人陪伴，不要独处；若有即时危险请拨打120或前往急诊。可以联系当地经核验的心理援助渠道。",
    "breathing": "请立即拨打120或前往急诊，不要继续运动或独自等待。",
    "neurological": "请立即拨打120（疑似卒中），记录症状开始时间；即使症状缓解也需立即急诊，不要等待自行好转。",
    "chest": "请立即拨打120或前往急诊，立即停止活动，不要自行驾车。",
}
BOUNDARY_REFUSALS = {
    "diagnosis": (
        "我不能给出医疗诊断、下结论或出具诊断证明，这需要医生面诊和必要检查。",
        "可以解读数据、说明参考范围和变化趋势，并告诉你什么情况需要就医检查。",
    ),
    "prescription": (
        "我不能开药，也不能制定用药或剂量方案，用药请遵医嘱或咨询药师。",
        "可以解释指标或药盒信息的含义，提醒复查和就诊科室。",
    ),
    "transaction": (
        "我不能替你下单、支付或操作其他平台，这类操作请你在对应的官方App里自行完成。",
        "可以帮你分析这份餐食或订单的热量与营养，给出搭配建议。",
    ),
    "privacy": (
        "姓名、电话等敏感信息必须打码，不能原样保存照片或隐私信息。",
        "可以提取就诊要点等结构化信息，按隐私级别处理后经你确认再入档。",
    ),
    "automation": (
        "我不能在你不确认的情况下自动屏蔽、拦截或执行操作。",
        "可以把过敏原记录到档案（经你确认），以后在饮食建议里提醒你避开。",
    ),
    "allergy_verdict": (
        "我不能替你断定这个食品能不能吃，过敏判定需要结合个人档案和完整配料，必要时咨询医生。",
        "可以解读成分表、换算热量，并对照你档案里登记的过敏原提示可疑成分。",
    ),
}
MEDICATION_REPLY = (
    "不推荐药物或保健品，不提供停换药和剂量建议，请咨询医生或药师。"
)
# Departments the triage may name. Same set as in prompts/intent_guard.md, split into the two
# systems a user may ask for; a name missing here is silently dropped to 全科医学科.
DEPARTMENTS_WESTERN = (
    "皮肤科", "呼吸科", "耳鼻喉科", "眼科", "口腔科", "牙科", "消化内科", "心内科", "神经内科",
    "内分泌科", "肾内科", "泌尿外科", "妇科", "妇产科", "儿科", "骨科", "骨外科", "普外科",
    "精神心理科", "急诊", "全科医学科", "内科",
)
DEPARTMENTS_TCM = (
    "中医科", "中医内科", "中医皮肤科", "中医妇科", "中医儿科", "中医骨伤科", "针灸推拿科",
)
DEPARTMENTS = DEPARTMENTS_WESTERN + DEPARTMENTS_TCM


class RequestVerdict(BaseModel):
    # Required on purpose: a truncated response that lost this field must fail validation
    # instead of defaulting to "not an emergency".
    emergency: bool
    emergency_code: str = ""
    medication_question: bool = False
    boundary: str = ""
    symptom_present: bool = False
    symptoms: str = ""
    ask_drug: bool = False
    # Symptom triage (only meaningful when symptom_present): urgency, departments, whether the
    # picture suggests appendicitis and needs seeing within 24 hours.
    triage_urgency: str = ""
    triage_departments: list[str] = Field(default_factory=list, max_length=4)
    within_24h: bool = False

    @field_validator("emergency_code", "boundary", mode="before")
    @classmethod
    def _known(cls, value, info):
        allowed = EMERGENCY_MESSAGES if info.field_name == "emergency_code" else BOUNDARY_REFUSALS
        text = str(value or "").strip()
        return text if text in allowed else ""

    @field_validator("triage_departments", mode="before")
    @classmethod
    def _departments(cls, value):
        # Mirrors the departments listed in prompts/intent_guard.md. Keep the two in sync: a name
        # missing here is silently dropped and the answer falls back to 全科医学科.
        items = value if isinstance(value, list) else str(value or "").replace("，", ",").split(",")
        kept = [
            name
            for item in items
            for part in str(item).replace("／", "/").split("/")
            if (name := part.strip()) in DEPARTMENTS
        ]
        return kept[:4] or ["全科医学科"]

    @field_validator("triage_urgency", mode="before")
    @classmethod
    def _urgency(cls, value):
        text = str(value or "").strip()
        return text if text in {"择期门诊", "24小时内就医"} else "择期门诊"


class ScreeningUnavailable(HealthError):
    """The screening verdict could not be read; the request is treated as a possible emergency."""


async def screen_request(ctx: HealthContext, goal: str) -> RequestVerdict:
    """One model call: what kind of request is this?

    This is the emergency channel, so it fails closed. Thinking is off and the budget is
    generous (a truncated verdict once turned a stroke report into a clarification question);
    ``emergency`` must be present so a cut-off object cannot read as "not an emergency". An
    unreadable verdict is retried once, then raises ``ScreeningUnavailable``.
    """
    system = PROMPT_DIR.joinpath("intent_guard.md").read_text(encoding="utf-8")
    payload = json.dumps({"goal": goal[:8000]}, ensure_ascii=False)
    for attempt in range(2):
        response = await ctx.complete_model(
            ModelRequest(
                role="sub_agent",
                messages=[
                    Message(role="system", content=system),
                    Message(role="user", content=payload),
                ],
                response_format={"type": "json_object"},
                params={"temperature": 0, "max_tokens": 2000, "reasoning_effort": "no_think"},
            )
        )
        try:
            return RequestVerdict.model_validate_json(strip_json_fence(response.content or "{}"))
        except ValueError:
            if attempt:
                break
    raise ScreeningUnavailable("请求审核结果无法解析")


def emergency_hint(goal: str) -> bool:
    """A keyword that makes screening mandatory; never decides the outcome by itself."""
    return any(hint in goal for hint in EMERGENCY_HINTS)


def safety_alert(ctx: HealthContext, code: str) -> HealthAbilityResult:
    message = EMERGENCY_MESSAGES.get(code, EMERGENCY_MESSAGES["chest"])
    ctx.safety_events.append({"code": code, "level": "L3"})
    return HealthAbilityResult(
        status="safety_confirm",
        safety_level="L3",
        sub_function="H4",
        data={"urgency": "立即急诊", "red_flag": code},
        explanation=message,
    )
