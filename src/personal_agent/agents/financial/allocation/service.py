"""F5 orchestration: parse -> retrieve -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import hashlib
import time
from datetime import date
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.allocation.explain import (
    DISCLOSURES,
    build_explanation_messages,
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.allocation.extraction import (
    apply_overrides,
    build_extraction_messages,
    extraction_from_structured,
    parse_extraction,
)
from personal_agent.agents.financial.allocation.models import (
    AllocationInputs,
    Assessment,
    ClarificationPayload,
    ExplanationFacts,
    ExtractionResult,
    ProductStatus,
    RiskData,
    RiskOutput,
    RiskState,
    SafetyLevel,
    ValuationLabel,
)
from personal_agent.agents.financial.allocation.questionnaire import (
    LETTERS,
    QUESTIONS,
    remaining_numbers,
    render_questions,
)
from personal_agent.agents.financial.allocation.state import (
    RETEST_LABEL,
    decide_turn,
    next_unanswered,
    sub_function_label,
)
from personal_agent.agents.financial.questions import QuestionOption, QuestionSpec
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

QUESTIONNAIRE_INTRO = "风险测评共 8 题，答完才能给配置比例，结果有效期 1 年。"
QUESTIONNAIRE_TAIL = "请一次性按题号回答，例如：1B 2C 3D 4C 5B 6C 7C 8D。"
CAPABILITY_ID = "financial.risk_allocation"
MODEL_ROLE = "sub_agent"
STATE_KEY = "risk_state"
ASSESSMENT_KEY = "risk_assessment"
STRUCTURED_KEY = "risk_allocation"
FINANCIAL_KEY = "financial_state"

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
    return "\n".join(
        m.content if isinstance(m.content, str) else "\n".join(getattr(p, "text", "") for p in m.content)
        for m in messages
    )


def _sum_usage(usages: list[Usage]) -> Usage:
    return Usage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        cost_usd=sum(u.cost_usd for u in usages),
        model_calls=sum(u.model_calls for u in usages),
        tool_calls=sum(u.tool_calls for u in usages),
        latency_s=sum(u.latency_s for u in usages),
    )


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
            update={"model_calls": max(response.usage.model_calls, 1), "latency_s": response.usage.latency_s + latency}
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


def _goal_text(request: Any) -> str:
    parts = [part.text for part in request.inputs if getattr(part, "kind", None) == "text"]
    return "\n".join([request.goal, *parts]) if parts else request.goal


def _today(request: Any) -> date:
    raw = request.constraints.get("today")
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        return date.fromisoformat(raw)
    return date.today()


def _load_state(request: Any) -> RiskState:
    raw = request.constraints.get(STATE_KEY)
    if isinstance(raw, dict) and isinstance(raw.get("state"), dict):
        raw = raw["state"]
    state = RiskState.model_validate(raw) if isinstance(raw, dict) else RiskState()
    profile = request.constraints.get(ASSESSMENT_KEY)
    if isinstance(profile, dict):
        record = Assessment.model_validate(profile)
        if state.assessment is None or record.assessed_at > state.assessment.assessed_at:
            state = state.model_copy(update={"assessment": record})
    label = request.constraints.get("valuation_label")
    if label is not None:
        state.inputs.valuation = ValuationLabel(label)
    financial = request.constraints.get(FINANCIAL_KEY)
    if isinstance(financial, dict):
        inputs: AllocationInputs = state.inputs
        if inputs.monthly_expense is None and financial.get("monthly_expense") is not None:
            inputs.monthly_expense = float(financial["monthly_expense"])
        # Same savings figure F2 used for its emergency-fund months, unless the user stated one here.
        no_emergency = inputs.emergency_fund is None and inputs.emergency_months is None
        if no_emergency and financial.get("liquid_savings") is not None:
            inputs.emergency_fund = float(financial["liquid_savings"])
    return state


async def _extract(
    ctx: ExecutionContext,
    state: RiskState,
    goal: str,
    usages: list[Usage],
) -> ExtractionResult:
    messages = build_extraction_messages(state, next_unanswered(state) if state.in_questionnaire else None, goal)
    response = await _call_model(
        ctx, messages, response_format={"type": "json_object"}, purpose="extract", usages=usages
    )
    try:
        return parse_extraction(response.content)
    except (ValueError, ValidationError) as first_error:
        correction = Message(
            role="user",
            content=f"上一次输出无法解析：{type(first_error).__name__}。请严格按 schema 只输出 JSON。",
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
        response = await _call_model(ctx, messages, response_format=None, purpose="explain", usages=usages)
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - explanation failures degrade to the fallback
        ctx.tracer.emit("explanation_fallback", {"reason": type(exc).__name__}, status="fallback")
        return render_fallback(facts), True
    text = (response.content or "").strip()
    errors = validate_explanation(text, facts)
    if not errors:
        return text, False
    correction = Message(
        role="user",
        content="上一次解释没有满足以下要求：" + "；".join(errors) + "。请只依据 facts 重写。",
    )
    try:
        response = await _call_model(
            ctx, [*messages, correction], response_format=None, purpose="explain_retry", usages=usages
        )
        retry = (response.content or "").strip()
        if not validate_explanation(retry, facts):
            return retry, False
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - retry failures degrade to the fallback
        ctx.tracer.emit("explanation_retry_failed", {"reason": type(exc).__name__}, status="fallback")
    ctx.tracer.emit("explanation_fallback", {"reasons": errors}, status="fallback")
    return render_fallback(facts), True


def _question_specs(numbers: list[int]) -> list[QuestionSpec]:
    """The remaining questionnaire items as 5-option single-choice questions."""
    return [
        QuestionSpec(
            id=f"q{number}",
            label=QUESTIONS[number - 1].text,
            kind="single_choice",
            field=f"question_{number}",
            options=[
                QuestionOption(value=letter, label=f"{letter}. {text}")
                for letter, text in zip(LETTERS, QUESTIONS[number - 1].options, strict=True)
            ],
        )
        for number in numbers
    ]


def _clarification(data: RiskData, status: ProductStatus) -> ClarificationPayload | None:
    if status == ProductStatus.SAFETY_CONFIRM:
        return ClarificationPayload(
            question="本系统不提供交易服务，不能代为下单或执行买卖。是否继续查看配置比例或风险说明？",
            options=["继续咨询", "取消"],
            questions=[
                QuestionSpec(
                    id="continue",
                    label="是否继续查看配置比例或风险说明？",
                    kind="confirm",
                    options=[QuestionOption(value="继续咨询", label="继续咨询"), QuestionOption(value="取消", label="取消")],
                )
            ],
        )
    if status != ProductStatus.NEED_INFO:
        return None
    if data.next_question is not None:
        remaining = remaining_numbers(data.state.answers)
        return ClarificationPayload(
            question="\n".join([QUESTIONNAIRE_INTRO, render_questions(remaining), QUESTIONNAIRE_TAIL]),
            missing_fields=data.missing_fields,
            options=["A", "B", "C", "D", "E"],
            questions=_question_specs(remaining),
        )
    return ClarificationPayload(
        question="上次测评已过期，需要重新做 8 题测评，现在开始吗？",
        missing_fields=data.missing_fields,
        options=["开始测评"],
        questions=[
            QuestionSpec(
                id="start",
                label="上次测评已过期，需要重新做 8 题测评，现在开始吗？",
                kind="confirm",
                options=[QuestionOption(value="开始测评", label="开始测评")],
            )
        ],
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


def _span(ctx: ExecutionContext, stage: str):
    return ctx.tracer.span(stage, agent_id="financial", capability_id=CAPABILITY_ID, stage=f"financial.{stage}")


def _emit(ctx: ExecutionContext, event: Any, payload: dict, stage: str) -> None:
    ctx.tracer.emit(
        event,
        payload,
        agent_id="financial",
        capability_id=CAPABILITY_ID,
        stage=f"financial.{stage}",
        task_id=ctx.request.task_id,
    )


async def _run_f5(ctx: ExecutionContext, usages: list[Usage], evidence: list[str]) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)
    today = _today(request)

    async with _span(ctx, "parse") as span:
        evidence.append(span)
        state = _load_state(request)
        structured = request.constraints.get(STRUCTURED_KEY)
        if structured is not None:
            extraction, mode = extraction_from_structured(structured), "structured"
        else:
            extraction, mode = await _extract(ctx, state, goal, usages), "llm"
        extraction = apply_overrides(extraction, state.in_questionnaire)
        _emit(
            ctx,
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "answered_questions": sorted(extraction.answers),
                "safety_flags": extraction.safety_flags,
            },
            "parse",
        )

    async with _span(ctx, "retrieve") as span:
        evidence.append(span)

    async with _span(ctx, "plan") as span:
        evidence.append(span)
        _emit(
            ctx,
            EventType.PLAN_CREATED,
            {
                "in_questionnaire": state.in_questionnaire,
                "has_assessment": state.assessment is not None,
                "intent": extraction.intent.value,
            },
            "plan",
        )

    async with _span(ctx, "execute") as span:
        evidence.append(span)
        outcome = decide_turn(state, extraction, today)
        _emit(
            ctx,
            "risk_allocation_calculated",
            {
                "sub_functions": outcome.sub_functions,
                "scored": outcome.assessment is not None,
                "has_allocation": outcome.allocation is not None,
                "binding": outcome.allocation.binding if outcome.allocation else None,
            },
            "execute",
        )

    async with _span(ctx, "reflect") as span:
        evidence.append(span)
        state = outcome.state
        missing = list(outcome.missing)
        notes = list(outcome.notes)
        if RETEST_LABEL in missing:
            notes.append("测评已过期，不能沿用。")
        data = RiskData(
            state=state,
            sub_functions=outcome.sub_functions,
            next_question=outcome.next_question,
            answered=len(state.answers),
            assessment=outcome.assessment,
            assessment_status=outcome.assessment_status,
            allocation=outcome.allocation,
            missing_fields=missing,
            notes=notes,
            level_jump=outcome.level_jump,
        )
        facts = build_facts(data, outcome.status, outcome.safety_level)
        _emit(
            ctx,
            EventType.REFLECTION_SUMMARY,
            {
                "status": outcome.status.value,
                "safety_level": outcome.safety_level.value,
                "missing_fields": missing,
            },
            "reflect",
        )

    async with _span(ctx, "finalize") as span:
        evidence.append(span)
        explanation, fallback_used = await _explain(ctx, facts, goal, usages)
        if fallback_used:
            data.notes.append("解释生成使用了确定性模板。")
        clarification = _clarification(data, outcome.status)
        output = RiskOutput(
            status=outcome.status,
            safety_level=outcome.safety_level,
            sub_function=sub_function_label(outcome.sub_functions),
            data=data,
            explanation=explanation,
            risk_disclosures=DISCLOSURES if outcome.safety_level in (SafetyLevel.L2, SafetyLevel.L3) else [],
            clarification=clarification,
        )
        if clarification is not None:
            _emit(
                ctx,
                EventType.CLARIFICATION_REQUESTED,
                {"status": outcome.status.value, "missing_fields": missing},
                "finalize",
            )
        result = AgentResult(
            status=STATUS_MAP[output.status],
            structured_output=output.model_dump(mode="json"),
            summary=explanation,
            evidence_refs=list(evidence),
            clarification=(
                ClarificationRequest(
                    question=clarification.question,
                    missing_fields=clarification.missing_fields,
                    options=clarification.options,
                    resume_token=request.invocation_id,
                )
                if clarification
                else None
            ),
            usage=_sum_usage(usages),
            trace_id=request.trace_id,
        )
        _emit(
            ctx,
            EventType.AGENT_FINISHED,
            {"status": outcome.status.value, "safety_level": outcome.safety_level.value},
            "finalize",
        )
        return result


async def run_risk_allocation(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span("financial.f5", agent_id="financial", capability_id=CAPABILITY_ID):
        ctx.tracer.emit(
            EventType.AGENT_STARTED,
            {"capability_id": request.capability_id},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        if request.capability_id != CAPABILITY_ID:
            result = _failure(ctx, ErrorCode.CAPABILITY_NOT_FOUND, f"unsupported capability: {request.capability_id}")
        elif any(getattr(part, "kind", None) == "media" for part in request.inputs):
            result = _failure(ctx, ErrorCode.MODALITY_UNSUPPORTED, "F5 only accepts text input")
        else:
            try:
                return await _run_f5(ctx, usages, evidence)
            except BudgetExhausted:
                result = _failure(
                    ctx,
                    ErrorCode.BUDGET_EXHAUSTED,
                    "model budget exhausted",
                    status=AgentStatus.BLOCKED,
                    usage=_sum_usage(usages),
                )
            except ExtractionFailed as exc:
                result = _failure(ctx, ErrorCode.INTERNAL, f"extraction failed: {exc}", usage=_sum_usage(usages))
            except (ValidationError, ValueError):
                result = _failure(ctx, ErrorCode.INVALID_REQUEST, "invalid risk state", usage=_sum_usage(usages))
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
            {"status": result.status.value, "issues": [str(i.code) for i in result.issues]},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        return result
