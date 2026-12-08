import asyncio
import json
import os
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

    @model_validator(mode="after")
    def date_range(self):
        self._sleep_lookback = self.start is None and self.end is None and "sleepAnalysis" in self.metrics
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

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("指标不可重复")
        return self


class HealthDataProvider(Protocol):
    owner: str

    async def call(self, name: str, arguments: dict) -> dict: ...


class StdioHealthSync:
    def __init__(self, script: Path, owner: str, allowed_metrics: set[str], *, env=None):
        self.script = Path(script).absolute()
        if not self.script.is_file() or self.script.is_symlink():
            raise HealthError("MCP服务脚本不存在或路径不安全")
        self.owner = owner
        self.allowed_metrics = frozenset(allowed_metrics)
        source = os.environ if env is None else env
        self.delivery_mode = source.get("HEALTHSYNC_DELIVERY_MODE", "pull")
        if self.delivery_mode not in {"pull", "push"}:
            raise HealthError("HEALTHSYNC_DELIVERY_MODE只能为pull或push")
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
        if self.delivery_mode == "push" and name == "sync_from_iphone":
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
            async with asyncio.timeout(self.timeout):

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
                    raise HealthError(
                        "手机MCP调用失败，请检查授权、密钥、配对和共享状态；未记录敏感响应"
                    )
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
    elif error and ctx.auto_archive_daily:
        data["archive_error"] = error
        text = f" {error}。"
    else:
        return result
    return result.model_copy(update={"data": data, "explanation": result.explanation + text})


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
    for metric in request.metrics:
        metric_start = sync_start if metric == "sleepAnalysis" else request.start
        ctx.charge_step()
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
                "请打开手机App等待前台自动上传；Mac接收程序需运行。当前缓存过期或不完整，不冒充实时数据。"
                if waiting
                else "已读取手机最近一次主动上传的加密缓存，保留采样/上传时间；没有反向拉取或上传外部模型。"
            ),
        )
        if waiting:
            return result
        return _with_daily_archive(ctx, responses, result, stale=stale, complete=complete)
    sync_error = None
    want_sync = request.sync_mode == "sync_now" or (request.sync_mode == "sync_if_stale" and stale)
    if want_sync:
        explicit = request.sync_mode == "sync_now"
        if not ctx.allow_phone_sync:
            sync_error = (
                "未授权连接已配对手机；需HEALTHSYNC_ALLOW_PHONE_SYNC=yes且未设置--no-phone-sync"
            )
        elif (date.today() - sync_start).days >= 7:
            sync_error = "当前同步仅覆盖近7天，不能刷新更早日期"
        elif ctx.steps_used + 1 + len(request.metrics) > ctx.max_steps:
            sync_error = "当前预算不足以同步并重新核验；未连接手机"
        else:
            try:
                ctx.charge_step()
                await provider.call(
                    "sync_from_iphone",
                    {"days": (date.today() - sync_start).days + 1, "types": request.metrics},
                )
                result = await query_phone_health_data(
                    ctx,
                    request.model_copy(
                        update={"sync_mode": "cache_only", "refresh_if_stale": False}
                    ),
                )
                result.data["sync_attempted"] = True
                result.data["sync_completed"] = True
                result.data.pop("refresh_attempted", None)
                return result
            except HealthError:
                sync_error = "手机同步失败；请保持手机解锁、App前台共享并检查精确配对地址"
        if explicit and sync_error:
            return HealthAbilityResult(
                status="fail",
                sub_function="HEALTH_DATA",
                safety_level="L0",
                data={
                    "metrics": responses,
                    "stale": stale,
                    "sync_error": sync_error,
                    "sync_completed": False,
                    "source": "paired_iphone_healthkit_cache",
                    "stored_in_profile": False,
                    "external_model_sent": False,
                },
                explanation="本次要求先同步再回答，但同步未完成；不把旧缓存当作最新数据。"
                + sync_error,
            )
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
        explanation="已按需查询加密手机缓存，未发送到外部模型。过期/截断/覆盖不足需先核对，不作实时或诊断依据。",
    )
    return _with_daily_archive(ctx, responses, result, stale=stale, complete=complete)


async def sync_phone_health_data(
    ctx: HealthContext, request: PhoneSyncRequest
) -> HealthAbilityResult:
    provider = ctx.health_data
    if provider is None or provider.owner != ctx.owner:
        raise HealthError("未配置当前用户的手机数据MCP")
    if not set(request.metrics) <= ctx.phone_metrics:
        raise HealthError("请求指标超出当前用户/任务授权范围")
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
    try:
        await provider.call("sync_from_iphone", {"days": request.days, "types": request.metrics})
    except HealthError:
        return HealthAbilityResult(
            status="fail",
            sub_function="PHONE_SYNC",
            explanation="同步失败；请保持手机解锁、App前台共享并检查精确配对地址，未伪造结果。",
        )
    return HealthAbilityResult(
        sub_function="PHONE_SYNC",
        safety_level="L0",
        data={
            "synced_metrics": request.metrics,
            "days": request.days,
            "sync_completed": True,
            "stored_in_profile": False,
            "external_model_sent": False,
        },
        explanation="已向已配对手机发起同步并写入本机加密缓存；请再用查询工具核对数据，手机数据未上传模型。",
    )
