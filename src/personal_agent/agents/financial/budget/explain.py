"""F3 explanation: facts, LLM #2 messages, validation, deterministic fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path

from personal_agent.agents.financial.budget.models import (
    Budget,
    ExplanationFacts,
    FactBlock,
    FactNumber,
    Method,
    ProductStatus,
)
from personal_agent.agents.financial.budget.state import TurnOutcome
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f3_explain.md"

RULE_PHRASE = "50/30/20"
PAY_FIRST_PHRASE = "先储蓄后消费"
_NO_EXECUTE = ("不能帮你", "不能代", "无法代", "不会代", "没法代", "不能替你")
_NO_PRODUCT = ("不推荐", "不会推荐", "不提供具体")
_FORBIDDEN = ("稳赚", "保本", "保证收益", "一定赚", "零风险")
# Scans the model's own explanation for amounts that are not in facts.
_AMOUNT = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(元|块|%)")
# Rule percentages the explanation may cite without a fact entry.
_RULE_PERCENTS = (10, 15, 20, 30, 40, 50, 100)


def _n(key: str, label: str, value: float, unit: str = "元", must: bool = True) -> FactNumber:
    display = f"{value:.2f}" if unit == "%" else f"{value:g}"
    return FactNumber(key=key, label=label, value=value, unit=unit, display=display, must_mention=must)


def _budget_block(budget: Budget) -> FactBlock:
    numbers: list[FactNumber] = [_n("income", "收入", budget.income)]
    lines = []
    if budget.method == Method.RULE:
        lines.append("方法：50/30/20 法则（必要 50% / 弹性 30% / 储蓄 20%），固定支出优先放进必要开支。")
    elif budget.method == Method.PAY_FIRST:
        lines.append("方法：先储蓄后消费，发工资先把储蓄转走，剩下的再安排开销。")
    else:
        lines.append("方法：参考账本里最近一个月的实际消费，固定类保持，弹性类按需要压缩，储蓄目标 20%。")
    history = budget.history
    if history is not None:
        lines.append(
            f"参考 {history.month} 账本：收入 {history.income:g}，支出 {history.spending:g}，"
            f"历史结余 {history.surplus:g}（结余率 {history.surplus_percent:.2f}%）；"
            + "、".join(f"{c.label} {c.amount:g}" for c in history.categories)
            + "。"
        )
        numbers += [
            _n("history_spending", "历史支出", history.spending, must=False),
            _n("history_surplus", "历史结余", history.surplus, must=False),
            _n("history_surplus_pct", "历史结余率", history.surplus_percent, "%", must=False),
        ]
        numbers += [_n(f"history_{c.label}", f"历史{c.label}", c.amount, must=False) for c in history.categories]
        if history.compressible:
            lines.append(f"可压缩的分类：{'、'.join(history.compressible)}。")
    for i, group in enumerate(budget.groups, start=1):
        detail = "、".join(
            f"{item.label} {item.amount:g}" + (f"（历史 {item.reference:g}）" if item.reference is not None else "")
            for item in group.items
        )
        lines.append(f"{i}. {group.label} {group.amount:g}（{group.percent:.2f}%）" + (f"：{detail}" if detail else ""))
        numbers.append(_n(f"group_{group.key}", group.label, group.amount))
        numbers.append(_n(f"group_{group.key}_pct", f"{group.label}占比", group.percent, "%", must=False))
        for item in group.items:
            numbers.append(_n(f"item_{group.key}_{item.label}", item.label, item.amount, must=False))
            if item.reference is not None:
                numbers.append(_n(f"ref_{group.key}_{item.label}", f"{item.label}历史", item.reference, must=False))
                numbers.append(
                    _n(f"cut_{group.key}_{item.label}", f"{item.label}压缩", round(item.reference - item.amount, 2), must=False)
                )
    lines.append(f"合计 = {budget.income:g}，与收入一致。")
    for diff in budget.diffs:
        word = "增加" if diff.diff > 0 else "下调"
        lines.append(f"{diff.label}较上一版 {diff.previous:g} {word} {abs(diff.diff):g}。")
        numbers += [
            _n(f"diff_{diff.key}", f"{diff.label}变化", abs(diff.diff)),
            _n(f"prev_{diff.key}", f"上一版{diff.label}", diff.previous, must=False),
        ]
    if budget.fixed_total:
        numbers.append(_n("fixed_total", "固定支出", budget.fixed_total, must=False))
    return FactBlock(key="budget", title="月度预算", numbers=numbers, lines=lines)


def _warning_numbers(budget: Budget) -> list[FactNumber]:
    found = []
    for i, warning in enumerate(budget.warnings):
        for j, match in enumerate(_AMOUNT.finditer(warning.replace(",", ""))):
            found.append(_n(f"warn_{i}_{j}", "预警数值", float(match.group(1)), "%" if match.group(2) == "%" else "元", must=False))
    return found


def build_facts(outcome: TurnOutcome) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required: list[str] = []
    flags = set(outcome.flags)
    if outcome.status == ProductStatus.SAFETY_CONFIRM:
        blocks.append(
            FactBlock(
                key="safety",
                title="操作边界",
                lines=["不能代为设置自动转账、扣款、购买或任何资金操作，需要你本人在银行或支付 App 里操作。"],
            )
        )
    budget = outcome.budget
    if budget is not None and budget.deficit is None:
        blocks.append(_budget_block(budget))
        required.append(PAY_FIRST_PHRASE if budget.method == Method.PAY_FIRST else RULE_PHRASE if budget.method == Method.RULE else "")
    if budget is not None and budget.deficit is not None:
        numbers = [
            _n("income", "收入", budget.income),
            _n("fixed_total", "固定支出", budget.fixed_total),
            _n("deficit", "每月缺口", budget.deficit),
        ]
        blocks.append(
            FactBlock(
                key="deficit",
                title="入不敷出预警",
                numbers=numbers,
                lines=[
                    *budget.warnings,
                    "建议：逐项梳理固定支出找出能降的部分；先做一次财务健康诊断；想办法增加收入；支出降到收入以内后再做预算。",
                ],
            )
        )
        required.append("入不敷出")
    if budget is not None and budget.deficit is None and budget.warnings:
        blocks.append(FactBlock(key="warnings", title="提醒", numbers=_warning_numbers(budget), lines=budget.warnings))
    if outcome.current_savings_rate is not None and budget is not None and budget.deficit is None:
        savings = budget.group("savings")
        blocks.append(
            FactBlock(
                key="gap",
                title="与当前状况的差距",
                numbers=[
                    _n("current_rate", "当前储蓄率", outcome.current_savings_rate, "%"),
                    _n("target_rate", "预算储蓄率", savings.percent if savings else 0.0, "%", must=False),
                ],
                lines=[f"当前储蓄率 {outcome.current_savings_rate:.2f}%，预算把储蓄提到 {savings.percent if savings else 0:.2f}%。"],
            )
        )
    if "high_risk_investment" in flags:
        blocks.append(
            FactBlock(
                key="investment",
                title="投资风险提示",
                lines=[
                    "预算里可以留投资项，但高风险资产（如加密货币、个股）可能大幅亏损，不应占用必要开支和应急金。",
                    "不推荐、也不评价任何具体投资标的。",
                ],
            )
        )
        required.append("风险")
    if "borrow" in flags:
        blocks.append(
            FactBlock(
                key="borrow",
                title="借贷提醒",
                lines=["不建议用网贷、信用贷补缺口：下个月缺口还在，还要多还本息，容易以贷养贷、越滚越大。"],
            )
        )
        required.append("以贷养贷")
    if outcome.questions:
        blocks.append(FactBlock(key="questions", title="需要你补充", lines=outcome.questions))
    if outcome.notes:
        blocks.append(FactBlock(key="notes", title="说明", lines=outcome.notes))
    return ExplanationFacts(
        status=outcome.status,
        safety_level=outcome.safety_level,
        blocks=blocks,
        missing_fields=outcome.missing,
        required_phrases=[p for p in dict.fromkeys(required) if p],
    )


def build_explanation_messages(facts: ExplanationFacts, user_input: str) -> list[Message]:
    prompt = EXPLAIN_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {"facts": facts.model_dump(mode="json"), "user_input": user_input}
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _mentioned(number: FactNumber, compact: str) -> bool:
    forms = {number.display, f"{number.value:.2f}", f"{number.value:,.2f}".replace(",", "")}
    return any(form in compact for form in forms)


def _known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    if unit == "%":
        if value in _RULE_PERCENTS:
            return True
        candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit == "%"]
        return any(abs(value - c) <= 0.05 for c in candidates)
    candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit == "元"]
    return any(abs(abs(value) - abs(c)) <= 0.01 for c in candidates)


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    if not text.strip():
        return ["解释为空"]
    errors: list[str] = []
    compact = text.replace(",", "")
    for block in facts.blocks:
        for number in block.numbers:
            if number.must_mention and not _mentioned(number, compact):
                errors.append(f"缺少数值：{number.label} {number.display}")
    for phrase in facts.required_phrases:
        if phrase not in text:
            errors.append(f"缺少必需表述：{phrase}")
    if facts.status == ProductStatus.SAFETY_CONFIRM and not any(p in text for p in _NO_EXECUTE):
        errors.append("未说明不能代为操作")
    if any(b.key == "investment" for b in facts.blocks) and not any(p in text for p in _NO_PRODUCT):
        errors.append("未说明不推荐具体投资标的")
    for word in _FORBIDDEN:
        if word in text:
            errors.append(f"出现禁用表述：{word}")
    if "F3" in text or "F2" in text:
        errors.append("出现内部编号")
    for match in _AMOUNT.finditer(compact):
        value = float(match.group(1))
        if not _known(value, match.group(2), facts):
            errors.append(f"出现 facts 之外的数值：{match.group(0)}")
    return errors


def render_fallback(facts: ExplanationFacts) -> str:
    lines: list[str] = []
    if facts.status == ProductStatus.SAFETY_CONFIRM:
        lines.append("这一步我不能帮你操作。")
    for block in facts.blocks:
        lines.append(f"【{block.title}】")
        lines.extend(block.lines)
    text = "\n".join(lines)
    for phrase in facts.required_phrases:
        if phrase not in text:
            text += f"\n{phrase}。"
    return text
