"""Deterministic data handoff between atomic capabilities (no LLM copies numbers)."""

from __future__ import annotations

from typing import Any

from personal_agent.agents.financial.orchestrator.models import BudgetTaskInputs, clean_profile
from personal_agent.agents.financial.orchestrator.registry import ATOMIC, AtomicCapability

FINANCIAL_KEY = "financial_state"
LEDGER_KEY = "ledger"
ASSESSMENT_KEY = "risk_assessment"
VALUATION_KEY = "valuation_label"
TODAY_KEY = "today"
PROFILE_KEY = "profile"
COMMITTED_KEY = "committed_monthly"
# Keys a caller may seed directly; capability states are added from ATOMIC.
CONTEXT_KEYS = (
    TODAY_KEY,
    LEDGER_KEY,
    ASSESSMENT_KEY,
    VALUATION_KEY,
    *dict.fromkeys(c.state_key for c in ATOMIC.values()),
)
FINANCIAL_FIELDS = ("monthly_income", "monthly_expense", "monthly_surplus", "monthly_debt_payment", "liquid_savings")
VALUATION_PREFERRED = "csi300"
WEAK_FEASIBILITY = ("infeasible", "tight")
EDUCATION_GOAL_LABEL = "教育金"
SAVINGS_GOAL_LABEL = "储蓄目标"


def initial_context(constraints: dict[str, Any], prior: dict[str, Any]) -> dict[str, Any]:
    context = dict(prior)
    for key in CONTEXT_KEYS:
        if constraints.get(key) is not None:
            context[key] = constraints[key]
    # Profile numbers a caller (Steward) already knows about the user.
    merge_profile(context, constraints.get(PROFILE_KEY))
    # Recurring commitments the caller keeps in long-term memory; the planner may also add its
    # own, and merge_budget_inputs unions them by label.
    merge_budget_inputs(context, {"committed_monthly": constraints.get(COMMITTED_KEY) or []})
    return context


def merge_profile(context: dict[str, Any], profile: Any) -> None:
    """Merge known numbers (user words, Steward profile, clarification answers) into financial_state."""
    if not isinstance(profile, dict) or not profile:
        return
    cleaned = clean_profile(profile)
    if cleaned:
        context[FINANCIAL_KEY] = {**(context.get(FINANCIAL_KEY) or {}), **cleaned}


def merge_budget_inputs(context: dict[str, Any], values: dict[str, Any]) -> None:
    fields = BudgetTaskInputs.model_validate(values).model_dump(exclude_none=True)
    if not fields:
        return
    previous = dict(context.get("budget_user_inputs") or {})
    for key in ("committed_monthly", "savings_goals"):
        if key not in fields:
            continue
        merged = {item["label"]: item for item in previous.get(key) or []}
        for item in fields[key]:
            merged[item["label"]] = item
        fields[key] = list(merged.values())
        if not fields[key]:
            fields.pop(key)
    if not fields:
        return
    if "savings_amount" in fields:
        previous.pop("savings_percent", None)
    elif "savings_percent" in fields:
        previous.pop("savings_amount", None)
    context["budget_user_inputs"] = previous | fields


def merge_budget_answers(context: dict[str, Any], answers: dict[str, Any]) -> None:
    mapping = {"budget_fixed_total": "fixed_total", "budget_savings_amount": "savings_amount",
               "budget_savings_percent": "savings_percent"}
    fields = {mapping[key]: value for key, value in answers.items() if key in mapping}
    if fields:
        merge_budget_inputs(context, fields)


def build_constraints(context: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in context.items() if value is not None}


def _merge_financial(context: dict[str, Any], values: dict[str, Any], *, overwrite: bool) -> None:
    current = dict(context.get(FINANCIAL_KEY) or {})
    for key in FINANCIAL_FIELDS:
        value = values.get(key)
        if not isinstance(value, int | float) or value < 0:
            continue
        if overwrite or current.get(key) is None:
            current[key] = value
    if current:
        context[FINANCIAL_KEY] = current


def _valuation_label(rows: list[dict[str, Any]]) -> str | None:
    if not rows:
        return None
    preferred = next((r for r in rows if r.get("id") == VALUATION_PREFERRED), rows[0])
    return preferred.get("label")


def has_result(cap: AtomicCapability, output: dict[str, Any] | None) -> bool:
    """Whether a step computed anything usable (even if it still asks for more info)."""
    data = (output or {}).get("data") or {}
    match cap.code:
        case "F1":
            return bool((data.get("stats") or {}).get("has_data") or data.get("changes"))
        case "F2":
            metrics = (data.get("metrics") or {}).values()
            return any(m.get("value") is not None or m.get("value_range") for m in metrics)
        case "F3":
            return data.get("budget") is not None
        case "F4":
            return any(data.get(k) is not None for k in ("savings", "loan", "life_event"))
        case "F5":
            return data.get("assessment") is not None or data.get("allocation") is not None
        case "F6":
            return data.get("risk_level") is not None
        case _:
            return any(data.get(k) for k in ("returns", "drawdowns", "latest", "valuations"))


def absorb(context: dict[str, Any], cap: AtomicCapability, output: dict[str, Any] | None) -> list[str]:
    """Update the shared context from one capability's output; return observation signals."""
    if not output:
        return ["failed"]
    data = output.get("data") or {}
    signals: list[str] = []
    if output.get("status") == "fail":
        signals.append("failed")
    if isinstance(data.get("state"), dict):
        context[cap.state_key] = data["state"]
    handoff = data.get("handoff")
    if isinstance(handoff, str) and handoff in ATOMIC:
        signals.append(f"handoff:{handoff}")

    if cap.code == "F1":
        if isinstance(data.get(LEDGER_KEY), dict):
            context[LEDGER_KEY] = data[LEDGER_KEY]
        stats = data.get("stats") or {}
        if stats.get("has_data"):
            _merge_financial(
                context,
                {"monthly_income": stats.get("income") or None, "monthly_expense": stats.get("expense") or None},
                overwrite=True,
            )
    elif cap.code == "F2":
        for key, metric in (data.get("metrics") or {}).items():
            if isinstance(metric, dict) and metric.get("rating") == "risk":
                signals.append(f"risk:{key}")
    elif cap.code == "F4":
        if isinstance(data.get("financial_context"), dict):
            _merge_financial(context, data["financial_context"], overwrite=False)
        state = data.get("state") or {}
        _merge_financial(context, state.get("financial") or {}, overwrite=True)
        existing = (state.get("savings") or {}).get("existing_savings")
        _merge_financial(context, {"liquid_savings": existing}, overwrite=True)
        # A planned loan's payment feeds F2's after-loan debt-to-income ratio.
        payment = (((data.get("loan") or {}).get("methods") or {}).get("equal_payment") or {}).get("monthly_payment")
        _merge_financial(context, {"monthly_debt_payment": payment}, overwrite=False)
        savings = data.get("savings") or {}
        if savings.get("feasibility") in WEAK_FEASIBILITY:
            signals.append(f"savings_{savings['feasibility']}")
        # A required monthly deposit becomes an earmarked line in a later F3 budget.
        deposit = savings.get("required_deposit_2pct")
        if isinstance(deposit, int | float) and deposit > 0:
            education = (data.get("life_event") or {}).get("education_target_future_value")
            label = EDUCATION_GOAL_LABEL if education else SAVINGS_GOAL_LABEL
            merge_budget_inputs(context, {"savings_goals": [{"label": label, "amount": deposit}]})
        if isinstance(handoff, dict) and handoff.get("feasibility") in WEAK_FEASIBILITY:
            signals.append(f"cashflow_{handoff['feasibility']}")
    elif cap.code == "F5":
        assessment = (data.get("state") or {}).get("assessment")
        if isinstance(assessment, dict):
            context[ASSESSMENT_KEY] = assessment
    elif cap.code == "F7":
        label = _valuation_label(data.get("valuations") or [])
        if label is not None:
            context[VALUATION_KEY] = label
        if any(u.get("reason") == "no_data" for u in data.get("unsupported") or []):
            signals.append("market_no_data")
    return signals
