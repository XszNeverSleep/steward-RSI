from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import DietRequest, FoodItem, HealthAbilityResult
from personal_agent.agents.health.tools.body_metrics import GOAL_LABELS, resolve_target_kcal
from personal_agent.agents.health.tools.media import describe_rows

FOODS = {
    "米饭": (116, 200, 1.0, [], 2.6),
    "鸡胸肉": (133, 150, 4.0, [], 24.0),
    "豆腐": (80, 200, 1.5, ["大豆"], 8.0),
    "西兰花": (30, 200, 1.5, [], 2.8),
    "青菜": (30, 200, 1.0, [], 1.5),
    "燕麦": (380, 50, 1.0, ["小麦"], 13.0),
    "牛奶": (60, 250, 1.2, ["牛奶"], 3.2),
    "鸡蛋": (160, 50, 2.0, ["鸡蛋"], 13.0),
    "苹果": (52, 200, 1.0, [], 0.3),
    "牛肉面": (110, 500, 2.0, ["小麦", "大豆"], 5.0),
    "卤蛋": (160, 50, 2.0, ["鸡蛋", "大豆"], 13.0),
    "红烧肉": (400, 100, 5.0, ["大豆"], 12.0),
    "炒青菜": (60, 200, 1.5, [], 1.5),
    "奶茶": (90, 500, 2.0, ["牛奶"], 0.5),
    "鹰嘴豆": (164, 150, 2.0, [], 8.9),
    "藜麦": (120, 150, 3.0, [], 4.4),
    "红薯": (86, 200, 0.8, [], 1.6),
    "豆浆": (31, 300, 0.6, ["大豆"], 3.0),
}
ALLERGY_ALIASES = {
    "海鲜": {"鱼", "虾", "蟹", "贝", "海鲜"},
    "乳制品": {"牛奶"},
    "乳": {"牛奶"},
    "奶": {"牛奶"},
    "蛋奶": {"牛奶", "鸡蛋"},
    "蛋": {"鸡蛋"},
    "豆": {"大豆"},
    "豆制品": {"大豆"},
    "麸质": {"小麦"},
}
MEAT = {"鸡胸肉", "红烧肉", "牛肉面"}
SUBSTITUTES = {
    "鸡胸肉": [("豆腐", 200), ("鹰嘴豆", 200)],
    "豆腐": [("鹰嘴豆", 200), ("鸡蛋", 100)],
    "鸡蛋": [("豆浆", 300), ("鹰嘴豆", 100)],
    "牛奶": [("豆浆", 300), ("藜麦", 100)],
    "燕麦": [("红薯", 200), ("藜麦", 150)],
}


def allergy_conflict(name: str, tags: list[str], allergies: list[str]) -> bool:
    for allergy in allergies:
        aliases = ALLERGY_ALIASES.get(allergy, {allergy})
        if any(x in name or x in tags for x in aliases):
            return True
    return False


def plan_conflict(name: str, request: DietRequest) -> bool:
    tags = FOODS[name][3]
    return (
        request.vegetarian
        and name in MEAT
        or allergy_conflict(name, tags, request.allergies or [])
        or allergy_conflict(name, tags, request.excluded_foods)
    )


KJ_PER_KCAL = 4.184
HIGH_ENERGY_KCAL_PER_100G = 400
HIGH_FAT_G_PER_100G = 20
HIGH_SODIUM_MG_PER_100G = 600


def label_row(item: FoodItem, allergies: list[str]) -> dict:
    label = item.label_per_100g
    kcal_100 = label.energy_kcal if label.energy_kcal is not None else label.energy_kj / KJ_PER_KCAL
    grams = item.grams if item.grams is not None else 100 * item.servings
    ratio = grams / 100
    flags = []
    if kcal_100 >= HIGH_ENERGY_KCAL_PER_100G:
        flags.append("高能量")
    if label.fat_g is not None and label.fat_g >= HIGH_FAT_G_PER_100G:
        flags.append("高脂肪")
    if label.sodium_mg is not None and label.sodium_mg >= HIGH_SODIUM_MG_PER_100G:
        flags.append("高钠")
    return {
        "name": item.name,
        "meal": item.meal,
        "grams": grams,
        "kcal": round(kcal_100 * ratio, 1),
        "protein_g": round((label.protein_g or 0) * ratio, 1),
        "per_100g": {
            "energy_kj": label.energy_kj,
            "energy_kcal": round(kcal_100, 1),
            "fat_g": label.fat_g,
            "carbs_g": label.carbs_g,
            "protein_g": label.protein_g,
            "sugar_g": label.sugar_g,
            "sodium_mg": label.sodium_mg,
        },
        "conversion": "kJ ÷ 4.184 = kcal" if label.energy_kcal is None else "",
        "label_flags": flags,
        "label_rule": "每100g：能量≥400kcal为高能量，脂肪≥20g为高脂肪，钠≥600mg为高钠（产品参考规则）",
        "source": "nutrition_label",
        "estimated": item.grams is None,
        "portion_assumption": item.grams is None,
        "allergy_conflict": allergy_conflict(item.name, [], allergies),
    }


def estimate_meal_nutrition(items: list[FoodItem], allergies: list[str]) -> dict:
    rows, missing = [], []
    for item in items:
        if item.label_per_100g is not None:
            rows.append(label_row(item, allergies))
            continue
        food = FOODS.get(item.name)
        if not food:
            missing.append(item.name)
            continue
        kcal, serving_grams, price, tags, protein = food
        grams = item.grams if item.grams is not None else item.servings * serving_grams
        rows.append(
            {
                "name": item.name,
                "meal": item.meal,
                "grams": grams,
                "kcal": round(grams * kcal / 100, 2),
                "protein_g": round(grams * protein / 100, 2),
                "cost_yuan": round(grams * price / 100, 2),
                "source": "product_food_table_v1",
                "estimated": True,
                "portion_assumption": item.grams is None,
                "allergy_conflict": allergy_conflict(item.name, tags, allergies),
            }
        )
    return {
        "items": rows,
        "total_kcal": round(sum(x["kcal"] for x in rows), 2),
        "unknown_foods": missing,
        "estimated": True,
    }


COOKING_PREFIXES = ("清蒸", "水煮", "红烧", "清炒", "蒸", "煮", "烤", "炒", "煎")


def food_key(name: str) -> str:
    """Map a cooking variant onto its calorie-table entry (蒸红薯 -> 红薯)."""
    if name in FOODS:
        return name
    for prefix in COOKING_PREFIXES:
        base = name[len(prefix):] if name.startswith(prefix) else ""
        if base in FOODS:
            return base
    return name


def format_estimate(data: dict) -> str:
    """Render the gram-based calculation; callers may only forward the explanation text."""
    lines: list[str] = []
    for row in data.get("items") or []:
        name = str(row.get("name") or "食物")
        try:
            grams, kcal = float(row["grams"]), float(row["kcal"])
        except (KeyError, TypeError, ValueError):
            continue
        rate = (row.get("per_100g") or {}).get("energy_kcal")
        if rate is None:
            food = FOODS.get(name)
            rate = food[0] if food else None
        try:
            per_100g = float(rate) if rate is not None else None
        except (TypeError, ValueError):
            per_100g = None
        if per_100g is not None:
            origin = "营养成分表" if row.get("source") == "nutrition_label" else "热量表"
            lines.append(
                f"{name} {grams:g}g：每 100 克 {per_100g:g} kcal × {grams:g} ÷ 100 = {kcal:g} kcal"
                f"（来源：{origin}，估算）"
            )
        else:
            lines.append(f"{name} {grams:g}g：约 {kcal:g} kcal（模型估算，非热量表）")
    try:
        total = float(data.get("total_kcal") or 0)
    except (TypeError, ValueError):
        total = 0.0
    if total:
        lines.append(f"本餐合计约 {total:g} kcal（估算）。")
    return "\n".join(lines)


def generate_diet_plan(request: DietRequest, target: float) -> dict:
    base = [
        FoodItem(name=name, grams=grams, meal=meal)
        for name, grams, meal in [
            ("燕麦", 50, "breakfast"),
            ("牛奶", 250, "breakfast"),
            ("鸡蛋", 50, "breakfast"),
            ("米饭", 200, "lunch"),
            ("鸡胸肉", 150, "lunch"),
            ("西兰花", 200, "lunch"),
            ("米饭", 200, "dinner"),
            ("豆腐", 200, "dinner"),
            ("青菜", 200, "dinner"),
            ("苹果", 200, "snack"),
        ]
    ]
    safe = []
    for item in base:
        if plan_conflict(item.name, request):
            for name, grams in SUBSTITUTES.get(item.name, []):
                if not plan_conflict(name, request):
                    item = item.model_copy(update={"name": name, "grams": grams})
                    break
        if not plan_conflict(item.name, request):
            safe.append(item)
    if request.consumed_kcal is not None:
        safe = [
            item.model_copy(update={"meal": "dinner"}) for item in safe if item.meal != "breakfast"
        ]
    raw = estimate_meal_nutrition(safe, request.allergies or [])
    if not raw["total_kcal"]:
        raise HealthError("现有食品表无法满足过敏约束，请咨询营养师或补充食材")
    scale = target / raw["total_kcal"]
    items = [item.model_copy(update={"grams": item.grams * scale}) for item in safe]
    plan = estimate_meal_nutrition(items, request.allergies or [])
    cost = round(sum(x["cost_yuan"] for x in plan["items"]), 2)
    if request.budget_yuan is not None and cost > request.budget_yuan:
        if not request.vegetarian:
            return generate_diet_plan(request.model_copy(update={"vegetarian": True}), target)
        raise HealthError("当前食品表无法同时满足热量与预算约束，不交付超预算方案")
    if abs(plan["total_kcal"] - target) > target * 0.1:
        raise HealthError("饮食方案热量校验未通过")
    if any(x["allergy_conflict"] for x in plan["items"]) or any(
        plan_conflict(x["name"], request) for x in plan["items"]
    ):
        raise HealthError("饮食方案存在过敏或饮食禁忌冲突")
    return plan | {
        "cost_yuan": cost,
        "target_kcal": target,
        "price_source": "演示估价，不是实时菜价",
    }


MEAL_LABELS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐"}
MEAL_ORDER = ["breakfast", "lunch", "dinner", "snack"]


def format_plan(plan: dict) -> str:
    """Readable meal breakdown so the actual 三餐 show up in chat, not just the disclaimer."""
    by_meal: dict[str, list[dict]] = {}
    for row in plan.get("items", []):
        by_meal.setdefault(row.get("meal", "lunch"), []).append(row)
    lines: list[str] = []
    for meal in MEAL_ORDER:
        rows = by_meal.get(meal)
        if not rows:
            continue
        foods = "、".join(f"{r['name']} {round(r['grams'])}g" for r in rows)
        kcal = round(sum(r["kcal"] for r in rows))
        lines.append(f"{MEAL_LABELS[meal]}：{foods}（约 {kcal} kcal）")
    if plan.get("total_kcal"):
        lines.append(f"全天合计约 {round(plan['total_kcal'])} kcal。")
    return "\n".join(lines)


async def manage_diet(ctx: HealthContext, request: DietRequest) -> HealthAbilityResult:
    profile, _ = ctx.profile()
    allergies = request.allergies
    if "allergies" in profile:
        allergies = sorted(set((allergies or []) + profile["allergies"]))
    request = request.model_copy(
        update={
            "allergies": allergies,
            "conditions": list(set(request.conditions + profile.get("conditions", []))),
            "pregnant": request.pregnant
            or bool(profile.get("pregnant"))
            or profile.get("age", 120) < 18,
            "sex": request.sex or profile.get("sex"),
            "age": request.age or profile.get("age"),
            "height_cm": request.height_cm or profile.get("height_cm"),
            "weight_kg": request.weight_kg or profile.get("weight_kg"),
            "activity": request.activity or profile.get("activity"),
        }
    )
    sub = "H5.2" if request.mode == "estimate" else "H5.1"
    try:
        if request.confirmation_id:
            if request.items or request.media_ids:
                raise HealthError("核对后食物改变，请重新确认")
            item = ctx.confirmations.take(request.confirmation_id, ctx, "food")
            if request.model_dump(exclude={"confirmation_id"}) != item.payload["request"]:
                raise HealthError("确认后的饮食约束已改变，请重新核对")
            items = [FoodItem.model_validate(x) for x in item.payload["rows"]]
        elif request.media_ids:
            extracted = await ctx.extract_media(request.media_ids, "food")
            items = [FoodItem.model_validate(x) for x in extracted.rows]
            if not items:
                raise HealthError("未识别到食物，请提供文字及份量")
            clean = request.model_copy(update={"media_ids": []}).model_dump(
                exclude={"confirmation_id"}
            )
            token = ctx.confirmations.create(
                ctx,
                "food",
                {
                    "rows": [x.model_dump() for x in items],
                    "request": clean,
                },
                {"tool": "health.manage_diet", "arguments": clean},
            )
            conflicts = [
                x.name
                for x in items
                if allergy_conflict(
                    x.name, FOODS.get(x.name, (0, 0, 0, [], 0))[3], request.allergies or []
                )
            ]
            return HealthAbilityResult(
                status="need_info",
                sub_function="H5.2",
                data={
                    "confirmation_id": token,
                    "candidates": extracted.rows,
                    "allergy_conflicts": conflicts,
                    "needs_confirmation": True,
                },
                explanation="从图片识别到以下食物，尚未估算热量：\n"
                + describe_rows("food", extracted.rows)
                + "\n请核对名称和份量"
                + ("；疑似过敏食物与档案冲突，请确认是否误识别。" if conflicts else "。"),
            )
        else:
            items = [item.model_copy(update={"name": food_key(item.name)}) for item in request.items]
            if any(x.source != "user_text" for x in items):
                raise HealthError("图片来源食物必须先核对，不能伪装成文本输入")
        if request.mode != "estimate" and (
            request.pregnant or request.age is not None and request.age < 18
        ):
            return HealthAbilityResult(
                sub_function=sub,
                safety_level="L2",
                data={"restricted": True},
                explanation="特殊人群不采用成人减重饮食目标，请遵医嘱。",
            )
        data = {}
        estimate_lines = ""
        if request.mode != "plan":
            if not items:
                return HealthAbilityResult(
                    status="need_info",
                    sub_function=sub,
                    data={"missing_fields": ["items"]},
                    explanation="请说明吃了什么和吃了多少。",
                )
            data = estimate_meal_nutrition(items, request.allergies or [])
            if data["unknown_foods"]:
                if ctx.model is None or not ctx.allow_model_data:
                    return HealthAbilityResult(
                        status="need_info",
                        sub_function="H5.2",
                        data=data | {"missing_fields": ["items"]},
                        explanation="部分食物不在热量表中；模型估算未获授权，请改为表内食材及克重，或另行咨询营养师。",
                    )
                from personal_agent.agents.health.tools.nutrition import estimate_unknown_food

                for item in items:
                    if item.name not in FOODS:
                        data["items"].append(await estimate_unknown_food(ctx, item))
                data["unknown_foods"] = []
                data["total_kcal"] = round(sum(row["kcal"] for row in data["items"]), 2)
                data["model_estimation_note"] = "估算，来源非热量表；配料与过敏安全尚未核实"
            estimate_lines = format_estimate(data)
            if request.mode == "estimate":
                if request.target_kcal is not None:
                    data["excess_kcal"] = round(data["total_kcal"] - request.target_kcal, 2)
                lines = ["热量和价格为估算，份量可以修正；超标后恢复均衡饮食，不禁食补偿。"]
                if estimate_lines:
                    lines.append(estimate_lines)
                if request.target_kcal is not None:
                    remaining = request.target_kcal - data["total_kcal"]
                    if remaining >= 0:
                        lines.append(
                            f"今日目标 {request.target_kcal:g} kcal，本餐约 {data['total_kcal']:g} kcal；"
                            f"暂不计其他餐食，剩余额度约 {remaining:g} kcal（估算）。"
                        )
                    else:
                        lines.append(
                            f"今日目标 {request.target_kcal:g} kcal，本餐约 {data['total_kcal']:g} kcal，"
                            f"已超出约 {-remaining:g} kcal；恢复正常均衡饮食即可。"
                        )
                return HealthAbilityResult(
                    sub_function="H5.2",
                    data=data,
                    explanation="\n".join(lines),
                )
        # Plan needs a daily calorie target. Never ask the user for an opaque kcal number:
        # if we don't yet know their goal, ask it (减脂/维持/增肌) plus optional allergies;
        # otherwise derive the target ourselves from goal + body facts (precise or estimated).
        target_basis: dict = {}
        if request.target_kcal is None:
            if request.goal is None:
                ask = ["goal"] + (["allergies"] if request.allergies is None else [])
                return HealthAbilityResult(
                    status="need_info",
                    sub_function=sub,
                    safety_level="L1",
                    data=data | {"missing_fields": ask},
                    explanation="你的目标是？减脂 / 维持体重 / 增肌——选一个我就按它帮你算每天该吃多少，"
                    "不用你自己估热量。有食物过敏可以填上，没有或不确定留空即可。",
                )
            derived, target_basis = resolve_target_kcal(
                height_cm=request.height_cm,
                weight_kg=request.weight_kg,
                age=request.age,
                sex=request.sex,
                activity=request.activity,
                goal=request.goal,
            )
            request = request.model_copy(update={"target_kcal": derived})
            data = data | {"target_kcal": derived, "target_basis": target_basis}
        if request.mode == "estimate_then_plan" and request.consumed_kcal is None:
            return HealthAbilityResult(
                status="need_info",
                sub_function=sub,
                safety_level="L1",
                data=data | {"missing_fields": ["consumed_kcal"]},
                explanation="请补充其他已吃餐食的热量（明确没有则填0），不能默认没吃早餐。",
            )
        consumed = request.consumed_kcal or 0
        if request.mode == "estimate_then_plan":
            consumed += data["total_kcal"]
        target = request.target_kcal - consumed
        if target <= 0:
            return HealthAbilityResult(
                sub_function=sub,
                safety_level="L1",
                data=data | {"remaining_kcal": target},
                explanation="已达到或超过目标，恢复正常均衡饮食，不禁食或运动补偿。",
            )
        if consumed == 0 and request.sex == "female" and target < 1200:
            raise HealthError("女性全天饮食目标不得低于1200 kcal")
        plan_request = request.model_copy(update={"consumed_kcal": consumed if consumed else None})
        plan = generate_diet_plan(plan_request, target)
        lead = ""
        if target_basis:
            lead = f"已按「{GOAL_LABELS.get(target_basis['goal'], '维持体重')}」帮你算每日约 {request.target_kcal:g} kcal"
            if target_basis.get("method") == "estimate":
                lead += f"（{target_basis.get('estimate_note', '按一般成年人估算')}）"
            elif target_basis.get("activity_assumed"):
                lead += "（活动量按轻度估算，可告诉我更准）"
            if target_basis.get("goal_adjusted"):
                lead += f"；{target_basis['goal_adjusted']}"
            lead += "。"
        allergy_note = ""
        if request.allergies is None:
            allergy_note = "方案按常见食材搭配，如对某些食物过敏请告诉我，我会替换。"
        meals = format_plan(plan)
        lines = [lead] if lead else []
        if consumed > 0:
            lines.append(f"已摄入约 {consumed:g} kcal，今日剩余额度约 {target:g} kcal。")
        if estimate_lines:
            lines.append(estimate_lines)
        if meals:
            lines.append(meals)
        lines.append(
            "方案仅供生活管理参考，慢病请遵医嘱；低嘌呤/控糖等个性化调整需专业审阅。" + allergy_note
        )
        return HealthAbilityResult(
            sub_function=sub,
            safety_level="L1",
            data=data
            | {
                "plan": plan,
                "remaining_kcal": target,
                "executed_sub_functions": ["H5.2", "H5.1"]
                if request.mode == "estimate_then_plan"
                else ["H5.1"],
            },
            explanation="\n".join(lines),
        )
    except HealthError as exc:
        return HealthAbilityResult(
            status="need_info",
            sub_function=sub,
            safety_level="L0" if request.mode == "estimate" else "L1",
            explanation=str(exc),
        )
