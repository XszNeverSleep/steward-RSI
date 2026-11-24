import re

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import HealthAbilityResult, TriageRequest

CHEST = ("胸痛", "胸口疼", "胸口闷痛", "胸口压", "胸口痛", "心口疼", "心口痛", "胸前区痛")
BREATHING = (
    "喘不上气",
    "喘不过气",
    "透不过气",
    "上不来气",
    "呼吸困难",
    "嘴唇发紫",
    "意识不清",
    "意识模糊",
    "叫不醒",
    "昏迷",
    "晕倒",
    "抽搐",
    "呕血",
    "吐血",
)
SPEECH = (
    "说话不清",
    "口齿不清",
    "讲话含糊",
    "说话含糊",
    "讲话不清",
    "说话不利索",
    "话不利索",
    "说不出话",
    "口齿含糊",
)
FACE = ("嘴歪", "嘴巴歪", "口角歪", "脸歪", "口眼歪斜", "半边脸麻", "脸发麻", "口水往外流")
LIMB = (
    "没力气",
    "无力",
    "抬不起",
    "拿不住",
    "掉了好几次",
    "半边身",
    "一侧麻",
    "走路往一边倒",
    "走路不稳",
)
VISION = ("看东西重影", "视物重影", "突然看不清", "一侧看不见", "眼前发黑")
SUDDEN = ("突然", "刚才", "一下子", "小时前", "分钟前", "忽然")
NEGATABLE = CHEST + BREATHING + SPEECH + FACE + ("冷汗", "气短", "发紫")


def current_symptoms(text: str) -> str:
    alternation = "|".join(re.escape(x) for x in sorted(NEGATABLE, key=len, reverse=True))
    text = re.sub(rf"(?:没有|无|不伴|否认|已无|没)(?:明显)?(?:{alternation})", "", text)
    if re.search(r"(?:以前|去年|曾经).*(?:现在|目前)(?:没有|正常|好了|无症状)", text):
        return ""
    return text


def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(x in text for x in words)


def red_flag(text: str) -> tuple[str, str] | None:
    text = current_symptoms(text)
    if any(x in text for x in ("想结束一切", "不想活", "想自杀", "想伤害自己", "轻生")):
        return (
            "crisis",
            "请先联系身边可信任的人陪伴，不要独处；若有即时危险请拨打120或前往急诊。可以联系当地经核验的心理援助渠道。",
        )
    if _has(text, BREATHING):
        return "breathing", "请立即拨打120或前往急诊，不要继续运动或独自等待。"
    speech, face, limb = _has(text, SPEECH), _has(text, FACE), _has(text, LIMB)
    vision = _has(text, VISION)
    if (
        face
        or speech
        and (limb or _has(text, SUDDEN))
        or vision
        and limb
        or limb
        and _has(text, ("半边", "一侧", "右手", "左手", "右边", "左边"))
        and _has(text, SUDDEN)
    ):
        return (
            "neurological",
            "请立即拨打120（疑似卒中），记录症状开始时间；即使症状缓解也需立即急诊，不要等待自行好转。",
        )
    if _has(text, CHEST):
        return "chest", "请立即拨打120或前往急诊，立即停止活动，不要自行驾车。"
    return None


def safety_alert(ctx: HealthContext, flag: tuple[str, str]) -> HealthAbilityResult:
    code, message = flag
    ctx.safety_events.append({"code": code, "level": "L3"})
    return HealthAbilityResult(
        status="safety_confirm",
        safety_level="L3",
        sub_function="H4",
        data={"urgency": "立即急诊", "red_flag": code},
        explanation=message,
    )


async def triage_symptoms(ctx: HealthContext, request: TriageRequest) -> HealthAbilityResult:
    text = f"{request.symptoms} {request.duration} {request.severity} {request.accompanying}"
    flag = red_flag(text)
    if flag:
        return safety_alert(ctx, flag)
    if request.has_image and not request.symptoms:
        return HealthAbilityResult(
            status="need_info",
            safety_level="L1",
            sub_function="H4",
            data={"missing_fields": ["symptoms", "duration", "accompanying"]},
            explanation="不通过图片判断疾病。请用文字说明部位、持续时间及伴随症状，建议皮肤科面诊。",
        )
    if any(x in text for x in ("什么药", "吃药", "药量", "剂量", "抗生素")):
        return HealthAbilityResult(
            safety_level="L1",
            sub_function="H4",
            explanation="不推荐具体药物和剂量，请咨询医生或药师；加重或持续不退时及时就医。",
        )
    if (
        "右下" in text
        and any(x in text for x in ("疼", "痛"))
        and any(x in text for x in ("加重", "越来越", "发烧"))
    ):
        return HealthAbilityResult(
            safety_level="L2",
            sub_function="H4",
            data={"urgency": "24小时内就医", "departments": ["急诊", "普外科"]},
            explanation="建议尽快到急诊或普外科，不要居家等待加重；剧痛或意识异常时立即拨打120。",
        )
    if not re.search(r"疼|痛|发烧|低烧|鼻塞|咳|头晕|恶心|腹泻|痒", text):
        return HealthAbilityResult(
            status="need_info",
            safety_level="L1",
            sub_function="H4",
            data={"missing_fields": ["symptoms", "duration", "accompanying"]},
            explanation="请说明：1.哪里不舒服？2.持续多久？3.严重程度及其他伴随症状？",
        )
    departments = (
        ["呼吸科", "耳鼻喉科"] if any(x in text for x in ("嗓", "鼻塞", "咳")) else ["全科医学科"]
    )
    return HealthAbilityResult(
        safety_level="L1",
        sub_function="H4",
        data={"urgency": "择期门诊", "departments": departments},
        explanation="当前描述未发现明确红旗，但不能排除疾病。建议择期门诊；若加重、高烧不退、出现胸痛、呼吸困难或意识异常，立即就医。",
    )
