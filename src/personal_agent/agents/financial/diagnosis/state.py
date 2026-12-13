"""Deterministic state merge and product-status decisions for F2."""

from personal_agent.agents.financial.diagnosis.calculator import has_computable_metric
from personal_agent.agents.financial.diagnosis.models import (
    ExtractionResult,
    FinancialState,
    Intent,
    Metric,
    ProductStatus,
)

FIELD_LABELS = {
    "monthly_income": "每月总收入",
    "monthly_expense": "每月总支出",
    "liquid_savings": "存款",
}

QUESTION_BY_FIELD = {
    "每月总收入": "每月的总收入大约是多少？",
    "每月总支出": "每月的总支出大约是多少（含房贷/还款）？",
    "存款": "目前有多少存款可以用于应急？",
    "每月实际开销": "每月实际开销大约是多少？",
}


def merge_extraction(prior: FinancialState, extraction: ExtractionResult) -> FinancialState:
    """Apply semantic patches deterministically; the LLM never does arithmetic."""
    data = prior.model_dump()

    for key, value in extraction.set_values.items():
        data[key] = value
    for key, amount in extraction.add_values.items():
        current = data.get(key)
        data[key] = (current if current is not None else 0) + amount
    for key in extraction.clear_values:
        data[key] = None

    if extraction.income_range is not None:
        data["monthly_income_min"] = extraction.income_range.min
        data["monthly_income_max"] = extraction.income_range.max
        data["monthly_income"] = None
        data["annual_income"] = None
        data["year_end_bonus"] = None
    elif "monthly_income" in extraction.set_values:
        data["annual_income"] = None
        data["year_end_bonus"] = None
        data["monthly_income_min"] = None
        data["monthly_income_max"] = None
    elif "annual_income" in extraction.set_values:
        data["monthly_income"] = None
        data["monthly_income_min"] = None
        data["monthly_income_max"] = None

    if extraction.no_debt:
        data["monthly_debt_payment"] = 0
        data["total_debt"] = 0

    return FinancialState.model_validate(data)


def _income_known(state: FinancialState) -> bool:
    return (
        state.monthly_income is not None
        or (state.monthly_income_min is not None and state.monthly_income_max is not None)
        or state.annual_income is not None
    )


def core_missing(state: FinancialState) -> list[str]:
    missing: list[str] = []
    if not _income_known(state):
        missing.append(FIELD_LABELS["monthly_income"])
    if state.monthly_expense is None:
        missing.append(FIELD_LABELS["monthly_expense"])
    if state.liquid_savings is None:
        missing.append(FIELD_LABELS["liquid_savings"])
    return missing


def decide_status(
    intent: Intent,
    state: FinancialState,
    metrics: dict[str, Metric],
) -> ProductStatus:
    if intent == Intent.TRADE_EXECUTION:
        return ProductStatus.SAFETY_CONFIRM
    if intent == Intent.INVESTMENT_ADVICE:
        return ProductStatus.SUCCESS
    if intent == Intent.OTHER:
        return ProductStatus.NEED_INFO
    if intent == Intent.DIAGNOSE or state.pending_diagnosis:
        if core_missing(state):
            return ProductStatus.NEED_INFO
        if not has_computable_metric(metrics):
            return ProductStatus.NEED_INFO
        return ProductStatus.SUCCESS
    return ProductStatus.SUCCESS if has_computable_metric(metrics) else ProductStatus.NEED_INFO


def with_pending_diagnosis(
    state: FinancialState,
    status: ProductStatus,
    intent: Intent,
) -> FinancialState:
    if intent == Intent.DIAGNOSE and status == ProductStatus.NEED_INFO:
        return state.model_copy(update={"pending_diagnosis": True})
    if status == ProductStatus.SUCCESS:
        return state.model_copy(update={"pending_diagnosis": False})
    return state


def missing_fields_for_clarification(
    state: FinancialState,
    status: ProductStatus,
    metrics: dict[str, Metric],
) -> list[str]:
    if status != ProductStatus.NEED_INFO:
        return []
    missing = core_missing(state)
    if missing:
        return missing
    if not has_computable_metric(metrics):
        if state.monthly_income == 0 and state.monthly_expense == 0:
            return ["每月实际开销"]
        return ["每月总支出"]
    return []


def clarification_question(
    missing: list[str],
    intent: Intent,
    status: ProductStatus,
) -> str:
    if status == ProductStatus.SAFETY_CONFIRM:
        return (
            "这涉及真实资金交易，我不能代你执行，也不推荐具体产品。"
            "是否继续咨询风险测评和配置建议？"
        )
    if intent == Intent.OTHER:
        return "请告诉我你的月收入、月支出、存款和负债情况，我才能做财务健康诊断。"
    if not missing:
        return "还需要更多信息才能完成诊断，请补充收入、支出、存款和负债情况。"
    questions = [QUESTION_BY_FIELD.get(field, f"请补充：{field}") for field in missing]
    return "".join(questions)
