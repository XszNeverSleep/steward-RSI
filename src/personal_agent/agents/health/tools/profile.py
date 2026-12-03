from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import HealthAbilityResult, ProfilePatch, ProfileRequest


async def manage_health_profile(ctx: HealthContext, request: ProfileRequest) -> HealthAbilityResult:
    try:
        if request.operation == "read":
            profile, version = ctx.require_store().read_profile(ctx.owner)
            return HealthAbilityResult(
                sub_function="H1",
                safety_level="L1",
                data={"profile": profile, "version": version, "saved": bool(version)},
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
            version = ctx.require_store().save_profile(
                ctx.owner, item.payload["profile"], item.payload["version"], item.generation
            )
            return HealthAbilityResult(
                sub_function="H1",
                safety_level="L1",
                data={"saved": True, "version": version, "profile": item.payload["profile"]},
                explanation="经您确认，健康档案已加密保存，可跨会话查看、修改和删除。",
            )
        if request.confirmation_id:
            raise HealthError("更新后的内容需要重新确认，不能复用旧确认")
        current, version = ctx.profile()
        if request.expected_version not in (None, version):
            raise HealthError("档案版本已变化，请先查看最新档案")
        patch = request.patch.model_dump(exclude_none=True, mode="json")
        if any(name not in ProfilePatch.model_fields for name in request.remove_fields):
            raise HealthError("不允许删除未知字段")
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
        token = ctx.confirmations.create(
            ctx,
            "profile",
            {
                "profile": updated,
                "version": version,
            },
            {"tool": "health.manage_profile", "arguments": {"operation": "commit"}},
        )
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
            explanation="这是未保存的草稿，请核对变化并明确同意保存；未确认不会写入档案。",
        )
    except HealthError as exc:
        return HealthAbilityResult(
            status="fail", sub_function="H1", safety_level="L1", explanation=str(exc)
        )
