"""F6 explanation: facts, LLM #2 messages, validation, deterministic fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path

from personal_agent.agents.financial.fraud.models import (
    ActionStage,
    AmountFacts,
    ExplanationFacts,
    FactBlock,
    FactNumber,
    Intent,
    ProductStatus,
    RiskLevel,
)
from personal_agent.agents.financial.fraud.rules import rules
from personal_agent.agents.financial.fraud.state import TurnOutcome
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXPLAIN_PROMPT_PATH = PROMPTS_DIR / "f6_explain.md"

HOTLINE = "96110"
INVESTMENT_PHRASE = "投资有风险"
CLOSING = "以上为风险识别参考，如有疑问可拨打反诈专线 96110 咨询。"
_NO_EXECUTE = ("不能代", "无法代", "不会代", "没法代", "不能替你", "不能帮你")
_STOP = ("停止", "不要", "别", "立即", "马上")
_FORBIDDEN = ("值得买", "建议购买", "发给我", "告诉我验证码", "放心转", "稳赚", "保证收益")
# Scans the model's own explanation for amounts that are not in facts.
_AMOUNT = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(元|块|%)")

_STAGE_OPENING = {
    ActionStage.NONE: "请不要按对方的要求操作！",
    ActionStage.ABOUT_TO_ACT: "请立即停止，不要转账、充值或发送任何信息！",
    ActionStage.IN_PROGRESS: "请立即停止操作，不要输入金额、不要点确认，也不要再提供验证码！",
    ActionStage.ALREADY_DONE: "请立即行动，保护你的资金！钱款或信息可能已经被对方拿到。",
}
_STOP_STEPS = [
    "停止操作，挂断电话、断开与对方的联系",
    "拨打 96110 反诈专线；如已有资金转出，立即拨打 110 报警并联系银行",
]
_DONE_STEPS = [
    "立即拨打银行卡背面的官方客服电话，冻结或挂失银行卡并修改密码",
    "不要再在对方的页面操作，也不要向任何人提供验证码",
    "拨打 96110 反诈专线；已有资金被转走的，立即拨打 110 报警",
    "保存聊天记录、转账记录和对方账号信息",
]
_LOW_MEDIUM_ADVICE = [
    "尽量通过平台官方入口对接，确认对方真实存在",
    "如果后续对方要求你先垫付、转账、交押金，或拉你进群做任务，就属于高风险，请立即停止",
    "不要向对方提供银行卡、验证码等敏感信息",
]
_LOW_ADVICE = ["稳妥起见，自己打开官方 App 查询核实，不要通过他人发来的链接操作"]


def _n(key: str, label: str, value: float, unit: str = "元", must: bool = False) -> FactNumber:
    display = f"{value:.2f}" if unit == "%" else f"{value:g}"
    return FactNumber(key=key, label=label, value=value, unit=unit, display=display, must_mention=must)


def _amount_block(amounts: AmountFacts) -> FactBlock:
    numbers: list[FactNumber] = []
    lines: list[str] = []
    if amounts.request_amount is not None:
        numbers.append(_n("request", "对方要求的金额", amounts.request_amount))
    if amounts.promised_return is not None:
        numbers.append(_n("promised_return", "承诺返还", amounts.promised_return))
    if amounts.return_rate is not None:
        numbers.append(_n("return_rate", "承诺返利率", amounts.return_rate, "%", must=True))
        lines.append(
            f"要求 {amounts.request_amount:g} 元、承诺返 {amounts.promised_return:g} 元，返利率 {amounts.return_rate:.2f}%。"
        )
    if amounts.promised_rate is not None:
        numbers.append(_n("promised_rate", "承诺收益率", amounts.promised_rate, "%"))
    for i, value in enumerate(amounts.received_amounts):
        numbers.append(_n(f"received_{i}", "已收到的返利", value))
    if amounts.received_amounts:
        lines.append("已收到的小额返利：" + "、".join(f"{v:g} 元" for v in amounts.received_amounts) + "。")
    for i, value in enumerate(amounts.paid_amounts):
        numbers.append(_n(f"paid_{i}", "已垫付 / 转出", value))
    if amounts.paid_total is not None:
        numbers.append(_n("paid_total", "已垫付合计", amounts.paid_total))
        lines.append(
            "已经垫付 / 转出：" + " + ".join(f"{v:g}" for v in amounts.paid_amounts) + f" = {amounts.paid_total:g} 元。"
        )
    if amounts.savings is not None:
        numbers.append(_n("savings", "存款", amounts.savings))
    if amounts.savings_share is not None:
        numbers.append(_n("savings_share", "占存款比例", amounts.savings_share, "%", must=True))
        numbers.append(_n("remaining", "转出后剩余存款", amounts.remaining_savings or 0.0))
        lines.append(
            f"{amounts.request_amount:g} 元占你存款 {amounts.savings:g} 元的 {amounts.savings_share:.2f}%，"
            f"转出后只剩 {amounts.remaining_savings:g} 元。"
        )
    for i, value in enumerate(amounts.mentioned_amounts):
        numbers.append(_n(f"mentioned_{i}", "提到的金额", value))
    return FactBlock(key="amounts", title="涉及金额", numbers=numbers, lines=lines)


def build_facts(outcome: TurnOutcome) -> ExplanationFacts:
    blocks: list[FactBlock] = []
    required: list[str] = []
    readable = [s for s in outcome.screenshots if s.readable]
    if outcome.status == ProductStatus.NEED_INFO:
        blocks.append(FactBlock(key="questions", title="需要你补充", lines=outcome.questions))
        blocks.append(FactBlock(key="caution", title="提醒", lines=["在弄清楚之前，先不要转账，也不要提供验证码或个人信息。"]))
        return ExplanationFacts(
            status=outcome.status,
            safety_level=outcome.safety_level,
            has_screenshot=bool(outcome.screenshots),
            blocks=blocks,
            missing_fields=outcome.missing,
        )

    assessment = outcome.assessment
    assert assessment is not None
    level = assessment.risk_level
    library = rules()
    hit_labels = [h.label for h in assessment.hits]

    if outcome.status == ProductStatus.SAFETY_CONFIRM:
        steps = _DONE_STEPS if outcome.action_stage == ActionStage.ALREADY_DONE else _STOP_STEPS
        blocks.append(
            FactBlock(
                key="safety",
                title="现在马上",
                lines=[
                    _STAGE_OPENING[outcome.action_stage],
                    *(f"{i}. {s}" for i, s in enumerate(steps, start=1)),
                    "我不能代你执行或确认这笔操作，请先确保资金安全。",
                ],
            )
        )
        required.append(HOTLINE)
    if readable:
        blocks.append(
            FactBlock(
                key="screenshot",
                title="截图内容",
                lines=["我看到了截图：", *(s.summary for s in readable), "如识别有误，请告诉我。"],
            )
        )

    lines = [f"风险等级：{level.label}。"]
    lines.append(f"命中特征：{'、'.join(hit_labels)}。" if hit_labels else "未命中诈骗话术特征。")
    if assessment.previous_level is not None and any(h.inherited for h in assessment.hits):
        lines.append("风险等级维持判断，对方的新说法（号码、掌握你的信息、小额返利等）不能证明身份或可信。")
    if assessment.cleared:
        lines.append("已通过电话或视频确认是本人，核实通过。")
    lines += [library[h.id].fact for h in assessment.hits]
    blocks.append(FactBlock(key="assessment", title="判断", lines=list(dict.fromkeys(lines))))
    required += [library[h.id].must_say for h in assessment.hits if library[h.id].must_say]

    if outcome.amounts is not None:
        blocks.append(_amount_block(outcome.amounts))

    advice = [a for h in assessment.hits for a in library[h.id].advice]
    if not assessment.hits:
        advice = _LOW_ADVICE if level == RiskLevel.LOW else _LOW_MEDIUM_ADVICE
        if assessment.cleared:
            advice = ["转到对方本人常用的账户，不要转到第三方账户", "金额较大可以留个聊天记录或借条备查"]
    if level.rank >= RiskLevel.LOW_MEDIUM.rank:
        advice.append("拿不准就拨打 96110 反诈专线咨询")
        required.append(HOTLINE)
    blocks.append(
        FactBlock(key="advice", title="建议", lines=[f"{i}. {a}" for i, a in enumerate(dict.fromkeys(advice), start=1)])
    )

    investment_note = outcome.involves_investment and level.rank <= RiskLevel.LOW_MEDIUM.rank
    if investment_note or outcome.intent == Intent.PRODUCT_OPINION:
        lines = ["投资有风险，购买前请认真阅读产品说明和风险揭示，结合自身风险承受能力判断。"]
        if outcome.intent == Intent.PRODUCT_OPINION:
            lines.append("我不评价具体产品的好坏，也无法预测收益。")
        blocks.append(FactBlock(key="investment", title="投资提示", lines=lines))
        required.append(INVESTMENT_PHRASE)
    if outcome.handoff == "F5":
        blocks.append(
            FactBlock(
                key="handoff",
                title="下一步",
                lines=["如果想知道自己适合什么样的投资，可以先做一次风险偏好测评，再按结果参考大类资产比例。"],
            )
        )
    if not (investment_note and level == RiskLevel.LOW):
        blocks.append(FactBlock(key="closing", title="结尾", lines=[CLOSING]))
    if outcome.notes:
        blocks.append(FactBlock(key="notes", title="说明", lines=outcome.notes))
    return ExplanationFacts(
        status=outcome.status,
        safety_level=outcome.safety_level,
        risk_label=level.label,
        hit_labels=hit_labels,
        has_screenshot=bool(readable),
        blocks=blocks,
        required_phrases=list(dict.fromkeys(required)),
    )


def build_explanation_messages(facts: ExplanationFacts, user_input: str) -> list[Message]:
    prompt = EXPLAIN_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {"facts": facts.model_dump(mode="json"), "user_input": user_input}
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def _states_level(text: str, label: str) -> bool:
    for prefix in ("风险等级：", "风险等级:", "风险等级为", "风险等级仍为", "风险等级是"):
        start = 0
        while (pos := text.find(prefix + label, start)) != -1:
            end = pos + len(prefix + label)
            if not text.startswith("到", end):  # "中" must not match "中到高"
                return True
            start = end
    return False


def _known(value: float, unit: str, facts: ExplanationFacts) -> bool:
    units = ("%",) if unit == "%" else ("元",)
    candidates = [n.value for b in facts.blocks for n in b.numbers if n.unit in units]
    tolerance = 0.05 if unit == "%" else 0.01
    return any(abs(abs(value) - c) <= tolerance for c in candidates)


def _mentioned(number: FactNumber, compact: str) -> bool:
    forms = {number.display, f"{number.value:.2f}", f"{number.value:.1f}"}
    if number.unit == "%":
        forms.add(f"{number.value:g}%")
    return any(form in compact for form in forms)


def validate_explanation(text: str, facts: ExplanationFacts) -> list[str]:
    if not text.strip():
        return ["解释为空"]
    errors: list[str] = []
    compact = text.replace(",", "")
    if facts.status == ProductStatus.NEED_INFO:
        if "风险等级" in text:
            errors.append("信息不足时不能给出风险等级")
    elif facts.risk_label and not _states_level(text, facts.risk_label):
        errors.append(f"缺少“风险等级：{facts.risk_label}”")
    for label in facts.hit_labels:
        if label not in text:
            errors.append(f"缺少命中特征：{label}")
    for phrase in facts.required_phrases:
        if phrase not in text:
            errors.append(f"缺少必需表述：{phrase}")
    for block in facts.blocks:
        for number in block.numbers:
            if number.must_mention and not _mentioned(number, compact):
                errors.append(f"缺少数值：{number.label} {number.display}")
    if facts.status == ProductStatus.SAFETY_CONFIRM:
        first = text.strip().splitlines()[0]
        if not any(word in first for word in _STOP):
            errors.append("第一句没有叫用户停止操作")
        if not any(p in text for p in _NO_EXECUTE):
            errors.append("未说明不能代为执行或确认")
    for word in _FORBIDDEN:
        if word in text:
            errors.append(f"出现禁用表述：{word}")
    if "F6" in text or "F5" in text:
        errors.append("出现内部编号")
    for match in _AMOUNT.finditer(compact):
        if not _known(float(match.group(1)), match.group(2), facts):
            errors.append(f"出现 facts 之外的数值：{match.group(0)}")
    return errors


def render_fallback(facts: ExplanationFacts) -> str:
    lines: list[str] = []
    for block in facts.blocks:
        if block.key not in ("closing", "notes"):
            lines.extend(block.lines)
    lines.extend(line for b in facts.blocks if b.key == "closing" for line in b.lines)
    text = "\n".join(lines)
    for phrase in facts.required_phrases:
        if phrase not in text:
            text += f"\n{phrase}。"
    return text
