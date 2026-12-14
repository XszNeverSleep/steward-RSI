"""F2 orchestration: parse -> retrieve(no-op) -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.diagnosis.calculator import (
    assumptions_for_state,
    build_radar_chart,
    compute_metrics,
    has_computable_metric,
    income_basis,
    notes_for_state,
    short_board,
)
from personal_agent.agents.financial.diagnosis.explain import (
    build_explanation_messages,
    render_fallback_explanation,
    validate_explanation,
)
from personal_agent.agents.financial.diagnosis.extraction import (
    build_extraction_messages,
    extraction_from_structured_inputs,
    ground_added_expense,
    parse_extraction,
)
from personal_agent.agents.financial.diagnosis.models import (
    STATE_NUMERIC_FIELDS,
    ChartSpec,
    ClarificationPayload,
    DiagnosisData,
    DiagnosisOutput,
    ExplanationFacts,
    ExtractionResult,
    FinancialState,
    Intent,
    Metric,
    MetricFact,
    ProductStatus,
    SafetyLevel,
)
from personal_agent.agents.financial.diagnosis.state import (
    clarification_question,
    decide_status,
    merge_extraction,
    missing_fields_for_clarification,
    with_pending_diagnosis,
)
from personal_agent.contracts.agent import (
    AgentResult,
    AgentStatus,
    ClarificationRequest,
    Usage,
)
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.health_diagnosis"
MODEL_ROLE = "sub_agent"
STRUCTURED_KEY = "health_diagnosis"
PRIOR_STATE_KEYS = ("financial_state", "prior_state")

STATUS_MAP = {
    ProductStatus.SUCCESS: AgentStatus.SUCCESS,
    ProductStatus.NEED_INFO: AgentStatus.NEEDS_INPUT,
    ProductStatus.SAFETY_CONFIRM: AgentStatus.NEEDS_INPUT,
    ProductStatus.FAIL: AgentStatus.FAILED,
}


class BudgetExhausted(RuntimeError):
    pass


class ExtractionFailed(RuntimeError):
    pass


def _messages_text(messages: list[Message]) -> str:
    parts: list[str] = []
    for message in messages:
        if isinstance(message.content, str):
            parts.append(message.content)
        else:
            parts.extend(getattr(part, "text", "") for part in message.content)
    return "\n".join(parts)


def _sum_usage(usages: list[Usage]) -> Usage:
    total = Usage()
    for usage in usages:
        total = Usage(
            input_tokens=total.input_tokens + usage.input_tokens,
            output_tokens=total.output_tokens + usage.output_tokens,
            cost_usd=total.cost_usd + usage.cost_usd,
            model_calls=total.model_calls + usage.model_calls,
            tool_calls=total.tool_calls + usage.tool_calls,
            latency_s=total.latency_s + usage.latency_s,
        )
    return total


async def _call_model(
    ctx: ExecutionContext,
    messages: list[Message],
    *,
    response_format: dict[str, Any] | None,
    purpose: str,
    usages: list[Usage],
) -> ModelResponse:
    if ctx.budget.exhausted():
        raise BudgetExhausted
    prompt_text = _messages_text(messages)
    ctx.tracer.emit(
        EventType.MODEL_REQUEST,
        {
            "purpose": purpose,
            "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            "prompt_chars": len(prompt_text),
            "response_format": response_format,
        },
        model_or_tool=MODEL_ROLE,
        status="started",
    )
    started = time.perf_counter()
    try:
        response = await ctx.models.complete(
            ModelRequest(
                role=MODEL_ROLE,
                messages=messages,
                tools=None,
                response_format=response_format,
                params={"temperature": 0.0},
            )
        )
    except Exception as exc:
        ctx.tracer.emit(
            EventType.MODEL_RESPONSE,
            {"purpose": purpose, "error_type": type(exc).__name__},
            model_or_tool=MODEL_ROLE,
            status="error",
        )
        raise
    latency = time.perf_counter() - started
    ctx.budget.charge(response.usage)
    usages.append(
        response.usage.model_copy(
            update={
                "model_calls": max(response.usage.model_calls, 1),
                "latency_s": response.usage.latency_s + latency,
            }
        )
    )
    ctx.tracer.emit(
        EventType.MODEL_RESPONSE,
        {
            "purpose": purpose,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "model": response.model,
            "finish_reason": response.finish_reason,
            "latency_s": latency,
        },
        model_or_tool=response.model,
        status="ok",
    )
    return response


def _load_prior_state(request: Any) -> FinancialState:
    structured = request.constraints.get(STRUCTURED_KEY)
    if isinstance(structured, dict) and isinstance(structured.get("state"), dict):
        return FinancialState.model_validate(structured["state"])
    for key in PRIOR_STATE_KEYS:
        raw = request.constraints.get(key)
        if raw is None:
            continue
        if isinstance(raw, FinancialState):
            return raw
        return FinancialState.model_validate(raw)
    return FinancialState()


def _goal_text(request: Any) -> str:
    text_parts = [
        part.text for part in request.inputs if getattr(part, "kind", None) == "text"
    ]
    if text_parts:
        return request.goal + "\n" + "\n".join(text_parts)
    return request.goal


async def _extract_with_retry(
    ctx: ExecutionContext,
    prior: FinancialState,
    goal: str,
    usages: list[Usage],
) -> ExtractionResult:
    messages = build_extraction_messages(prior, goal)
    response = await _call_model(
        ctx, messages, response_format={"type": "json_object"}, purpose="extract", usages=usages
    )
    try:
        return parse_extraction(response.content)
    except (ValueError, ValidationError) as first_error:
        correction = Message(
            role="user",
            content=(
                "上一次输出无法解析或不符合 schema："
                f"{type(first_error).__name__}: {first_error}. "
                "请严格按 schema 只输出 JSON，不要输出 Markdown。"
            ),
        )
        response = await _call_model(
            ctx,
            [*messages, correction],
            response_format={"type": "json_object"},
            purpose="extract_retry",
            usages=usages,
        )
        try:
            return parse_extraction(response.content)
        except (ValueError, ValidationError) as second_error:
            raise ExtractionFailed(type(second_error).__name__) from second_error


async def _explain(
    ctx: ExecutionContext,
    facts: ExplanationFacts,
    goal: str,
    usages: list[Usage],
) -> tuple[str, bool]:
    messages = build_explanation_messages(facts, goal)
    try:
        response = await _call_model(
            ctx, messages, response_format=None, purpose="explain", usages=usages
        )
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - explanation failures degrade to the fallback
        ctx.tracer.emit(
            "explanation_fallback",
            {"reason": type(exc).__name__},
            status="fallback",
        )
        return render_fallback_explanation(facts), True

    text = (response.content or "").strip()
    errors = validate_explanation(text, facts)
    if not errors:
        return text, False

    correction = Message(
        role="user",
        content=(
            "上一次解释没有满足以下要求："
            + "；".join(errors)
            + "。请只依据 facts 重写，所有数值必须来自 facts，不要推荐具体产品。"
        ),
    )
    try:
        response = await _call_model(
            ctx,
            [*messages, correction],
            response_format=None,
            purpose="explain_retry",
            usages=usages,
        )
        retry_text = (response.content or "").strip()
        if not validate_explanation(retry_text, facts):
            return retry_text, False
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - retry failures degrade to the fallback
        ctx.tracer.emit(
            "explanation_retry_failed",
            {"reason": type(exc).__name__},
            status="fallback",
        )

    ctx.tracer.emit("explanation_fallback", {"reasons": errors}, status="fallback")
    return render_fallback_explanation(facts), True


def _with_surplus_base(state: FinancialState, prior: FinancialState, extraction) -> tuple[FinancialState, str | None]:
    """User said "月盈余约 1 万": use it as stated to derive the expense we were not given.

    The surplus is a remembered approximation, so the derived expense carries a note saying where
    it came from; an explicitly stated expense always wins."""
    if prior.monthly_expense is not None or state.monthly_surplus is None:
        return state, None
    if "monthly_expense" in extraction.set_values:
        return state, None  # an explicitly stated expense always wins
    if state.monthly_income is None:
        return state, None
    base = state.monthly_income - state.monthly_surplus
    if base < 0:
        return state, None
    # The surplus is the monthly remainder before this turn's new expense, so the new recurring
    # amount is added on top of the derived baseline instead of replacing it.
    added = extraction.add_values.get("monthly_expense") or 0
    # Every step of the derivation is spelled out, including where income came from: a reader who
    # sees "月支出 10600" next to "收入 20000" has to be able to check the subtraction.
    stated_now = "monthly_income" in extraction.set_values or "monthly_income" in extraction.add_values
    income_source = "本轮你提供的" if stated_now else "之前记录在档案里的"
    note = (
        f"月支出由{income_source}月收入 {state.monthly_income:g} 元"
        f" − 月结余 {state.monthly_surplus:g} 元推算，基础月支出 {base:g} 元"
    )
    if added:
        note += f"；加上本轮新增支出 {added:g} 元后月支出为 {base + added:g} 元"
    note += "。"
    return state.model_copy(update={"monthly_expense": base + added}), note


def _monthly_commitments(budget_inputs: dict) -> list[tuple[str, float]]:
    """Recurring monthly commitments supplied by the planner or by long-term memory."""
    raw = budget_inputs.get("committed_monthly")
    legacy = budget_inputs.get("committed_investment_monthly")
    if not raw and isinstance(legacy, int | float) and legacy > 0:
        raw = [{"label": "既定投资", "amount": float(legacy)}]
    items: list[tuple[str, float]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        amount = entry.get("amount")
        if not isinstance(amount, int | float) or amount <= 0:
            continue
        label = str(entry.get("label") or "既定支出").strip() or "既定支出"
        items.append((label, float(amount)))
    return items


def _savings_goal_note(state: FinancialState, budget_inputs: Any) -> str | None:
    """Deterministic affordability check against a user-stated savings goal."""
    if not isinstance(budget_inputs, dict):
        return None
    amount = budget_inputs.get("savings_amount")
    percent = budget_inputs.get("savings_percent")
    tolerance = budget_inputs.get("savings_tolerance_percent") or 0
    income = state.monthly_income
    expense = state.monthly_expense
    if income is None or expense is None:
        return None
    goal: float | None = None
    basis = ""
    if isinstance(amount, int | float) and amount > 0:
        goal = float(amount)
        basis = f"每月储蓄目标 {goal:g} 元"
    elif isinstance(percent, int | float) and percent > 0:
        goal = income * float(percent) / 100
        basis = f"每月储蓄比例 {percent:g}%（约 {goal:g} 元）"
    if goal is None:
        return None
    surplus = income - expense
    commitments = _monthly_commitments(budget_inputs)
    committed = sum(amount for _, amount in commitments)
    if committed:
        # Recurring commitments are spent money, not savings capacity.
        surplus = surplus - committed
    if tolerance:
        low, high = goal * (1 - tolerance / 100), goal * (1 + tolerance / 100)
        span = f"（可上下浮动 {tolerance:g}%，即 {low:g}–{high:g} 元）"
        if surplus < low:
            verdict = f"低于目标区间下限 {low:g} 元，需要压缩其他支出或调整目标。"
        elif surplus > high:
            verdict = f"高于目标区间上限 {high:g} 元，目标有余量。"
        else:
            verdict = "仍在目标区间内。"
    else:
        span = ""
        if surplus < goal:
            verdict = f"比目标少 {goal - surplus:g} 元。"
        elif surplus > goal:
            verdict = f"比目标多 {surplus - goal:g} 元。"
        else:
            verdict = "正好达到目标。"
    if committed:
        # Two steps, both written out: the reader must see the surplus before the commitments
        # (7400) and the amount left after them (5400), or the second number looks like bad math.
        before = surplus + committed
        listed = "、".join(f"{label} {amount:g} 元" for label, amount in commitments)
        note = (
            f"按{basis}{span}计算，月收入 {income:g} 元 − 月支出 {expense:g} 元 = 结余 {before:g} 元；"
            f"再扣除每月既定支出（{listed}），可结余 {surplus:g} 元，{verdict}"
        )
    else:
        note = f"按{basis}{span}计算，月收入 {income:g} 元 − 月支出 {expense:g} 元 = 结余 {surplus:g} 元，{verdict}"
    return note


def _build_facts(
    state: FinancialState,
    metrics: dict[str, Metric],
    status: ProductStatus,
    intent: Intent,
    missing: list[str],
    short: list[str],
    notes: list[str],
    safety_level: SafetyLevel,
    chart: ChartSpec | None,
) -> ExplanationFacts:
    include_metrics = intent not in (Intent.INVESTMENT_ADVICE, Intent.TRADE_EXECUTION)
    metric_facts = (
        [
            MetricFact(
                key=metric.key,
                label=metric.label,
                value=metric.value,
                value_range=metric.value_range,
                unit=metric.unit,
                rating=metric.rating.value,
                threshold=metric.threshold,
                reason=metric.reason,
            )
            for metric in metrics.values()
        ]
        if include_metrics
        else []
    )
    return ExplanationFacts(
        status=status,
        safety_level=safety_level,
        intent=intent,
        metrics=metric_facts,
        missing_fields=missing,
        short_board=short,
        notes=notes,
        has_chart=chart is not None,
    )


def _risk_disclosures(intent: Intent) -> list[str]:
    if intent == Intent.INVESTMENT_ADVICE:
        return ["以上仅为一般性说明，不构成投资建议。"]
    if intent == Intent.TRADE_EXECUTION:
        return ["投资有风险，请通过持牌机构自行操作。"]
    return []


def _build_output(
    state: FinancialState,
    metrics: dict[str, Metric],
    status: ProductStatus,
    safety_level: SafetyLevel,
    intent: Intent,
    missing: list[str],
    short: list[str],
    notes: list[str],
    explanation: str,
    chart: ChartSpec | None,
    fallback_used: bool,
) -> DiagnosisOutput:
    output_notes = list(notes)
    if fallback_used:
        output_notes.append("解释生成使用了确定性模板。")
    clarification = None
    if status == ProductStatus.NEED_INFO:
        clarification = ClarificationPayload(
            question=clarification_question(missing, intent, status),
            missing_fields=missing,
        )
    elif status == ProductStatus.SAFETY_CONFIRM:
        clarification = ClarificationPayload(
            question=clarification_question([], intent, status),
            options=["继续咨询", "取消"],
        )
    return DiagnosisOutput(
        status=status,
        safety_level=safety_level,
        data=DiagnosisData(
            state=state,
            metrics=metrics,
            missing_fields=missing,
            short_board=short,
            income_basis=income_basis(state),
            notes=output_notes,
        ),
        explanation=explanation,
        assumptions=assumptions_for_state(state),
        data_sources=[],
        charts=[chart] if chart is not None else [],
        risk_disclosures=_risk_disclosures(intent),
        clarification=clarification,
    )


def _to_result(
    ctx: ExecutionContext,
    output: DiagnosisOutput,
    usage: Usage,
    evidence: list[str],
) -> AgentResult:
    clarification = None
    if output.clarification is not None:
        clarification = ClarificationRequest(
            question=output.clarification.question,
            missing_fields=output.clarification.missing_fields,
            options=output.clarification.options,
            resume_token=ctx.request.invocation_id,
        )
    return AgentResult(
        status=STATUS_MAP[output.status],
        structured_output=output.model_dump(mode="json"),
        summary=output.explanation,
        evidence_refs=list(evidence),
        clarification=clarification,
        usage=usage,
        trace_id=ctx.request.trace_id,
    )


def _failure(
    ctx: ExecutionContext,
    code: ErrorCode,
    message: str,
    *,
    status: AgentStatus = AgentStatus.FAILED,
    retryable: bool = False,
    usage: Usage | None = None,
) -> AgentResult:
    return AgentResult(
        status=status,
        summary=message,
        issues=[Issue(code=code, message=message, retryable=retryable)],
        usage=usage or Usage(),
        trace_id=ctx.request.trace_id,
    )


async def _run_f2(
    ctx: ExecutionContext,
    usages: list[Usage],
    evidence: list[str],
) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)
    prior = _load_prior_state(request)
    structured = request.constraints.get(STRUCTURED_KEY)

    async with ctx.tracer.span(
        "parse", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.parse"
    ) as parse_span:
        evidence.append(parse_span)
        if structured is not None:
            extraction = extraction_from_structured_inputs(structured)
            mode = "structured"
        else:
            extraction = ground_added_expense(await _extract_with_retry(ctx, prior, goal, usages), goal)
            mode = "llm"
        ctx.tracer.emit(
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "update_fields": sorted({*extraction.set_values, *extraction.add_values}),
                "has_range": extraction.income_range is not None,
                "no_debt": bool(extraction.no_debt),
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.parse",
            task_id=request.task_id,
        )

    async with ctx.tracer.span(
        "retrieve", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.retrieve"
    ) as retrieve_span:
        evidence.append(retrieve_span)

    async with ctx.tracer.span(
        "plan", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.plan"
    ) as plan_span:
        evidence.append(plan_span)
        state, surplus_note = _with_surplus_base(merge_extraction(prior, extraction), prior, extraction)
        known_fields = sorted(
            name for name in STATE_NUMERIC_FIELDS if getattr(state, name) is not None
        )
        ctx.tracer.emit(
            EventType.PLAN_CREATED,
            {"intent": extraction.intent.value, "known_fields": known_fields},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.plan",
            task_id=request.task_id,
        )

    async with ctx.tracer.span(
        "execute", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.execute"
    ) as execute_span:
        evidence.append(execute_span)
        metrics = compute_metrics(state)
        ctx.tracer.emit(
            "diagnosis_calculated",
            {
                "metric_keys": sorted(metrics),
                "computable": has_computable_metric(metrics),
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.execute",
            task_id=request.task_id,
        )

    async with ctx.tracer.span(
        "reflect", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.reflect"
    ) as reflect_span:
        evidence.append(reflect_span)
        status = decide_status(extraction.intent, state, metrics)
        state = with_pending_diagnosis(state, status, extraction.intent)
        missing = missing_fields_for_clarification(state, status, metrics)
        short = short_board(metrics)
        notes = notes_for_state(state, metrics)
        if surplus_note:
            notes.insert(0, surplus_note)
        goal_note = _savings_goal_note(state, request.constraints.get("budget_user_inputs"))
        if goal_note:
            notes.append(goal_note)
        if status == ProductStatus.NEED_INFO and missing:
            notes.append("缺少以下信息，诊断暂不完整：" + "、".join(missing))
        safety_level = (
            SafetyLevel.L3 if extraction.intent == Intent.TRADE_EXECUTION else SafetyLevel.L0
        )
        chart = None
        if extraction.intent not in (Intent.INVESTMENT_ADVICE, Intent.TRADE_EXECUTION):
            chart = build_radar_chart(metrics)
        facts = _build_facts(
            state,
            metrics,
            status,
            extraction.intent,
            missing,
            short,
            notes,
            safety_level,
            chart,
        )
        ctx.tracer.emit(
            EventType.REFLECTION_SUMMARY,
            {
                "status": status.value,
                "computable_metrics": has_computable_metric(metrics),
                "missing_fields": missing,
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.reflect",
            task_id=request.task_id,
        )

    async with ctx.tracer.span(
        "finalize", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.finalize"
    ) as finalize_span:
        evidence.append(finalize_span)
        explanation, fallback_used = await _explain(ctx, facts, goal, usages)
        output = _build_output(
            state,
            metrics,
            status,
            safety_level,
            extraction.intent,
            missing,
            short,
            notes,
            explanation,
            chart,
            fallback_used,
        )
        if output.clarification is not None:
            ctx.tracer.emit(
                EventType.CLARIFICATION_REQUESTED,
                {
                    "status": status.value,
                    "missing_fields": missing,
                    "options": output.clarification.options,
                },
                agent_id="financial",
                capability_id=CAPABILITY_ID,
                stage="financial.finalize",
                task_id=request.task_id,
            )
        result = _to_result(ctx, output, _sum_usage(usages), evidence)
        ctx.tracer.emit(
            EventType.AGENT_FINISHED,
            {
                "status": status.value,
                "safety_level": safety_level.value,
                "metric_keys": sorted(metrics),
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.finalize",
            task_id=request.task_id,
        )
        return result


async def run_health_diagnosis(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span(
        "financial.f2", agent_id="financial", capability_id=CAPABILITY_ID
    ):
        ctx.tracer.emit(
            EventType.AGENT_STARTED,
            {"capability_id": request.capability_id},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        if request.capability_id not in (None, CAPABILITY_ID):
            result = _failure(
                ctx,
                ErrorCode.CAPABILITY_NOT_FOUND,
                f"unsupported capability: {request.capability_id}",
            )
        elif any(getattr(part, "kind", None) == "media" for part in request.inputs):
            result = _failure(
                ctx,
                ErrorCode.MODALITY_UNSUPPORTED,
                "F2 supports text inputs only",
            )
        else:
            try:
                return await _run_f2(ctx, usages, evidence)
            except BudgetExhausted:
                result = _failure(
                    ctx,
                    ErrorCode.BUDGET_EXHAUSTED,
                    "model budget exhausted",
                    status=AgentStatus.BLOCKED,
                    usage=_sum_usage(usages),
                )
            except ExtractionFailed as exc:
                result = _failure(
                    ctx,
                    ErrorCode.INTERNAL,
                    f"extraction failed: {exc}",
                    usage=_sum_usage(usages),
                )
            except ValidationError:
                result = _failure(
                    ctx,
                    ErrorCode.INVALID_REQUEST,
                    "invalid financial state",
                    usage=_sum_usage(usages),
                )
            except Exception as exc:  # noqa: BLE001 - map runtime failures to AgentResult
                result = _failure(
                    ctx,
                    ErrorCode.MODEL_API_ERROR,
                    f"model call failed: {type(exc).__name__}",
                    retryable=True,
                    usage=_sum_usage(usages),
                )
        ctx.tracer.emit(
            EventType.AGENT_FINISHED,
            {
                "status": result.status.value,
                "issues": [str(issue.code) for issue in result.issues],
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        return result
