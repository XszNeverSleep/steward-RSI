"""Daily phone-data archive into the encrypted H1 profile (local-only, explicitly opted in)."""

import json
import os
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.phone_data import PhoneDataRequest, query_phone_health_data
from personal_agent.agents.health.service import HealthService
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.cli.console.server import health_section
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse

OWNER = "archive-owner"
TODAY = date.today()
DAY = TODAY.isoformat()
PREVIOUS = (TODAY - timedelta(days=1)).isoformat()

STEPS_BY_DAY = {
    DAY: {"count": 3, "unit": "count", "raw_sample_sum": 30.0},
    PREVIOUS: {"count": 2, "unit": "count", "raw_sample_sum": 20.0},
}
SLEEP_BY_DAY = {
    DAY: {"count": 4, "unit": "category", "categories": {"0": 2, "2": 2}},
}
RICH_SLEEP_BY_DAY = {
    DAY: {"count": 39, "unit": "category", "categories": {"3": 12},
          "asleep_minutes": 457.0,
          "stage_minutes": {"核心睡眠": 250.67, "深睡": 61.2, "快速眼动睡眠": 144.78}},
}
EXERCISE_BY_DAY = {
    DAY: {"count": 9, "unit": "min", "raw_sample_sum": 9.0},
}


class Provider:
    owner = OWNER
    delivery_mode = "pull"

    def __init__(self, *, truncated=False, by_metric=None):
        self.truncated = truncated
        self.by_metric = by_metric
        self.calls = []

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        metric = arguments["type"]
        # A sample's startDate can be on the previous UTC day; the cache file's `day` is authoritative.
        return {
            "samples": [{
                "id": "one", "type": metric, "value": 1.0, "unit": "count",
                "startDate": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                "endDate": datetime.now(UTC).isoformat(),
            }],
            "lastSuccessfulSync": datetime.now(UTC).isoformat(),
            "rangeComplete": True,
            "truncated": self.truncated,
            "coverage": [DAY],
            "byDay": (self.by_metric or {}).get(metric, STEPS_BY_DAY),
        }


def make_store(tmp_path):
    return SQLiteHealthStore(tmp_path / "health.sqlite3", os.urandom(32))


def make_ctx(provider, *, store=None, archive=False):
    return HealthContext(
        owner=OWNER, task_id="archive-task", store=store,
        health_data=provider,
        phone_metrics=frozenset({"steps", "sleepAnalysis", "exerciseTime"}),
        auto_archive_daily=archive, max_steps=30,
    )


def request(metrics=None):
    return PhoneDataRequest(
        metrics=metrics or ["steps"], start=TODAY, end=TODAY, sync_mode="cache_only"
    )


def archived_profile(day, metric="steps", **summary):
    return {
        "daily_records": {
            day: {"day": day, "source": "paired_iphone_healthkit_cache", "archived_at": "",
                  "stale": False, "complete": True,
                  "metrics": {metric: {"count": 3, "unit": "count", "average": None,
                                       "minimum": None, "maximum": None, "categories": {},
                                       **summary}}},
        },
    }


async def test_archive_is_off_without_explicit_consent(tmp_path):
    store = make_store(tmp_path)
    ctx = make_ctx(Provider(), store=store, archive=False)
    result = await query_phone_health_data(ctx, request())
    assert result.data["stored_in_profile"] is False
    assert "archived_days" not in result.data
    assert store.read_profile(OWNER)[0] == {}


async def test_query_archives_each_mac_calendar_day(tmp_path):
    store = make_store(tmp_path)
    provider = Provider(by_metric={"sleepAnalysis": SLEEP_BY_DAY})
    ctx = make_ctx(provider, store=store, archive=True)
    result = await query_phone_health_data(ctx, request(["steps", "sleepAnalysis"]))
    assert result.status == "success"
    assert result.data["stored_in_profile"] is True
    assert result.data["archived_days"] == [PREVIOUS, DAY]
    assert "归档" not in result.explanation  # housekeeping stays in data, not the answer

    profile, version = store.read_profile(OWNER)
    assert version == 1
    days = profile["daily_records"]
    assert set(days) == {DAY, PREVIOUS}
    assert days[DAY]["source"] == "paired_iphone_healthkit_cache"
    assert days[DAY]["complete"] is True
    assert days[DAY]["metrics"]["steps"]["raw_sample_sum"] == 30.0
    assert days[PREVIOUS]["metrics"]["steps"]["count"] == 2
    # Sleep categories are counted, never summed into hours.
    assert days[DAY]["metrics"]["sleepAnalysis"]["categories"] == {"0": 2, "2": 2}
    assert "raw_sample_sum" not in days[DAY]["metrics"]["sleepAnalysis"]


async def test_truncated_samples_still_archive_complete_by_day_aggregates(tmp_path):
    """byDay comes from every cache file, so the `limit` cap on samples cannot invalidate it."""
    store = make_store(tmp_path)
    ctx = make_ctx(Provider(truncated=True), store=store, archive=True)
    result = await query_phone_health_data(ctx, request())
    assert result.data["stored_in_profile"] is True
    profile, _ = store.read_profile(OWNER)
    day = profile["daily_records"][DAY]
    assert day["complete"] is False  # bounded sample response is still flagged
    assert day["metrics"]["steps"]["raw_sample_sum"] == 30.0


async def test_no_by_day_summary_is_not_archived(tmp_path):
    store = make_store(tmp_path)
    ctx = make_ctx(Provider(by_metric={"steps": {}}), store=store, archive=True)
    result = await query_phone_health_data(ctx, request())
    assert result.data["stored_in_profile"] is False
    assert "未归档" in result.data["archive_error"]
    assert store.read_profile(OWNER)[0] == {}


async def test_second_query_merges_days_without_losing_earlier_ones(tmp_path):
    store = make_store(tmp_path)
    await query_phone_health_data(make_ctx(Provider(), store=store, archive=True), request())
    provider = Provider(by_metric={
        "steps": {DAY: {"count": 9, "unit": "count", "raw_sample_sum": 90.0}}
    })
    result = await query_phone_health_data(make_ctx(provider, store=store, archive=True), request())
    assert result.data["archived_days"] == [DAY]
    profile, version = store.read_profile(OWNER)
    assert version == 2
    assert profile["daily_records"][PREVIOUS]["metrics"]["steps"]["count"] == 2
    assert profile["daily_records"][DAY]["metrics"]["steps"]["count"] == 9


async def test_later_exercise_query_keeps_sleep_on_the_same_day(tmp_path):
    """Regression: a per-day `records.update(days)` used to wipe the earlier sleep summary."""
    store = make_store(tmp_path)
    sleep_ctx = make_ctx(
        Provider(by_metric={"sleepAnalysis": RICH_SLEEP_BY_DAY}), store=store, archive=True
    )
    first = await query_phone_health_data(sleep_ctx, request(["sleepAnalysis"]))
    assert first.data["archived_days"] == [DAY]
    exercise_ctx = make_ctx(
        Provider(by_metric={"exerciseTime": EXERCISE_BY_DAY}), store=store, archive=True
    )
    await query_phone_health_data(exercise_ctx, request(["exerciseTime"]))

    metrics = store.read_profile(OWNER)[0]["daily_records"][DAY]["metrics"]
    assert set(metrics) == {"sleepAnalysis", "exerciseTime"}
    assert metrics["sleepAnalysis"]["asleep_minutes"] == 457.0
    assert metrics["sleepAnalysis"]["stage_minutes"]["核心睡眠"] == 250.67
    assert metrics["exerciseTime"]["raw_sample_sum"] == 9.0


def test_memory_drawer_shows_archived_days(tmp_path):
    store = make_store(tmp_path)
    payload = archived_profile(DAY, raw_sample_sum=30.0)
    payload["height_cm"] = 175
    payload["observations"] = [
        {"row_id": "r1", "name": "淋巴细胞计数", "value": 0.95, "unit": "10^9/L",
         "lower": 1.2, "upper": 3.8, "report_flag": "↓"},
    ]
    store.save_profile(OWNER, payload, 0, store.generation(OWNER))
    view = health_section(store, OWNER)
    labels = {item["label"]: item.get("value") for item in view["fields"]}
    assert view["has_profile"] is True
    assert labels["身高"] == "175 cm"
    assert "步数 30" in labels[f"健康数据 · {DAY}"]
    observation = next(item for item in view["fields"] if item["key"] == "observations")
    assert observation["value"] == "1 条"
    assert observation["details"] == ["淋巴细胞计数 0.95 10^9/L（参考 1.2–3.8） ↓"]

    remote = health_section(store, OWNER, include_values=False)
    assert any(item["label"] == f"健康数据 · {DAY}" and "value" not in item
               for item in remote["fields"])
    assert all("details" not in item for item in remote["fields"])


def test_memory_drawer_shows_sleep_duration_and_stages(tmp_path):
    store = make_store(tmp_path)
    payload = archived_profile(
        DAY, metric="sleepAnalysis", unit="category", count=39,
        asleep_minutes=457.0,
        stage_minutes={"核心睡眠": 250.67, "深睡": 61.2, "快速眼动睡眠": 144.78},
    )
    store.save_profile(OWNER, payload, 0, store.generation(OWNER))
    view = health_section(store, OWNER)
    labels = {item["label"]: item.get("value") for item in view["fields"]}
    value = labels[f"健康数据 · {DAY}"]
    assert "睡眠 7小时37分" in value
    assert "核心 250.67分钟" in value and "深睡 61.2分钟" in value
    assert "快速眼动 144.78分钟" in value
    assert "睡眠分期" not in value


class CaptureModel:
    def __init__(self):
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            content=json.dumps({"tool": "health.out_of_scope", "arguments": {}}),
            model="fake", usage=Usage(model_calls=1, input_tokens=10, output_tokens=10),
        )


async def test_daily_archive_never_enters_the_model_context(tmp_path):
    store = make_store(tmp_path)
    store.save_profile(
        OWNER, archived_profile(DAY, raw_sample_sum=9999.0), 0, store.generation(OWNER)
    )
    model = CaptureModel()
    ctx = make_ctx(Provider(), store=store)
    ctx.model, ctx.allow_model_data = model, True
    await HealthService()._plan_and_run(ctx, "查一下健康数据", SimpleNamespace(medication_question=False))
    payload = model.requests[0].messages[1].content
    assert "daily_records" not in payload
    assert "9999" not in payload
