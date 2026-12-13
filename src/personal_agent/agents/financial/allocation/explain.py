"""F5 explanation: facts, LLM #2 messages, validation, deterministic fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path

from personal_agent.agents.financial.allocation.calculator import build_allocation
from personal_agent.agents.financial.allocation.models import (
    AllocationInputs,
    AllocationResult,
    ExplanationFacts,
    FactBlock,
    FactNumber,
    ProductStatus,
    RiskData,
    RiskLevel,
    SafetyLevel,
    ValuationLabel,
)
from personal_agent.agents.financial.allocation.questionnaire import (
    QUESTIONS,
    max_loss_of_answers,
    remaining_numbers,
    render_questions,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f5_explain.md"

RISK_PHRASE = "投资有风险"
DRAWDOWN_PHRASE = "估算回撤不代表未来最大亏损"
DISCLOSURES = [
    "投资有风险，以上为大类资产比例建议，不构成具体产品推荐。",
    "估算回撤不代表未来最大亏损，实际亏损可能更大。",
]

_NO_PRODUCT = ("不推荐", "不会推荐", "不提供具体", "不构成具体产品推荐", "不会帮您挑", "不帮你挑")
_NO_TRADE = ("不提供交易", "不能代", "无法代", "不会代", "没法代", "不能帮你下单", "不代为")
_FORBIDDEN = ("稳赚", "保本", "保证收益", "一定赚", "零风险", "不会亏超过", "低估应买入", "高估应卖出")
# Scans the model's own explanation for numbers that are not in facts.
_AMOUNT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(万元|万|元|%|分(?!钟))")

VALUATION_CN = {ValuationLabel.LOW: "偏低", ValuationLabel.MID: "适中", ValuationLabel.HIGH: "偏高"}


def _n(key: str, label: str, value: float, unit: str, display: str, must: bool = True) -> FactNumber:
    return FactNumber(key=key, label=label, value=value, unit=unit, display=display, must_mention=must)


def _pct(value: float) -> str:
    return f"{value:.1f}"


def _allocation_block(result: AllocationResult) -> FactBlock:
    final = result.final
    numbers = [
        _n("cash", "现金", final.cash, "%", _pct(final.cash)),
        _n("fixed_income", "固收", final.fixed_income, "%", _pct(final.fixed_income)),
        _n("equity", "权益", final.equity, "%", _pct(final.equity)),
        _n("drawdown", "估算回撤", final.drawdown, "%", f"{final.drawdown:.2f}"),
        _n("level_cap", "等级回撤上限", result.level_cap, "%", f"{result.level_cap:g}", must=False),
    ]
    lines = [
        f"风险等级：{result.level_cn}，等级回撤上限 {result.level_cap:g}%。",
        f"建议比例：现金 {_pct(final.cash)}% / 固收 {_pct(final.fixed_income)}% / 权益 {_pct(final.equity)}%，合计 100%。",
        f"估算回撤：{final.drawdown:.2f}%（压力假设：固收下跌 3%、权益下跌 42%）。",
    ]
    if result.user_cap is not None:
        numbers.append(_n("user_cap", "用户亏损上限", result.user_cap, "%", f"{result.user_cap:g}", must=False))
        if result.binding == "user":
            lines.append(
                f"你给的亏损上限 {result.user_cap:g}% 比等级上限 {result.level_cap:g}% 更严，"
                "保持现金比例不变，按更严的上限重新倒推。"
            )
        else:
            lines.append(
                f"等级上限 {result.level_cap:g}% 比你给的 {result.user_cap:g}% 更严，按等级上限执行，不上调权益。"
            )
    if result.binding == "user" or result.valuation_adjusted:
        preset = result.preset
        numbers.extend(
            [
                _n("preset_cash", "原配置现金", preset.cash, "%", _pct(preset.cash), must=False),
                _n("preset_fixed", "原配置固收", preset.fixed_income, "%", _pct(preset.fixed_income), must=False),
                _n("preset_equity", "原配置权益", preset.equity, "%", _pct(preset.equity), must=False),
                _n("preset_drawdown", "原配置估算回撤", preset.drawdown, "%", f"{preset.drawdown:.2f}", must=False),
            ]
        )
        lines.append(
            f"{result.level_cn}原配置：现金 {_pct(preset.cash)}% / 固收 {_pct(preset.fixed_income)}% / "
            f"权益 {_pct(preset.equity)}%。"
        )
    if result.valuation is not None:
        label = VALUATION_CN[result.valuation]
        if result.valuation_adjusted:
            lines.append(f"估值标签“{label}”：权益下调最多 5 个百分点转入固收，只做微调。")
        elif result.valuation == ValuationLabel.LOW:
            lines.append(f"估值标签“{label}”：等级回撤上限已卡满，估值偏低时不上调权益，比例不变。")
        else:
            lines.append(f"估值标签“{label}”：比例不变。")
    if result.amount is not None:
        numbers.append(_n("amount", "总金额", result.amount, "元", f"{result.amount:,.2f}", must=False))
        if result.emergency_reserve > 0:
            numbers.append(
                _n("reserve", "先补应急金", result.emergency_reserve, "元", f"{result.emergency_reserve:,.2f}")
            )
            lines.append(
                f"应急金不足 6 个月：先留出 {result.emergency_reserve:,.2f} 元补足，剩余 "
                f"{result.invest_amount:,.2f} 元再按比例配置。"
            )
            numbers.append(
                _n("invest", "按比例配置金额", result.invest_amount or 0.0, "元", f"{result.invest_amount:,.2f}", must=False)
            )
        if result.invest_amount:
            numbers.extend(
                [
                    _n("cash_amount", "现金金额", result.cash_amount or 0.0, "元", f"{result.cash_amount:,.2f}"),
                    _n("fixed_amount", "固收金额", result.fixed_income_amount or 0.0, "元", f"{result.fixed_income_amount:,.2f}"),
                    _n("equity_amount", "权益金额", result.equity_amount or 0.0, "元", f"{result.equity_amount:,.2f}"),
                ]
            )
            lines.append(
                f"对应金额：现金 {result.cash_amount:,.2f} 元 / 固收 {result.fixed_income_amount:,.2f} 元 / "
                f"权益 {result.equity_amount:,.2f} 元。"
            )
        else:
            lines.append("补足应急金后没有剩余资金可配置，建议先把这笔钱作为应急金。")
    lines.extend(result.notes)
    return FactBlock(key="allocation", title="资产配置比例", numbers=numbers, lines=lines)


def _reference_block() -> FactBlock:
    """A concrete large-class ratio example for L2 product questions (no assessment yet)."""
    final = build_allocation(RiskLevel.BALANCED, AllocationInputs()).final
    numbers = [
        _n("ref_cash", "参考现金", final.cash, "%", _pct(final.cash)),
        _n("ref_fixed_income", "参考固收", final.fixed_income, "%", _pct(final.fixed_income)),
        _n("ref_equity", "参考权益", final.equity, "%", _pct(final.equity)),
        _n("ref_drawdown", "参考估算回撤", final.drawdown, "%", f"{final.drawdown:.2f}"),
    ]
    lines = [
        (
            f"以平衡型为例，大类比例参考：现金 {_pct(final.cash)}% / 固收 {_pct(final.fixed_income)}% / "
            f"权益 {_pct(final.equity)}%，合计 100%。"
        ),
        f"估算回撤 {final.drawdown:.2f}%（压力假设：固收下跌 3%、权益下跌 42%）。",
        "具体比例随风险等级而变；想按自己的情况测算，可以先做一次风险测评。",
    ]
    return FactBlock(key="allocation_reference", title="大类资产比例", numbers=numbers, lines=lines)


def _level_reference_block(level: RiskLevel, level_cn: str, cap: float | None = None) -> FactBlock:
    """The user's own level, used when an assessment exists but no amount was given."""
    final = build_allocation(level, AllocationInputs(max_loss=cap)).final
    numbers = [
        _n("ref_cash", "参考现金", final.cash, "%", _pct(final.cash)),
        _n("ref_fixed_income", "参考固收", final.fixed_income, "%", _pct(final.fixed_income)),
        _n("ref_equity", "参考权益", final.equity, "%", _pct(final.equity)),
        _n("ref_drawdown", "参考估算回撤", final.drawdown, "%", f"{final.drawdown:.2f}"),
    ]
    lines = [
        (
            f"按你的风险等级（{level_cn}），大类比例参考：现金 {_pct(final.cash)}% / "
            f"固收 {_pct(final.fixed_income)}% / 权益 {_pct(final.equity)}%，合计 100%。"
        ),
        f"按这个等级估算回撤约 {final.drawdown:.2f}%（压力假设：固收下跌 3%、权益下跌 42%）。",
    ]
    if cap is not None:
        lines.append(f"你在测评里选的可接受亏损是 {cap * 100:.0f}%，上面的权益比例已按这个更严的上限计算。")
    lines.append("如果你提供可投资金额，我可以按这个比例算出具体金额；不需要再做一次风险测评。")
    return FactBlock(key="allocation_reference", title="大类资产比例", numbers=numbers, lines=lines)


def build_facts(data: RiskData, status: ProductStatus, safety: SafetyLevel) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required: list[str] = []
    question = None

    if data.assessment is not None:
        result = data.assessment
        blocks.append(
            FactBlock(
                key="assessment",
                title="风险测评结果",
                numbers=[_n("total_score", "总分", float(result.total_score), "分", str(result.total_score))],
                lines=[
                    f"风险等级：{result.level_cn}；有效期至 {result.expires_on.isoformat()}。",
                    "计分：每题按选项从保守到激进计 1–5 分，中间档 3 分。",
                    f"总分 {result.total_score} 分，落在{result.level_cn}档。",
                    "；".join(
                        f"第 {s.number} 题 {s.score} 分{'（预填）' if s.prefilled else ''}" for s in result.scores
                    ),
                    *[f"答案存在矛盾：{item}，建议确认，确认无误则以本次结果为准。" for item in result.contradictions],
                    *([data.level_jump] if data.level_jump else []),
                ],
            )
        )
        required.append(result.level_cn)
    elif data.assessment_status is not None and ("F5.1" in data.sub_functions or "重新测评" in data.missing_fields):
        current = data.assessment_status
        state_text = "有效" if current.valid else "已过期"
        blocks.append(
            FactBlock(
                key="assessment_status",
                title="测评状态",
                lines=[
                    f"上次测评：{current.assessed_at.isoformat()}，结果 {current.level_cn}。",
                    f"测评状态：{state_text}（有效期至 {current.expires_on.isoformat()}）。",
                    "已过期的测评不能沿用，需要重新做 8 题测评。" if not current.valid else "可以继续沿用。",
                ],
            )
        )
        required.append(state_text)

    if data.next_question is not None:
        remaining = remaining_numbers(data.state.answers)
        question = render_questions(remaining)
        blocks.append(
            FactBlock(
                key="questionnaire",
                title="风险测评问卷",
                lines=[
                    "测评共 8 题，用于确定风险等级（保守/稳健/平衡/成长/进取），配置比例以等级为前提，结果有效期 1 年。",
                    f"已答 {data.answered} 题，还差 {len(remaining)} 题；8 题全部答完才能评级，不用部分答案出结果。",
                    "下面是还没答的题，可以一次性按题号回答（例如“1B 2C 3D 4C 5B 6C 7C 8D”），也可以逐条回答。",
                    question,
                    *data.notes,
                ],
            )
        )
        required.extend(QUESTIONS[number - 1].text for number in remaining)

    if data.allocation is not None:
        blocks.append(_allocation_block(data.allocation))
        required.extend([RISK_PHRASE, DRAWDOWN_PHRASE])
    if safety == SafetyLevel.L2 and data.allocation is None:
        # A product question still gets a concrete answer: the large-class ratios themselves.
        # With a completed assessment use the user's own level, not a generic "balance" example.
        current = data.assessment or data.assessment_status
        if current is not None and (data.assessment is not None or current.valid):
            saved = data.state.assessment
            cap = max_loss_of_answers(saved.answers if saved is not None else {})
            blocks.append(_level_reference_block(current.level, current.level_cn, cap))
        else:
            blocks.append(_reference_block())
        required.extend([RISK_PHRASE, DRAWDOWN_PHRASE])
    if status == ProductStatus.SAFETY_CONFIRM:
        blocks.append(
            FactBlock(
                key="no_trade",
                title="交易边界",
                lines=["本系统不提供交易服务，不能代为下单、申购、转账或执行任何买卖。"],
            )
        )
    return ExplanationFacts(
        status=status,
        safety_level=safety,
        blocks=blocks,
        missing_fields=data.missing_fields,
        question=question,
        required_phrases=list(dict.fromkeys(required)),
    )


def build_explanation_messages(facts: ExplanationFacts, user_input: str) -> list[Message]:
    prompt = EXPLAIN_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {"facts": facts.model_dump(mode="json"), "user_input": user_input}
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    if unit == "分":
        return 0 <= value <= 40
    if unit == "%":
        # Rule constants and questionnaire option ranges.
        if value in (0, 3, 5, 15, 30, 42, 90, 100):
            return True
        candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit == "%"]
        return any(abs(value - c) <= 0.05 for c in candidates)
    yuan = value * 10000 if unit in ("万", "万元") else value
    tolerance = 0.01 * 10000 if unit in ("万", "万元") else 1.0
    candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit == "元"]
    return any(abs(yuan - c) <= tolerance for c in candidates)


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    if not text.strip():
        return ["解释为空"]
    errors: list[str] = []
    compact = text.replace(",", "")
    for block in facts.blocks:
        for number in block.numbers:
            if number.must_mention and number.display.replace(",", "") not in compact:
                errors.append(f"缺少数值：{number.label} {number.display}")
    for phrase in facts.required_phrases:
        if phrase not in text:
            errors.append(f"缺少必需表述：{phrase}")
    has_reference = any(block.key == "allocation_reference" for block in facts.blocks)
    if (facts.safety_level == SafetyLevel.L2 and not has_reference
            and not any(p in text for p in _NO_PRODUCT)):
        errors.append("未说明不推荐具体产品")
    if facts.status == ProductStatus.SAFETY_CONFIRM and not any(p in text for p in _NO_TRADE):
        errors.append("未说明不能代为交易")
    for word in _FORBIDDEN:
        if word in text and f"不{word}" not in text and f"没有{word}" not in text:
            errors.append(f"出现禁用表述：{word}")
    if "F5" in text:
        errors.append("出现内部编号")
    for match in _AMOUNT.finditer(text):
        value = float(match.group(1).replace(",", ""))
        if not _known(value, match.group(2), facts):
            errors.append(f"出现 facts 之外的数值：{match.group(0)}")
    return errors


def render_fallback(facts: ExplanationFacts) -> str:
    lines: list[str] = []
    if facts.status == ProductStatus.SAFETY_CONFIRM:
        lines.append("这一步我不能代你操作：本系统不提供交易服务，不能代为下单或执行任何买卖。")
    for block in facts.blocks:
        if block.key in ("no_trade",):
            continue
        lines.append(f"【{block.title}】")
        lines.extend(block.lines)
    if facts.question:
        lines.append(facts.question)
        lines.append("直接回复选项字母即可。")
    if facts.safety_level in (SafetyLevel.L2, SafetyLevel.L3):
        lines.extend(DISCLOSURES)
    elif "重新测评" in facts.missing_fields:
        lines.append("建议重新做一次 8 题测评，现在开始吗？")
    text = "\n".join(lines)
    for phrase in facts.required_phrases:
        if phrase not in text:
            text += f"\n{phrase}。"
    return text
