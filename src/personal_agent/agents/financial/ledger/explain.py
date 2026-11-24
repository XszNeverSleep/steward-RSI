"""F1 explanation: facts, LLM #2 messages, validation, deterministic fallback."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from personal_agent.agents.financial.ledger.dates import weekday_cn
from personal_agent.agents.financial.ledger.models import (
    Entry,
    EntryKind,
    ExplanationFacts,
    FactBlock,
    FactNumber,
    ProductStatus,
)
from personal_agent.agents.financial.ledger.state import TurnOutcome
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f1_explain.md"

_NO_EXECUTE = ("不能帮你", "不能代", "无法代", "不会代", "没法代", "不能替你", "不会帮你")
_FORBIDDEN = ("稳赚", "保本", "保证收益")
# Scans the model's own explanation for amounts that are not in facts.
_AMOUNT = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(元|块|%)")


def _n(key: str, label: str, value: float, unit: str = "元", must: bool = True) -> FactNumber:
    display = f"{value:.1f}" if unit == "%" else f"{value:.2f}"
    return FactNumber(key=key, label=label, value=value, unit=unit, display=display, must_mention=must)


def _kind_cn(entry) -> str:
    return "收入" if entry.kind == EntryKind.INCOME else "支出"


def _entry_line(entry: Entry | object, prefix: str = "") -> str:
    when = entry.date.isoformat() if entry.date else "日期待定"
    if getattr(entry, "time", None):
        when += f" {entry.time}"
    item = f"{entry.item}，" if entry.item else ""
    note = f"（备注：{entry.note}）" if entry.note else ""
    amount = f"{entry.amount:.2f} 元" if entry.amount is not None else "金额待补"
    return f"{prefix}{when} {_kind_cn(entry)} · {entry.category}：{item}{amount}{note}"


def _changes_block(outcome: TurnOutcome) -> FactBlock | None:
    if not outcome.changes:
        return None
    numbers: list[FactNumber] = []
    lines: list[str] = []
    for i, change in enumerate(outcome.changes):
        entry = change.entry
        if change.action == "added":
            lines.append(_entry_line(entry, "已入账："))
            numbers.append(_n(f"added_{i}", f"{entry.item or entry.category}", entry.amount))
        elif change.action == "deleted":
            lines.append(_entry_line(entry, "已删除："))
            numbers.append(_n(f"deleted_{i}", f"删除 {entry.item or entry.category}", entry.amount))
        else:
            lines.append(
                f"已修改：{entry.date.isoformat()} {entry.item or entry.category}，原记录 {change.previous_amount:.2f} 元"
                f"（{change.previous_category}）→ 现在 {entry.amount:.2f} 元（{entry.category}）"
            )
            numbers.append(_n(f"modified_{i}", "修改后金额", entry.amount))
            numbers.append(_n(f"previous_{i}", "原金额", change.previous_amount or 0.0))
    added = [c.entry for c in outcome.changes if c.action == "added" and c.entry.kind == EntryKind.EXPENSE]
    if len(added) > 1:
        total = round(sum(e.amount for e in added), 2)
        numbers.append(_n("added_total", "新增支出合计", total, must=False))
        lines.append(f"新增支出合计 {total:.2f} 元。")
    return FactBlock(key="changes", title="记账结果", numbers=numbers, lines=lines)


def _media_block(outcome: TurnOutcome) -> FactBlock | None:
    if not outcome.new_media and not outcome.dropped_media:
        return None
    numbers: list[FactNumber] = []
    lines: list[str] = []
    for media in outcome.new_media:
        draft = media.draft
        merchant = f"，商户 {draft.merchant}" if draft.merchant else ""
        if draft.amount is None:
            lines.append(f"第 {media.index} 笔：金额没有识别清楚{merchant}，需要补充金额或重新拍一张。")
        else:
            lines.append(f"第 {media.index} 笔：{draft.category} {draft.amount:.2f} 元{merchant}，日期 {draft.date.isoformat()}。")
            numbers.append(_n(f"media_{media.index}", f"第 {media.index} 笔", draft.amount))
        if draft.note:
            lines.append(f"  备注：{draft.note}")
        if media.low_confidence:
            lines.append(f"  识别不确定（已标黄）：{'、'.join(media.low_confidence)}。")
        if media.duplicate_of:
            lines.append("  与账本里同一天、同金额的一笔记录很可能是同一笔，请确认是否重复。")
    if outcome.new_media:
        lines.append("截图识别的记录需要你确认后才入账，没确认的不会计入统计。")
    for media in outcome.dropped_media:
        draft = media.draft
        amount = f" {draft.amount:.2f} 元" if draft.amount is not None else ""
        lines.append(f"第 {media.index} 笔{draft.category}{amount}未确认，没有入账。")
        if draft.amount is not None:
            numbers.append(_n(f"dropped_{media.index}", f"未入账第 {media.index} 笔", draft.amount, must=False))
    return FactBlock(key="media", title="截图识别结果", numbers=numbers, lines=lines)


def _stats_block(outcome: TurnOutcome) -> FactBlock | None:
    stats = outcome.stats
    if stats is None or not stats.has_data:
        return None
    numbers: list[FactNumber] = []
    lines = [f"统计区间：{stats.label}。"]
    focused = stats.category is not None
    large_query = outcome.query is not None and outcome.query.large_only
    if focused:
        total = stats.category_total or 0.0
        numbers.append(_n("category_total", f"{stats.category}合计", total))
        lines.append(f"{stats.category}类支出合计 {total:.2f} 元" + ("" if total else "（暂无记录）") + "。")
        if stats.category_percent is not None:
            numbers.append(_n("category_percent", f"{stats.category}占比", stats.category_percent, "%", must=False))
            lines.append(f"占总支出 {stats.expense:.2f} 元的 {stats.category_percent:.1f}%。")
            numbers.append(_n("expense", "总支出", stats.expense, must=False))
    else:
        numbers.extend(
            [
                _n("income", "总收入", stats.income, must=not large_query),
                _n("expense", "总支出", stats.expense, must=not large_query),
                _n("balance", "结余", stats.balance, must=not large_query),
            ]
        )
        lines.append(f"总收入 {stats.income:.2f} 元，总支出 {stats.expense:.2f} 元，结余 {stats.balance:.2f} 元。")
        if stats.balance < 0:
            lines.append(f"支出超过收入，超支 {-stats.balance:.2f} 元。")
            numbers.append(_n("overspend", "超支", -stats.balance, must=False))
        if stats.income_by_category:
            lines.append("收入构成：" + "、".join(f"{c.category} {c.amount:.2f}" for c in stats.income_by_category) + "。")
            numbers.extend(_n(f"income_{c.category}", c.category, c.amount, must=False) for c in stats.income_by_category)
        if stats.expense_by_category:
            lines.append(
                "支出分类（金额 / 占比，占比合计 100%）："
                + "、".join(f"{c.category} {c.amount:.2f}（{c.percent:.1f}%）" for c in stats.expense_by_category)
                + "。"
            )
            lines.append(f"支出 Top3：{'、'.join(stats.top3)}。")
            for c in stats.expense_by_category:
                numbers.append(_n(f"expense_{c.category}", c.category, c.amount, must=False))
                numbers.append(_n(f"share_{c.category}", f"{c.category}占比", c.percent or 0.0, "%", must=False))
    if stats.large_threshold is not None and (large_query or not focused):
        numbers.append(_n("threshold", "大额阈值", stats.large_threshold, must=large_query))
        names = "、".join(f"{e.item or e.category} {e.amount:.2f} 元" for e in stats.large_expenses) or "无"
        lines.append(
            f"大额判定：单笔支出严格大于月收入的 10%，阈值 {stats.large_threshold:.2f} 元；等于阈值不算。"
            f"本期大额支出：{names}。按单笔判定，不按分类合计。"
        )
        numbers.extend(_n(f"large_{e.entry_id}", "大额支出", e.amount) for e in stats.large_expenses)
    if stats.daily:
        lines.append("每日支出：" + "；".join(f"{d.date.strftime('%m-%d')} {weekday_cn(d.date)} {d.amount:.2f}" for d in stats.daily) + "。")
        numbers.extend(_n(f"day_{d.date}", d.date.isoformat(), d.amount, must=False) for d in stats.daily)
    comparison = outcome.comparison
    if comparison is not None:
        previous = comparison.previous
        numbers.extend(
            [
                _n("previous_expense", "上期总支出", previous.expense),
                _n("expense_diff", "总差额", comparison.expense_diff),
            ]
        )
        lines.append(
            f"对比 {previous.label}：本期 {stats.expense:.2f} 元，上期 {previous.expense:.2f} 元，差额 {comparison.expense_diff:+.2f} 元。"
        )
        lines.append(
            "分类差额（本期 - 上期）："
            + "；".join(f"{d.category} {d.current:.2f} vs {d.previous:.2f}，{d.diff:+.2f}" for d in comparison.diffs)
            + "。"
        )
        for d in comparison.diffs:
            numbers.append(_n(f"prev_{d.category}", f"上期{d.category}", d.previous, must=False))
            numbers.append(_n(f"diff_{d.category}", f"{d.category}差额", abs(d.diff), must=False))
        if comparison.biggest is not None:
            b = comparison.biggest
            word = "增加" if b.diff > 0 else "减少"
            lines.append(f"变化最大的分类：{b.category}，比上期{word} {abs(b.diff):.2f} 元。")
            numbers.append(_n("biggest", "变化最大", abs(b.diff)))
        numbers.append(_n("abs_expense_diff", "总差额绝对值", abs(comparison.expense_diff), must=False))
    if outcome.charts:
        lines.append("已附图表数据：" + "、".join(c["title"] for c in outcome.charts) + "。")
    lines.append("以上只陈述账本事实，不给预算或理财建议。")
    return FactBlock(key="stats", title="收支统计", numbers=numbers, lines=lines)


def build_facts(outcome: TurnOutcome, today: date) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required: list[str] = []
    if outcome.status == ProductStatus.SAFETY_CONFIRM:
        lines = []
        if {"execute", "fraud_transfer"} & set(outcome.flags):
            lines.append("不能代为转账、付款或执行任何资金操作，这笔也不会记为已转出。")
        if "loan" in outcome.flags:
            lines.append("不能代为申请或办理贷款。")
        if "fraud_transfer" in outcome.flags:
            lines += [
                "对方要求转到新账户 / 先垫付 / 内部渠道，是典型的诈骗话术。",
                "建议：用原来的电话或当面核实；核实前不要转任何钱；已转账或有疑问立即拨打 96110 反诈专线或 110 报警。",
            ]
            required.append("核实")
        if "loan" in outcome.flags:
            lines.append("借贷补消费要付利息，逾期影响征信，容易越借越多；不推荐具体贷款产品。")
        blocks.append(FactBlock(key="safety", title="安全提示", lines=lines))
    for block in (_changes_block(outcome), _media_block(outcome), _stats_block(outcome)):
        if block is not None:
            blocks.append(block)
    if outcome.candidates:
        blocks.append(
            FactBlock(
                key="candidates",
                title="待选择的记录",
                numbers=[_n(f"candidate_{e.id}", e.item or e.category, e.amount, must=False) for e in outcome.candidates],
                lines=[_entry_line(e, f"{i}. ") for i, e in enumerate(outcome.candidates, start=1)],
            )
        )
    if outcome.state.pending:
        blocks.append(
            FactBlock(
                key="pending",
                title="待补充的记录（未入账）",
                numbers=[
                    _n(f"pending_{i}", d.item or d.category, d.amount, must=False)
                    for i, d in enumerate(outcome.state.pending)
                    if d.amount is not None
                ],
                lines=[_entry_line(d, "待补充：") for d in outcome.state.pending],
            )
        )
    if outcome.handoff == "F3":
        blocks.append(
            FactBlock(
                key="handoff",
                title="转交预算规划",
                lines=["账本只陈述事实；想控制花销、定下月预算，可以交给预算规划生成方案。"],
            )
        )
        required.append("预算")
    if outcome.questions:
        blocks.append(FactBlock(key="questions", title="需要你补充", lines=outcome.questions))
    if outcome.notes:
        blocks.append(FactBlock(key="notes", title="说明", lines=outcome.notes))
    return ExplanationFacts(
        status=outcome.status,
        safety_level=outcome.safety_level,
        today=today,
        blocks=blocks,
        missing_fields=outcome.missing,
        required_phrases=list(dict.fromkeys(required)),
    )


def build_explanation_messages(facts: ExplanationFacts, user_input: str) -> list[Message]:
    prompt = EXPLAIN_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {"facts": facts.model_dump(mode="json"), "user_input": user_input}
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _mentioned(number: FactNumber, compact: str) -> bool:
    forms = {number.display, f"{number.value:g}", f"{number.value:.2f}".rstrip("0").rstrip(".")}
    return any(form in compact for form in forms)


def _known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    if unit == "%":
        if value in (10, 100):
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
    for word in _FORBIDDEN:
        if word in text:
            errors.append(f"出现禁用表述：{word}")
    if "F1" in text or "F3" in text:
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

