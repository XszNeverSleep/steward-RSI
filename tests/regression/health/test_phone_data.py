import base64
import json
import os
from datetime import UTC, datetime, timedelta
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
    assert sync_args == [{"days": 2, "types": ["sleepAnalysis"]}]
    assert result.data["sync_completed"] is True
    assert provider.calls[-1][1]["start"] == (datetime.now().date() - timedelta(days=1)).isoformat()
