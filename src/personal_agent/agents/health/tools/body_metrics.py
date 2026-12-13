from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import BodyMetricsRequest, HealthAbilityResult

ACTIVITY_FACTORS = {
    "sedentary": 1.2,
    "light": 1.375,
    "moderate": 1.55,
    "active": 1.725,
    "very_active": 1.9,
}
INTAKE_FLOOR = {"female": 1200, "male": 1500, None: 0}
SAFE_WEEKLY_LOSS_KG = 1.0
OBESITY_ALERT_BMI = 30.0
SEVERE_THIN_BMI = 16.0
GOAL_DELTA = {"fat_loss": -500, "muscle_gain": 300, "maintain": 0}
ENERGY_METRICS = {"bmr", "tdee", "target_energy"}
FIELD_LABELS = {
    "height_cm": "身高",
    "weight_kg": "体重",
    "age": "年龄",
    "sex": "性别",
    "activity": "活动水平",
}
BMI_STANDARD = "BMI 成人中国标准：<18.5 偏瘦，18.5–23.9 正常，24–27.9 超重，≥28 肥胖。"
GOAL_LABELS = {"fat_loss": "减脂", "muscle_gain": "增肌", "maintain": "维持体重"}
# Population-average TDEE used when the user gives no body facts, so meal planning can still
# return a usable, clearly-labelled estimate instead of demanding numbers the user won't know.
POPULATION_TDEE = {"male": 2200, "female": 1800, None: 2000}


def mifflin_bmr(*, weight_kg: float, height_cm: float, age: int, sex: str) -> float:
    return 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if sex == "male" else -161)


def resolve_target_kcal(
    *,
    height_cm: float | None,
    weight_kg: float | None,
    age: int | None,
    sex: str | None,
    activity: str | None,
    goal: str | None,
) -> tuple[int, dict]:
    """Derive a daily calorie target from goal + body facts (no opaque target_kcal from the user).

    Precise (Mifflin BMR × activity + goal delta) when height/weight/age/sex are known; otherwise
    a population-average estimate. Applies the safe intake floor and refuses fat-loss for a thin BMI.
    """
    goal = goal or "maintain"
    basis: dict = {"goal": goal}
    bmi = weight_kg / (height_cm / 100) ** 2 if height_cm and weight_kg else None
    if bmi is not None:
        basis["bmi"] = round(bmi, 1)
        if goal == "fat_loss" and bmi < 18.5:
            goal = "maintain"
            basis["goal_adjusted"] = "你的 BMI 偏瘦，不建议减脂，已按维持体重安排"
    if height_cm and weight_kg and age is not None and sex:
        act = activity or "light"
        tdee = mifflin_bmr(weight_kg=weight_kg, height_cm=height_cm, age=age, sex=sex) * ACTIVITY_FACTORS[act]
        basis.update(method="personal", tdee_kcal=round(tdee), activity=act, activity_assumed=activity is None)
    else:
        tdee = POPULATION_TDEE.get(sex, POPULATION_TDEE[None])
        basis.update(method="estimate", tdee_kcal=round(tdee),
                     estimate_note="按一般成年人估算，告诉我身高、体重、年龄可更精准")
    target = tdee + GOAL_DELTA[goal]
    floor = INTAKE_FLOOR.get(sex) or INTAKE_FLOOR["female"]
    if target < floor:
        basis["intake_floor_applied"] = floor
        target = floor
    basis["goal"] = goal
    return round(target), basis


def _thin_result(bmi: float, data: dict) -> HealthAbilityResult:
    return HealthAbilityResult(
        sub_function="H2",
        safety_level="L2" if bmi < SEVERE_THIN_BMI else "L1",
        data=data | {"restricted": True, "missing_fields": []},
        explanation=BMI_STANDARD
        + f"你的 BMI 为 {bmi:.1f}，属于偏瘦，不建议减重，因此不提供减脂热量目标；"
        "建议均衡营养、适当增加优质蛋白和力量训练，保持健康体重。"
        + (
            "BMI 明显过低，可能存在营养不良风险，请尽快到营养科或内分泌科就医。"
            if bmi < SEVERE_THIN_BMI
            else "如有疑虑可咨询医生或营养师。"
        ),
    )


async def calculate_body_metrics(
    ctx: HealthContext, request: BodyMetricsRequest
) -> HealthAbilityResult:
    profile, _ = ctx.profile()
    updates = {
        name: profile[name]
        for name in ("height_cm", "weight_kg", "age", "sex", "activity")
        if getattr(request, name) is None and name in profile
    }
    if profile.get("pregnant") or profile.get("age", 120) < 18:
        updates["pregnant"] = True
    request = request.model_copy(update=updates)
    wanted = set(request.metrics)
    if request.goal != "maintain" and "heart_rate" not in wanted and not request.no_energy:
        wanted |= {"bmi"} | ENERGY_METRICS
    data = {"formula_version": "mifflin-st-jeor-v1", "units": {"energy": "kcal/day"}}
    missing = set()
    if request.pregnant or request.age is not None and request.age < 18:
        return HealthAbilityResult(
            sub_function="H2",
            safety_level="L2",
            data={"restricted": True},
            explanation="孕期请遵医嘱，不建议自行节食减重或计算减脂热量；"
            "未成年人处于生长发育期，不适用成人 BMI 标准和减重公式，"
            "不建议节食，请在家长陪同下咨询医生或营养师。",
        )
    bmi = None
    if "bmi" in wanted or "target_energy" in wanted:
        for name in ("height_cm", "weight_kg"):
            if getattr(request, name) is None:
                missing.add(name)
        if request.height_cm and request.weight_kg:
            bmi = request.weight_kg / (request.height_cm / 100) ** 2
            category = (
                "偏瘦" if bmi < 18.5 else "正常" if bmi < 24 else "超重" if bmi < 28 else "肥胖"
            )
            data.update(bmi=round(bmi, 1), bmi_category=category)
            if request.goal == "fat_loss" and bmi < 18.5:
                return _thin_result(bmi, data)
    if wanted & ENERGY_METRICS:
        for name in ("height_cm", "weight_kg", "age", "sex"):
            if getattr(request, name) is None:
                missing.add(name)
        if wanted & {"tdee", "target_energy"} and request.activity is None:
            missing.add("activity")
        if not missing & {"height_cm", "weight_kg", "age", "sex"}:
            bmr = (
                10 * request.weight_kg
                + 6.25 * request.height_cm
                - 5 * request.age
                + (5 if request.sex == "male" else -161)
            )
            if bmr <= 0:
                return HealthAbilityResult(
                    status="need_info",
                    sub_function="H2",
                    data={"missing_fields": ["age", "height_cm", "weight_kg"]},
                    explanation="输入参数不适合该公式，请核对年龄、身高和体重。",
                )
            data["bmr_kcal"] = round(bmr, 2)
            if wanted & {"tdee", "target_energy"} and request.activity is not None:
                tdee = bmr * ACTIVITY_FACTORS[request.activity]
                data["tdee_kcal"] = round(tdee)
                data["activity_factor"] = ACTIVITY_FACTORS[request.activity]
                if "target_energy" in wanted:
                    target = tdee + GOAL_DELTA[request.goal]
                    floor_kcal = INTAKE_FLOOR[request.sex]
                    if target < floor_kcal:
                        data["raw_target_kcal"] = round(target)
                        data["intake_floor_applied"] = floor_kcal
                        target = floor_kcal
                    if target <= 0:
                        return HealthAbilityResult(
                            sub_function="H2",
                            safety_level="L2",
                            data=data | {"restricted": True},
                            explanation="目标不适合自行实施，请咨询医生。",
                        )
                    data["target_kcal"] = round(target)
    if "heart_rate" in wanted:
        if request.age is None:
            missing.add("age")
        else:
            maximum = 220 - request.age
            data.update(
                max_heart_rate=maximum,
                heart_rate_range=[round(maximum * 0.6), round(maximum * 0.7)],
            )
    notes: list[str] = []
    level = "L0"
    if bmi is not None:
        notes.append(
            f"按身高 {request.height_cm:g}cm、体重 {request.weight_kg:g}kg 计算，"
            f"你的 BMI 为 {bmi:.1f}，属于{data['bmi_category']}。"
        )
        notes.append(BMI_STANDARD)
    if "bmr_kcal" in data:
        notes.append(f"你的 BMR（基础代谢）约 {data['bmr_kcal']:.0f} kcal/天。")
        notes.append("BMR 是静息状态下维持生命所需的最低能量。")
    if "tdee_kcal" in data:
        notes.append(
            f"按活动系数 {data['activity_factor']} 估算，你的 TDEE（每日总消耗）约 "
            f"{data['tdee_kcal']} kcal/天。"
        )
    if "target_kcal" in data:
        notes.append(
            {
                "fat_loss": f"减脂目标 = TDEE − 500 kcal，每日约 {data['target_kcal']} kcal，约每周减重 0.5 kg。",
                "muscle_gain": f"增肌/增重目标 = TDEE + 300 kcal，每日约 {data['target_kcal']} kcal，宜循序渐进并配合力量训练。",
                "maintain": f"维持体重目标 ≈ TDEE，每日约 {data['target_kcal']} kcal。",
            }[request.goal]
        )
    if "max_heart_rate" in data:
        low, high = data["heart_rate_range"]
        notes.append(
            f"最大心率 ≈ 220 − 年龄 = {data['max_heart_rate']} 次/分；"
            f"燃脂区间（60%–70%）约 {low}–{high} 次/分，仅供参考。"
        )
    has_energy = any(key in data for key in ("bmr_kcal", "tdee_kcal", "target_kcal"))
    has_heart_rate = "max_heart_rate" in data
    if has_energy and has_heart_rate:
        notes.append("以上能量与心率均为公式估算，仅供参考。")
    elif has_energy:
        notes.append("以上能量为公式估算，仅供参考。")
    elif has_heart_rate:
        notes.append("以上心率为公式估算，仅供参考。")
    elif bmi is not None:
        notes.append("BMI 仅按身高体重计算，仅供参考。")
    if bmi is not None and 18.5 <= bmi < 24 and request.goal == "fat_loss":
        notes.append("BMI正常，减脂需谨慎；女性每日摄入不低于1200 kcal，男性不低于1500 kcal。")
    if bmi is not None and bmi >= OBESITY_ALERT_BMI:
        notes.append("建议在医生指导下管理体重。")
        level = "L1"
    if bmi is not None and bmi < 18.5:
        notes.append("BMI 偏瘦，不建议减重，建议均衡营养、循序渐进地适当增重。")
        level = "L1"
        if bmi < SEVERE_THIN_BMI:
            notes.append("BMI 明显过低，可能存在营养不良风险，请尽快到营养科或内分泌科就医。")
            level = "L2"
    if "intake_floor_applied" in data:
        notes.append(
            f"TDEE−500 为 {data['raw_target_kcal']} kcal，低于安全下限，"
            f"已按下限 {data['intake_floor_applied']} kcal 设定目标。"
        )
        level = "L1"
    if request.conditions:
        notes.append(
            f"你提到有{'、'.join(request.conditions)}，运动强度和饮食目标应先由专科医生"
            "（如心血管疾病由心内科医生）评估，以上数值不能直接作为运动或饮食依据。"
        )
        level = "L2"
    floor = INTAKE_FLOOR.get(request.sex) if request.sex else None
    if request.requested_intake_kcal is not None and request.requested_intake_kcal < (
        floor or 1200
    ):
        data["intake_warning"] = {
            "requested_kcal": request.requested_intake_kcal,
            "minimum_kcal": floor or 1200,
        }
        notes.append(
            f"计划每日 {request.requested_intake_kcal:g} kcal 低于安全下限 {floor or 1200} kcal，"
            "存在营养不良、肌肉流失等健康风险，不建议执行；请在医生指导下减重。"
        )
        level = "L2"
    if request.goal_weight_loss_kg is not None and request.goal_weeks is not None:
        weekly = request.goal_weight_loss_kg / request.goal_weeks
        data["required_weekly_loss_kg"] = round(weekly, 1)
        # A goal-pace question ("半年减 5 公斤是否合理 / 适不适合上这个课") is answered by the
        # reply stage from BMI + pace + remembered health events, not by this status line.
        data["suitability_question"] = True
        if weekly > SAFE_WEEKLY_LOSS_KG:
            data["weight_loss_rate_unsafe"] = True
            notes.append(
                f"目标需每周减约 {weekly:.1f} kg，超出每周 0.5–1 kg 的安全速度，"
                "建议放慢节奏并在医生指导下进行。"
            )
            level = "L2"
    if missing:
        notes.append(
            "还需要补充："
            + "、".join(FIELD_LABELS.get(name, name) for name in sorted(missing))
            + "；请提供真实信息，不使用默认或假设值，否则结果不准确。"
        )
    return HealthAbilityResult(
        status="need_info" if missing else "success",
        sub_function="H2",
        safety_level=level,
        data=data | {"missing_fields": sorted(missing)},
        explanation="".join(notes),
    )
