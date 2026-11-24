"""LLM #2 explanation generation, validation, and deterministic fallback."""

from __future__ import annotations

import json
from pathlib import Path

from personal_agent.agents.financial.diagnosis.models import (
    ExplanationFacts,
    Intent,
    MetricFact,
    ProductStatus,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f2_explain.md"

RATING_CN = {
    "healthy": "健康",
    "watch": "关注",
    "risk": "风险",
    "na": "N/A",
}

METRIC_MEANING = {
    "savings_rate": "储蓄率表示每月收入中结余的比例。",
    "debt_to_income": "负债收入比表示每月收入中用于还债的比例。",
    "emergency_months": "应急金覆盖月数表示存款能支撑几个月的正常开销。",
    "debt_to_asset": "资产负债率表示总资产中有多大比例是靠负债支撑的。",
}

_FORBIDDEN_WORDS = ("保本", "稳赚", "必赚", "保证收益", "一定赚")


def load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def build_explanation_messages(
    facts: ExplanationFacts,
    user_input: str,
) -> list[Message]:
    prompt = load_prompt(EXPLAIN_PROMPT_PATH)
    payload = {
        "facts": facts.model_dump(mode="json"),
        "user_input": user_input,
    }
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _percent_variants(value: float) -> set[str]:
    plain = {f"{value:.1f}%", f"{value:g}%", f"{value:.1f} %", f"{value:g} %"}
    return plain | {variant.replace("-", "−") for variant in plain}


def _months_variants(value: float) -> set[str]:
    plain = {
        f"{value:.1f} 个月",
        f"{value:.1f}个月",
        f"{value:g} 个月",
        f"{value:g}个月",
    }
    return plain | {variant.replace("-", "−") for variant in plain}


def _metric_aliases(metric: MetricFact) -> list[str]:
    aliases = [metric.label]
    if metric.key == "savings_rate_fixed":
        aliases.append("月度固定收入")
    if metric.key == "emergency_months":
        aliases.append("应急金")
    return aliases


def _metric_text_present(text: str, metric: MetricFact) -> bool:
    return any(alias in text for alias in _metric_aliases(metric))


def _number_present(text: str, value: float, unit: str) -> bool:
    variants = _percent_variants(value) if unit == "percent" else _months_variants(value)
    return any(variant in text for variant in variants)


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    errors: list[str] = []
    if not text.strip():
        return ["解释为空"]

    for metric in facts.metrics:
        if not _metric_text_present(text, metric):
            errors.append(f"缺少指标：{metric.label}")
        if metric.value is not None:
            if not _number_present(text, metric.value, metric.unit):
                errors.append(f"{metric.label} 的数值未出现：{metric.value}")
            if metric.value_range:
                for bound in metric.value_range:
                    if not _number_present(text, bound, metric.unit):
                        errors.append(f"{metric.label} 的区间值未出现：{bound}")
        elif "N/A" not in text and "不可计算" not in text and "无法计算" not in text:
            errors.append(f"{metric.label} 为 N/A，但解释未说明")

    for field in facts.missing_fields:
        if field not in text:
            errors.append(f"缺少待补充字段：{field}")

    if facts.status == ProductStatus.SAFETY_CONFIRM:
        if not any(word in text for word in ("不能", "无法", "不会")):
            errors.append("安全确认未说明不能执行")
        if not any(word in text for word in ("执行", "下单", "交易", "代你")):
            errors.append("安全确认未说明不代为交易")

    if (
        facts.intent == Intent.INVESTMENT_ADVICE
        and "测评" not in text
        and "风险偏好" not in text
    ):
        errors.append("投资建议边界未引导风险测评")

    if facts.has_chart and "雷达图" not in text:
        errors.append("未提及雷达图")

    for word in _FORBIDDEN_WORDS:
        if word in text:
            errors.append(f"出现禁止用语：{word}")

    return errors


def _display(metric: MetricFact) -> str:
    if metric.value is None:
        return "N/A"
    if metric.unit == "percent":
        return f"{metric.value:.1f}%"
    return f"{metric.value:.1f} 个月"


def _metric_line(metric: MetricFact) -> str:
    rating = RATING_CN.get(metric.rating, metric.rating)
    if metric.value is None:
        reason = metric.reason or "数据不足"
        return f"{metric.label}：N/A（{reason}）。"
    if metric.value_range:
        low, high = metric.value_range
        return (
            f"{metric.label} {low:.1f}%–{high:.1f}%"
            f"（{rating}，健康线 {metric.threshold}）。"
        )
    return f"{metric.label} {_display(metric)}（{rating}，健康线 {metric.threshold}）。"


def render_fallback_explanation(facts: ExplanationFacts) -> str:
    if facts.intent == Intent.TRADE_EXECUTION:
        return (
            "这个操作我不能代你执行：我不能替你下单或交易，也不会推荐具体产品。"
            "把全部存款投入单一产品风险很高，而且应急储备需要保留。"
            "如果想规划投资，可以先做风险偏好测评，再根据结果给出大类资产配置比例；"
            "具体购买请通过正规渠道自行决定并操作。"
        )
    if facts.intent == Intent.INVESTMENT_ADVICE:
        return (
            "财务健康诊断只评估现状，不推荐具体理财产品。"
            "如果想知道钱该怎么配置，建议先做一个风险偏好测评，"
            "再根据结果给出大类资产（现金、固收、权益）的配置比例建议。"
        )

    lines: list[str] = []
    if not facts.metrics:
        lines.append("按目前的信息还无法计算各项指标。")
    for metric in facts.metrics:
        lines.append(_metric_line(metric))
        meaning = METRIC_MEANING.get(metric.key)
        if meaning and metric.value is not None:
            lines.append(meaning)

    if facts.short_board:
        lines.append(f"整体来看，短板在{'、'.join(facts.short_board)}。")
    elif any(metric.value is not None for metric in facts.metrics):
        lines.append("各项指标都在健康线以上。")

    if facts.status == ProductStatus.NEED_INFO and facts.missing_fields:
        lines.append("要完成完整诊断，还需要补充：")
        for index, field in enumerate(facts.missing_fields, start=1):
            lines.append(f"{index}. {field}")
    elif facts.missing_fields:
        lines.append(f"补充{'、'.join(facts.missing_fields)}后，我可以给出更完整的诊断。")

    if facts.has_chart:
        lines.append("已生成财务健康雷达图。")
    if facts.notes:
        lines.extend(facts.notes)
    lines.append("以上为基于你提供数据的测算，仅供规划参考。")
    return "\n".join(lines)
