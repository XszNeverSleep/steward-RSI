from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import HealthAbilityResult, ProfilePatch, ProfileRequest

PROFILE_LABELS = {
    "sex": "性别", "age": "年龄", "height_cm": "身高", "weight_kg": "体重", "goal": "目标",
    "activity": "活动水平", "pregnant": "孕期", "allergies": "过敏", "conditions": "疾病/情况",
    "medications": "用药", "exercise_limits": "运动限制", "observations": "化验指标",
}
PROFILE_UNITS = {"height_cm": "cm", "weight_kg": "kg", "age": "岁"}
PROFILE_VALUES = {
    "sex": {"male": "男", "female": "女"},
    "goal": {"fat_loss": "减脂", "muscle_gain": "增肌", "maintain": "维持"},
    "activity": {
        "sedentary": "久坐", "light": "轻度活动", "moderate": "中等活动",
        "active": "活跃", "very_active": "高强度活动",
    },
}


def _profile_summary(patch: dict) -> str:
    """A short Chinese description of what is being written, never raw English keys."""
    parts = []
    for key, value in patch.items():
        label = PROFILE_LABELS.get(key, key)
        if isinstance(value, list):
            parts.append(f"{label} {len(value)} 项")
        elif key in PROFILE_VALUES and str(value) in PROFILE_VALUES[key]:
            parts.append(f"{label} {PROFILE_VALUES[key][str(value)]}")
        elif isinstance(value, bool):
            parts.append(f"{label}{'是' if value else '否'}")
        else:
            unit = PROFILE_UNITS.get(key, "")
            text = f"{value:g}" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)
            parts.append(f"{label} {text}{unit}")
    return "、".join(parts) or "新的健康信息"


async def manage_health_profile(ctx: HealthContext, request: ProfileRequest) -> HealthAbilityResult:
    try:
        if getattr(ctx, "readonly", False) and request.operation != "read":
            return HealthAbilityResult(
                status="fail",
                sub_function="H1",
                safety_level="L1",
                explanation="本次只做只读汇总，不会写入、修改或删除健康档案。",
            )
        if request.operation == "read":
            profile, version = ctx.require_store().read_profile(ctx.owner)
            return HealthAbilityResult(
                sub_function="H1",
                safety_level="L1",
                data={"operation": "read", "profile": profile, "version": version,
                      "saved": bool(version)},
                explanation="仅返回当前用户的档案。" if version else "尚无已保存的健康档案。",
            )
        if request.operation == "delete":
            ctx.require_store()
            if not request.confirmation_id:
                generation = ctx.generation()
                _, version = ctx.profile()
                token = ctx.confirmations.create(
                    ctx,
                    "delete",
                    {"version": version},
                    {"tool": "health.manage_profile", "arguments": {"operation": "delete"}},
                    generation=generation,
                )
                return HealthAbilityResult(
                    status="need_info",
                    sub_function="H1",
                    safety_level="L1",
                    data={"confirmation_id": token, "missing_fields": ["delete_consent"],
                          "previous_version": version},
                    explanation="确认删除全部健康档案及历史？此操作不可撤销，不包含外部副本。",
                )
            item = ctx.confirmations.take(request.confirmation_id, ctx, "delete")
            ctx.require_store().delete_all(ctx.owner, item.generation, item.payload["version"])
            ctx.confirmations.clear_owner(ctx.owner)
            ctx.clarifications.clear_owner(ctx.owner)
            ctx.continuation_state.clear()
            return HealthAbilityResult(
                sub_function="H1",
                safety_level="L1",
                data={"deleted": True, "scope": "local"},
                explanation="本地档案、历史和待确认数据已删除；外部系统/自行复制的副本不在此范围。",
            )
        if request.operation == "commit":
            if not request.confirmation_id:
                raise HealthError("保存必须提供由用户确认的草稿引用")
            if request.patch.model_dump(exclude_none=True) or request.remove_fields:
                raise HealthError("确认后不能附加新字段，请重新生成草稿")
            item = ctx.confirmations.take(request.confirmation_id, ctx, "profile")
            if request.expected_version not in (None, item.payload["version"]):
                raise HealthError("确认版本不一致")
            store = ctx.require_store()
            version = store.save_profile(ctx.owner, item.payload["profile"], item.payload["version"], item.generation)
            temporary = getattr(store, "is_ephemeral", False)
            return HealthAbilityResult(
                sub_function="H1",
                safety_level="L1",
                data={"saved": True, "version": version, "profile": item.payload["profile"],
                      "scope": "session" if temporary else "local"},
                explanation=("经您确认，健康档案仅在本会话中记录，未写入持久档案。" if temporary else
                             "经您确认，健康档案已保存，可跨会话查看、修改和删除。"),
            )
        if request.confirmation_id:
            raise HealthError("更新后的内容需要重新确认，不能复用旧确认")
        current, version = ctx.profile()
        if request.expected_version not in (None, version):
            raise HealthError("档案版本已变化，请先查看最新档案")
        patch = request.patch.model_dump(exclude_none=True, mode="json")
        if any(name not in ProfilePatch.model_fields for name in request.remove_fields):
            raise HealthError("不允许删除未知字段")
        # "记住我的身高体重" carries no numbers: if the profile already knows them, answer from
        # the profile instead of asking the user to repeat values they have already given.
        for name in request.requested_fields:
            if name not in patch and current.get(name) is not None:
                patch[name] = current[name]
        missing = [f"patch.{name}" for name in dict.fromkeys(request.requested_fields) if name not in patch]
        if missing:
            return HealthAbilityResult(
                status="need_info", sub_function="H1", safety_level="L1",
                data={"missing_fields": missing}, explanation="请提供要记录的数值；目前尚未保存。",
            )
        if not patch and not request.remove_fields:
            return HealthAbilityResult(
                status="need_info",
                sub_function="H1",
                safety_level="L1",
                data={"missing_fields": ["profile_fields"]},
                explanation="请提供需要记录或修改的字段。",
            )
        if "conditions" in patch:
            patch["conditions"] = [
                x if "疑似" in x else f"疑似{x}（用户自述）" for x in patch["conditions"]
            ]
        if not request.replace_lists:
            for name, value in patch.items():
                if isinstance(value, list):
                    previous = list(current.get(name, []))
                    patch[name] = previous + [x for x in value if x not in previous]
        updated = current | patch
        for name in request.remove_fields:
            updated.pop(name, None)
        ProfilePatch.model_validate(updated)
        if not request.remove_fields and updated == current:
            store = ctx.require_store()
            temporary = getattr(store, "is_ephemeral", False)
            return HealthAbilityResult(
                status="success",
                sub_function="H1",
                safety_level="L1",
                data={
                    "saved": True, "already_saved": True, "version": version, "profile": updated,
                    "scope": "session" if temporary else "local",
                    "changed_fields": [],
                },
                explanation=(
                    f"健康档案里已有：{_profile_summary(patch)}，无需重复记录；"
                    "如需修改请直接说新的数值。"
                ),
            )
        auto_overwrites: list[str] = []
        if request.operation == "auto":
            for name, value in patch.items():
                previous = current.get(name)
                if previous is None:
                    continue
                if isinstance(value, list):
                    if request.replace_lists:
                        auto_overwrites.append(PROFILE_LABELS.get(name, name))
                elif previous != value:
                    auto_overwrites.append(PROFILE_LABELS.get(name, name))
            if request.remove_fields:
                auto_overwrites.extend(PROFILE_LABELS.get(name, name) for name in request.remove_fields)
            if not auto_overwrites:
                store = ctx.require_store()
                saved = store.save_profile(ctx.owner, updated, version, ctx.generation())
                temporary = getattr(store, "is_ephemeral", False)
                written = _profile_summary(patch)
                explanation = (
                    f"已根据你的描述记入本会话（仅在本会话有效，不写入持久档案）：{written}。"
                    if temporary else f"已根据你的描述记入健康档案：{written}。"
                )
                return HealthAbilityResult(
                    status="success",
                    sub_function="H1",
                    safety_level="L1",
                    data={
                        "saved": True, "auto_saved": True, "version": saved, "profile": updated,
                        "scope": "session" if temporary else "local",
                        "changed_fields": sorted(set(patch) | set(request.remove_fields)),
                    },
                    explanation=explanation,
                )
        token = ctx.confirmations.create(
            ctx,
            "profile",
            {
                "profile": updated,
                "version": version,
            },
            {"tool": "health.manage_profile", "arguments": {"operation": "commit"}},
        )
        explanation = "这是未保存的草稿，请核对变化并明确同意保存；未确认不会写入档案。"
        if request.operation == "auto" and auto_overwrites:
            explanation = (
                f"这会修改健康档案里已有的字段：{'、'.join(dict.fromkeys(auto_overwrites))}。"
                "请核对后确认覆盖；未确认不会写入。"
            )
        if request.requested_fields:
            labels = {"height_cm": ("身高", "cm"), "weight_kg": ("体重", "kg")}
            values = "、".join(f"{labels[name][0]} {patch[name]:g} {labels[name][1]}"
                              for name in dict.fromkeys(request.requested_fields))
            explanation = f"待核对：{values}。{explanation}"
        if getattr(ctx.store, "is_ephemeral", False):
            explanation += "确认后仅记录在本会话，不写入持久档案。"
        return HealthAbilityResult(
            status="success" if request.operation == "preview" else "need_info",
            sub_function="H1",
            safety_level="L1",
            data={
                "saved": False,
                "profile": updated,
                "previous_version": version,
                "confirmation_id": token,
                "changed_fields": sorted(set(patch) | set(request.remove_fields)),
            },
            explanation=explanation,
        )
    except HealthError as exc:
        return HealthAbilityResult(
            status="fail", sub_function="H1", safety_level="L1", explanation=str(exc)
        )
