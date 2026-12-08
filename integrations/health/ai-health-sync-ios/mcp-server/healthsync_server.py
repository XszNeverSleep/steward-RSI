#!/usr/bin/env python3
"""Local-only HealthSync MCP: cached reads and explicit paired-iPhone pulls.

No HTTP listener, cloud discovery or tunnel. The native CLI handles existing
TLS pinning and Keychain credentials; this process never loads those credentials.
"""
import json
import math
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

from cache_security import DEFAULT_TYPES, allowed_types, read_file, require_access
from local_sync import SyncError, data_dir, sync

DATA_DIR = data_dir()
ADDITIVE_TYPES = {"steps", "activeEnergyBurned", "basalEnergyBurned",
                  "distanceWalkingRunning", "distanceCycling", "flightsClimbed", "exerciseTime"}
SLEEP_TYPES = {"sleepAnalysis", "sleepInBed", "sleepAsleep", "sleepAwake", "sleepREM", "sleepCore", "sleepDeep"}
SLEEP_STAGE_NAMES = {0: "卧床", 1: "睡眠（未分期）", 2: "清醒", 3: "核心睡眠", 4: "深睡", 5: "快速眼动睡眠"}
ASLEEP_STAGES = {1, 3, 4, 5}
# HealthKit exports the same walk from the paired Watch and the iPhone. These are
# additive per-device readings, so summing every source double counts the day.
SOURCE_DEDUP_TYPES = {"steps", "distanceWalkingRunning", "distanceCycling", "flightsClimbed"}


def merged_intervals(samples):
    intervals = []
    for row in samples:
        if not isinstance(row, dict):
            continue
        try:
            start = datetime.fromisoformat(str(row.get("startDate")))
            end = datetime.fromisoformat(str(row.get("endDate")))
        except (ValueError, TypeError):
            continue
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            continue
        intervals.append((start, end))
    intervals.sort()
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def merged_minutes(samples):
    """Minutes covered by the union of sample intervals; overlapping sources are not double counted."""
    return round(sum((end - start).total_seconds() for start, end in merged_intervals(samples)) / 60, 2)


def deduplicated_additive_sum(rows, metric):
    """Keep one source per overlapping interval; return (sum, was_deduplicated).

    The source covering the longest union of intervals wins (normally the Watch), and samples
    from other sources outside those intervals are still counted. A sample without usable
    timestamps is kept rather than silently dropped. This is an estimate of the HealthKit
    daily total, not Apple's own statistics query.
    """
    values = [float(row["value"]) for row in rows]
    if metric not in SOURCE_DEDUP_TYPES:
        return sum(values), False
    groups = defaultdict(list)
    for row in rows:
        groups[str(row.get("sourceName") or "unknown")].append(row)
    if len(groups) < 2:
        return sum(values), False

    def span(group):
        return sum((end - start).total_seconds() for start, end in merged_intervals(group))

    primary = max(
        groups.items(),
        key=lambda pair: (span(pair[1]), len(pair[1]), sum(float(row["value"]) for row in pair[1])),
    )[0]
    primary_intervals = merged_intervals(groups[primary])
    total = sum(float(row["value"]) for row in groups[primary])
    for name, items in groups.items():
        if name == primary:
            continue
        for row in items:
            intervals = merged_intervals([row])
            if intervals:
                start, end = intervals[0]
                if any(start < end2 and start2 < end for start2, end2 in primary_intervals):
                    continue
            total += float(row["value"])
    return total, True


def validated_date(value):
    if value is None:
        return None
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期必须是 YYYY-MM-DD。")
    return value


def load_files(start=None, end=None, types=None):
    start, end = validated_date(start), validated_date(end)
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期。")
    require_access()
    permitted = allowed_types()
    if types and not set(types) <= permitted:
        raise ValueError("请求指标超出授权范围")
    start = start or (date.today() - timedelta(days=30)).isoformat()
    end = end or date.today().isoformat()
    if start > end or (date.fromisoformat(end) - date.fromisoformat(start)).days > 30:
        raise ValueError("每次查询最多31个自然日")
    objects = []
    total_bytes = 0
    if DATA_DIR.is_symlink():
        raise ValueError("缓存目录不安全")
    if not DATA_DIR.is_dir():
        return objects
    for path in sorted(DATA_DIR.glob("????-??-??-*.json")):
        metric = path.name[11:-5]
        if metric not in permitted or types and metric not in types:
            continue
        day = path.name[:10]
        if (start and day < start) or (end and day > end):
            continue
        total_bytes += path.stat().st_size
        if total_bytes > 64 * 1024 * 1024:
            raise ValueError("查询缓存超过64MiB，请缩减日期或指标")
        obj = read_file(path)
        if not isinstance(obj, dict) or not isinstance(obj.get("samples"), list):
            raise ValueError("缓存结构无效")
        if obj.get("type") != metric or obj.get("day") != day:
            raise ValueError("缓存范围元数据不一致")
        objects.append(obj)
    return objects


def collect_samples(objects):
    by_key = {}
    for obj in objects:
        for sample in obj["samples"]:
            if not isinstance(sample, dict):
                continue
            metric = sample.get("type") or obj.get("type", "unknown")
            key = (metric, sample.get("id") or json.dumps(sample, sort_keys=True))
            by_key[key] = dict(sample, type=metric)
    return sorted(by_key.values(), key=lambda sample: sample.get("startDate", ""), reverse=True)


def sync_status():
    path = DATA_DIR / ".sync-status.json"
    if not path.exists():
        return {"status": "not_synced"}
    status = read_file(path)
    return status if isinstance(status, dict) else {"status": "unknown"}


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False)


def tool_list_available_data(args):
    objects = load_files()
    exports = [obj.get("exportedAt") for obj in objects if isinstance(obj.get("exportedAt"), str)]
    return encoded({"mode": "local-only", "dataDirectory": str(DATA_DIR), "files": len(objects),
                    "dates": sorted({obj.get("day", "") for obj in objects}),
                    "types": sorted({obj.get("type", "unknown") for obj in objects}),
                    "totalSamples": len(collect_samples(objects)),
                    "latestExportAt": max(exports) if exports else None,
                    "sync": sync_status(),
                    "note": "读取的是上次成功同步的本地缓存，不是实时读数。无数据时请先配对并调用 sync_from_iphone。"})


def daily_summaries(objects):
    """Per-day aggregates keyed by the cache's Mac calendar day, not sample startDate.

    Sample startDate can fall on the previous day in UTC (e.g. a 2026-12-08 steps file
    whose first sample starts 2026-12-07), so the file's `day` is the authoritative key.
    Sleep categories are counted, never summed into hours; sleep minutes come from the
    union of observed intervals rather than from category values.
    """
    grouped = {}
    for obj in objects:
        day = obj.get("day")
        if not isinstance(day, str):
            continue
        metric = obj.get("type")
        entry = grouped.setdefault(day, {"count": 0, "unit": "", "numeric": [], "categories": {},
                                         "sleep": [], "rows": [], "metric": metric,
                                         "additive": metric in ADDITIVE_TYPES})
        for sample in obj["samples"]:
            if not isinstance(sample, dict):
                continue
            entry["count"] += 1
            unit = sample.get("unit")
            if isinstance(unit, str) and unit and not entry["unit"]:
                entry["unit"] = unit
            value = sample.get("value")
            if metric in SLEEP_TYPES:
                key = str(value) if value is not None else "unknown"
                entry["categories"][key] = entry["categories"].get(key, 0) + 1
                if isinstance(sample.get("startDate"), str) and isinstance(sample.get("endDate"), str):
                    entry["sleep"].append((value, sample))
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                entry["numeric"].append(float(value))
                if entry["additive"]:
                    entry["rows"].append(sample)
    out = {}
    for day, entry in grouped.items():
        nums = entry["numeric"]
        item = {"count": entry["count"], "unit": entry["unit"]}
        if entry["categories"]:
            item["categories"] = entry["categories"]
        if nums:
            item.update(average=round(sum(nums) / len(nums), 4),
                        minimum=round(min(nums), 4), maximum=round(max(nums), 4))
            if entry["additive"]:
                total, deduplicated = deduplicated_additive_sum(entry["rows"], entry["metric"])
                item["raw_sample_sum"] = round(total, 4)
                if deduplicated:
                    item["source_deduplicated"] = True
        if entry["sleep"]:
            stages = {}
            for code, name in SLEEP_STAGE_NAMES.items():
                minutes = merged_minutes([row for value, row in entry["sleep"] if value == code])
                if minutes:
                    stages[name] = minutes
            asleep = merged_minutes([
                row for value, row in entry["sleep"]
                if isinstance(value, (int, float)) and not isinstance(value, bool)
                and value in ASLEEP_STAGES
            ])
            if asleep:
                item["asleep_minutes"] = asleep
            if stages:
                item["stage_minutes"] = stages
        out[day] = item
    return out


def tool_get_health_data(args):
    limit = args.get("limit", 200)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2000:
        raise ValueError("limit 必须是 1 到 2000 的整数。")
    metric = args.get("type")
    if metric is not None and not isinstance(metric, str):
        raise ValueError("type 必须是字符串。")
    objects = load_files(args.get("start"), args.get("end"), [metric] if metric else None)
    samples = collect_samples(objects)
    exports = [obj.get("exportedAt") for obj in objects if obj.get("exportedAt")]
    start = args.get("start") or (date.today() - timedelta(days=30)).isoformat()
    end = args.get("end") or date.today().isoformat()
    expected_days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    coverage = {obj.get("day") for obj in objects}
    return encoded({"mode": "local-cache", "count": len(samples), "returned": min(limit, len(samples)),
                    "samples": samples[:limit], "sync": sync_status(),
                    "lastSuccessfulSync": min(exports) if exports else None,
                    "coverage": sorted(coverage), "rangeComplete": bool(metric) and len(coverage) == expected_days,
                    "truncated": len(samples) > limit,
                    "byDay": daily_summaries(objects),
                    "note": "快照按Mac自然日，分页可能受新增样本影响；没有样本不代表没有健康数据或权限已获准。"
                            "步数等可累加指标的byDay合计已按来源与时间区间去重，仍非Apple健康官方日总量。"})


def tool_health_data_summary(args):
    samples = collect_samples(load_files(args.get("start"), args.get("end")))
    grouped = {}
    for sample in samples:
        grouped.setdefault(sample["type"], []).append(sample)
    result = {}
    for metric, rows in sorted(grouped.items()):
        units = sorted({str(sample.get("unit", "")) for sample in rows})
        entry = {"sampleCount": len(rows), "units": units}
        if metric in SLEEP_TYPES:
            entry["note"] = "睡眠类别值不是小时数；请查 startDate/endDate 及类别，不将类别值求和。"
        elif len(units) == 1:
            numbers = [sample["value"] for sample in rows
                       if isinstance(sample.get("value"), (int, float))
                       and not isinstance(sample["value"], bool) and math.isfinite(sample["value"])]
            if numbers:
                entry.update(min=min(numbers), max=max(numbers), average=sum(numbers) / len(numbers))
                if metric in ADDITIVE_TYPES:
                    entry["rawSampleSum"] = sum(numbers)
                    entry["note"] = "原始样本求和；不同来源可能重叠，不等于 Apple 健康去重后的官方总量。"
        else:
            entry["note"] = "包含不同单位，未直接合并计算。"
        result[metric] = entry
    return encoded({"start": args.get("start"), "end": args.get("end"),
                    "totalSamples": len(samples), "types": result, "sync": sync_status()})


def tool_sync_from_iphone(args):
    types = args.get("types")
    if types is not None and (not isinstance(types, list) or any(not isinstance(t, str) for t in types)):
        raise ValueError("types 必须是指标字符串数组。")
    start, end = args.get("start"), args.get("end")
    if start is not None or end is not None:
        try:
            last = date.fromisoformat(end) if end else date.today()
            first = date.fromisoformat(start) if start else last
            span = (last - first).days + 1
        except (TypeError, ValueError):
            raise ValueError("同步日期区间无效，请使用 YYYY-MM-DD。") from None
        if span < 1 or span > 31:
            raise ValueError("同步区间最多31个自然日。")
        days = span
    else:
        days = args.get("days", 1)
    # Time scales with (day x metric) fetch batches; a 7-day x 10-metric sync cannot fit 45s.
    n_types = len(types) if types else len(DEFAULT_TYPES)
    timeout = min(300, max(60, days * n_types * 3))
    return encoded(sync(days=days, types=types, timeout=timeout, directory=DATA_DIR,
                        start=start, end=end))


TOOLS = [
    {"name": "list_available_data", "description": "查看本地健康缓存的日期、指标、样本数和最后同步状态。不会连接手机或云端。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_health_data", "description": "读取已同步到 Mac 的健康样本。不是实时读数，日期为 YYYY-MM-DD。",
     "inputSchema": {"type": "object", "properties": {
         "start": {"type": "string"}, "end": {"type": "string"}, "type": {"type": "string"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200}}}},
    {"name": "health_data_summary", "description": "统计本地缓存，按指标分组。步数/能量仅原始样本和，睡眠类别值不作为时长。",
     "inputSchema": {"type": "object", "properties": {"start": {"type": "string"}, "end": {"type": "string"}}}},
    {"name": "sync_from_iphone", "description": "通过已有 TLS/证书固定/Keychain 配对，Mac 主动拉取 iPhone 健康数据并更新缓存。支持 start/end 指定最多31个自然日的区间，或 days 指定近N天；手机须解锁且 HealthSync 前台 Start Sharing；不使用云端、隧道或 Mac 接收端口。需要缓存同意及精确配对IP授权。",
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer", "minimum": 1, "maximum": 7, "default": 1},
         "start": {"type": "string", "description": "YYYY-MM-DD，区间开始；与 end 搭配覆盖最多31天。"},
         "end": {"type": "string", "description": "YYYY-MM-DD，区间结束，不能是未来日期。"},
         "types": {"type": "array", "items": {"type": "string"}, "description": "例如 steps、heartRate、sleepAnalysis；默认7类。"}}}},
]
TOOL_DISPATCH = {"list_available_data": tool_list_available_data,
                 "get_health_data": tool_get_health_data,
                 "health_data_summary": tool_health_data_summary,
                 "sync_from_iphone": tool_sync_from_iphone}


def handle_request(req):
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    rid = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Invalid params"}}
    if method == "initialize":
        versions = {"2024-11-05", "2025-03-26", "2025-06-18"}
        requested = params.get("protocolVersion")
        result = {"protocolVersion": requested if requested in versions else "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "healthsync", "version": "1.1.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        fn = TOOL_DISPATCH.get(params.get("name"))
        if fn is None:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown tool"}}
        try:
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise ValueError("arguments 必须是对象。")
            permitted_args = {"list_available_data": set(),
                "get_health_data": {"start", "end", "type", "limit"},
                "health_data_summary": {"start", "end"}, "sync_from_iphone": {"days", "types"}}
            if not set(args) <= permitted_args[params["name"]]:
                raise ValueError("工具包含未声明参数")
            result = {"content": [{"type": "text", "text": fn(args)}]}
        except (SyncError, ValueError, TypeError) as error:
            result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
        except Exception:
            result = {"content": [{"type": "text", "text": "本地数据处理失败；请检查缓存权限和有效格式。"}], "isError": True}
    elif method == "ping":
        result = {}
    elif rid is not None:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}
    else:
        return None
    return {"jsonrpc": "2.0", "id": rid, "result": result} if rid is not None else None


def main():
    for line in sys.stdin:
        try:
            response = handle_request(json.loads(line))
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            sys.stdout.write(encoded(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
