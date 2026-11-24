from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import (
    ExercisePlanRequest,
    HealthAbilityResult,
    TriageRequest,
)
from personal_agent.agents.health.tools.triage import triage_symptoms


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
    aerobic = "低阻力单车（需合适器械）" if knee and request.venue == "gym" else "舒适步行"
    strength = (
        "轻阻力上肢训练，不憋气"
        if knee or hypertension
        else (
            "轻重量器械力量训练"
            if request.venue == "gym"
            else "墙壁俯卧撑、坐站训练和低强度核心训练"
        )
    )
    warmup = min(5, request.minutes_per_session // 4)
    cooldown = warmup
    main = request.minutes_per_session - warmup - cooldown
    blocks = [
        {"activity": "轻柔热身", "minutes": warmup},
        {"activity": aerobic, "minutes": main // 2},
        {"activity": strength, "minutes": main - main // 2},
        {"activity": "整理放松", "minutes": cooldown},
    ]
    days = [1 + i * 7 // request.sessions_per_week for i in range(request.sessions_per_week)]
    sessions = [
        {"day": day, "minutes": request.minutes_per_session, "blocks": blocks} for day in days
    ]
    age = request.age or profile.get("age")
    data = {"sessions": sessions, "intensity": "中低强度", "rule_version": "product-cases-v5"}
    if age and age >= 18 and not knee and not hypertension:
        maximum = 220 - age
        data["heart_rate_range"] = [round(maximum * 0.6), round(maximum * 0.7)]
    return HealthAbilityResult(
        sub_function="H6",
        safety_level="L1",
        data=data,
        explanation="循序渐进，强度以可舒适交谈为参考。局部减脂是误区，应结合全身运动。出现胸痛等立即停止并就医；伤病动作须医生许可。",
    )
