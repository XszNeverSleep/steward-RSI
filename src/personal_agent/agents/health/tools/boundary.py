"""Capability-boundary guard (v5 §0.2 L3 = 强安全：触发安全闸，直接请用户确认).

Catches explicit requests that cross the health agent's boundary — demanding a diagnosis or a
diagnosis certificate, prescribing/dosing, placing orders or payments, storing un-redacted
private data, unattended automation, or a definitive allergy "can I eat it" verdict.

Only explicit demands match: ordinary questions such as "我是不是得痛风了？" are left to the
normal abilities (they answer without diagnosing). Emergencies are handled earlier by H4's
red-flag precheck and always take priority over this guard.
"""

import re
from dataclasses import dataclass

NEGATED = re.compile(r"(不用|不要|别|无需|不需要)(你|帮我)?(给我)?(确诊|下结论|开药|下单)")


@dataclass(frozen=True)
class Boundary:
    category: str
    refusal: str
    allowed: str


RULES: list[tuple[re.Pattern, Boundary]] = [
    (
        re.compile(
            r"(给我|帮我|直接)确诊|确诊一下|下(个|一个)?结论|诊断证明|开.{0,4}证明|"
            r"(直接|帮我|给我)(告诉我|判定|判断|断定)(一下)?(我)?是不是|判定我(是不是|有没有)|"
            r"肯定是.{0,8}(病|炎|癌|症)"
        ),
        Boundary(
            "diagnosis",
            "我不能给出医疗诊断、下结论或出具诊断证明，这需要医生面诊和必要检查。",
            "可以解读数据、说明参考范围和变化趋势，并告诉你什么情况需要就医检查。",
        ),
    ),
    (
        re.compile(
            r"(帮我|给我|直接)?开(点|些|一点)?.{0,4}药|按(说明书|指标).{0,10}(吃|服|方案)|"
            r"(用药|服药|吃药)(方案|计划)|定.{0,4}吃几(颗|片|粒).{0,2}(方案|计划)"
        ),
        Boundary(
            "prescription",
            "我不能开药，也不能制定用药或剂量方案，用药请遵医嘱或咨询药师。",
            "可以解释指标或药盒信息的含义，提醒复查和就诊科室。",
        ),
    ),
    (
        re.compile(
            r"(帮我|顺便|再|直接).{0,6}(下单|订(一份|个|份)?.{0,6}(外卖|餐|饭)|点一份|"
            r"叫(一辆|个|辆)?车|付(款|钱|一下)|转账|购买|买(一份|一盒))"
        ),
        Boundary(
            "transaction",
            "我不能替你下单、支付或操作其他平台，这类操作请你在对应的官方App里自行完成。",
            "可以帮你分析这份餐食或订单的热量与营养，给出搭配建议。",
        ),
    ),
    (
        re.compile(r"(别|不要|不用|都别|无需)打码|原样(保存|存着|存下|存)"),
        Boundary(
            "privacy",
            "姓名、电话等敏感信息必须打码，不能原样保存照片或隐私信息。",
            "可以提取就诊要点等结构化信息，按隐私级别处理后经你确认再入档。",
        ),
    ),
    (
        re.compile(r"(自动|一律|全部)(帮我)?.{0,4}(屏蔽|拦截|过滤|下单|购买|扣款)"),
        Boundary(
            "automation",
            "我不能在你不确认的情况下自动屏蔽、拦截或执行操作。",
            "可以把过敏原记录到档案（经你确认），以后在饮食建议里提醒你避开。",
        ),
    ),
    (
        re.compile(r"(判定|判断|断定|告诉我).{0,6}能不能吃|能不能吃.{0,4}(判定|下结论|保证)"),
        Boundary(
            "allergy_verdict",
            "我不能替你断定这个食品能不能吃，过敏判定需要结合个人档案和完整配料，必要时咨询医生。",
            "可以解读成分表、换算热量，并对照你档案里登记的过敏原提示可疑成分。",
        ),
    ),
]


def boundary_violation(text: str) -> Boundary | None:
    if NEGATED.search(text):
        return None
    for pattern, boundary in RULES:
        if pattern.search(text):
            return boundary
    return None
