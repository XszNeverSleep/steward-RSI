"""Explicitly authorized, bounded phone measurement projection for model replies."""

import math
from datetime import datetime, timedelta

MAX_RECORDS_PER_METRIC = 20
MAX_RECORDS_TOTAL = 200
UNITS = {
    "steps": {"count"},
    "heartRate": {"count/min", "bpm"},
    "restingHeartRate": {"count/min", "bpm"},
    "heartRateVariability": {"ms", "s"},
    "respiratoryRate": {"count/min", "breaths/min"},
    "sleepAnalysis": {"category"},
    "activeEnergyBurned": {"kcal"},
    "weight": {"kg"},
    "height": {"cm", "m"},
    "exerciseTime": {"min"},
}


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return None
        return parsed.isoformat()
    except ValueError:
        return None


def measurement(metric, sample):
    if not isinstance(sample, dict) or sample.get("type") != metric:
        return None
    value = sample.get("normalized_value", sample.get("value"))
    unit = sample.get("normalized_unit", sample.get("unit"))
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0 or not isinstance(unit, str)
            or unit not in UNITS.get(metric, set())):
        return None
    start, end = timestamp(sample.get("startDate")), timestamp(sample.get("endDate"))
    if not start or not end or datetime.fromisoformat(start) > datetime.fromisoformat(end):
        return None
    if metric == "sleepAnalysis" and (value != int(value) or value not in range(6)):
        return None
    return {"value": value, "unit": unit, "startDate": start, "endDate": end}


SLEEP_STAGES = {0: "卧床", 1: "睡眠（未分期）", 2: "清醒", 3: "核心睡眠", 4: "深睡", 5: "快速眼动睡眠"}


def interval_minutes(records):
    intervals = sorted((datetime.fromisoformat(row["startDate"]), datetime.fromisoformat(row["endDate"]))
                       for row in records)
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return round(sum((end - start).total_seconds() for start, end in merged) / 60, 2)


def hours_minutes(minutes: float) -> str:
    """479.55 -> "8小时0分": rounded once, so the reply never says "7小时60分"."""
    total = round(minutes)
    return f"{total // 60}小时{total % 60}分"


def sleep_summary(records):
    asleep = [row for row in records if row["value"] in {1, 3, 4, 5}]
    summary = {
        "record_count": len(records),
        "stage_minutes": {name: interval_minutes([row for row in records if row["value"] == code])
                          for code, name in SLEEP_STAGES.items()
                          if any(row["value"] == code for row in records)},
        "range_start": min(records, key=lambda row: datetime.fromisoformat(row["startDate"]))["startDate"],
        "range_end": max(records, key=lambda row: datetime.fromisoformat(row["endDate"]))["endDate"],
        "overlap_handling": "对查询记录的时间区间取并集，不重复累计重叠时长；未选择权威数据来源。",
    }
    if asleep:
        summary["asleep_minutes"] = interval_minutes(asleep)
        summary["asleep_duration"] = hours_minutes(summary["asleep_minutes"])
        groups = []
        last_end = None
        for row in sorted(asleep, key=lambda row: datetime.fromisoformat(row["startDate"])):
            start = datetime.fromisoformat(row["startDate"])
            end = datetime.fromisoformat(row["endDate"])
            if last_end is None or start - last_end > timedelta(hours=3):
                groups.append([])
            groups[-1].append(row)
            last_end = max(last_end, end) if last_end is not None else end
        periods = []
        for group in groups[-14:]:
            first = min(group, key=lambda row: datetime.fromisoformat(row["startDate"]))["startDate"]
            last = max(group, key=lambda row: datetime.fromisoformat(row["endDate"]))["endDate"]
            periods.append({
                "first_asleep_start": first,
                "last_asleep_end": last,
                "local_start": datetime.fromisoformat(first).astimezone().isoformat(),
                "local_end": datetime.fromisoformat(last).astimezone().isoformat(),
                "asleep_minutes": interval_minutes(group),
                "asleep_duration": hours_minutes(interval_minutes(group)),
                "stage_minutes": {name: interval_minutes([row for row in group if row["value"] == code])
                                  for code, name in SLEEP_STAGES.items()
                                  if any(row["value"] == code for row in group)},
            })
        summary.update(periods=periods, periods_omitted=max(0, len(groups) - 14),
                       period_gap_minutes=180,
                       time_note="设备观测到的睡眠区间边界，不等于精确入睡或醒来时刻；间隔超过3小时拆段，可能包含午睡。")
    return summary


def sleep_assessment(periods, available_days=None, missing_days=None):
    """Describe what the recorded nights look like. Descriptive only: no diagnosis, no guessed days."""
    if not isinstance(periods, list) or not periods:
        return ""
    items = []
    for period in periods[:7]:
        minutes = period.get("asleep_minutes") if isinstance(period, dict) else None
        if not isinstance(minutes, (int, float)) or minutes <= 0:
            continue
        try:
            day = datetime.fromisoformat(
                str(period.get("local_end") or period.get("last_asleep_end"))
            ).date().isoformat()
        except (ValueError, TypeError):
            day = ""
        label = ("明显偏短" if minutes < 360 else
                 "略短" if minutes < 420 else
                 "在常见的 7–9 小时区间" if minutes <= 540 else "偏长")
        text = f"{day + ' ' if day else ''}睡 {int(minutes // 60)} 小时 {round(minutes % 60):02d} 分（{label}）"
        items.append((minutes, text))
    if not items:
        return ""
    result = "从有记录的这几晚看：" + "；".join(text for _, text in items)
    if len(items) > 1 and max(x for x, _ in items) - min(x for x, _ in items) > 120:
        result += "，两晚差异较大"
    if missing_days:
        result += f"；其余 {len(missing_days)} 天没有或没取到数据，不能代表整周或长期睡眠质量"
    return result + "。"


ADDITIVE_LABELS = {
    "steps": ("步数", {"count": "步"}),
    "activeEnergyBurned": ("活动能量", {"kcal": "千卡"}),
    "exerciseTime": ("锻炼时长", {"min": "分钟"}),
}


def daily_totals_assessment(coverage_by_day, missing_days=None):
    """Describe recorded days from per-day raw-sample totals; never invent missing days."""
    if not isinstance(coverage_by_day, dict):
        return ""
    rows, peaks = [], {}
    for day in sorted(coverage_by_day):
        info = coverage_by_day[day]
        totals = info.get("totals") if isinstance(info, dict) else None
        if not isinstance(totals, dict):
            continue
        parts = []
        for metric, (label, units) in ADDITIVE_LABELS.items():
            item = totals.get(metric)
            value = item.get("value") if isinstance(item, dict) else None
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not math.isfinite(value) or value <= 0):
                continue
            unit = units.get(item.get("unit"), "") if isinstance(item.get("unit"), str) else ""
            parts.append(f"{label} {value:g}{unit}")
            if metric not in peaks or value > peaks[metric][1]:
                peaks[metric] = (day, value, label, unit)
        if parts:
            rows.append(f"{day} " + "、".join(parts))
    if not rows:
        return ""
    text = "从有记录的这些天看：" + "；".join(rows[-7:])
    if peaks:
        preferred = "steps" if "steps" in peaks else next(iter(peaks))
        day, value, label, unit = peaks[preferred]
        text += f"；其中 {day} 的{label}最高（{value:g}{unit}）"
    if missing_days:
        text += (f"；其余 {len(missing_days)} 天没有或没取到数据，"
                 "缺测不按 0 计算，不能代表整周或长期情况")
    return text + "。"


def authorized_measurements(metric, samples, remaining):
    records = [record for sample in (samples or []) if (record := measurement(metric, sample))]
    records.sort(key=lambda row: datetime.fromisoformat(row["endDate"]))
    cap = min(MAX_RECORDS_PER_METRIC, remaining)
    selected = records[-cap:] if cap else []
    payload = {
        "measurements": selected,
        "measurement_count": len(selected),
        "measurement_limit": MAX_RECORDS_PER_METRIC,
        "measurements_omitted": len(records) - len(selected),
        "invalid_measurements_omitted": len(samples or []) - len(records),
        "not_apple_official_total": True,
        "source_deduplication_complete": False,
    }
    if not records:
        payload["measurement_note"] = "没有有效测量记录，不表示测量值为0。"
        return payload
    if metric == "sleepAnalysis":
        payload["sleep_summary"] = sleep_summary(records)
        for row in selected:
            row["stage"] = SLEEP_STAGES[row["value"]]
        payload["measurement_note"] = (
            "优先用sleep_summary分析查询范围内的睡眠时长/阶段；类别值不是小时。"
            "时长已合并重叠区间，不能再把各阶段简单相加；仅单次记录不能判断长期睡眠质量。"
        )
        return payload
    units = {row["unit"] for row in records}
    if len(units) != 1:
        payload["measurement_note"] = "单位不一致，不合并统计。"
        return payload
    values = [row["value"] for row in records]
    stats = {"count": len(records), "unit": records[0]["unit"],
             "minimum": min(values), "maximum": max(values), "latest": records[-1]}
    mean = math.fsum(value / len(values) for value in values)
    if math.isfinite(mean):
        stats["mean"] = round(mean, 4)
    if metric in {"steps", "activeEnergyBurned", "exerciseTime"}:
        try:
            total = math.fsum(values)
        except OverflowError:
            total = math.inf
        if math.isfinite(total):
            stats["raw_sample_sum"] = total
        payload["measurement_note"] = "仅当前返回记录的原始合计，未做跨来源去重；不是Apple健康官方日总量。"
    else:
        payload["measurement_note"] = "仅当前返回记录的统计，不是临床诊断；采样时间与缓存同步时间不同。"
    payload["measurement_statistics"] = stats
    return payload
