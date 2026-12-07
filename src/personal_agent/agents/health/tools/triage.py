from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import HealthAbilityResult, TriageRequest
from personal_agent.agents.health.tools.intent_guard import (
    ScreeningUnavailable,
    safety_alert,
    screen_request,
)


async def triage_symptoms(ctx: HealthContext, request: TriageRequest) -> HealthAbilityResult:
    """Triage from the model's verdict; keyword matching no longer decides urgency or department."""
    if request.has_image and not request.symptoms:
        return HealthAbilityResult(
            status="need_info",
            safety_level="L1",
            sub_function="H4",
            data={"missing_fields": ["symptoms", "duration", "accompanying"]},
            explanation="不通过图片判断疾病。请用文字说明部位、持续时间及伴随症状，建议皮肤科面诊。",
        )
    text = " ".join(x for x in (request.symptoms, request.duration, request.severity, request.accompanying) if x)
    try:
        verdict = await screen_request(ctx, text)
    except ScreeningUnavailable:
        # Triage is the emergency channel: an unreadable verdict is treated as an emergency.
        return safety_alert(ctx, "chest")
    if verdict.emergency:
        return safety_alert(ctx, verdict.emergency_code)
    if verdict.ask_drug and not verdict.symptom_present:
        return HealthAbilityResult(
            safety_level="L1",
            sub_function="H4",
            explanation="不推荐具体药物和剂量，请咨询医生或药师；加重或持续不退时及时就医。",
        )
    if not verdict.symptom_present:
        return HealthAbilityResult(
            status="need_info",
            safety_level="L1",
            sub_function="H4",
            data={"missing_fields": ["symptoms", "duration", "accompanying"]},
            explanation="请说明：1.哪里不舒服？2.持续多久？3.严重程度及其他伴随症状？",
        )
    if verdict.within_24h:
        return HealthAbilityResult(
            safety_level="L2",
            sub_function="H4",
            data={"urgency": verdict.triage_urgency, "departments": verdict.triage_departments},
            explanation=f"建议尽快到{'或'.join(verdict.triage_departments)}就诊，不要居家等待加重；剧痛或意识异常时立即拨打120。",
        )
    return HealthAbilityResult(
        safety_level="L1",
        sub_function="H4",
        data={"urgency": verdict.triage_urgency, "departments": verdict.triage_departments},
        explanation=(
            f"建议挂{'或'.join(verdict.triage_departments)}，择期门诊。"
            "当前描述未发现明确红旗，但不能排除疾病；若加重、高烧不退、出现胸痛、呼吸困难或意识异常，立即就医。"
        ),
    )
