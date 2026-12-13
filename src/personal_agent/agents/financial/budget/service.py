"""F3 orchestration: parse -> retrieve -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import hashlib
import time
from datetime import date
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.budget.explain import (
    build_explanation_messages,
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.budget.extraction import (
    build_extraction_messages,
    parse_extraction,
)
from personal_agent.agents.financial.budget.models import (
    BudgetData,
    BudgetOutput,
    BudgetState,
    ClarificationPayload,
    ExplanationFacts,
    ExtractionResult,
    ProductStatus,
)
from personal_agent.agents.financial.budget.state import TurnOutcome, decide_turn
from personal_agent.agents.financial.ledger.models import Ledger
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.budget"
MODEL_ROLE = "sub_agent"
STATE_KEY = "budget_state"
LEDGER_KEY = "ledger"
FINANCIAL_KEY = "financial_state"
STRUCTURED_KEY = "budget_request"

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


def _load(request: Any) -> tuple[BudgetState, Ledger | None, dict | None]:
    raw = request.constraints.get(STATE_KEY)
    if isinstance(raw, dict) and isinstance(raw.get("state"), dict):
        raw = raw["state"]
    state = BudgetState.model_validate(raw) if isinstance(raw, dict) else BudgetState()
    raw_ledger = request.constraints.get(LEDGER_KEY)
    ledger = Ledger.model_validate(raw_ledger) if isinstance(raw_ledger, dict) else None
    financial = request.constraints.get(FINANCIAL_KEY)
    if isinstance(financial, dict) and isinstance(financial.get("state"), dict):
        financial = financial["state"]
    return state, ledger, financial if isinstance(financial, dict) else None


async def _extract(
    ctx: ExecutionContext,
    state: BudgetState,
    goal: str,
    usages: list[Usage],
    *,
    has_ledger: bool,
    financial: dict | None,
) -> ExtractionResult:
    messages = build_extraction_messages(state, goal, has_ledger=has_ledger, financial=financial)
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


def _clarification(outcome: TurnOutcome) -> ClarificationPayload | None:
    if outcome.status == ProductStatus.SAFETY_CONFIRM:
        return ClarificationPayload(
            question="自动转账、扣款需要你本人在银行或支付 App 里设置，我不能代为操作。是否继续看预算方案？",
            options=["继续", "取消"],
        )
    if outcome.status != ProductStatus.NEED_INFO:
        return None
    return ClarificationPayload(question="\n".join(outcome.questions), missing_fields=outcome.missing)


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


async def _run_f3(ctx: ExecutionContext, usages: list[Usage], evidence: list[str]) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)
    today = _today(request)

    async with _span(ctx, "parse") as span:
        evidence.append(span)
        state, ledger, financial = _load(request)
        has_ledger = ledger is not None and bool(ledger.entries)
        structured = request.constraints.get(STRUCTURED_KEY)
        if structured is not None:
            extraction, mode = ExtractionResult.model_validate(structured), "structured"
        else:
            extraction = await _extract(ctx, state, goal, usages, has_ledger=has_ledger, financial=financial)
            mode = "llm"
        user_inputs = request.constraints.get("budget_user_inputs")
        if isinstance(user_inputs, dict):
            supplied = {key: value for key, value in user_inputs.items()
                        if key in {"fixed_total", "savings_amount", "savings_percent", "savings_goals"}
                        and value is not None}
            if "savings_amount" in supplied:
                supplied["savings_percent"] = None
            elif "savings_percent" in supplied:
                supplied["savings_amount"] = None
            extraction = ExtractionResult.model_validate(extraction.model_dump() | supplied)
        _emit(
            ctx,
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "method": extraction.method.value if extraction.method else None,
                "use_history": extraction.use_history,
                "fixed_items": len(extraction.fixed_items),
                "safety_flags": sorted(set(extraction.safety_flags)),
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
            {"has_ledger": has_ledger, "has_previous_budget": state.last_budget is not None},
            "plan",
        )

    async with _span(ctx, "execute") as span:
        evidence.append(span)
        outcome = decide_turn(state, extraction, ledger=ledger, financial=financial, today=today)
        budget = outcome.budget
        _emit(
            ctx,
            "budget_calculated",
            {
                "method": budget.method.value if budget else None,
                "deficit": budget is not None and budget.deficit is not None,
                "warnings": len(budget.warnings) if budget else 0,
            },
            "execute",
        )

    async with _span(ctx, "reflect") as span:
        evidence.append(span)
        facts = build_facts(outcome)
        _emit(
            ctx,
            EventType.REFLECTION_SUMMARY,
            {"status": outcome.status.value, "safety_level": outcome.safety_level.value, "missing_fields": outcome.missing},
            "reflect",
        )

    async with _span(ctx, "finalize") as span:
        evidence.append(span)
        explanation, fallback_used = await _explain(ctx, facts, goal, usages)
        notes = list(outcome.notes)
        if fallback_used:
            notes.append("解释生成使用了确定性模板。")
        clarification = _clarification(outcome)
        output = BudgetOutput(
            status=outcome.status,
            safety_level=outcome.safety_level,
            data=BudgetData(
                state=outcome.state,
                budget=outcome.budget,
                current_savings_rate=outcome.current_savings_rate,
                missing_fields=outcome.missing,
                notes=notes,
            ),
            explanation=explanation,
            clarification=clarification,
        )
        if clarification is not None:
            _emit(
                ctx,
                EventType.CLARIFICATION_REQUESTED,
                {"status": outcome.status.value, "missing_fields": outcome.missing},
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


async def run_budget(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span("financial.f3", agent_id="financial", capability_id=CAPABILITY_ID):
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
            result = _failure(ctx, ErrorCode.MODALITY_UNSUPPORTED, "F3 only accepts text input")
        else:
            try:
                return await _run_f3(ctx, usages, evidence)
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
                result = _failure(ctx, ErrorCode.INVALID_REQUEST, "invalid budget state", usage=_sum_usage(usages))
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
