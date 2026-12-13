"""F4 orchestration: parse -> retrieve -> plan -> execute -> reflect -> finalize."""

from __future__ import annotations

import dataclasses
import hashlib
import time
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.planning.calculator import (
    BACHELOR_START_AGE,
    build_charts,
    build_life_event_result,
    build_loan_result,
    build_savings_result,
)
from personal_agent.agents.financial.planning.explain import (
    build_explanation_messages,
    render_fallback_explanation,
    validate_explanation,
)
from personal_agent.agents.financial.planning.extraction import (
    build_extraction_messages,
    extraction_from_structured_inputs,
    normalize_safety,
    parse_extraction,
)
from personal_agent.agents.financial.planning.media import (
    MEDIA_CONFIRM_LABEL,
    REPAYMENT_PLAN,
    apply_confirmation,
    attach_candidates,
    candidates_from_parse,
    confirmation_lines,
    confirmation_question,
    suggestion_text,
)
from personal_agent.agents.financial.planning.models import (
    ClarificationPayload,
    ExplanationFacts,
    ExtractionResult,
    FactBlock,
    FactNumber,
    Feasibility,
    LifeEvent,
    LifeEventResult,
    LoanMethod,
    LoanResult,
    MediaFieldCandidate,
    PlannerFinancialState,
    PlanningData,
    PlanningOutput,
    PlanningState,
    PriorResultSnapshot,
    ProductStatus,
    SafetyLevel,
    SavingsResult,
    SubFunction,
)
from personal_agent.agents.financial.planning.state import (
    abnormal_loan_rate,
    build_handoff,
    clarification_question,
    decide_safety,
    decide_status,
    derive_home,
    merge_extraction,
    missing_fields,
    route_sub_functions,
)
from personal_agent.contracts.agent import (
    AgentResult,
    AgentStatus,
    ClarificationRequest,
    Usage,
)
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.budget import BudgetExhausted as RuntimeBudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.errors import MediaAccessDenied, ModalityUnsupportedError
from personal_agent.runtime.media.parser import parse_media
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.planning_calculator"
MODEL_ROLE = "sub_agent"
STRUCTURED_KEY = "planning_calculator"
PRIOR_STATE_KEYS = ("planning_state", "prior_state")
FINANCIAL_KEY = "financial_state"

STATUS_MAP = {
    ProductStatus.SUCCESS: AgentStatus.SUCCESS,
    ProductStatus.NEED_INFO: AgentStatus.NEEDS_INPUT,
    ProductStatus.SAFETY_CONFIRM: AgentStatus.NEEDS_INPUT,
    ProductStatus.FAIL: AgentStatus.FAILED,
}

FEASIBILITY_CN = {
    Feasibility.FEASIBLE: "可行",
    Feasibility.TIGHT: "吃紧",
    Feasibility.INFEASIBLE: "不可行",
    Feasibility.ALREADY_MET: "已可达成",
    Feasibility.UNKNOWN: "缺少结余，暂无法判断",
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
        self.usages.append(
            response.usage.model_copy(update={"model_calls": max(response.usage.model_calls, 1)})
        )
        return response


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


def _load_prior_state(request: Any) -> PlanningState:
    structured = request.constraints.get(STRUCTURED_KEY)
    if isinstance(structured, dict) and isinstance(structured.get("state"), dict):
        return PlanningState.model_validate(structured["state"])
    for key in PRIOR_STATE_KEYS:
        raw = request.constraints.get(key)
        if raw is None:
            continue
        if isinstance(raw, PlanningState):
            return raw
        if isinstance(raw, dict):
            if isinstance(raw.get("state"), dict):
                return PlanningState.model_validate(raw["state"])
            try:
                return PlanningState.model_validate(raw)
            except ValidationError:
                continue
    return PlanningState()


def _load_financial_context(request: Any) -> PlannerFinancialState:
    raw = request.constraints.get(FINANCIAL_KEY)
    if isinstance(raw, PlannerFinancialState):
        financial = raw
    elif isinstance(raw, dict):
        try:
            financial = PlannerFinancialState.model_validate(raw)
        except ValidationError:
            financial = PlannerFinancialState()
    else:
        financial = PlannerFinancialState()
    surplus = request.constraints.get("monthly_surplus")
    if surplus is not None:
        try:
            financial = financial.model_copy(update={"monthly_surplus": float(surplus)})
        except (TypeError, ValueError):
            pass
    return financial


def _goal_text(request: Any) -> str:
    text_parts = [
        part.text for part in request.inputs if getattr(part, "kind", None) == "text"
    ]
    if text_parts:
        return request.goal + "\n" + "\n".join(text_parts)
    return request.goal


async def _extract_with_retry(
    ctx: ExecutionContext,
    prior: PlanningState,
    financial: PlannerFinancialState,
    goal: str,
    usages: list[Usage],
    has_media: bool = False,
) -> ExtractionResult:
    messages = build_extraction_messages(prior, financial, goal, has_media=has_media)
    response = await _call_model(
        ctx,
        messages,
        response_format={"type": "json_object"},
        purpose="extract",
        usages=usages,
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


def _snapshot_from_data(data: PlanningData) -> PriorResultSnapshot | None:
    snapshot = PriorResultSnapshot(
        sub_function=data.sub_functions[0] if len(data.sub_functions) == 1 else "F4"
    )
    found = False
    if data.savings is not None:
        snapshot.monthly_deposit = data.savings.monthly_deposit
        snapshot.months = data.savings.horizon_months
        snapshot.future_value = data.savings.future_value
        found = found or any(
            value is not None
            for value in (snapshot.monthly_deposit, snapshot.months, snapshot.future_value)
        )
    if data.loan is not None:
        for method in data.loan.methods.values():
            if method.monthly_payment is not None:
                snapshot.monthly_payment = method.monthly_payment
                snapshot.total_interest = method.total_interest
                found = True
                break
    if data.life_event is not None:
        snapshot.life_present_total = data.life_event.present_total
        snapshot.life_nominal_total = data.life_event.nominal_total
        found = True
    return snapshot if found else None


def _execute_plan(
    state: PlanningState,
    sub_functions: list[SubFunction],
    financial: PlannerFinancialState,
    extraction: ExtractionResult,
) -> tuple[PlanningData, PlanningState]:
    prior_snapshot = state.prior
    data = PlanningData(
        state=state,
        sub_functions=[item.value for item in sub_functions],
        financial_context=financial,
    )
    data.notes = list(state.notes)

    if SubFunction.F43 in sub_functions:
        life = state.life_event
        if (life.event is None or life.event == LifeEvent.CHILD) and not (
            life.city_name and "香港" in life.city_name
        ):
            prep_years = life.prep_years
            if prep_years is None and state.savings.horizon_months is not None:
                prep_years = round(state.savings.horizon_months / 12)
            if prep_years is None and life.current_child_age is not None:
                # Saving for university runs until it starts; "刚出生" means 18 years to go.
                prep_years = max(0, BACHELOR_START_AGE - life.current_child_age)
            data.life_event = build_life_event_result(life, prep_years=prep_years)
            if (
                data.life_event.education_target_future_value is not None
                and state.savings.target_amount is None
            ):
                state = state.model_copy(deep=True)
                state.savings.target_amount = data.life_event.education_target_future_value
                if state.savings.horizon_months is None and prep_years:
                    state.savings.horizon_months = prep_years * 12
                data.state = state
        if life.child_count >= 3:
            data.notes.append("三孩没有可靠基准，未套用 71.5%，请提供年度成本假设。")
        if life.unsupported_events:
            data.notes.append("以下部分暂不支持：" + "、".join(life.unsupported_events))
        data.unsupported_events = list(life.unsupported_events)

    if SubFunction.F41 in sub_functions:
        data.savings = build_savings_result(state.savings, financial)

    if SubFunction.F42 in sub_functions:
        can_compute = not abnormal_loan_rate(state.loan) and not state.media_pending
        if state.loan.components:
            can_compute = can_compute and all(
                component.principal > 0
                and component.annual_rate is not None
                and component.term_months is not None
                and component.term_months > 0
                for component in state.loan.components
            )
        else:
            can_compute = can_compute and all(
                value is not None
                for value in (state.loan.principal, state.loan.annual_rate, state.loan.term_months)
            )
            can_compute = can_compute and (state.loan.term_months or 0) > 0
        if can_compute:
            data.loan = build_loan_result(state.loan, financial)

    if extraction.handoff == "loan_plus_savings":
        build_handoff(state, data, financial)

    data.prior = prior_snapshot
    snapshot = _snapshot_from_data(data)
    if snapshot is not None:
        state = state.model_copy(update={"prior": snapshot})
        data.state = state
    return data, state


def _savings_required_phrases(result: SavingsResult) -> list[str]:
    return ["收益不保证"]


def _loan_required_phrases(result: LoanResult) -> list[str]:
    phrases: list[str] = []
    if "equal_payment" in result.methods:
        phrases.append("等额本息")
    if "equal_principal" in result.methods:
        phrases.append("等额本金")
    if result.prepayment:
        phrases.append("违约金")
    return phrases


def _number(key: str, label: str, value: float, unit: str, display: str, must: bool = True) -> FactNumber:
    return FactNumber(
        key=key,
        label=label,
        value=value,
        unit=unit,
        display=display,
        must_mention=must,
    )


def _savings_block(result: SavingsResult) -> FactBlock:
    numbers: list[FactNumber] = []
    if result.target_amount is not None:
        if result.target_amount >= 10000:
            numbers.append(
                _number(
                    "target_amount",
                    "目标金额",
                    round(result.target_amount / 10000, 2),
                    "万元",
                    f"{result.target_amount / 10000:.1f}",
                    must=False,
                )
            )
        else:
            numbers.append(
                _number(
                    "target_amount",
                    "目标金额",
                    result.target_amount,
                    "元",
                    f"{result.target_amount:.2f}",
                    must=False,
                )
            )
    if result.existing_savings:
        numbers.append(
            _number(
                "existing_savings",
                "现有存款",
                result.existing_savings,
                "元",
                f"{result.existing_savings:.2f}",
                must=False,
            )
        )
    if result.monthly_deposit is not None:
        numbers.append(
            _number(
                "monthly_deposit",
                "每月需存",
                result.monthly_deposit,
                "元",
                f"{result.monthly_deposit:.2f}",
            )
        )
    if result.future_value is not None:
        numbers.append(
            _number("future_value", "目标终值", result.future_value, "元", f"{result.future_value:.2f}")
        )
    if result.existing_future_value is not None and result.existing_future_value > 0:
        numbers.append(
            _number(
                "existing_future_value",
                "现有存款终值",
                result.existing_future_value,
                "元",
                f"{result.existing_future_value:.2f}",
            )
        )
    if result.target_amount is not None and result.existing_future_value is not None:
        target_gap = result.target_amount - result.existing_future_value
        if target_gap > 0:
            numbers.append(
                _number(
                    "target_gap",
                    "目标缺口",
                    round(target_gap / 10000, 2),
                    "万元",
                    f"{target_gap / 10000:.2f}",
                    must=False,
                )
            )
    if result.total_principal is not None:
        numbers.append(
            _number(
                "total_principal",
                "本金合计",
                result.total_principal,
                "元",
                f"{result.total_principal:.2f}",
                must=False,
            )
        )
    if result.horizon_months is not None:
        numbers.append(
            _number(
                "horizon_months",
                "需要月数",
                float(result.horizon_months),
                "个月",
                f"{result.horizon_months:.0f}",
            )
        )
    if result.monthly_gap is not None and result.monthly_gap > 0:
        numbers.append(
            _number("monthly_gap", "每月缺口", result.monthly_gap, "元", f"{result.monthly_gap:.2f}")
        )
    if result.months_at_surplus is not None:
        numbers.append(
            _number(
                "months_at_surplus",
                "按结余需要月数",
                float(result.months_at_surplus),
                "个月",
                f"{result.months_at_surplus:.0f}",
            )
        )
    for tier in result.tiers:
        rate_label = f"{tier.annual_rate * 100:.1f}%档"
        numbers.append(
            _number(
                f"tier_rate_{tier.annual_rate}",
                "假设收益率",
                tier.annual_rate * 100,
                "%",
                f"{tier.annual_rate * 100:.1f}",
                must=False,
            )
        )
        if tier.monthly_deposit is not None:
            numbers.append(
                _number(
                    f"tier_{tier.annual_rate}_monthly",
                    f"{rate_label}月存",
                    tier.monthly_deposit,
                    "元",
                    f"{tier.monthly_deposit:.2f}",
                    must=False,
                )
            )
        if tier.future_value is not None:
            numbers.append(
                _number(
                    f"tier_{tier.annual_rate}_fv",
                    f"{rate_label}终值",
                    tier.future_value,
                    "元",
                    f"{tier.future_value:.2f}",
                    must=False,
                )
            )
        if tier.total_principal is not None:
            numbers.append(
                _number(
                    f"tier_{tier.annual_rate}_principal",
                    f"{rate_label}本金",
                    tier.total_principal,
                    "元",
                    f"{tier.total_principal:.2f}",
                    must=False,
                )
            )
        if tier.investment_gain is not None:
            numbers.append(
                _number(
                    f"tier_{tier.annual_rate}_gain",
                    f"{rate_label}收益",
                    tier.investment_gain,
                    "元",
                    f"{tier.investment_gain:.2f}",
                    must=False,
                )
            )
    for standard_rate in (4.0, 6.0):
        if not any(abs(tier.annual_rate * 100 - standard_rate) < 1e-9 for tier in result.tiers):
            numbers.append(
                _number(
                    f"standard_rate_{standard_rate}",
                    "对照档收益率",
                    standard_rate,
                    "%",
                    f"{standard_rate:.1f}",
                    must=False,
                )
            )
    lines = []
    for tier in result.tiers:
        if tier.monthly_deposit is not None and tier.future_value is not None:
            lines.append(
                f"{tier.annual_rate * 100:.1f}%档：月存 {tier.monthly_deposit:.2f} 元，"
                f"终值 {tier.future_value:.2f} 元，本金 {tier.total_principal:.2f} 元。"
            )
    if result.tiers:
        lines.append("期限不足 5 年时只给 2% 稳健档；5 年及以上给 2%/4%/6% 多档。")
    return FactBlock(
        key="savings",
        title="储蓄目标测算",
        formula=result.formula,
        numbers=numbers,
        lines=lines,
        feasibility=FEASIBILITY_CN.get(result.feasibility),
        warnings=result.warnings,
    )


def _loan_block(result: LoanResult) -> FactBlock:
    numbers: list[FactNumber] = [
        _number(
            "principal",
            "贷款金额",
            round(result.principal / 10000, 2),
            "万元",
            f"{result.principal / 10000:.1f}",
            must=False,
        )
    ]
    if result.annual_rate is not None:
        numbers.append(
            _number(
                "annual_rate",
                "年利率",
                result.annual_rate * 100,
                "%",
                f"{result.annual_rate * 100:.2f}",
                must=False,
            )
        )
    for component in result.components:
        numbers.append(
            _number(
                f"component_{component.label}_principal",
                f"{component.label}贷款金额",
                round(component.principal / 10000, 2),
                "万元",
                f"{component.principal / 10000:.1f}",
                must=False,
            )
        )
        numbers.append(
            _number(
                f"component_{component.label}_rate",
                f"{component.label}年利率",
                component.annual_rate * 100,
                "%",
                f"{component.annual_rate * 100:.2f}",
                must=False,
            )
        )
    for method in result.methods.values():
        if method.monthly_payment is not None:
            label = "等额本息月供" if method.method.value == "equal_payment" else "月供"
            numbers.append(
                _number(
                    f"{method.method.value}_monthly",
                    label,
                    method.monthly_payment,
                    "元",
                    f"{method.monthly_payment:.2f}",
                )
            )
        if method.first_month_payment is not None and method.method.value == "equal_principal":
            numbers.append(
                _number(
                    "equal_principal_first",
                    "等额本金首月还款",
                    method.first_month_payment,
                    "元",
                    f"{method.first_month_payment:.2f}",
                )
            )
        if method.last_month_payment is not None and method.method.value == "equal_principal":
            numbers.append(
                _number(
                    "equal_principal_last",
                    "等额本金末月还款",
                    method.last_month_payment,
                    "元",
                    f"{method.last_month_payment:.2f}",
                )
            )
        numbers.append(
            _number(
                f"{method.method.value}_interest",
                "总利息",
                method.total_interest,
                "元",
                f"{method.total_interest:.2f}",
            )
        )
    if result.effective_annual_rate is not None:
        numbers.append(
            _number(
                "effective_annual_rate",
                "实际年化",
                result.effective_annual_rate * 100,
                "%",
                f"{result.effective_annual_rate * 100:.2f}",
            )
        )
    if result.payment_share_of_surplus is not None:
        numbers.append(
            _number(
                "payment_share",
                "月供占结余",
                result.payment_share_of_surplus * 100,
                "%",
                f"{result.payment_share_of_surplus * 100:.1f}",
                must=False,
            )
        )
    for prepayment in result.prepayment:
        numbers.extend(
            [
                _number(
                    "remaining_principal",
                    "剩余本金",
                    prepayment.remaining_principal,
                    "元",
                    f"{prepayment.remaining_principal:.2f}",
                ),
                _number(
                    "interest_saved",
                    "节省利息",
                    prepayment.gross_interest_saved,
                    "元",
                    f"{prepayment.gross_interest_saved:.2f}",
                ),
            ]
        )
        if prepayment.new_monthly_payment is not None:
            numbers.append(
                _number(
                    "new_monthly_payment",
                    "新月供",
                    prepayment.new_monthly_payment,
                    "元",
                    f"{prepayment.new_monthly_payment:.2f}",
                )
            )
        if prepayment.remaining_months is not None:
            numbers.append(
                _number(
                    "remaining_months",
                    "剩余期数",
                    float(prepayment.remaining_months),
                    "期",
                    f"{prepayment.remaining_months:.0f}",
                )
            )
        if prepayment.penalty:
            numbers.append(
                _number(
                    "penalty",
                    "违约金",
                    prepayment.penalty,
                    "元",
                    f"{prepayment.penalty:.2f}",
                )
            )
        numbers.append(
            _number(
                "net_interest_saved",
                "净节省利息",
                prepayment.net_interest_saved,
                "元",
                f"{prepayment.net_interest_saved:.2f}",
                must=False,
            )
        )
        if prepayment.payoff_amount is not None:
            numbers.append(
                _number(
                    "payoff_amount",
                    "结清金额",
                    prepayment.payoff_amount,
                    "元",
                    f"{prepayment.payoff_amount:.2f}",
                    must=False,
                )
            )
        if prepayment.final_payment is not None:
            numbers.append(
                _number(
                    "final_payment",
                    "末期还款",
                    prepayment.final_payment,
                    "元",
                    f"{prepayment.final_payment:.2f}",
                    must=False,
                )
            )
    lines: list[str] = []
    if result.comparison:
        lines.append(result.comparison)
    for component in result.components:
        lines.append(
            f"{component.label}：本金 {component.principal:.2f} 元，年利率 "
            f"{component.annual_rate * 100:.2f}%，期限 {component.term_months} 期。"
        )
    for phase in result.phases:
        lines.append(
            f"第 {phase.start_month}–{phase.end_month} 期：月供 {phase.monthly_payment:.2f} 元，"
            f"在贷分项 {'、'.join(phase.active_components)}。"
        )
    warnings = ["提前还款可能需要预约或收取违约金，具体以银行实际规则为准。"] if result.prepayment else []
    return FactBlock(
        key="loan",
        title="贷款与提前还款测算",
        formula="年利率÷12 为月利率；等额本息与等额本金按标准公式逐月计算。",
        numbers=numbers,
        lines=lines,
        warnings=warnings,
    )


def _life_block(result: LifeEventResult) -> FactBlock:
    numbers = [
        _number(
            "present_total",
            "现价总额",
            round(result.present_total / 10000, 2),
            "万元",
            f"{result.present_total / 10000:.1f}",
        ),
        _number(
            "nominal_total",
            "名义总额",
            round(result.nominal_total / 10000, 2),
            "万元",
            f"{result.nominal_total / 10000:.1f}",
        ),
    ]
    if result.nominal_total_2_5pct is not None:
        numbers.append(
            _number(
                "nominal_total_2_5pct",
                "2.5%通胀对照名义总额",
                round(result.nominal_total_2_5pct / 10000, 2),
                "万元",
                f"{result.nominal_total_2_5pct / 10000:.1f}",
                must=False,
            )
        )
    numbers.append(
        _number(
            "inflation_rate",
            "通胀率",
            result.inflation_rate * 100,
            "%",
            f"{result.inflation_rate * 100:.1f}",
            must=False,
        )
    )
    if result.monthly_average_0_17 is not None:
        numbers.append(
            _number(
                "monthly_average",
                "月均养育成本",
                result.monthly_average_0_17,
                "元",
                f"{result.monthly_average_0_17:.2f}",
            )
        )
    if result.second_child_additional_present is not None:
        numbers.append(
            _number(
                "second_child_present",
                "二孩净增现价",
                round(result.second_child_additional_present / 10000, 2),
                "万元",
                f"{result.second_child_additional_present / 10000:.1f}",
            )
        )
        numbers.append(
            _number(
                "second_child_factor",
                "二孩成本比例",
                71.5,
                "%",
                "71.5",
                must=False,
            )
        )
    if result.education_target_future_value is not None:
        numbers.append(
            _number(
                "education_target",
                "教育金目标终值",
                round(result.education_target_future_value / 10000, 2),
                "万元",
                f"{result.education_target_future_value / 10000:.2f}",
            )
        )
    for stage in result.stages:
        if stage.present_cost <= 0:
            continue
        numbers.append(
            _number(
                f"stage_{stage.key}",
                f"{stage.label}现价",
                round(stage.present_cost / 10000, 2),
                "万元",
                f"{stage.present_cost / 10000:.2f}",
                must=False,
            )
        )
        numbers.append(
            _number(
                f"stage_{stage.key}_nominal",
                f"{stage.label}名义",
                round(stage.nominal_cost / 10000, 2),
                "万元",
                f"{stage.nominal_cost / 10000:.2f}",
                must=False,
            )
        )
    lines = [
        f"{stage.label}：现价 {stage.present_cost / 10000:.2f} 万元，"
        f"名义 {stage.nominal_cost / 10000:.2f} 万元。"
        for stage in result.stages
        if stage.present_cost > 0
    ]
    if result.nominal_total_2_5pct is not None:
        lines.append(
            f"按 2.5% 通胀对照，名义总额约 {result.nominal_total_2_5pct / 10000:.1f} 万元。"
        )
    lines.append(f"数据来源：{result.source}")
    return FactBlock(
        key="life_event",
        title="人生大事费用测算",
        formula="阶段成本按年数分摊并逐月按通胀折算；现价与名义总额分开列示。",
        numbers=numbers,
        lines=lines,
        warnings=result.assumptions,
    )


def _handoff_block(data: PlanningData) -> FactBlock | None:
    if data.handoff is None or data.handoff.required_monthly_cash is None:
        return None
    numbers = [
        _number(
            "required_monthly_cash",
            "每月所需现金",
            data.handoff.required_monthly_cash,
            "元",
            f"{data.handoff.required_monthly_cash:.2f}",
        )
    ]
    if data.handoff.surplus is not None:
        numbers.append(
            _number(
                "surplus",
                "每月结余",
                data.handoff.surplus,
                "元",
                f"{data.handoff.surplus:.2f}",
            )
        )
    if data.handoff.missing_cash is not None:
        numbers.append(
            _number(
                "missing_cash",
                "每月缺口",
                data.handoff.missing_cash,
                "元",
                f"{data.handoff.missing_cash:.2f}",
            )
        )
    return FactBlock(
        key="handoff",
        title="月度现金可行性",
        numbers=numbers,
        feasibility=FEASIBILITY_CN.get(data.handoff.feasibility),
        lines=["月供与月存相加后与每月结余比较；可行性按 2% 储蓄档判断。"],
    )


HOME_DEFAULT_TEXT = {
    "down_payment_ratio": "首付比例按三成",
    "annual_rate": "房贷年利率按 3%",
    "term_months": "贷款期限按 30 年",
    "monthly_deposit": "每月结余全部用于首付储蓄",
}


def _home_block(data: PlanningData) -> FactBlock | None:
    home = data.home
    if home is None:
        return None
    ratio_percent = home.down_payment_ratio * 100
    numbers = [
        _number("home_price", "房屋总价", home.total_price, "元", f"{home.total_price:.2f}"),
        _number("down_payment_ratio", "首付比例", ratio_percent, "%", f"{ratio_percent:g}%"),
        _number("down_payment", "首付金额", home.down_payment, "元", f"{home.down_payment:.2f}"),
        _number("existing_savings_home", "现有存款", home.existing_savings, "元", f"{home.existing_savings:.2f}", must=False),
        _number("down_payment_gap", "首付缺口", home.down_payment_gap, "元", f"{home.down_payment_gap:.2f}"),
        _number("loan_principal", "贷款金额", home.loan_principal, "元", f"{home.loan_principal:.2f}"),
    ]
    lines = [
        "首付金额 = 总价 × 首付比例；贷款金额 = 总价 − 首付；首付缺口 = 首付 − 现有存款，缺口部分按 2% 稳健档月存测算。",
        "契税、维修基金、中介费、装修等费用未计入；交完首付后需要重新留出应急金。",
    ]
    if home.defaults:
        lines.append(
            "以下参数用户未提供，按默认假设测算（以银行审批为准，可告诉我实际数字重新算）："
            + "；".join(HOME_DEFAULT_TEXT[item] for item in home.defaults)
            + "。"
        )
    if home.down_payment_gap == 0:
        lines.append("现有存款已经够付首付，不需要额外储蓄。")
    return FactBlock(key="home", title="买房首付与贷款", numbers=numbers, lines=lines)


def _rate_check_block(data: PlanningData) -> FactBlock | None:
    loan = data.state.loan
    rate = loan.annual_rate
    if rate is None:
        return None
    if 0 < rate < 0.005:
        suggested = rate * 10
    elif rate > 0.24:
        suggested = rate / 10
    else:
        return None
    return FactBlock(
        key="rate_check",
        title="利率确认",
        numbers=[
            _number(
                "detected_rate",
                "当前识别到的年利率",
                rate * 100,
                "%",
                f"{rate * 100:.2f}",
            ),
            _number(
                "suggested_rate",
                "请确认是否为",
                suggested * 100,
                "%",
                f"{suggested * 100:.2f}",
            ),
        ],
        lines=["该利率明显异常，先确认小数点位或单位，再继续测算。"],
    )


def _savings_comparison(
    prior: PriorResultSnapshot,
    result: SavingsResult,
) -> tuple[list[FactNumber], list[str]]:
    numbers: list[FactNumber] = []
    lines: list[str] = []
    if prior.monthly_deposit is not None and result.monthly_deposit is not None:
        diff = result.monthly_deposit - prior.monthly_deposit
        if abs(diff) >= 0.01:
            direction = "多存" if diff > 0 else "少存"
            numbers.append(
                _number(
                    "monthly_deposit_change",
                    "与上轮月存差额",
                    abs(diff),
                    "元",
                    f"{abs(diff):.2f}",
                    must=False,
                )
            )
            lines.append(f"比上轮{direction} {abs(diff):.2f} 元。")
    if prior.months is not None and result.horizon_months is not None:
        diff = result.horizon_months - prior.months
        if diff != 0:
            direction = "多" if diff > 0 else "少"
            numbers.append(
                _number(
                    "months_change",
                    "与上轮月数差额",
                    float(abs(diff)),
                    "个月",
                    f"{abs(diff)}",
                    must=False,
                )
            )
            lines.append(f"比上轮{direction} {abs(diff)} 个月。")
    return numbers, lines


def _loan_comparison(
    prior: PriorResultSnapshot,
    result: LoanResult,
) -> tuple[list[FactNumber], list[str]]:
    numbers: list[FactNumber] = []
    lines: list[str] = []
    payment = next(
        (
            method.monthly_payment
            for method in result.methods.values()
            if method.monthly_payment is not None
        ),
        None,
    )
    if prior.monthly_payment is not None and payment is not None:
        diff = payment - prior.monthly_payment
        if abs(diff) >= 0.01:
            direction = "多还" if diff > 0 else "少还"
            numbers.append(
                _number(
                    "monthly_payment_change",
                    "与上轮月供差额",
                    abs(diff),
                    "元",
                    f"{abs(diff):.2f}",
                    must=False,
                )
            )
            lines.append(f"比上轮{direction} {abs(diff):.2f} 元。")
    return numbers, lines


def _life_comparison(
    prior: PriorResultSnapshot,
    result: LifeEventResult,
) -> tuple[list[FactNumber], list[str]]:
    numbers: list[FactNumber] = []
    lines: list[str] = []
    if prior.life_present_total is not None:
        diff = prior.life_present_total - result.present_total
        if abs(diff) >= 100:
            direction = "少" if diff > 0 else "多"
            numbers.append(
                _number(
                    "life_present_change",
                    "与上轮现价差额",
                    round(abs(diff) / 10000, 2),
                    "万元",
                    f"{abs(diff) / 10000:.2f}",
                    must=False,
                )
            )
            lines.append(f"比上轮{direction} {abs(diff) / 10000:.2f} 万元。")
    return numbers, lines


def _media_value(candidate: MediaFieldCandidate, value: float) -> tuple[float, str]:
    if candidate.unit == "%":
        return value * 100, f"{value * 100:g}"
    if candidate.unit == "元":
        return value, f"{value:.2f}"
    return value, f"{value:g}"


def _media_block(data: PlanningData) -> FactBlock | None:
    pending = data.state.media_pending
    unread = [note for note in data.notes if note.startswith("截图中未识别")]
    if not pending:
        if not unread:
            return None
        return FactBlock(key="media", title="截图识别", lines=unread)
    numbers: list[FactNumber] = []
    for candidate in pending:
        for kind, value in (("value", candidate.value), ("suggested", candidate.suggested)):
            if value is None:
                continue
            number_value, display = _media_value(candidate, value)
            numbers.append(
                _number(
                    f"media_{candidate.field}_{kind}",
                    candidate.label,
                    number_value,
                    candidate.unit,
                    display,
                    must=False,
                )
            )
    return FactBlock(
        key="media",
        title="截图识别结果（待确认）",
        numbers=numbers,
        lines=[
            *confirmation_lines(pending),
            "以上数值来自截图识别，确认前不做计算；确认无误请回复“确认”，有误请直接告诉我正确数字。",
        ],
    )


def _build_facts(
    data: PlanningData,
    status: ProductStatus,
    safety_level: SafetyLevel,
    missing: list[str],
) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required_phrases: list[str] = []
    media = _media_block(data)
    if media is not None:
        blocks.append(media)
        required_phrases.extend(
            text
            for candidate in data.state.media_pending
            if (text := suggestion_text(candidate)) is not None
        )
    rate_check = _rate_check_block(data)
    if rate_check is not None:
        blocks.append(rate_check)
    home = _home_block(data)
    if home is not None:
        blocks.append(home)
        required_phrases.append("未计入")
    if data.savings is not None:
        savings_block = _savings_block(data.savings)
        # Feasibility inputs are facts too: without them the explainer is rejected for
        # citing the surplus (or the profile income/expense) and falls back to bare numbers.
        savings = data.savings
        financial = data.financial_context
        if financial is not None:
            for key, label in (("monthly_income", "档案月收入"), ("monthly_expense", "档案月支出")):
                value = getattr(financial, key, None)
                if value is not None:
                    savings_block.numbers.append(
                        _number(key, label, value, "元", f"{value:.2f}", must=False)
                    )
        if savings.monthly_surplus is not None:
            savings_block.numbers.append(
                _number(
                    "monthly_surplus",
                    "每月结余",
                    savings.monthly_surplus,
                    "元",
                    f"{savings.monthly_surplus:.2f}",
                    must=False,
                )
            )
        if savings.monthly_gap is not None and savings.monthly_gap > 0:
            savings_block.lines.append(
                "所需月存高于每月结余，可以考虑增加收入、减少支出或延长储蓄期限，"
                "也可以按当前每月结余重新测算所需月数。"
            )
        if data.home is not None and data.savings.mode == "solve_horizon":
            # Saving the whole surplus: the answer is the month count, not a feasibility verdict.
            savings_block.feasibility = None
        blocks.append(savings_block)
        required_phrases.extend(_savings_required_phrases(data.savings))
    if data.loan is not None:
        blocks.append(_loan_block(data.loan))
        required_phrases.extend(_loan_required_phrases(data.loan))
    if data.life_event is not None:
        blocks.append(_life_block(data.life_event))
        required_phrases.extend(
            [
                "现价",
                "名义",
                "育娲",
                f"{data.life_event.inflation_rate * 100:.1f}%",
            ]
        )
    handoff = _handoff_block(data)
    if handoff is not None:
        blocks.append(handoff)
    if data.prior is not None:
        for block in blocks:
            if block.key == "savings" and data.savings is not None:
                numbers, lines = _savings_comparison(data.prior, data.savings)
                block.numbers.extend(numbers)
                block.lines.extend(lines)
            elif block.key == "loan" and data.loan is not None:
                numbers, lines = _loan_comparison(data.prior, data.loan)
                block.numbers.extend(numbers)
                block.lines.extend(lines)
            elif block.key == "life_event" and data.life_event is not None:
                numbers, lines = _life_comparison(data.prior, data.life_event)
                block.numbers.extend(numbers)
                block.lines.extend(lines)
    if len(data.sub_functions) > 1 or data.handoff is not None:
        keep = {
            "monthly_deposit",
            "horizon_months",
            "equal_payment_monthly",
            "required_monthly_cash",
            "surplus",
            "missing_cash",
            "present_total",
            "education_target",
            "down_payment",
            "down_payment_gap",
            "loan_principal",
        }
        for block in blocks:
            for number in block.numbers:
                number.must_mention = number.key in keep

    chart_titles = [chart.title for chart in build_charts(data)]
    return ExplanationFacts(
        status=status,
        safety_level=safety_level,
        sub_functions=data.sub_functions,
        blocks=blocks,
        missing_fields=missing,
        assumptions=_assumptions(data),
        data_sources=_data_sources(data),
        chart_titles=chart_titles,
        required_phrases=list(dict.fromkeys(required_phrases)),
    )


def _assumptions(data: PlanningData) -> list[str]:
    assumptions: list[str] = ["金额单位为人民币元；结果基于用户提供的数据和假设测算。"]
    if data.savings is not None:
        assumptions.append("储蓄按月复利、月末存入；收益率不是保证收益。")
    if data.loan is not None:
        assumptions.extend(data.loan.assumptions)
    if data.life_event is not None:
        assumptions.extend(data.life_event.assumptions)
    if data.handoff is not None:
        assumptions.append("可行性按 2% 稳健储蓄档和当前月结余判断。")
    return list(dict.fromkeys(assumptions))


def _data_sources(data: PlanningData) -> list[str]:
    if data.life_event is not None:
        return [data.life_event.source]
    return []


def _risk_disclosures(data: PlanningData) -> list[str]:
    disclosures: list[str] = []
    if data.savings is not None:
        disclosures.append("收益不保证，以上为按假设收益率的测算。")
    if data.loan is not None:
        disclosures.append("贷款测算仅供规划参考，实际利率、费用和提前还款规则以银行合同为准。")
    if data.life_event is not None:
        disclosures.append("养育成本为参考区间，实际会因城市、教育选择等差异较大。")
    return disclosures


def _build_output(
    data: PlanningData,
    status: ProductStatus,
    safety_level: SafetyLevel,
    missing: list[str],
    explanation: str,
    extraction: ExtractionResult,
    fallback_used: bool,
) -> PlanningOutput:
    notes = list(data.notes)
    if fallback_used:
        notes.append("解释生成使用了确定性模板。")
    if status == ProductStatus.FAIL:
        notes.append("首版人生大事测算只支持养育孩子，其他事件暂不支持。")
    if safety_level == SafetyLevel.L2:
        notes.append("未推荐具体产品、机构或渠道，只做一般性测算和风险提示。")
    if data.life_event is not None and data.state.life_event.child_count >= 3:
        notes.append("三孩没有可靠基准，未套用 71.5%。")
    data = data.model_copy(update={"notes": list(dict.fromkeys(notes)), "missing_fields": missing})

    clarification = None
    if status == ProductStatus.NEED_INFO:
        pending = data.state.media_pending
        others = [field for field in missing if field != MEDIA_CONFIRM_LABEL]
        question = confirmation_question(pending) if pending else ""
        if others or not pending:
            question += clarification_question(others, status, _sub_functions(data))
        clarification = ClarificationPayload(
            question=question,
            missing_fields=missing,
            options=["确认"] if pending else [],
        )
    elif status == ProductStatus.SAFETY_CONFIRM:
        clarification = ClarificationPayload(
            question=clarification_question([], status, _sub_functions(data)),
            options=["继续咨询", "取消"],
        )

    sub_function = data.sub_functions[0] if len(data.sub_functions) == 1 else "F4"
    return PlanningOutput(
        status=status,
        safety_level=safety_level,
        sub_function=sub_function,
        data=data,
        explanation=explanation,
        assumptions=_assumptions(data),
        data_sources=_data_sources(data),
        charts=build_charts(data),
        risk_disclosures=_risk_disclosures(data),
        clarification=clarification,
    )


def _sub_functions(data: PlanningData) -> list[SubFunction]:
    result: list[SubFunction] = []
    for item in data.sub_functions:
        try:
            result.append(SubFunction(item))
        except ValueError:
            continue
    return result


def _to_result(
    ctx: ExecutionContext,
    output: PlanningOutput,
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


async def _run_f4(
    ctx: ExecutionContext,
    usages: list[Usage],
    evidence: list[str],
) -> AgentResult:
    request = ctx.request
    goal = _goal_text(request)
    prior = _load_prior_state(request)
    financial = _load_financial_context(request)
    structured = request.constraints.get(STRUCTURED_KEY)
    media_refs = [part.media for part in request.inputs if getattr(part, "kind", None) == "media"]
    candidates: list[MediaFieldCandidate] = []
    methods: list[LoanMethod] = []

    async with ctx.tracer.span(
        "parse", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.parse"
    ) as parse_span:
        evidence.append(parse_span)
        if media_refs:
            media_ctx = dataclasses.replace(ctx, models=_UsageRecorder(ctx.models, usages))
            for ref in media_refs:
                parsed = await parse_media(
                    media_ctx, ref, templates=[REPAYMENT_PLAN], agent_id="financial"
                )
                found, found_methods = candidates_from_parse(parsed)
                # Later screenshots override earlier ones field by field.
                by_field = {c.field: c for c in candidates} | {c.field: c for c in found}
                candidates = list(by_field.values())
                methods = found_methods or methods
        if structured is not None:
            extraction = extraction_from_structured_inputs(structured)
            mode = "structured"
        else:
            extraction = await _extract_with_retry(
                ctx, prior, financial, goal, usages, has_media=bool(media_refs)
            )
            mode = "llm"
        extraction = normalize_safety(extraction)
        ctx.tracer.emit(
            EventType.INTENT_PARSED,
            {
                "mode": mode,
                "intent": extraction.intent.value,
                "sub_functions": [item.value for item in extraction.sub_functions],
                "safety_flags": extraction.safety_flags,
                "has_handoff": extraction.handoff is not None,
                "media_count": len(media_refs),
                "media_fields": sorted(c.field for c in candidates),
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
        state = merge_extraction(prior, extraction)
        if media_refs:
            state = attach_candidates(state, candidates, methods)
        else:
            state = apply_confirmation(state, extraction)
        sub_functions = route_sub_functions(state, extraction)
        if media_refs and SubFunction.F42 not in sub_functions:
            sub_functions.append(SubFunction.F42)
        ctx.tracer.emit(
            EventType.PLAN_CREATED,
            {
                "intent": extraction.intent.value,
                "sub_functions": [item.value for item in sub_functions],
                "handoff": extraction.handoff,
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.plan",
            task_id=request.task_id,
        )

    async with ctx.tracer.span(
        "execute", agent_id="financial", capability_id=CAPABILITY_ID, stage="financial.execute"
    ) as execute_span:
        evidence.append(execute_span)
        calc_state, home_plan = derive_home(state, financial)
        if home_plan is not None and home_plan.down_payment_gap == 0 and SubFunction.F41 in sub_functions:
            sub_functions.remove(SubFunction.F41)
        data, calc_state = _execute_plan(calc_state, sub_functions, financial, extraction)
        # Derived home values are recomputed each turn; persist only what the user said.
        state = state.model_copy(update={"prior": calc_state.prior})
        data.state = state
        data.home = home_plan
        if media_refs and not candidates:
            data.notes.append(
                "截图中未识别到贷款参数，可以重新截图，或直接告诉我贷款金额、期限和年利率。"
            )
        ctx.tracer.emit(
            "planning_calculated",
            {
                "sub_functions": data.sub_functions,
                "has_savings": data.savings is not None,
                "has_loan": data.loan is not None,
                "has_life_event": data.life_event is not None,
                "has_handoff": data.handoff is not None,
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
        missing = missing_fields(calc_state, sub_functions, extraction, financial)
        forced_status, safety_level = decide_safety(state, extraction)
        status = decide_status(
            state, extraction, data, missing, forced_status, safety_level
        )
        if status == ProductStatus.NEED_INFO and not missing:
            missing = ["补充参数"]
        facts = _build_facts(data, status, safety_level, missing)
        ctx.tracer.emit(
            EventType.REFLECTION_SUMMARY,
            {
                "status": status.value,
                "safety_level": safety_level.value,
                "missing_fields": missing,
                "feasibility": (
                    data.handoff.feasibility.value
                    if data.handoff is not None
                    else None
                ),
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
            data,
            status,
            safety_level,
            missing,
            explanation,
            extraction,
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
                "sub_functions": data.sub_functions,
            },
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage="financial.finalize",
            task_id=request.task_id,
        )
        return result


async def run_planning_calculator(ctx: ExecutionContext) -> AgentResult:
    request = ctx.request
    usages: list[Usage] = []
    evidence: list[str] = []
    async with ctx.tracer.span(
        "financial.f4", agent_id="financial", capability_id=CAPABILITY_ID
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
        elif ctx.media is None and any(
            getattr(part, "kind", None) == "media" for part in request.inputs
        ):
            result = _failure(
                ctx,
                ErrorCode.MODALITY_UNSUPPORTED,
                "no media store configured for screenshot input",
            )
        else:
            try:
                return await _run_f4(ctx, usages, evidence)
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
                    ctx,
                    ErrorCode.MODALITY_UNSUPPORTED,
                    f"unsupported screenshot: {exc}",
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
                    "invalid planning state",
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
