import asyncio
import json
import math
import os
import re
import signal
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field, PrivateAttr, model_validator

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.daily_archive import archive_daily_phone_data
from personal_agent.agents.health.schemas import HealthAbilityResult, HealthModel

PHONE_METRICS = {
    "steps",
    "heartRate",
    "restingHeartRate",
    "heartRateVariability",
    "respiratoryRate",
    "sleepAnalysis",
    "activeEnergyBurned",
    "weight",
    "height",
    "exerciseTime",
}


PhoneMetric = Literal[
    "steps",
    "heartRate",
    "restingHeartRate",
    "heartRateVariability",
    "respiratoryRate",
    "sleepAnalysis",
    "activeEnergyBurned",
    "weight",
    "height",
    "exerciseTime",
]


class PhoneDataRequest(HealthModel):
    metrics: list[PhoneMetric] = Field(min_length=1, max_length=10)
    start: date | None = None
    end: date | None = None
    limit: int = Field(default=200, ge=1, le=1000)
    max_age_minutes: int = Field(default=1440, ge=1, le=43200)
    sync_mode: Literal["cache_only", "sync_if_stale", "sync_now"] = "cache_only"
    refresh_if_stale: bool = False
    _sleep_lookback: bool = PrivateAttr(default=False)
    _no_auto_sync: bool = PrivateAttr(default=False)
    _dates_defaulted: bool = PrivateAttr(default=False)  # no date in the request: "today" was assumed

    @model_validator(mode="after")
    def date_range(self):
        self._dates_defaulted = self.start is None and self.end is None
        self._sleep_lookback = self._dates_defaulted and "sleepAnalysis" in self.metrics
        end = self.end or date.today()
        start = self.start or end
        if start > end or (end - start).days > 30 or end > date.today():
            raise ValueError("最多查询31个自然日，不允许未来日期")
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("指标不可重复")
        if self.refresh_if_stale and self.sync_mode == "cache_only":
            self.sync_mode = "sync_if_stale"
        self.start, self.end = start, end
        return self


class PhoneSyncRequest(HealthModel):
    metrics: list[PhoneMetric] = Field(min_length=1, max_length=10)
    days: int = Field(default=1, ge=1, le=7)
    start: date | None = None
    end: date | None = None

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("指标不可重复")
        end = self.end or date.today()
        start = self.start or end
        if start > end or (end - start).days > 30 or end > date.today():
            raise ValueError("最多同步31个自然日，不允许未来日期")
        return self


class HealthDataProvider(Protocol):
    owner: str

    async def call(self, name: str, arguments: dict) -> dict: ...


SYNC_TIMEOUT_S = 300
SYNC_ERROR_HINT = {
    "timeout": "这次要同步的天数或指标太多，超过时间上限；已完成的部分保留，建议缩小日期范围或只同步所问指标。",
    "pairing": "配对地址或证书未通过校验；请确认 HealthSync 里的精确配对地址与配置一致。",
    "healthkit_permission": "手机返回了空样本；请检查 HealthKit 授权与 App 前台共享状态。",
    "unreachable": "连不上手机；请保持手机解锁、App 前台共享并检查精确配对地址。",
    "unknown": "同步未完成；请保持手机解锁、App 前台共享并检查精确配对地址。",
}


def _sync_error_kind(text: str) -> str:
    """Classify the MCP error without echoing stderr, pairing IPs or certificate details."""
    if any(word in text for word in ("超过时间上限", "超时", "timed out")):
        return "timeout"
    if any(word in text for word in ("配对", "证书", "拒绝连接公网")):
        return "pairing"
    if any(word in text for word in ("空样本", "权限撤回", "健康数据授权")):
        return "healthkit_permission"
    if any(word in text for word in ("手机取数失败", "无法连接", "连接失败")):
        return "unreachable"
    return "unknown"


def _sync_failure(exc: HealthError) -> tuple[str, str]:
    """Return (kind, human hint) so callers can report what actually went wrong."""
    match = re.search(r"（([a-z_]+)）：", str(exc))
    kind = match.group(1) if match and match.group(1) in SYNC_ERROR_HINT else "unknown"
    return kind, SYNC_ERROR_HINT[kind]


class StdioHealthSync:
    def __init__(self, script: Path, owner: str, allowed_metrics: set[str], *, env=None):
        self.script = Path(script).absolute()
        if not self.script.is_file() or self.script.is_symlink():
            raise HealthError("MCP服务脚本不存在或路径不安全")
        self.owner = owner
        self.allowed_metrics = frozenset(allowed_metrics)
        source = os.environ if env is None else env
        self.delivery_mode = source.get("HEALTHSYNC_DELIVERY_MODE", "pull")
        if self.delivery_mode not in {"pull", "push", "upload"}:
            raise HealthError("HEALTHSYNC_DELIVERY_MODE只能为pull、push或upload")
        keys = {
            "HOME",
            "PATH",
            "LANG",
            "TMPDIR",
            "HEALTHSYNC_DATA_DIR",
            "HEALTH_ENCRYPTION_KEY",
            "HEALTHSYNC_ENCRYPTION_KEY",
            "HEALTHSYNC_CACHE_CONSENT",
            "HEALTHSYNC_CLI",
            "HEALTHSYNC_PAIRED_HOST",
            "HEALTHSYNC_ALLOW_PHONE_SYNC",
        }
        self.env = {k: source[k] for k in keys if k in source}
        self.env.update(
            HEALTHSYNC_OWNER_ID=owner, HEALTHSYNC_ALLOWED_TYPES=",".join(sorted(allowed_metrics))
        )
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.timeout = 50

    @classmethod
    def from_env(cls, owner: str):
        script = os.environ.get("HEALTHSYNC_MCP_SCRIPT")
        if not script:
            return None
        metrics = set(os.environ.get("HEALTHSYNC_ALLOWED_TYPES", "").split(",")) - {""}
        if not metrics or not metrics <= PHONE_METRICS:
            raise HealthError("请明确配置HEALTHSYNC_ALLOWED_TYPES中的允许指标")
        return cls(Path(script), owner, metrics)

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in {"get_health_data", "sync_from_iphone"}:
            raise HealthError("Agent只允许缓存查询及受控同步MCP工具")
        if self.delivery_mode in {"push", "upload"} and name == "sync_from_iphone":
            raise HealthError("手机主动上传模式不发起旧拉取；请打开手机App等待自动上传")
        metrics = (
            set(arguments.get("types", []))
            if name == "sync_from_iphone"
            else {arguments.get("type")}
        )
        if not metrics or not metrics <= self.allowed_metrics:
            raise HealthError("请求手机指标超出授权范围")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(self.script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=self.env,
            start_new_session=True,
            limit=2 * 1024 * 1024,
        )
        try:
            async with asyncio.timeout(SYNC_TIMEOUT_S if name == "sync_from_iphone" else self.timeout):

                async def exchange(request):
                    process.stdin.write((json.dumps(request) + "\n").encode())
                    await process.stdin.drain()
                    line = await process.stdout.readline()
                    if not line or len(line) > 2 * 1024 * 1024:
                        raise HealthError("MCP返回为空或超过容量上限")
                    result = json.loads(line)
                    if (
                        result.get("id") != request["id"]
                        or result.get("jsonrpc") != "2.0"
                        or "error" in result
                    ):
                        raise HealthError("MCP协议错误")
                    return result["result"]

                initialized = await exchange(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "steward-health", "version": "1"},
                        },
                    }
                )
                if initialized.get("protocolVersion") != "2025-03-26":
                    raise HealthError("MCP协议版本不兼容")
                process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                await process.stdin.drain()
                result = await exchange(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }
                )
                if result.get("isError"):
                    text = str((result.get("content") or [{}])[0].get("text") or "")
                    kind = _sync_error_kind(text) if name == "sync_from_iphone" else "unknown"
                    raise HealthError(f"手机MCP调用失败（{kind}）：{SYNC_ERROR_HINT[kind]}")
                text = result["content"][0]["text"]
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise HealthError("MCP结果不是对象")
                return data
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise HealthError("手机MCP超时或协议错误，不回显健康数据") from exc
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def normalize_sample(sample):
    row = dict(sample)
    metric, unit, value = row.get("type"), row.get("unit"), row.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if metric == "height" and unit == "m":
            row.update(normalized_value=round(value * 100, 2), normalized_unit="cm")
        elif metric == "heartRateVariability" and unit == "s":
            row.update(normalized_value=round(value * 1000, 2), normalized_unit="ms")
    if metric == "sleepAnalysis":
        row["note"] = "value为睡眠类别，不能当作小时或直接求和；跨午夜及来源去重尚待完善"
    return row


def _with_coverage(
    ctx: HealthContext, request: "PhoneDataRequest", result: HealthAbilityResult
) -> HealthAbilityResult:
    """Attach a per-day coverage report: archive days, cache days with samples, and missing days.

    This is computed deterministically from the encrypted profile and the MCP's coverage/byDay
    metadata, so the reply writer can say which days it knows about without inventing values.
    """
    days = [(request.start + timedelta(days=i)).isoformat()
            for i in range((request.end - request.start).days + 1)]
    if len(days) > 31:
        days = days[-31:]
    responses = result.data.get("metrics") or {}
    try:
        current, _ = ctx.profile()
        archive = current.get("daily_records") or {}
    except (HealthError, ValueError, TypeError, AttributeError):
        archive = {}
    if not isinstance(archive, dict):
        archive = {}
    coverage_by_day = {}
    available, missing = [], []
    for day in days:
        counts, totals, empty_files = {}, {}, []
        for metric in request.metrics:
            payload = responses.get(metric) if isinstance(responses, dict) else None
            payload = payload if isinstance(payload, dict) else {}
            by_day = payload.get("byDay") or {}
            entry = by_day.get(day) if isinstance(by_day, dict) else None
            count = entry.get("count") if isinstance(entry, dict) else None
            if count is None:
                count = 1 if day in (payload.get("coverage") or []) else 0
            counts[metric] = int(count or 0)
            # byDay is derived from every cache file, not from the capped `samples` list,
            # so its raw_sample_sum is the complete per-day sum even when samples were truncated.
            total = entry.get("raw_sample_sum") if isinstance(entry, dict) else None
            if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total):
                unit = entry.get("unit")
                totals[metric] = {"value": round(float(total), 4),
                                  "unit": unit if isinstance(unit, str) else ""}
            if day in (payload.get("coverage") or []) and not counts[metric]:
                empty_files.append(metric)
        archived = bool(archive.get(day))
        has = any(counts.values()) or archived
        coverage_by_day[day] = {"counts": counts, "totals": totals, "archived": archived,
                                "empty_cache_file": bool(empty_files)}
        (available if has else missing).append(day)
    known = "、".join(available[:6]) + ("等" if len(available) > 6 else "")
    lack = "、".join(missing[:6]) + ("等" if len(missing) > 6 else "")
    data = dict(result.data)
    data.update(
        coverage_by_day=coverage_by_day,
        available_days=available,
        missing_days=missing,
        archive_days=sorted(day for day, info in coverage_by_day.items() if info["archived"]),
        inferred_summary=(
            f"已核对 {days[0]} 至 {days[-1]} 共 {len(days)} 天：{len(available)} 天有记录"
            f"（{known or '无'}），{len(missing)} 天手机没有或没取到（{lack or '无'}）。"
            "只能就已有记录的日子做描述性说明；缺测天不按 0 计算，也不能据此判断整周或长期情况。"
        ),
        totals_note=(
            "coverage_by_day[day].totals 是当天缓存样本按来源与时间区间去重后的合计"
            "（已避免Watch与iPhone同时段双计，仍非Apple官方日总量，可能有小幅差异），"
            "counts 只是样本条数，不能当成步数、千卡或分钟；逐日数值优先用 totals 或 metrics[*].byDay。"
        ),
    )
    return result.model_copy(update={"data": data})


RECENT_UPLOAD_DAYS = 7


async def _recent_uploads(ctx: HealthContext, request: "PhoneDataRequest") -> HealthAbilityResult:
    """No date was asked and nothing was uploaded today yet: answer from the last few days.

    Uploads arrive a few times a day, so "today" is often still empty; "no records" would hide
    data the user has. An explicitly asked date is never widened.
    """
    today = request.end
    child = request.model_copy(
        update={"start": today - timedelta(days=RECENT_UPLOAD_DAYS - 1), "end": today}
    )
    child._dates_defaulted = False
    child._sleep_lookback = False
    result = await query_phone_health_data(ctx, child)
    data = dict(result.data)
    available = data.get("available_days") or []
    data["widened_from_today"] = True
    data["latest_available_day"] = available[-1] if available else None
    data["inferred_summary"] = (
        f"今天（{today.isoformat()}）还没有收到手机上传的数据，已改为核对最近 {RECENT_UPLOAD_DAYS} 天；"
        + (f"最近一次有记录的是 {available[-1]}。" if available else "这几天也都没有记录。")
        + str(data.get("inferred_summary") or "")
    )
    return result.model_copy(update={"data": data})


async def _try_sync_missing(
    ctx: HealthContext, request: "PhoneDataRequest", result: HealthAbilityResult
) -> HealthAbilityResult:
    """Archive-first: sync only the days that have no local archive/cache data, then re-query."""
    data = result.data or {}
    if (
        request.sync_mode == "sync_now"
        or request._no_auto_sync
        or ctx.skip_auto_sync
        or data.get("sync_attempted")
        or not ctx.allow_phone_sync
        or ctx.health_data is None
        or getattr(ctx.health_data, "delivery_mode", "pull") in {"push", "upload"}
    ):
        return result
    missing = data.get("missing_days") or []
    if not missing or ctx.steps_used + 2 > ctx.max_steps:  # sync + the re-query
        return result
    ranges, first, last = [], None, None
    for day in missing:
        current = date.fromisoformat(day)
        if first is None:
            first = last = current
        elif (current - last).days == 1:
            last = current
        else:
            ranges.append((first, last))
            first = last = current
    if first is not None:
        ranges.append((first, last))
    for start, end in ranges[:2]:
        try:
            ctx.charge_step()
            await ctx.health_data.call(
                "sync_from_iphone",
                {"start": start.isoformat(), "end": end.isoformat(), "types": request.metrics},
            )
        except HealthError as exc:
            kind, hint = _sync_failure(exc)
            updated = dict(result.data)
            updated["sync_error_kind"] = kind
            updated["sync_error"] = hint
            return result.model_copy(update={"data": updated})
    child = request.model_copy(update={"sync_mode": "cache_only", "refresh_if_stale": False})
    child._no_auto_sync = True
    refreshed = await query_phone_health_data(ctx, child)
    refreshed.data["sync_attempted"] = True
    refreshed.data["sync_completed"] = True
    return refreshed


def _with_daily_archive(
    ctx: HealthContext, responses: dict, result: HealthAbilityResult, *, stale: bool, complete: bool
) -> HealthAbilityResult:
    """Attach the local archive outcome to a successful cache query."""
    days, error = archive_daily_phone_data(ctx, responses, stale=stale, complete=complete)
    data = dict(result.data)
    if days:
        data["stored_in_profile"] = True
        data["archived_days"] = days
        text = (
            f" 已按Mac自然日归档到本机加密健康档案：{'、'.join(days)}；"
            "档案只保留聚合摘要，逐条样本仍在独立加密缓存。"
        )
        return result.model_copy(update={"data": data, "explanation": result.explanation + text})
    if error and ctx.auto_archive_daily:
        # Local housekeeping only: keep it in data for traces, but never show it to the user as
        # part of a health answer — it reads as meaningless jargon ("未归档…").
        data["archive_error"] = error
        return result.model_copy(update={"data": data})
    return result


async def query_phone_health_data(
    ctx: HealthContext, request: PhoneDataRequest
) -> HealthAbilityResult:
    provider = ctx.health_data
    if provider is None or provider.owner != ctx.owner:
        raise HealthError("未配置当前用户的手机数据MCP")
    if not set(request.metrics) <= ctx.phone_metrics:
        raise HealthError("请求指标超出当前用户/任务授权范围")
    responses = {}
    stale = False
    complete = True
    age_limit = (
        min(request.max_age_minutes, 10)
        if getattr(provider, "delivery_mode", "pull") == "push"
        else request.max_age_minutes
    )
    sync_start = request.start - timedelta(days=1) if request._sleep_lookback else request.start
    # One query is one step however many metrics it reads: they are local cache reads, and the
    # schema allows all ten metrics, which per-metric charging could never fit in a turn's budget.
    ctx.charge_step()
    for metric in request.metrics:
        metric_start = sync_start if metric == "sleepAnalysis" else request.start
        data = await provider.call(
            "get_health_data",
            {
                "type": metric,
                "start": metric_start.isoformat(),
                "end": request.end.isoformat(),
                "limit": request.limit,
            },
        )
        rows = data.get("samples", [])
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or row.get("type") != metric for row in rows
        ):
            raise HealthError("MCP返回指标与请求不符")
        exported = data.get("lastSuccessfulSync")
        try:
            stamp = datetime.fromisoformat(exported) if exported else None
            old = (
                stamp is None
                or stamp.tzinfo is None
                or (datetime.now(UTC) - stamp).total_seconds() > age_limit * 60
            )
        except (ValueError, TypeError, AttributeError):
            old = True
        data["stale"] = old
        data["rangeStart"] = metric_start.isoformat()
        data["rangeEnd"] = request.end.isoformat()
        data["samples"] = [normalize_sample(row) for row in rows[: request.limit]]
        responses[metric] = data
        stale |= old
        complete &= bool(data.get("rangeComplete")) and not data.get("truncated", False)
    if ctx.synthetic_data and getattr(provider, "delivery_mode", "pull") == "synthetic":
        for data in responses.values():
            data["stale"] = False
        return HealthAbilityResult(
            sub_function="HEALTH_DATA", safety_level="L0",
            data={"metrics": responses, "stale": False, "complete": complete,
                  "source": "synthetic_demo", "synthetic": True, "sync_completed": False,
                  "external_model_sent": False, "stored_in_profile": False},
            explanation="已读取当前演示身份的合成健康记录；不来自真实用户、未连接手机，也未自动保存到档案。",
        )
    if getattr(provider, "delivery_mode", "pull") == "upload":
        # Uploaded to the server by a shortcut/App a few times a day: answer from what arrived and
        # say how to refresh, rather than refusing until a fresh upload lands.
        received = any(d.get("coverage") for d in responses.values())
        note = ""
        if not received:
            note = "（这段时间还没有收到手机上传的数据；打开「连接手机」页面按步骤设置快捷指令即可上传。）"
        elif stale or not complete:
            note = "（部分时段的数据可能还没传上来；在手机上运行一次「上传健康数据」快捷指令即可更新。）"
        result = HealthAbilityResult(
            sub_function="HEALTH_DATA",
            safety_level="L0",
            data={
                "metrics": responses,
                "stale": stale,
                "complete": complete,
                "delivery_mode": "upload",
                "sync_completed": False,
                "external_model_sent": False,
                "stored_in_profile": False,
                "source": "phone_upload_cache",
            },
            explanation="已读取你手机上传到服务器的健康记录。" + note,
        )
        covered = _with_coverage(
            ctx, request, _with_daily_archive(ctx, responses, result, stale=stale, complete=complete)
        )
        if (request._dates_defaulted and not covered.data.get("available_days")
                and ctx.steps_used + 1 <= ctx.max_steps):
            return await _recent_uploads(ctx, request)
        return covered
    if getattr(provider, "delivery_mode", "pull") == "push":
        waiting = stale or not complete
        result = HealthAbilityResult(
            status="need_info" if waiting else "success",
            sub_function="HEALTH_DATA",
            safety_level="L0",
            data={
                "metrics": responses,
                "stale": stale,
                "complete": complete,
                "delivery_mode": "push",
                "waiting_for_phone_upload": waiting,
                "sync_completed": False,
                "external_model_sent": False,
                "stored_in_profile": False,
                "source": "paired_iphone_healthkit_cache",
            },
            explanation=(
                "手机数据还没传上来。请打开手机 App 并保持在前台，让它自动上传后我再回答。"
                if waiting
                else "已读取你手机最近一次上传的健康记录。"
            ),
        )
        if waiting:
            return _with_coverage(ctx, request, result)
        return _with_coverage(
            ctx, request, _with_daily_archive(ctx, responses, result, stale=stale, complete=complete)
        )
    sync_error = None
    sync_error_kind = None
    want_sync = request.sync_mode == "sync_now" or (request.sync_mode == "sync_if_stale" and stale)
    if want_sync:
        explicit = request.sync_mode == "sync_now"
        sync_args = {
            "types": request.metrics,
            "start": max(sync_start, request.end - timedelta(days=30)).isoformat(),
            "end": request.end.isoformat(),
        }
        if not ctx.allow_phone_sync:
            sync_error = (
                "未授权连接已配对手机；需HEALTHSYNC_ALLOW_PHONE_SYNC=yes且未设置--no-phone-sync"
            )
            sync_error_kind = "pairing"
        elif ctx.steps_used + 2 > ctx.max_steps:  # sync + the re-query
            sync_error = "当前预算不足以同步并重新核验；未连接手机"
            sync_error_kind = "budget"
        else:
            try:
                ctx.charge_step()
                await provider.call("sync_from_iphone", sync_args)
                child = request.model_copy(
                    update={"sync_mode": "cache_only", "refresh_if_stale": False}
                )
                child._no_auto_sync = True  # this turn already synced the requested range
                result = await query_phone_health_data(ctx, child)
                result.data["sync_attempted"] = True
                result.data["sync_completed"] = True
                result.data.pop("refresh_attempted", None)
                return result
            except HealthError as exc:
                sync_error_kind, sync_error = _sync_failure(exc)
        if explicit and sync_error:
            return _with_coverage(ctx, request, HealthAbilityResult(
                status="fail",
                sub_function="HEALTH_DATA",
                safety_level="L0",
                data={
                    "metrics": responses,
                    "stale": stale,
                    "sync_error": sync_error,
                    "sync_error_kind": sync_error_kind,
                    "sync_completed": False,
                    "source": "paired_iphone_healthkit_cache",
                    "stored_in_profile": False,
                    "external_model_sent": False,
                    "retry_hint": "弄好后说「再试一次」，我按同一时间段重新同步并查询；也可以先问我近 7 天的记录",
                },
                explanation=("这次需要先同步你问的那段时间的手机数据，但没同步成功。" + sync_error
                             + " 弄好后说「再试一次」，我就重新查；也可以先问我近 7 天的记录。"),
            ))
    result = HealthAbilityResult(
        sub_function="HEALTH_DATA",
        safety_level="L0",
        data={
            "metrics": responses,
            "stale": stale,
            "complete": complete,
            "sync_error": sync_error,
            "sync_completed": False,
            "source": "paired_iphone_healthkit_cache",
            "stored_in_profile": False,
            "external_model_sent": False,
        },
        explanation="已读取你手机同步过来的健康记录。",
    )
    return await _try_sync_missing(
        ctx, request,
        _with_coverage(
            ctx, request, _with_daily_archive(ctx, responses, result, stale=stale, complete=complete)
        ),
    )


async def sync_phone_health_data(
    ctx: HealthContext, request: PhoneSyncRequest
) -> HealthAbilityResult:
    provider = ctx.health_data
    if provider is None or provider.owner != ctx.owner:
        raise HealthError("未配置当前用户的手机数据MCP")
    if not set(request.metrics) <= ctx.phone_metrics:
        raise HealthError("请求指标超出当前用户/任务授权范围")
    if getattr(provider, "delivery_mode", "pull") == "upload":
        return HealthAbilityResult(
            status="need_info",
            sub_function="PHONE_SYNC",
            explanation="健康数据由手机主动上传，服务器不会反向拉取：在手机上运行「上传健康数据」快捷指令后再问我即可。",
        )
    if getattr(provider, "delivery_mode", "pull") == "push":
        return HealthAbilityResult(
            status="need_info",
            sub_function="PHONE_SYNC",
            explanation="当前是手机主动上传模式：请打开手机App，前台会自动上传到Mac；无需Start Sharing，也不会反向拉取。",
        )
    if not ctx.allow_phone_sync:
        return HealthAbilityResult(
            status="fail",
            sub_function="PHONE_SYNC",
            explanation="未授权连接已配对手机；需HEALTHSYNC_ALLOW_PHONE_SYNC=yes且未设置--no-phone-sync。",
        )
    ctx.charge_step()
    args: dict = {"types": request.metrics}
    span = request.days
    if request.start or request.end:
        end = request.end or date.today()
        start = request.start or end
        args.update(start=start.isoformat(), end=end.isoformat())
        span = (end - start).days + 1
    else:
        args["days"] = request.days
    try:
        await provider.call("sync_from_iphone", args)
    except HealthError as exc:
        kind, hint = _sync_failure(exc)
        return HealthAbilityResult(
            status="fail",
            sub_function="PHONE_SYNC",
            data={
                "sync_error_kind": kind,
                "retry_hint": "弄好后说「再试一次」，我按同一时间段重新同步并查询",
            },
            explanation=f"同步没成功。{hint}弄好后说「再试一次」，我就重新查。",
        )
    return HealthAbilityResult(
        sub_function="PHONE_SYNC",
        safety_level="L0",
        data={
            "synced_metrics": request.metrics,
            "days": span,
            "start": args.get("start"),
            "end": args.get("end"),
            "sync_completed": True,
            "stored_in_profile": False,
            "external_model_sent": False,
        },
        explanation="已让手机同步这段时间的健康数据到本机，稍后再问我就能看到更新后的记录。",
    )
