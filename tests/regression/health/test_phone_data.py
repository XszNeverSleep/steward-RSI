import base64
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from conftest import ScreeningModel
from pydantic import ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.phone_data import (
    PhoneDataRequest,
    PhoneSyncRequest,
    StdioHealthSync,
    query_phone_health_data,
    sync_phone_health_data,
)
from personal_agent.agents.health.schemas import HealthAction
from personal_agent.agents.health.service import HealthService
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse


class Provider:
    owner = "synthetic-a"

    def __init__(self, stale=False, offline=False):
        self.stale, self.offline = stale, offline
        self.calls = []

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "sync_from_iphone":
            if self.offline:
                raise HealthError("synthetic-offline")
            self.stale = False
            return {"status": "ok"}
        metric = arguments["type"]
        stamp = datetime.now(UTC) - timedelta(days=2 if self.stale else 0)
        return {
            "samples": [
                {
                    "id": "one",
                    "type": metric,
                    "value": 1.75,
                    "unit": "m",
                    "startDate": stamp.isoformat(),
                    "endDate": stamp.isoformat(),
                }
            ],
            "lastSuccessfulSync": stamp.isoformat(),
            "rangeComplete": True,
            "truncated": False,
        }


def context(provider=None):
    return HealthContext(
        owner="synthetic-a",
        task_id="phone-task",
        health_data=provider or Provider(),
        phone_metrics=frozenset({"height", "steps"}),
        max_steps=30,
    )


async def test_scopes_and_owner():
    ctx = context()
    with pytest.raises(HealthError):
        await query_phone_health_data(ctx, PhoneDataRequest(metrics=["heartRate"]))
    ctx.owner = "synthetic-b"
    with pytest.raises(HealthError):
        await query_phone_health_data(ctx, PhoneDataRequest(metrics=["height"]))


async def test_cache_first_and_refresh_fallback():
    provider = Provider()
    ctx = context(provider)
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["height"], refresh_if_stale=True)
    )
    assert not result.data["stale"]
    assert result.data["metrics"]["height"]["samples"][0]["normalized_value"] == 175
    assert all(name != "sync_from_iphone" for name, _ in provider.calls)
    provider = Provider(stale=True, offline=True)
    ctx = context(provider)
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["height"], refresh_if_stale=True)
    )
    assert result.data["stale"] and result.data["sync_error"]
    assert all(name != "sync_from_iphone" for name, _ in provider.calls)
    ctx.allow_phone_sync = True
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["height"], refresh_if_stale=True)
    )
    assert result.data["stale"] and result.data["sync_error"]
    assert any(name == "sync_from_iphone" for name, _ in provider.calls)


async def test_explanations_are_plain_and_free_of_internal_jargon():
    # Successful cache read: a short human note, no "external model"/diagnostic jargon.
    ok = await query_phone_health_data(context(Provider()), PhoneDataRequest(metrics=["height"]))
    # Explicit sync that fails: a plain, actionable message.
    fail_ctx = context(Provider(stale=True, offline=True))
    fail_ctx.allow_phone_sync = True
    bad = await query_phone_health_data(
        fail_ctx, PhoneDataRequest(metrics=["height"], sync_mode="sync_now")
    )
    assert bad.status == "fail"
    assert "再试一次" in bad.explanation and "近 7 天" in bad.explanation
    assert bad.data["retry_hint"]
    for text in (ok.explanation, bad.explanation):
        for jargon in ("未发送到外部模型", "过期/截断", "不作实时或诊断依据",
                       "不把旧缓存", "加密缓存", "未归档"):
            assert jargon not in text


async def test_successful_refresh_and_registered_function():
    provider = Provider(stale=True)
    ctx = context(provider)
    ctx.allow_phone_sync = True
    result = await HealthService().execute(
        ctx,
        HealthAction(
            tool="health.query_phone_data",
            arguments={"metrics": ["steps"], "refresh_if_stale": True},
        ),
    )
    assert result.status == "success" and not result.data["stale"]
    assert result.data["sync_attempted"] and result.data["sync_completed"]
    assert not result.data["external_model_sent"]


class Planner(ScreeningModel):
    """Records the planner prompts it was given; screening calls are answered by the base class."""

    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.requests = []

    async def complete_inner(self, request):
        self.requests.append(request)
        return ModelResponse(
            content=self.content,
            tool_calls=self.tool_calls,
            model="synthetic-hy4-flash",
            usage=Usage(model_calls=1, input_tokens=10, output_tokens=10),
        )


def planner_context(provider, content=None, tool_calls=None, native=False):
    planner = Planner(content, tool_calls)
    ctx = context(provider)
    ctx.model = planner
    ctx.allow_model_data = True
    ctx.allow_phone_sync = True
    ctx.native_tools = native
    return ctx, planner


async def test_sync_now_forces_sync_even_if_fresh():
    provider = Provider()
    ctx = context(provider)
    ctx.allow_phone_sync = True
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["steps"], sync_mode="sync_now")
    )
    assert result.status == "success"
    assert result.data["sync_completed"] and not result.data["stale"]
    assert any(name == "sync_from_iphone" for name, _ in provider.calls)


async def test_sync_now_without_authorization_fails_closed():
    provider = Provider()
    ctx = context(provider)
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["steps"], sync_mode="sync_now")
    )
    assert result.status == "fail" and not result.data["sync_completed"]
    assert all(name != "sync_from_iphone" for name, _ in provider.calls)


async def test_explicit_sync_tool():
    provider = Provider()
    ctx = context(provider)
    result = await sync_phone_health_data(ctx, PhoneSyncRequest(metrics=["steps"], days=1))
    assert result.status == "fail"
    ctx.allow_phone_sync = True
    result = await HealthService().execute(
        ctx,
        HealthAction(tool="health.sync_phone_data", arguments={"metrics": ["steps"], "days": 1}),
    )
    assert result.status == "success" and result.data["sync_completed"]
    assert any(name == "sync_from_iphone" for name, _ in provider.calls)


async def test_model_planner_starts_sync_and_returns_data():
    provider = Provider(stale=True)
    action = {
        "tool": "health.query_phone_data",
        "arguments": {"metrics": ["steps"], "sync_mode": "sync_now"},
    }
    ctx, planner = planner_context(provider, content=json.dumps(action))
    result = await HealthService().run_goal(ctx, "同步今天的步数并告诉我")
    assert result.status == "success" and result.data["sync_completed"]
    assert any(name == "sync_from_iphone" for name, _ in provider.calls)
    assert not planner.requests[0].tools
    assert "sync_mode" in planner.requests[0].messages[0].content


async def test_native_function_calling_catalog():
    provider = Provider()
    calls = [
        {
            "function": {
                "name": "health.query_phone_data",
                "arguments": json.dumps({"metrics": ["steps"], "sync_mode": "sync_now"}),
            }
        }
    ]
    ctx, planner = planner_context(provider, tool_calls=calls, native=True)
    result = await HealthService().run_goal(ctx, "同步今天步数")
    assert result.status == "success" and result.data["sync_completed"]
    tools = {item["function"]["name"] for item in planner.requests[0].tools}
    assert {"health.query_phone_data", "health.sync_phone_data"} <= tools
    assert planner.requests[0].response_format is None


async def test_push_delivery_reads_only_and_reports_stale():
    provider = Provider()
    provider.delivery_mode = "push"
    ctx = context(provider)
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["steps"], sync_mode="sync_now")
    )
    assert result.status == "success" and result.data["delivery_mode"] == "push"
    assert not result.data["sync_completed"]
    assert all(name != "sync_from_iphone" for name, _ in provider.calls)
    provider.stale = True
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["steps"], max_age_minutes=10)
    )
    assert result.status == "need_info" and result.data["waiting_for_phone_upload"]
    result = await sync_phone_health_data(ctx, PhoneSyncRequest(metrics=["steps"]))
    assert result.status == "need_info"
    assert all(name != "sync_from_iphone" for name, _ in provider.calls)


async def test_push_planner_has_cache_only_policy():
    provider = Provider()
    provider.delivery_mode = "push"
    action = {
        "tool": "health.query_phone_data",
        "arguments": {"metrics": ["steps"], "max_age_minutes": 10},
    }
    ctx, planner = planner_context(provider, content=json.dumps(action))
    result = await HealthService().run_goal(ctx, "今天手机步数是多少")
    assert result.status == "success"
    assert "phone_delivery=push" in planner.requests[0].messages[0].content
    assert not any(name == "sync_from_iphone" for name, _ in provider.calls)


def test_phone_request_sync_modes():
    assert PhoneDataRequest(metrics=["steps"], refresh_if_stale=True).sync_mode == "sync_if_stale"
    assert PhoneDataRequest(metrics=["steps"]).sync_mode == "cache_only"
    with pytest.raises(ValidationError):
        PhoneSyncRequest(metrics=["steps"], days=8)


def test_phone_query_validation():
    for arguments in (
        {"metrics": ["steps", "steps"]},
        {"metrics": ["unknown"]},
        {"metrics": ["steps"], "limit": 2001},
        {"metrics": ["steps"], "start": "2020-01-01", "end": "2021-01-01"},
        {"metrics": ["steps"], "host": "10.0.0.1"},
    ):
        with pytest.raises(ValidationError):
            PhoneDataRequest(**arguments)


async def test_real_stdio_encrypted_synthetic_cache(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[3] / "integrations/health/ai-health-sync-ios/mcp-server"
    monkeypatch.syspath_prepend(str(root))
    import local_sync

    key = base64.b64encode(os.urandom(32)).decode()
    env = {
        "HEALTHSYNC_CACHE_CONSENT": "yes",
        "HEALTHSYNC_OWNER_ID": "synthetic-a",
        "HEALTHSYNC_ENCRYPTION_KEY": key,
        "HEALTHSYNC_ALLOWED_TYPES": "steps",
        "HEALTHSYNC_DATA_DIR": str(tmp_path),
        "TOKENLINK_hy4_flash_API_KEY": "never-pass-this-key",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    today = datetime.now().date().isoformat()
    stamp = datetime.now(UTC).isoformat()
    local_sync.atomic_json(
        tmp_path / f"{today}-steps.json",
        {
            "day": today,
            "type": "steps",
            "exportedAt": stamp,
            "samples": [
                {
                    "id": "synthetic",
                    "type": "steps",
                    "value": 1234,
                    "unit": "count",
                    "startDate": stamp,
                    "endDate": stamp,
                }
            ],
        },
    )
    client = StdioHealthSync(root / "healthsync_server.py", "synthetic-a", {"steps"}, env=env)
    assert "TOKENLINK_hy4_flash_API_KEY" not in client.env
    ctx = HealthContext(
        "synthetic-a", "stdio-task", health_data=client, phone_metrics=frozenset({"steps"})
    )
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps"]))
    assert result.data["metrics"]["steps"]["samples"][0]["value"] == 1234
    assert not result.data["stale"]
    client.owner = "synthetic-other"
    with pytest.raises(HealthError):
        await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps"]))


async def test_default_sleep_window_includes_yesterday_without_expanding_steps():
    provider = Provider()
    ctx = context(provider)
    ctx.phone_metrics = frozenset({"steps", "sleepAnalysis"})
    today = datetime.now().date()
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["sleepAnalysis", "steps"]))
    requests = {args["type"]: args for name, args in provider.calls if name == "get_health_data"}
    assert requests["sleepAnalysis"]["start"] == (today - timedelta(days=1)).isoformat()
    assert requests["sleepAnalysis"]["end"] == today.isoformat()
    assert requests["steps"]["start"] == today.isoformat()
    assert result.data["metrics"]["sleepAnalysis"]["rangeStart"] == (today - timedelta(days=1)).isoformat()
    provider.calls.clear()
    await query_phone_health_data(ctx, PhoneDataRequest(metrics=["sleepAnalysis"], start=today, end=today))
    assert provider.calls[0][1]["start"] == today.isoformat()
    assert "_sleep_lookback" not in PhoneDataRequest(metrics=["sleepAnalysis"]).model_dump()


async def test_explicit_sleep_refresh_syncs_two_days():
    provider = Provider()
    ctx = context(provider)
    ctx.phone_metrics = frozenset({"sleepAnalysis"})
    ctx.allow_phone_sync = True
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["sleepAnalysis"], sync_mode="sync_now"))
    sync_args = [args for name, args in provider.calls if name == "sync_from_iphone"]
    assert sync_args == [{"types": ["sleepAnalysis"],
                          "start": (date.today() - timedelta(days=1)).isoformat(),
                          "end": date.today().isoformat()}]
    assert result.data["sync_completed"] is True
    assert "available_days" in result.data and "inferred_summary" in result.data
    assert provider.calls[-1][1]["start"] == (datetime.now().date() - timedelta(days=1)).isoformat()


class CoverageProvider(Provider):
    """Two cache files, only one holding samples; the other days have no local data."""

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "sync_from_iphone":
            return {"status": "ok"}
        return {
            "samples": [],
            "coverage": ["2026-12-03", "2026-12-04"],
            "byDay": {"2026-12-03": {"count": 2}, "2026-12-04": {"count": 0}},
            "lastSuccessfulSync": datetime.now(UTC).isoformat(),
            "rangeComplete": True,
            "truncated": False,
        }


def interval():
    return PhoneDataRequest(metrics=["height"], start=date(2026, 12, 1), end=date(2026, 12, 5))


async def test_coverage_report_names_available_and_missing_days():
    ctx = context(CoverageProvider())
    result = await query_phone_health_data(ctx, interval())
    assert result.data["available_days"] == ["2026-12-03"]
    assert result.data["missing_days"] == ["2026-12-01", "2026-12-02", "2026-12-04", "2026-12-05"]
    assert result.data["coverage_by_day"]["2026-12-04"]["empty_cache_file"] is True
    assert "共 5 天" in result.data["inferred_summary"] and "1 天有记录" in result.data["inferred_summary"]
    assert "不能据此判断整周" in result.data["inferred_summary"]


def test_mcp_daily_summaries_include_sleep_minutes(monkeypatch):
    root = Path(__file__).resolve().parents[3] / "integrations/health/ai-health-sync-ios/mcp-server"
    monkeypatch.syspath_prepend(str(root))
    import healthsync_server

    def row(code, start, end):
        return {"type": "sleepAnalysis", "value": code, "unit": "category",
                "startDate": start, "endDate": end}

    objects = [{"day": "2026-12-03", "type": "sleepAnalysis", "samples": [
        row(3, "2026-12-02T23:00:00Z", "2026-12-03T01:00:00Z"),
        row(3, "2026-12-02T23:30:00Z", "2026-12-03T00:30:00Z"),  # overlapping source
        row(4, "2026-12-03T01:00:00Z", "2026-12-03T02:00:00Z"),
        row(2, "2026-12-03T06:00:00Z", "2026-12-03T07:00:00Z"),
    ]}]
    item = healthsync_server.daily_summaries(objects)["2026-12-03"]
    assert item["asleep_minutes"] == 180.0
    assert item["stage_minutes"]["核心睡眠"] == 120.0
    assert item["stage_minutes"]["深睡"] == 60.0
    assert item["stage_minutes"]["清醒"] == 60.0
    assert item["categories"]["3"] == 2
    assert "raw_sample_sum" not in item


def test_mcp_daily_summaries_deduplicate_overlapping_device_sources(monkeypatch):
    """Watch and iPhone report the same walk; summing both sources nearly doubles the day."""
    root = Path(__file__).resolve().parents[3] / "integrations/health/ai-health-sync-ios/mcp-server"
    monkeypatch.syspath_prepend(str(root))
    import healthsync_server

    def row(source, value, start, end, metric="steps"):
        return {"type": metric, "value": value, "unit": "count", "sourceName": source,
                "startDate": start, "endDate": end}

    watch = [
        row("Watch", 300, "2026-12-04T01:00:00Z", "2026-12-04T01:10:00Z"),
        row("Watch", 200, "2026-12-04T02:00:00Z", "2026-12-04T02:10:00Z"),
    ]
    phone = [
        row("iPhone", 280, "2026-12-04T01:02:00Z", "2026-12-04T01:09:00Z"),  # overlapping
        row("iPhone", 40, "2026-12-04T05:00:00Z", "2026-12-04T05:05:00Z"),   # unique
    ]
    day = {"day": "2026-12-04", "type": "steps"}
    item = healthsync_server.daily_summaries([{**day, "samples": watch + phone}])["2026-12-04"]
    assert item["raw_sample_sum"] == 540.0  # 500 from Watch + 40 from the non-overlapping sample
    assert item["source_deduplicated"] is True
    assert item["count"] == 4  # counts stay sample-based for coverage reporting

    single = healthsync_server.daily_summaries([{**day, "samples": phone}])["2026-12-04"]
    assert single["raw_sample_sum"] == 320.0
    assert "source_deduplicated" not in single

    energy = [dict(row, type="activeEnergyBurned", unit="kcal") for row in watch + phone]
    other = healthsync_server.daily_summaries(
        [{"day": "2026-12-04", "type": "activeEnergyBurned", "samples": energy}]
    )["2026-12-04"]
    assert other["raw_sample_sum"] == 820.0  # non-step metrics keep their existing semantics


class TotalsProvider(CoverageProvider):
    """Truncated sample response whose byDay holds the complete per-day sums."""

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "sync_from_iphone":
            return {"status": "ok"}
        stamp = datetime.now(UTC)
        return {
            "samples": [{"id": "one", "type": "steps", "value": 77, "unit": "count",
                         "startDate": stamp.isoformat(), "endDate": stamp.isoformat()}],
            "lastSuccessfulSync": stamp.isoformat(),
            "rangeComplete": True,
            "truncated": True,
            "count": 10334,
            "returned": 200,
            "coverage": ["2026-12-03", "2026-12-04", "2026-12-05"],
            "byDay": {
                "2026-12-03": {"count": 261, "unit": "count", "raw_sample_sum": 10334.0},
                "2026-12-04": {"count": 218, "unit": "count", "raw_sample_sum": 21812.0},
                "2026-12-05": {"count": 0, "unit": "count"},
            },
        }


async def test_coverage_report_exposes_per_day_totals_separately_from_counts():
    ctx = context(TotalsProvider())
    result = await query_phone_health_data(
        ctx, PhoneDataRequest(metrics=["steps"], start=date(2026, 12, 1), end=date(2026, 12, 5))
    )
    by_day = result.data["coverage_by_day"]
    assert by_day["2026-12-03"]["counts"]["steps"] == 261  # sample count, not steps
    assert by_day["2026-12-03"]["totals"]["steps"] == {"value": 10334.0, "unit": "count"}
    assert by_day["2026-12-04"]["totals"]["steps"]["value"] == 21812.0
    assert by_day["2026-12-05"]["totals"] == {}
    assert "counts" in result.data["totals_note"]
    assert "不能据此判断整周" in result.data["inferred_summary"]


async def test_archive_first_syncs_only_the_missing_day_ranges():
    provider = CoverageProvider()
    ctx = context(provider)
    ctx.allow_phone_sync = True
    result = await query_phone_health_data(ctx, interval())
    syncs = [args for name, args in provider.calls if name == "sync_from_iphone"]
    assert syncs == [
        {"start": "2026-12-01", "end": "2026-12-02", "types": ["height"]},
        {"start": "2026-12-04", "end": "2026-12-05", "types": ["height"]},
    ]
    assert result.data["sync_completed"] is True
    assert result.data["available_days"] == ["2026-12-03"]  # still missing after the sync


async def test_reading_all_ten_metrics_fits_the_default_turn_budget():
    """'你能获取我哪些健康数据' plans all ten metrics; one cache query must cost one step."""
    from typing import get_args

    from personal_agent.agents.health.phone_data import (
        PhoneDataRequest,
        PhoneMetric,
        query_phone_health_data,
    )

    metrics = list(get_args(PhoneMetric))
    assert len(metrics) == 10

    class Upload:
        owner = "o"
        delivery_mode = "upload"

        async def call(self, name, arguments):
            return {"samples": [], "rangeComplete": True, "truncated": False}

    ctx = HealthContext("o", "t", health_data=Upload(), phone_metrics=frozenset(metrics), max_steps=12)
    ctx.steps_used = 3  # request screening, planner, dispatch
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=metrics, sync_mode="cache_only"))
    assert result.sub_function == "HEALTH_DATA"
    assert ctx.steps_used == 5  # today, then the 7-day look-back: still well inside 12


class _YesterdayOnlyUpload:
    """An upload cache whose latest file is yesterday's: nothing arrived today yet."""

    owner = "o"
    delivery_mode = "upload"

    def __init__(self):
        self.calls = []

    async def call(self, name, arguments):
        self.calls.append(arguments)
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        inside = arguments["start"] <= yesterday <= arguments["end"]
        return {
            "samples": [], "rangeComplete": True, "truncated": False,
            "coverage": [yesterday] if inside else [],
            "byDay": {yesterday: {"count": 3, "raw_sample_sum": 4321, "unit": "count"}} if inside else {},
        }


async def test_undated_query_with_no_upload_today_answers_from_recent_days():
    from personal_agent.agents.health.phone_data import PhoneDataRequest, query_phone_health_data

    provider = _YesterdayOnlyUpload()
    ctx = HealthContext("o", "t", health_data=provider, phone_metrics=frozenset({"steps"}), max_steps=12)
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps"]))
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    assert result.data["widened_from_today"] is True
    assert result.data["latest_available_day"] == yesterday
    assert result.data["coverage_by_day"][yesterday]["totals"]["steps"]["value"] == 4321
    assert "今天" in result.data["inferred_summary"]
    assert ctx.steps_used == 2  # today + the 7-day look-back


async def test_an_explicitly_asked_day_is_never_widened():
    from personal_agent.agents.health.phone_data import PhoneDataRequest, query_phone_health_data

    ctx = HealthContext("o", "t", health_data=_YesterdayOnlyUpload(), phone_metrics=frozenset({"steps"}), max_steps=12)
    today = date.today()
    result = await query_phone_health_data(ctx, PhoneDataRequest(metrics=["steps"], start=today, end=today))
    assert "widened_from_today" not in result.data
    assert result.data["missing_days"] == [today.isoformat()]
