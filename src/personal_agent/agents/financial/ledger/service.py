"""F1 orchestration: parse -> retrieve -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import dataclasses
import hashlib
import time
from datetime import date
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.ledger.explain import (
    build_explanation_messages,
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.ledger.extraction import (
    build_extraction_messages,
    normalize_flags,
    parse_extraction,
)
from personal_agent.agents.financial.ledger.media import RECEIPT, draft_from_parse
from personal_agent.agents.financial.ledger.models import (
    ClarificationPayload,
    ExplanationFacts,
    ExtractionResult,
    Ledger,
    LedgerData,
    LedgerOutput,
    LedgerState,
    MediaDraft,
    ProductStatus,
)
from personal_agent.agents.financial.ledger.state import (
    MEDIA_CONFIRM_LABEL,
    TurnOutcome,
    decide_turn,
    sub_function_label,
)
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.budget import BudgetExhausted as RuntimeBudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.errors import MediaAccessDenied, ModalityUnsupportedError
from personal_agent.runtime.media.parser import parse_media
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.ledger"
MODEL_ROLE = "sub_agent"
LEDGER_KEY = "ledger"
STATE_KEY = "ledger_state"
STRUCTURED_KEY = "ledger_request"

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


class _UsageRecorder:
    """Records usage of model calls made inside runtime helpers (M0 parsing)."""

    def __init__(self, inner: Any, usages: list[Usage]) -> None:
        self.inner = inner
        self.usages = usages

    async def complete(self, request: ModelRequest) -> ModelResponse:
        response = await self.inner.complete(request)
        self.usages.append(response.usage.model_copy(update={"model_calls": max(response.usage.model_calls, 1)}))
        return response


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


def _load(request: Any) -> tuple[Ledger, LedgerState]:
    raw_ledger = request.constraints.get(LEDGER_KEY)
    ledger = Ledger.model_validate(raw_ledger) if isinstance(raw_ledger, dict) else Ledger()
    raw_state = request.constraints.get(STATE_KEY)
    state = LedgerState.model_validate(raw_state) if isinstance(raw_state, dict) else LedgerState()
    return ledger, state


async def _extract(
    ctx: ExecutionContext,
    state: LedgerState,
    today: date,
    goal: str,
    usages: list[Usage],
    screenshots: int,
) -> ExtractionResult:
    messages = build_extraction_messages(state, today, goal, screenshots=screenshots)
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
            question="这一步我不能代你操作（转账、付款或申请贷款）。是否继续查看账本或统计？",
            options=["继续", "取消"],
        )
    if outcome.status != ProductStatus.NEED_INFO:
        return None
    options: list[str] = []
    if MEDIA_CONFIRM_LABEL in outcome.missing:
        options = ["全部确认"]
    elif outcome.state.pending_action is not None:
        options = [str(i) for i in range(1, len(outcome.state.pending_action.candidates) + 1)]
        if len(options) == 1:
            options = ["确认删除" if outcome.state.pending_action.kind == "delete" else "确认", "取消"]
    return ClarificationPayload(
        question="\n".join(outcome.questions) or "还需要补充一些信息。",
        missing_fields=outcome.missing,
        options=options,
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


async def _run_f1(ctx: ExecutionContext, usages: list[Usage], evidence: list[str]) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)
    today = _today(request)
    media_refs = [part.media for part in request.inputs if getattr(part, "kind", None) == "media"]

    async with _span(ctx, "parse") as span:
        evidence.append(span)
        ledger, state = _load(request)
        new_media: list[MediaDraft] = []
        if media_refs:
            media_ctx = dataclasses.replace(ctx, models=_UsageRecorder(ctx.models, usages))
            for index, ref in enumerate(media_refs, start=1):
                parsed = await parse_media(media_ctx, ref, templates=[RECEIPT], agent_id="financial")
                if parsed.doc_type == RECEIPT.doc_type:
                    new_media.append(draft_from_parse(parsed, index, ledger, today))
        structured = request.constraints.get(STRUCTURED_KEY)
        if structured is not None:
            extraction, mode = ExtractionResult.model_validate(structured), "structured"
        else:
            extraction, mode = await _extract(ctx, state, today, goal, usages, len(media_refs)), "llm"
        extraction = normalize_flags(extraction)
        _emit(
            ctx,
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "entry_count": len(extraction.entries),
                "has_query": extraction.query is not None,
                "media_count": len(media_refs),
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
                "ledger_entries": len(ledger.entries),
                "pending": len(state.pending),
                "media_pending": len(state.media_pending),
            },
            "plan",
        )

    async with _span(ctx, "execute") as span:
        evidence.append(span)
        outcome = decide_turn(ledger, state, extraction, new_media, today,
                              write_allowed=request.constraints.get("ledger_write_allowed", True) is True)
        _emit(
            ctx,
            "ledger_updated",
            {
                "sub_functions": outcome.sub_functions,
                "changes": [c.action for c in outcome.changes],
                "has_stats": outcome.stats is not None,
            },
            "execute",
        )

    async with _span(ctx, "reflect") as span:
        evidence.append(span)
        facts = build_facts(outcome, today)
        _emit(
            ctx,
            EventType.REFLECTION_SUMMARY,
            {
                "status": outcome.status.value,
                "safety_level": outcome.safety_level.value,
                "missing_fields": len(outcome.missing),
            },
            "reflect",
        )

    async with _span(ctx, "finalize") as span:
        evidence.append(span)
        explanation, fallback_used = await _explain(ctx, facts, goal, usages)
        notes = list(outcome.notes)
        if fallback_used:
            notes.append("解释生成使用了确定性模板。")
        data = LedgerData(
            ledger=outcome.ledger,
            state=outcome.state,
            sub_functions=outcome.sub_functions,
            changes=outcome.changes,
            stats=outcome.stats,
            comparison=outcome.comparison,
            charts=outcome.charts,
            handoff=outcome.handoff,
            candidates=outcome.candidates,
            missing_fields=outcome.missing,
            notes=notes,
        )
        clarification = _clarification(outcome)
        output = LedgerOutput(
            status=outcome.status,
            safety_level=outcome.safety_level,
            sub_function=sub_function_label(outcome.sub_functions),
            data=data,
            explanation=explanation,
            clarification=clarification,
        )
        if clarification is not None:
            _emit(
                ctx,
                EventType.CLARIFICATION_REQUESTED,
                {"status": outcome.status.value, "missing_fields": len(outcome.missing)},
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


async def run_ledger(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span("financial.f1", agent_id="financial", capability_id=CAPABILITY_ID):
        ctx.tracer.emit(
            EventType.AGENT_STARTED,
            {"capability_id": request.capability_id},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        if request.capability_id != CAPABILITY_ID:
            result = _failure(ctx, ErrorCode.CAPABILITY_NOT_FOUND, f"unsupported capability: {request.capability_id}")
        elif ctx.media is None and any(getattr(part, "kind", None) == "media" for part in request.inputs):
            result = _failure(ctx, ErrorCode.MODALITY_UNSUPPORTED, "no media store configured for screenshot input")
        else:
            try:
                return await _run_f1(ctx, usages, evidence)
            except (BudgetExhausted, RuntimeBudgetExhausted):
                result = _failure(
                    ctx,
                    ErrorCode.BUDGET_EXHAUSTED,
                    "model budget exhausted",
                    status=AgentStatus.BLOCKED,
                    usage=_sum_usage(usages),
                )
            except MediaAccessDenied:
                result = _failure(
                    ctx,
                    ErrorCode.MEDIA_NOT_ACCESSIBLE,
                    "screenshot is not accessible to the financial agent",
                    usage=_sum_usage(usages),
                )
            except ModalityUnsupportedError as exc:
                result = _failure(
                    ctx, ErrorCode.MODALITY_UNSUPPORTED, f"unsupported screenshot: {exc}", usage=_sum_usage(usages)
                )
            except ExtractionFailed as exc:
                result = _failure(ctx, ErrorCode.INTERNAL, f"extraction failed: {exc}", usage=_sum_usage(usages))
            except (ValidationError, ValueError):
                result = _failure(ctx, ErrorCode.INVALID_REQUEST, "invalid ledger or state", usage=_sum_usage(usages))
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
