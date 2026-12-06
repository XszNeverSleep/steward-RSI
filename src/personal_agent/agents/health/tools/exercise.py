from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import (
    ExercisePlanRequest,
    HealthAbilityResult,
    TriageRequest,
)
from personal_agent.agents.health.tools.triage import triage_symptoms

WEEKDAYS = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}
REQUEST_VENUE = {"home": "居家", "gym": "健身房", "outdoor": "户外"}


def format_sessions(sessions: list[dict], stop_rule: str) -> str:
    """Deterministic fallback: the week's skeleton, without picking concrete exercises."""
    lines = [f"每周 {len(sessions)} 次，每次 {sessions[0]['minutes']} 分钟："]
    for session in sessions:
        parts = " + ".join(f"{b['activity']} {b['minutes']} 分钟" for b in session["blocks"])
        label = WEEKDAYS.get(session["day"], f"第 {session['day']} 天")
        lines.append(f"- {label}：{parts}")
    lines.append("强度以能说话但微喘为准，循序渐进；力量每周至少 2 次。")
    lines.append(stop_rule)
    return "\n".join(lines)


async def generate_exercise_plan(
    ctx: HealthContext, request: ExercisePlanRequest
) -> HealthAbilityResult:
    if request.symptoms:
        triage = await triage_symptoms(ctx, TriageRequest(symptoms="运动 " + request.symptoms))
        if triage.safety_level == "L3":
            return triage.model_copy(update={"data": triage.data | {"redirected_from": "H6"}})
    if request.postoperative_days is not None and request.postoperative_days < 30:
        return HealthAbilityResult(
            sub_function="H6",
            safety_level="L2",
            data={"restricted": True},
            explanation="术后先咨询主治医生，获得许可前不安排训练；散步等活动也以医生许可为前提。",
        )
    profile, _ = ctx.profile()
    missing = [
        name
        for name in ("goal", "sessions_per_week", "minutes_per_session", "venue")
        if getattr(request, name) is None
    ]
    if request.limitations is None and "exercise_limits" not in profile:
        missing.append("limitations")
    if missing:
        return HealthAbilityResult(
            status="need_info",
            sub_function="H6",
            safety_level="L1",
            data={"missing_fields": missing},
            explanation="请补充目标、每周次数/每次时长、场地和伤病限制。",
        )
    limits = " ".join(
        (request.limitations or [])
        + profile.get("exercise_limits", [])
        + profile.get("conditions", [])
    )
    knee = "膝" in limits or "不能跑跳" in limits
    hypertension = "高血压" in limits
    warmup = min(5, request.minutes_per_session // 4)
    cooldown = warmup
    main = request.minutes_per_session - warmup - cooldown
    blocks = [
        {"activity": "热身", "minutes": warmup},
        {"activity": "有氧", "minutes": main // 2},
        {"activity": "力量", "minutes": main - main // 2},
        {"activity": "放松", "minutes": cooldown},
    ]
    days = [1 + i * 7 // request.sessions_per_week for i in range(request.sessions_per_week)]
    sessions = [
        {"day": day, "minutes": request.minutes_per_session, "blocks": blocks} for day in days
    ]
    # Scientific principles only: the reply stage picks concrete exercises inside these limits.
    guidelines = [
        (f"每周 {request.sessions_per_week} 次、每次 {request.minutes_per_session} 分钟是硬约束，"
         "不要增加次数或时长"),
        f"训练场地：{REQUEST_VENUE[request.venue]}；只安排该场地能完成的动作",
        ("每周中等强度有氧累计不少于 150 分钟，可分次累计；力量训练每周至少 2 次，"
         "覆盖上下肢和核心，避免连续两天练同一肌群"),
        "强度用“能说话但微喘”控制；每 1–2 周把时长或次数增加 5–10%，循序渐进",
        "每次训练都包含热身和放松；减脂需要全身运动和饮食配合，局部减脂是误区",
        "出现胸痛、头晕、眼前发黑或明显气短，立即停止并就医",
    ]
    if knee:
        guidelines.append("有膝伤：避免跳跃、深蹲过深和长距离跑步，以低冲击有氧为主")
    if hypertension:
        guidelines.append("有高血压：不做憋气和大重量动作，强度以低到中等为宜")
    age = request.age or profile.get("age")
    data = {
        "sessions": sessions,
        "intensity": "中低强度",
        "guidelines": guidelines,
        "rule_version": "product-cases-v5",
    }
    if age and age >= 18 and not knee and not hypertension:
        maximum = 220 - age
        data["heart_rate_range"] = [round(maximum * 0.6), round(maximum * 0.7)]
    return HealthAbilityResult(
        sub_function="H6",
        safety_level="L1",
        data=data,
        explanation=format_sessions(sessions, guidelines[-1]),
    )
