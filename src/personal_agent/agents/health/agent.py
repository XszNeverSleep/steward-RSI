import asyncio
from pathlib import Path

from pydantic import ValidationError

from personal_agent.agents.health.context import (
    ClarificationVault,
    ConfirmationVault,
    HealthContext,
    HealthError,
)
from personal_agent.agents.health.schemas import HealthAbilityResult, HealthAction
from personal_agent.agents.health.service import ABILITIES, HealthService, clarification_specs
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.runtime.context.execution_context import ExecutionContext

REPLY_TIMEOUT_S = 45
# Sub-functions whose raw tool explanation is unfit to show the user: a report's per-item reading,
# an exercise plan's week, and phone-data queries (whose explanation is an internal note, not an
# answer). The finalize stage rewrites them into a direct, human reply via reply.md/reply_phone.md.
# A general consultation has no tool output at all: its answer is written by reply_consult.md.
# Symptom triage (H4/K4) only yields urgency + departments; the user's actual question ("拉伤能
# 练力量吗") is not in the tool input, so the reply stage answers it (reply.md + reply_triage.md).
REPLY_SUBFUNCTIONS = {"H6", "H3.2", "K1", "HEALTH_DATA", "CONSULT", "H4", "K4"}


class HealthAgent:
    agent_id = "health"
    package_dir = Path(__file__).parent

    def __init__(
        self,
        *,
        owner: str | None = None,
        store=None,
        media_parser=None,
        confirmations: ConfirmationVault | None = None,
        clarifications: ClarificationVault | None = None,
        allow_model_data: bool = False,
        health_data=None,
        phone_metrics: frozenset[str] = frozenset(),
        allow_phone_sync: bool = False,
        allow_phone_values_to_model: bool = False,
        model_phone_metrics: frozenset[str] = frozenset(),
        auto_archive_daily: bool = False,
        native_tools: bool = False,
        observer=None,
    ):
        self.owner = owner
        self.store = store
        self.media_parser = media_parser
        self.confirmations = confirmations or ConfirmationVault()
        self.clarifications = clarifications or ClarificationVault()
        self.allow_model_data = allow_model_data
        self.health_data = health_data
        self.phone_metrics = phone_metrics
        self.allow_phone_sync = allow_phone_sync
        self.allow_phone_values_to_model = allow_phone_values_to_model
        self.model_phone_metrics = model_phone_metrics
        self.auto_archive_daily = auto_archive_daily
        self.native_tools = native_tools
        self.observer = observer  # optional event sink (tool args/results) for trace logs

    def capabilities(self) -> list[CapabilitySpec]:
        import yaml

        specs = []
        for path in sorted((self.package_dir / "capabilities").glob("*.yaml")):
            if path.name.startswith("_"):
                continue
            spec = CapabilitySpec.model_validate(yaml.safe_load(path.read_text()))
            item = ABILITIES[spec.capability_id]
            spec.input_schema = item.request.model_json_schema()
            spec.output_schema = HealthAbilityResult.model_json_schema()
            specs.append(spec)
        return specs

    def stages(self) -> list[StageSpec]:
        return [
            StageSpec(
                stage_id=f"health.{name}",
                owner_agent="health",
                test_ids=["tests/regression/health/test_health_agent.py::test_runtime_entry"],
            )
            for name in ("parse", "retrieve", "plan", "execute", "reflect", "finalize")
        ]

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        request = ctx.request
        if not self.owner:
            return AgentResult(
                status=AgentStatus.BLOCKED,
                trace_id=request.trace_id,
                summary="未注入可信用户主体，不能从模型或context_ref推断身份。",
            )
        max_steps = request.budget.max_steps if request.budget.max_steps is not None else 12
        scope = set(request.tool_scope) if request.tool_scope is not None else None
        timeout = request.budget.timeout_s if request.budget.timeout_s is not None else 60
        cost_limit = request.budget.max_cost_usd
        if ctx.policy is not None:
            max_steps = min(max_steps, ctx.policy.max_steps)
            timeout = min(timeout, ctx.policy.default_timeout_s)
            if ctx.policy.allowed_tools is not None:
                allowed = set(ctx.policy.allowed_tools)
                scope = allowed if scope is None else scope & allowed
            cost_limit = (
                ctx.policy.max_cost_usd_per_task
                if cost_limit is None
                else min(cost_limit, ctx.policy.max_cost_usd_per_task)
            )
        if (
            max_steps < 1
            or request.budget.max_tokens is not None
            and request.budget.max_tokens <= 0
            or timeout <= 0
        ):
            return AgentResult(
                status=AgentStatus.BLOCKED,
                trace_id=request.trace_id,
                summary="健康任务预算已耗尽。",
            )
        service = HealthService(observer=self.observer)
        health = HealthContext(
            owner=self.owner,
            task_id=request.task_id,
            store=self.store,
            confirmations=self.confirmations,
            clarifications=self.clarifications,
            model=ctx.models,
            allow_model_data=self.allow_model_data,
            readonly=bool(request.constraints.get("readonly")),
            health_data=self.health_data,
            phone_metrics=self.phone_metrics,
            allow_phone_sync=self.allow_phone_sync,
            allow_phone_values_to_model=self.allow_phone_values_to_model,
            model_phone_metrics=self.model_phone_metrics or self.phone_metrics,
            auto_archive_daily=self.auto_archive_daily,
            native_tools=self.native_tools,
            media_parser=self.media_parser,
            media={
                part.media.media_id: part.media for part in request.inputs if part.kind == "media"
            },
            media_scope=frozenset(request.media_scope),
            tool_scope=frozenset(scope) if scope is not None else None,
            max_steps=max_steps,
            max_tokens=request.budget.max_tokens,
            max_cost_usd=cost_limit,
        )
        try:
            async with asyncio.timeout(timeout):
                async with ctx.tracer.span("health.run", agent_id="health", stage="health.execute"):
                    answers = request.clarification_answers
                    token = answers.get("confirmation_id")
                    if token:
                        if answers.get("approved") is not True:
                            health.confirmations.reject(token, health)
                            result = HealthAbilityResult(
                                sub_function="H1",
                                safety_level="L1",
                                data={"saved": False},
                                explanation="已拒绝该操作，候选数据未保存。",
                            )
                        else:
                            if "rows" in answers:
                                token = health.confirmations.revise_rows(
                                    token, health, answers["rows"]
                                )
                            pending = health.confirmations.peek(token, health)
                            health.accepted_confirmations = frozenset({token})
                            action = HealthAction.model_validate(pending.action)
                            action.arguments["confirmation_id"] = token
                            result = await service.execute(health, action)
                    elif answers.get("resume_token"):
                        result = await service.resume(
                            health,
                            answers["resume_token"],
                            {k: v for k, v in answers.items() if k != "resume_token"},
                            goal=request.goal,
                        )
                    elif answers:
                        raise HealthError("补充答案必须携带当前任务的恢复凭据")
                    elif request.capability_id:
                        product_map: dict[str, str] = {}
                        for name, item in ABILITIES.items():
                            product_map.setdefault(item.product_id, name)
                        capability = product_map.get(request.capability_id, request.capability_id)
                        result = await service.execute(
                            health,
                            HealthAction(
                                tool=capability, arguments=request.constraints.get("arguments", {})
                            ),
                        )
                    else:
                        result = await service.run_goal(health, request.goal)
                    for event in service.trace:
                        ctx.tracer.emit(
                            "tool_result" if "tool" in event else "model_response", event
                        )
                    for event in health.safety_events:
                        ctx.tracer.emit("safety_event", event)
            usage = health.usage.model_copy(
                update={
                    name: max(0, getattr(health.usage, name) - getattr(health.prior_usage, name))
                    for name in type(health.usage).model_fields
                }
            )
            ctx.budget.charge(usage)
            token = result.data.get("confirmation_id")
            status = {
                "success": AgentStatus.SUCCESS,
                "need_info": AgentStatus.NEEDS_INPUT,
                "safety_confirm": AgentStatus.NEEDS_INPUT,
                "fail": AgentStatus.FAILED,
            }[result.status]
            if token and status == AgentStatus.SUCCESS:
                status = AgentStatus.NEEDS_INPUT
            if status == AgentStatus.NEEDS_INPUT and result.data.get("resume_token"):
                # Every need_info path (single, multi-action, combination) exits here, so the
                # card specs are attached once from the clarification the user will answer.
                result.data["field_specs"] = clarification_specs(health, result.data["resume_token"])
            # A pending question the user still has to answer. Only the step that owns it is kept
            # verbatim — appending the whole explanation duplicated the report interpretation.
            pending_question = ""
            if status == AgentStatus.NEEDS_INPUT:
                owner = next(
                    (step for step in (result.data.get("steps") or [])
                     if (step.get("data") or {}).get("confirmation_id")),
                    None,
                )
                pending_question = (owner or {}).get("explanation") or ("" if token else result.explanation)
            profile_read = (
                result.sub_function == "H1" and result.data.get("operation") == "read"
            )
            readonly_summary = status == AgentStatus.SUCCESS and getattr(health, "readonly", False)
            wants_reply = (
                status == AgentStatus.SUCCESS
                and (
                    result.sub_function in REPLY_SUBFUNCTIONS
                    or profile_read
                    or bool(result.data.get("suitability_question"))
                )
            ) or (
                status == AgentStatus.NEEDS_INPUT and result.sub_function == "K1" and token
            ) or readonly_summary or result.sub_function == "CONSULT"  # CONSULT also after a refused part
            if wants_reply:
                # The result is computed deterministically; the finalize stage writes it out in
                # detail (prompt: reply.md, plus reply_exercise.md for a plan). Without it a
                # report reads as one sentence and exercises as a skeleton.
                before = health.usage.model_copy()
                try:
                    async with asyncio.timeout(REPLY_TIMEOUT_S):
                        text = await service.compose_reply(health, request.goal, result)
                except Exception as exc:  # noqa: BLE001 - a reply failure must not fail the ability
                    ctx.tracer.emit(
                        "health_reply_error",
                        {"error": f"{type(exc).__name__}: {exc}"[:300]},
                        agent_id="health",
                    )
                    text = ""
                if text:
                    # The model often restates the pending save question in its own words; only
                    # append it when the reply does not mention saving at all.
                    if pending_question and "保存" not in text and pending_question not in text:
                        text = f"{text}\n\n{pending_question}"
                    result = result.model_copy(update={"explanation": text})
                spent = Usage(
                    input_tokens=health.usage.input_tokens - before.input_tokens,
                    output_tokens=health.usage.output_tokens - before.output_tokens,
                    cost_usd=health.usage.cost_usd - before.cost_usd,
                    model_calls=health.usage.model_calls - before.model_calls,
                )
                if spent.model_calls:
                    ctx.budget.charge(spent)
                    usage = usage.model_copy(update={
                        "input_tokens": usage.input_tokens + spent.input_tokens,
                        "output_tokens": usage.output_tokens + spent.output_tokens,
                        "cost_usd": usage.cost_usd + spent.cost_usd,
                        "model_calls": usage.model_calls + spent.model_calls,
                    })
            clarification = None
            if status == AgentStatus.NEEDS_INPUT:
                clarification = ClarificationRequest(
                    question=result.explanation,
                    missing_fields=result.data.get("missing_fields", []),
                    options=["确认", "拒绝"] if token else [],
                    resume_token=token or result.data.get("resume_token", ""),
                )
            return AgentResult(
                status=status,
                trace_id=request.trace_id,
                structured_output=result.model_dump(),
                summary=result.explanation,
                clarification=clarification,
                usage=usage,
            )
        except HealthError as exc:
            return AgentResult(
                status=AgentStatus.BLOCKED, trace_id=request.trace_id, summary=str(exc)
            )
        except (ValidationError, ValueError, KeyError, TypeError):
            return AgentResult(
                status=AgentStatus.FAILED,
                trace_id=request.trace_id,
                summary="健康调用协议错误，未执行未验证动作；请核对参数。",
            )
        except (TimeoutError, NotImplementedError):
            return AgentResult(
                status=AgentStatus.BLOCKED,
                trace_id=request.trace_id,
                summary="健康任务超时或共享依赖尚未实现，未伪造结果。",
            )
