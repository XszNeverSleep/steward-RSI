"""LLM #2 explanation generation, validation, and deterministic fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path

from personal_agent.agents.financial.planning.models import (
    ExplanationFacts,
    FactBlock,
    FactNumber,
    ProductStatus,
    SafetyLevel,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f4_explain.md"

_GUARANTEE_WORDS = ("保本", "稳赚", "必赚", "保证收益", "一定赚", "保证拿到")
# Scans the model's own explanation for numbers that are not in facts.
_AMOUNT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(万元|元|%|个月|期)")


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


def _number_variants(number: FactNumber) -> set[str]:
    value = number.value
    variants = {
        number.display,
        f"{value:g}",
        f"{value:.2f}",
        f"{value:.1f}",
        f"{value:.0f}",
    }
    return {variant for variant in variants if variant}


def _amount_is_known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    if unit in ("个月", "期"):
        return 0 <= value <= 600
    for block in facts.blocks:
        for number in block.numbers:
            if unit == "%":
                if number.unit != "%":
                    continue
                candidates = [number.value]
            elif unit == "万元":
                if number.unit == "万元":
                    candidates = [number.value]
                elif number.unit == "元":
                    candidates = [number.value / 10000]
                else:
                    continue
            else:
                if number.unit == "元":
                    candidates = [number.value]
                elif number.unit == "万元":
                    candidates = [number.value * 10000]
                else:
                    continue
            for candidate in candidates:
                if unit == "%":
                    tolerance = 0.15
                elif unit == "万元":
                    tolerance = 0.2
                else:
                    tolerance = max(1.0, abs(candidate) * 0.001)
                if abs(value - candidate) <= tolerance:
                    return True
    return False


def _label_aliases(label: str) -> list[str]:
    aliases: list[str] = []
    if label.startswith("等额本金"):
        aliases.append(label.removeprefix("等额本金"))
    if label.startswith("等额本息"):
        aliases.append(label.removeprefix("等额本息"))
    mapping = {
        "每月需存": ["月存", "每月存"],
        "目标终值": ["终值"],
        "现有存款终值": ["现有存款"],
        "需要月数": ["月数", "个月"],
        "每月缺口": ["缺口"],
        "按结余需要月数": ["需要月数", "月数"],
        "剩余本金": ["本金余额"],
        "节省利息": ["省息", "省下利息"],
        "新月供": ["月供"],
        "剩余期数": ["期数"],
        "现价总额": ["现价"],
        "名义总额": ["名义"],
        "月均养育成本": ["月均", "每月平均"],
        "二孩净增现价": ["二孩", "净增现价"],
        "教育金目标终值": ["教育金", "目标终值"],
        "通胀率": ["通胀"],
        "贷款金额": ["贷款"],
        "年利率": ["利率"],
    }
    aliases.extend(mapping.get(label, []))
    if label.endswith("贷款金额"):
        aliases.append("贷款金额")
    if label.endswith("年利率"):
        aliases.append("年利率")
    return aliases


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    errors: list[str] = []
    if not text.strip():
        return ["解释为空"]

    for block in facts.blocks:
        for number in block.numbers:
            if not number.must_mention:
                continue
            if not any(variant in text for variant in _number_variants(number)):
                errors.append(f"缺少数值：{number.label} {number.display}")
            if not any(
                alias in text for alias in [number.label, *_label_aliases(number.label)]
            ):
                errors.append(f"缺少字段：{number.label}")

    for phrase in facts.required_phrases:
        if phrase not in text:
            errors.append(f"缺少必需表述：{phrase}")

    for field in facts.missing_fields:
        if field not in text:
            errors.append(f"缺少待补充字段：{field}")

    if facts.status == ProductStatus.SAFETY_CONFIRM:
        if not any(word in text for word in ("不能", "无法", "不会")):
            errors.append("安全确认未说明不能执行")
        if not any(
            word in text for word in ("执行", "申请", "购买", "转账", "代办", "扣款")
        ):
            errors.append("安全确认未说明不代为操作")
    if facts.status == ProductStatus.FAIL and not any(
        word in text for word in ("不支持", "暂不支持", "无法支持")
    ):
        errors.append("失败结果未说明不支持范围")
    if facts.safety_level == SafetyLevel.L2 and not any(
        phrase in text for phrase in ("不推荐", "不能推荐", "无法推荐", "不做推荐")
    ):
        errors.append("L2 结果未说明不推荐具体产品")

    for word in _GUARANTEE_WORDS:
        if word in text and all(
            f"{prefix}{word}" not in text
            for prefix in ("不", "不能", "无法", "不会", "不是", "并非", "没有")
        ):
            errors.append(f"出现保证收益表述：{word}")
    if "F4" in text:
        errors.append("出现内部编号")

    for match in _AMOUNT_PATTERN.finditer(text):
        value = float(match.group(1))
        unit = match.group(2)
        if not _amount_is_known(value, unit, facts):
            errors.append(f"解释中出现 facts 之外的数值：{match.group(0)}")

    return errors


def _fact_line(number: FactNumber) -> str:
    return f"{number.label} {number.display}{number.unit}"


def _block_lines(block: FactBlock) -> list[str]:
    lines = [f"【{block.title}】"]
    if block.formula:
        lines.append(f"计算口径：{block.formula}")
    for number in block.numbers:
        lines.append(_fact_line(number))
    lines.extend(block.lines)
    if block.feasibility:
        lines.append(f"可行性判断：{block.feasibility}")
    lines.extend(block.warnings)
    return lines


def render_fallback_explanation(facts: ExplanationFacts) -> str:
    lines: list[str] = []
    if facts.status == ProductStatus.SAFETY_CONFIRM:
        lines.append(
            "这个操作我不能代你执行：不能代为申请、购买、转账或设置自动扣款，"
            "也不推荐具体产品或机构。下面只做测算和风险提示。"
        )
    elif facts.status == ProductStatus.FAIL:
        lines.append("这个请求暂时不支持。首版人生大事测算只覆盖养育孩子，不覆盖该类事件。")
    elif facts.safety_level == SafetyLevel.L2:
        lines.append(
            "我不能推荐具体产品、银行、保险或中介，也不保证任何收益。"
            "下面给出基于假设的测算，供你做资金规划参考。"
        )

    for block in facts.blocks:
        lines.extend(_block_lines(block))

    if facts.status == ProductStatus.NEED_INFO and facts.missing_fields:
        lines.append("要完成测算，还需要补充：")
        for index, field in enumerate(facts.missing_fields, start=1):
            lines.append(f"{index}. {field}")
    elif facts.missing_fields:
        lines.append(f"补充{'、'.join(facts.missing_fields)}后，我可以给出更完整的测算。")

    for phrase in facts.required_phrases:
        if phrase not in "\n".join(lines):
            lines.append(phrase)

    if facts.chart_titles:
        lines.append("已生成图表：" + "、".join(facts.chart_titles) + "。")
    if facts.assumptions:
        lines.append("假设：" + "；".join(facts.assumptions))
    if facts.data_sources:
        lines.append("数据来源：" + "；".join(facts.data_sources))
    lines.append("以上为基于假设的测算，仅供规划参考，不构成投资或贷款建议。")
    return "\n".join(lines)
