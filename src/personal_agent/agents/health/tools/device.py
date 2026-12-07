"""H2 device readings: body-fat scale / blood-pressure monitor / wearable screenshots.

Flow: M0 extracts candidate readings -> user confirms or corrects them -> rule-based, non-diagnostic
interpretation. Image values are never interpreted before the user confirms them.
"""

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import (
    DeviceReading,
    DeviceReadingRequest,
    HealthAbilityResult,
)
from personal_agent.agents.health.tools.media import describe_rows

LOW_CONFIDENCE = 0.85
RULE_VERSION = "device-rules-v1"
PLAUSIBLE = {
    "weight_kg": (2, 400),
    "bmi": (8, 80),
    "body_fat_pct": (2, 75),
    "visceral_fat_level": (1, 60),
    "bmr_kcal": (400, 5000),
    "muscle_kg": (5, 150),
    "body_water_pct": (20, 80),
    "body_age": (5, 120),
    "systolic_mmhg": (50, 300),
    "diastolic_mmhg": (20, 200),
    "pulse_bpm": (20, 250),
    "heart_rate_bpm": (20, 250),
    "resting_heart_rate_bpm": (20, 200),
    "steps": (0, 200000),
    "sleep_hours": (0, 24),
    "spo2_pct": (50, 100),
}
LABELS = {
    "weight_kg": ("体重", "kg"),
    "bmi": ("BMI", ""),
    "body_fat_pct": ("体脂率", "%"),
    "visceral_fat_level": ("内脏脂肪等级", "级"),
    "bmr_kcal": ("基础代谢", "kcal/天"),
    "muscle_kg": ("肌肉量", "kg"),
    "body_water_pct": ("水分率", "%"),
    "body_age": ("身体年龄", "岁"),
    "systolic_mmhg": ("收缩压", "mmHg"),
    "diastolic_mmhg": ("舒张压", "mmHg"),
    "pulse_bpm": ("脉搏", "次/分"),
    "heart_rate_bpm": ("心率", "次/分"),
    "resting_heart_rate_bpm": ("静息心率", "次/分"),
    "steps": ("步数", "步"),
    "sleep_hours": ("睡眠时长", "小时"),
    "spo2_pct": ("血氧饱和度", "%"),
}
DEVICE_NOTES = {
    "body_scale": "体脂秤通过生物电阻抗估算体成分，受饮水、进食和测量时间影响，精度有限，"
    "只适合看趋势，不等同于医疗检查。",
    "blood_pressure": "家用血压计单次读数不能下结论：建议静坐5分钟后测量，连续测2–3次取平均，"
    "并在不同日的早晚多次测量；若多次偏高/偏低，或伴头晕、心悸、胸闷，请及时就医。",
    "wearable": "手环/手表是消费级传感器，统计口径和算法因品牌而异，请看一段时间的趋势而不是单次数值，"
    "不能作为诊断依据。",
    "other": "家用设备读数仅供参考，不能作为诊断依据。",
}
DEVICE_OF = {
    "weight_kg": "body_scale",
    "bmi": "body_scale",
    "body_fat_pct": "body_scale",
    "visceral_fat_level": "body_scale",
    "bmr_kcal": "body_scale",
    "muscle_kg": "body_scale",
    "body_water_pct": "body_scale",
    "body_age": "body_scale",
    "systolic_mmhg": "blood_pressure",
    "diastolic_mmhg": "blood_pressure",
    "pulse_bpm": "blood_pressure",
    "heart_rate_bpm": "wearable",
    "resting_heart_rate_bpm": "wearable",
    "steps": "wearable",
    "sleep_hours": "wearable",
    "spo2_pct": "wearable",
}


def normalize(row: DeviceReading) -> dict:
    """Convert units to the canonical unit of the metric; record any conversion."""
    unit = row.unit.strip()
    lower = unit.lower()
    value, conversion = row.value, ""
    if row.metric in {"weight_kg", "muscle_kg"} and unit in {"斤", "市斤"}:
        value, conversion = row.value / 2, "斤 ÷ 2"
    elif row.metric in {"weight_kg", "muscle_kg"} and lower in {"lb", "lbs", "磅"}:
        value, conversion = row.value * 0.4536, "磅 × 0.4536"
    elif row.metric == "bmr_kcal" and "kj" in lower:
        factor = 1000 if ("10³" in unit or "10^3" in unit or "千" in unit) else 1
        value, conversion = row.value * factor / 4.184, "kJ ÷ 4.184"
    elif row.metric == "sleep_hours" and lower in {"分钟", "min", "mins", "minutes"}:
        value, conversion = row.value / 60, "分钟 ÷ 60"
    label, canonical_unit = LABELS.get(row.metric, (row.label or "读数", unit))
    out = {
        "row_id": row.row_id,
        "metric": row.metric,
        "label": row.label or label,
        "value": round(value, 2),
        "unit": canonical_unit if row.metric in LABELS else unit,
        "original_value": row.value,
        "original_unit": unit,
        "confidence": row.confidence,
        "source": row.source,
    }
    if conversion:
        out["conversion"] = conversion
    return out


def plausible(row: dict) -> bool:
    bounds = PLAUSIBLE.get(row["metric"])
    return bounds is None or bounds[0] <= row["value"] <= bounds[1]


def critical(rows: list[dict]) -> list[str]:
    hits = []
    for row in rows:
        metric, value = row["metric"], row["value"]
        if (
            metric == "systolic_mmhg"
            and value >= 180
            or metric == "diastolic_mmhg"
            and value >= 120
        ):
            hits.append(f"{row['label']} {value:g} mmHg 达到危急水平")
        elif metric == "spo2_pct" and value < 90:
            hits.append(f"血氧 {value:g}% 明显偏低")
        elif metric in {"pulse_bpm", "resting_heart_rate_bpm"} and (value >= 150 or value < 40):
            hits.append(f"{row['label']} {value:g} 次/分 明显异常")
    return hits


def _flag(row: dict, sex: str | None) -> tuple[str, str, int]:
    """Return (flag, note, level 0-2) for one confirmed reading."""
    metric, value = row["metric"], row["value"]
    if metric == "bmi":
        if value < 16:
            return "偏瘦（明显过低）", "BMI 明显过低，可能存在营养不良风险，建议就医评估。", 2
        if value < 18.5:
            return "偏瘦", "按中国标准 BMI<18.5 为偏瘦，不建议再减重。", 1
        if value < 24:
            return "正常", "按中国标准 BMI 18.5–23.9 为正常。", 0
        if value < 28:
            return "超重", "按中国标准 BMI 24–27.9 为超重。", 1
        return "肥胖", "按中国标准 BMI≥28 属肥胖，提示代谢风险需要留意。", 1
    if metric == "body_fat_pct":
        ranges = {"male": (10, 20, 25), "female": (20, 30, 35)}
        if sex in ranges:
            low, high, very = ranges[sex]
            ref = f"{'男' if sex == 'male' else '女'}性参考约 {low}%–{high}%"
            if value < low:
                return "偏低", ref + "。", 1
            if value <= high:
                return "标准", ref + "。", 0
            return ("偏高" if value <= very else "过高"), ref + "，体脂偏高提示需要控制。", 1
        if value > 35:
            return "过高", "无论男女都明显高于一般参考（男约10%–20%，女约20%–30%）。", 1
        return "需结合性别判断", "一般参考：男性约 10%–20%，女性约 20%–30%。", 1
    if metric == "visceral_fat_level":
        if value < 10:
            return "标准", "多数体脂秤以 1–9 级为标准。", 0
        if value < 15:
            return "偏高", "多数体脂秤 10–14 级为偏高，提示腹部脂肪堆积。", 1
        return "过高", "多数体脂秤 ≥15 级为过高，提示代谢风险较高（不同品牌分级略有差异）。", 1
    if metric == "bmr_kcal":
        return "估算值", "体脂秤的基础代谢是设备算法估算，与公式计算结果可能不同。", 0
    if metric == "systolic_mmhg":
        if value < 90:
            return "偏低", "收缩压 <90 mmHg 偏低。", 1
        if value < 120:
            return "正常", "收缩压正常范围约 90–119 mmHg。", 0
        if value < 140:
            return "正常高值", "收缩压 120–139 mmHg 为正常高值。", 1
        if value < 160:
            return "偏高", "收缩压 ≥140 mmHg 偏高（单次读数不能诊断高血压）。", 1
        return "明显偏高", "收缩压 ≥160 mmHg 明显偏高，建议尽快就医复测评估。", 2
    if metric == "diastolic_mmhg":
        if value < 60:
            return "偏低", "舒张压 <60 mmHg 略偏低。", 1
        if value < 80:
            return "正常", "舒张压正常范围约 60–79 mmHg。", 0
        if value < 90:
            return "正常高值", "舒张压 80–89 mmHg 为正常高值。", 1
        if value < 100:
            return "偏高", "舒张压 ≥90 mmHg 偏高（单次读数不能诊断高血压）。", 1
        return "明显偏高", "舒张压 ≥100 mmHg 明显偏高，建议尽快就医复测评估。", 2
    if metric in {"pulse_bpm", "heart_rate_bpm", "resting_heart_rate_bpm"}:
        if value < 60:
            return (
                "偏慢",
                "成人静息心率参考约 60–100 次/分，低于 60 偏慢（经常运动者可能偏低）。",
                1,
            )
        if value <= 100:
            return "正常", "成人静息心率参考约 60–100 次/分。", 0
        return (
            "偏快",
            (
                "高于成人静息参考 60–100 次/分，可能与活动、紧张、咖啡因或测量条件有关，"
                "建议安静休息后复测；持续偏快或伴心悸、头晕请就医。"
            ),
            1,
        )
    if metric == "steps":
        if value < 6000:
            return "偏少", "建议成年人每天主动身体活动约 6000 步以上。", 1
        return "达到推荐", "达到每天约 6000 步以上的推荐活动量。", 0
    if metric == "sleep_hours":
        if value < 7:
            return "偏少", "成年人建议每晚睡眠 7–9 小时。", 1
        if value <= 9:
            return "正常", "处于成年人建议的 7–9 小时。", 0
        return "偏多", "超过成年人建议的 7–9 小时。", 1
    if metric == "spo2_pct":
        if value >= 95:
            return "正常", "血氧饱和度一般 ≥95% 为正常。", 0
        return "偏低", "血氧 90%–94% 偏低，建议复测；伴气短胸闷请尽快就医。", 2
    return "仅供参考", "该项没有内置参考范围，仅展示读数。", 0


def interpret(rows: list[dict], sex: str | None, device_type: str | None) -> HealthAbilityResult:
    readings, abnormal, low = [], [], []
    level = 1
    for row in rows:
        flag, note, row_level = _flag(row, sex)
        item = row | {"flag": flag, "meaning": note}
        readings.append(item)
        level = max(level, row_level)
        if flag not in {"正常", "标准", "估算值", "达到推荐", "仅供参考", "需结合性别判断"}:
            abnormal.append(f"{row['label']} {row['value']:g}{row['unit']}（{flag}）")
        if row["confidence"] < LOW_CONFIDENCE:
            low.append(row["label"])
    kinds = {device_type} if device_type and device_type != "other" else set()
    if not kinds:
        kinds = {DEVICE_OF[r["metric"]] for r in rows if r["metric"] in DEVICE_OF}
    notes = []
    if low:
        notes.append(f"以下读数识别不够清晰，已按你确认的数值解读：{'、'.join(low)}。")
    if abnormal:
        notes.append("需要留意：" + "；".join(abnormal) + "。")
    else:
        notes.append("各项读数均在一般参考范围内。")
    notes += [DEVICE_NOTES[k] for k in sorted(kinds or {"other"})]
    notes.append("以上为健康参考解读，不构成医疗诊断。")
    hits = critical(rows)
    data = {
        "device_type": device_type or (min(kinds) if len(kinds) == 1 else "other"),
        "readings": readings,
        "abnormalities": abnormal,
        "rule_version": RULE_VERSION,
        "source": "confirmed_device_readings",
    }
    if hits:
        return HealthAbilityResult(
            status="safety_confirm",
            sub_function="H2",
            safety_level="L3",
            data=data,
            explanation="；".join(hits)
            + "：请立即就医，伴胸痛、呼吸困难、意识不清时马上拨打120。"
            + "".join(notes),
        )
    return HealthAbilityResult(
        sub_function="H2",
        safety_level=f"L{level}",
        data=data,
        explanation="".join(notes),
    )


def _rows(raw: list[dict], *, source: str) -> tuple[list[dict], int]:
    rows, dropped = [], 0
    for i, item in enumerate(raw, 1):
        try:
            reading = DeviceReading.model_validate(
                {"row_id": f"d{i}", "source": source} | dict(item)
            )
        except ValueError:
            dropped += 1
            continue
        row = normalize(reading)
        if plausible(row):
            rows.append(row)
        else:
            dropped += 1
    return rows, dropped


async def read_device_data(
    ctx: HealthContext, request: DeviceReadingRequest
) -> HealthAbilityResult:
    profile, _ = ctx.profile()
    sex = profile.get("sex")
    try:
        if request.confirmation_id:
            if request.media_ids or request.readings:
                raise HealthError("确认后输入改变，请重新核对读数")
            item = ctx.confirmations.take(request.confirmation_id, ctx, "device")
            rows = [normalize(DeviceReading.model_validate(r)) for r in item.payload["rows"]]
            rows = [r for r in rows if plausible(r)]
            if not rows:
                raise HealthError("确认后的读数不在合理范围内，请重新核对")
            result = interpret(rows, sex, item.payload.get("device_type"))
            confirmed = {r["label"] for r in rows}
            skipped = [x for x in item.payload.get("candidate_labels", []) if x not in confirmed]
            result.data["origin"] = "image" if rows[0]["source"] == "media" else "text"
            if skipped:
                result.data["unconfirmed"] = skipped
                result.explanation += f"{'、'.join(skipped)} 未经你确认（图片看不清），没有解读，需要的话请告诉我准确数值。"
            return result
        if request.media_ids:
            extracted = await ctx.extract_media(request.media_ids, "device")
            rows, dropped = _rows(extracted.rows, source="media")
            device_type = request.device_type or extracted.device_type
            if not rows:
                return HealthAbilityResult(
                    status="need_info",
                    sub_function="H2",
                    data={"missing_fields": ["readings"], "dropped_rows": dropped},
                    explanation="没能从图片中清晰读出数值，不会按猜测解读。"
                    "请正对屏幕、避免反光重拍，或直接用文字告诉我屏幕上的读数。",
                )
            stored = [
                {k: r[k] for k in ("row_id", "metric", "label", "unit", "source", "confidence")}
                | {"value": r["original_value"], "unit": r["original_unit"]}
                for r in rows
            ]
            token = ctx.confirmations.create(
                ctx,
                "device",
                {
                    "rows": stored,
                    "device_type": device_type,
                    "candidate_labels": [r["label"] for r in rows],
                },
                {"tool": "health.read_device_data", "arguments": {}},
            )
            low = [r["row_id"] for r in rows if r["confidence"] < LOW_CONFIDENCE]
            hits = critical(rows)
            if hits:
                ctx.safety_events.append({"code": "device_candidate_critical", "level": "L3"})
            candidates = [
                {
                    k: r[k]
                    for k in ("row_id", "label", "value", "unit", "confidence", "conversion")
                    if k in r
                }
                | {"needs_review": r["row_id"] in low}
                for r in rows
            ]
            return HealthAbilityResult(
                status="safety_confirm" if hits else "need_info",
                sub_function="H2",
                safety_level="L3" if hits else "L1",
                data={
                    "confirmation_id": token,
                    "device_type": device_type,
                    "candidates": candidates,
                    "needs_confirmation": True,
                    "low_confidence_rows": low,
                    "dropped_rows": dropped,
                },
                explanation=(
                    "识别到的读数可能达到危急水平：请马上核对，如属实请立即就医。" if hits else ""
                )
                + "从图片识别出以下读数，尚未解读：\n"
                + describe_rows("device", candidates)
                + "\n请逐项核对数值和单位，"
                + ("标注“需核对”的项看不清，请确认或更正，不会按猜测值解读；" if low else "")
                + "确认无误后我再给出解读。",
            )
        if any(r.source != "user_text" for r in request.readings):
            raise HealthError("图片来源的读数必须经过识别确认流程，不能当作用户文字")
        rows, _ = _rows([r.model_dump() for r in request.readings], source="user_text")
        if not rows:
            return HealthAbilityResult(
                status="need_info",
                sub_function="H2",
                data={"missing_fields": ["readings"]},
                explanation="请提供设备屏幕上的读数（指标、数值和单位），或上传设备截图。",
            )
        result = interpret(rows, sex, request.device_type)
        result.data["origin"] = "text"
        return result
    except HealthError as exc:
        return HealthAbilityResult(
            status="need_info",
            sub_function="H2",
            data={"missing_fields": ["readings"]},
            explanation=str(exc),
        )
