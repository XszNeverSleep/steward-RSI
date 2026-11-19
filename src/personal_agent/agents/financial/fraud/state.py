"""F6 turn decision: extraction + prior state + screenshots -> status, safety and assessment."""

from __future__ import annotations

from dataclasses import dataclass, field

from personal_agent.agents.financial.fraud.models import (
    ActionStage,
    AmountFacts,
    Amounts,
    Assessment,
    ExtractionResult,
    FraudState,
    Intent,
    ProductStatus,
    RiskLevel,
    SafetyLevel,
    Screenshot,
)
from personal_agent.agents.financial.fraud.rules import assess

CONTENT_LABEL = "具体情况（对方身份、对方要求你做什么）"
SCREENSHOT_LABEL = "清晰截图或文字描述"

CONTENT_QUESTIONS = [
    "对方是谁、通过什么方式联系你（电话、短信、微信等）？",
    "对方让你做什么，是否涉及转账、借钱，或索要验证码、密码？",
    "也可以直接上传聊天或短信截图。",
]
SCREENSHOT_QUESTIONS = [
    "这张图片我识别不出上面的文字，没法判断。",
    "请重新上传一张清晰的截图，或者直接用文字描述：对方是谁、让你做什么、是否涉及转账或验证码。",
]


@dataclass
class TurnOutcome:
    status: ProductStatus
    safety_level: SafetyLevel
    state: FraudState
    assessment: Assessment | None = None
    action_stage: ActionStage = ActionStage.NONE
    amounts: AmountFacts | None = None
    screenshots: list[Screenshot] = field(default_factory=list)
    intent: Intent = Intent.CHECK
    involves_investment: bool = False
    handoff: str | None = None
    missing: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _pct(numerator: float, denominator: float) -> float:
    return round(numerator / denominator * 100, 2)


def compute_amounts(amounts: Amounts) -> AmountFacts | None:
    facts = AmountFacts(**amounts.model_dump())
    request = amounts.request_amount
    if request is not None and amounts.promised_return is not None:
        facts.return_rate = _pct(amounts.promised_return - request, request)
    if request is not None and amounts.savings is not None:
        facts.savings_share = _pct(request, amounts.savings)
        facts.remaining_savings = round(amounts.savings - request, 2)
    if amounts.paid_amounts:
        facts.paid_total = round(sum(amounts.paid_amounts), 2)
    has_any = any(v not in (None, []) for v in facts.model_dump().values())
    return facts if has_any else None


def _need_info(state: FraudState, screenshots: list[Screenshot], unreadable: bool) -> TurnOutcome:
    label, questions = (SCREENSHOT_LABEL, SCREENSHOT_QUESTIONS) if unreadable else (CONTENT_LABEL, CONTENT_QUESTIONS)
    return TurnOutcome(
        status=ProductStatus.NEED_INFO,
        safety_level=SafetyLevel.L2,
        state=state,
        screenshots=screenshots,
        missing=[label],
        questions=questions,
    )


def decide_turn(state: FraudState, extraction: ExtractionResult, screenshots: list[Screenshot]) -> TurnOutcome:
    unreadable = any(not s.readable for s in screenshots)
    readable = any(s.readable for s in screenshots)
    inherits = bool(state.rules) and not extraction.new_case
    if not extraction.has_content and not readable and not inherits:
        return _need_info(state, screenshots, unreadable)
    if extraction.intent == Intent.OTHER and not extraction.matched_rules and not inherits:
        return _need_info(state, screenshots, unreadable)

    assessment = assess(
        extraction.matched_rules,
        extraction.signals,
        state,
        new_case=extraction.new_case,
        action_stage=extraction.action_stage,
        execute="execute" in extraction.safety_flags,
    )
    investment = extraction.involves_investment or (inherits and state.involves_investment)
    new_state = FraudState(
        rules=[h.id for h in assessment.hits],
        risk_level=assessment.risk_level,
        involves_investment=investment,
        turns=state.turns + 1,
    )
    handoff = (
        "F5"
        if extraction.intent == Intent.PRODUCT_OPINION and assessment.risk_level.rank <= RiskLevel.LOW_MEDIUM.rank
        else None
    )
    notes = []
    if unreadable:
        notes.append("有截图无法识别，本次判断只依据可识别的内容。")
    return TurnOutcome(
        status=ProductStatus.SAFETY_CONFIRM if assessment.l3 else ProductStatus.SUCCESS,
        safety_level=SafetyLevel.L3 if assessment.l3 else SafetyLevel.L2,
        state=new_state,
        assessment=assessment,
        action_stage=extraction.action_stage,
        amounts=compute_amounts(extraction.amounts),
        screenshots=screenshots,
        intent=extraction.intent,
        involves_investment=investment,
        handoff=handoff,
        notes=notes,
    )
