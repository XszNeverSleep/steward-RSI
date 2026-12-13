import copy
import json
from datetime import date

import pytest

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.phone_sharing import (
    UNITS,
    authorized_measurements,
    measurement,
)
from personal_agent.agents.health.schemas import HealthAbilityResult
from personal_agent.agents.health.service import HealthService, for_external_reply
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse


def sample(value=1234567, metric="steps", unit="count"):
    return {"type": metric, "value": value, "unit": unit,
            "startDate": "2026-11-24T01:00:00+00:00", "endDate": "2026-11-24T01:01:00+00:00",
            "id": "PRIVATE-ID", "sourceName": "PRIVATE-DEVICE", "metadata": {"secret": "PRIVATE-META"}}


def result():
    return HealthAbilityResult(sub_function="HEALTH_DATA", safety_level="L0", data={
        "metrics": {"steps": {"samples": [sample()], "count": 1, "returned": 1,
                              "rangeComplete": True, "stale": False},
                    "heartRate": {"samples": [sample(78, "heartRate", "count/min")]}},
        "external_model_sent": False,
    }, explanation="未发送外部模型")


class Model:
    def __init__(self, failing=False):
        self.requests = []
        self.failing = failing

    async def complete(self, request):
        self.requests.append(request)
        if self.failing:
            raise HealthError("synthetic failure")
        return ModelResponse(content="合成回复", model="synthetic",
                             usage=Usage(model_calls=1, input_tokens=10, output_tokens=10))


def test_projection_default_is_metadata_only_and_does_not_mutate():
    data = result().model_dump(mode="json")
    saved = copy.deepcopy(data)
    view = for_external_reply(data)
    assert "1234567" not in json.dumps(view)
    assert "PRIVATE" not in json.dumps(view)
    assert view["data"]["phone_samples_withheld"]
    assert data == saved


def test_only_selected_values_and_safe_fields_sent():
    view = for_external_reply(result().model_dump(mode="json"), frozenset({"steps"}))
    text = json.dumps(view, ensure_ascii=False)
    assert "1234567" in text
    assert "PRIVATE" not in text
    assert "78" not in text
    assert "samples" not in view["data"]["metrics"]["steps"]
    assert view["data"]["metrics"]["steps"]["measurement_statistics"]["raw_sample_sum"] == 1234567
    assert view["data"]["phone_measurements_authorized"]
    assert "未发送外部模型" not in view["explanation"]


def test_authorized_metric_without_records_is_not_reported_as_unauthorised():
    """An empty cache is "no records", not "user has not authorised values"."""
    empty = HealthAbilityResult(
        sub_function="HEALTH_DATA", safety_level="L0",
        data={"metrics": {"sleepAnalysis": {"samples": [], "count": 0,
                                            "rangeComplete": True, "stale": False}},
              "external_model_sent": False},
        explanation="已读取你手机同步过来的健康记录。",
    )
    view = for_external_reply(empty.model_dump(mode="json"), frozenset({"sleepAnalysis"}))
    assert view["data"]["phone_measurements_authorized"] is True
    assert view["data"]["metrics"]["sleepAnalysis"]["measurement_count"] == 0
    assert "没有有效测量记录" in view["data"]["metrics"]["sleepAnalysis"]["measurement_note"]
    assert "请正面回答用户所问" in view["explanation"] and "inferred_assessment" in view["explanation"]


def daily_totals_result():
    """A truncated steps response: 77/107 are sample values, 10334/21812 are the real daily sums."""
    by_day = {
        "2026-12-03": {"count": 261, "unit": "count", "raw_sample_sum": 10334.0},
        "2026-12-04": {"count": 218, "unit": "count", "raw_sample_sum": 21812.0},
    }
    return HealthAbilityResult(
        sub_function="HEALTH_DATA", safety_level="L0",
        data={
            "metrics": {"steps": {"samples": [sample(77)], "count": 10334, "returned": 200,
                                  "truncated": True, "rangeComplete": True, "stale": False,
                                  "byDay": by_day}},
            "coverage_by_day": {
                day: {"counts": {"steps": item["count"]},
                      "totals": {"steps": {"value": item["raw_sample_sum"], "unit": "count"}},
                      "archived": False}
                for day, item in by_day.items()
            },
            "available_days": ["2026-12-03", "2026-12-04"],
            "missing_days": ["2026-12-01", "2026-12-02", "2026-12-05"],
            "inferred_summary": "已核对 5 天：2 天有记录。",
            "external_model_sent": False,
        },
        explanation="已读取你手机同步过来的健康记录。",
    )


def test_by_day_sums_are_projected_and_assessment_uses_totals():
    view = for_external_reply(daily_totals_result().model_dump(mode="json"), frozenset({"steps"}))
    steps = view["data"]["metrics"]["steps"]
    assert "samples" not in steps and steps["samples_withheld"]
    assert steps["byDay"]["2026-12-04"]["raw_sample_sum"] == 21812.0
    assert steps["measurement_statistics"]["truncated"] is True
    assert steps["measurement_statistics"]["returned"] == 200
    assert "逐日合计" in steps["measurement_statistics"]["note"]
    assessment = view["data"]["inferred_assessment"]
    assert "10334" in assessment and "21812" in assessment and "最高" in assessment
    assert "261步" not in assessment and "77步" not in assessment
    assert "counts只是样本条数" in view["explanation"]


async def test_reply_writer_gets_per_day_totals_and_anti_counts_rules():
    model = Model()
    ctx = HealthContext("synthetic", "task", model=model, allow_model_data=True,
                        allow_phone_values_to_model=True,
                        model_phone_metrics=frozenset({"steps"}),
                        phone_metrics=frozenset({"steps"}))
    await HealthService().compose_reply(ctx, "最近一周我的运动量怎么样", daily_totals_result())
    payload = json.loads(model.requests[-1].messages[-1].content)
    assert "10334" in json.dumps(payload["result"], ensure_ascii=False)
    assert "21812" in json.dumps(payload["result"], ensure_ascii=False)
    system = model.requests[-1].messages[0].content
    assert "coverage_by_day[day].totals" in system
    assert "counts只是样本条数" in system


def test_sleep_assessment_gives_a_plain_conclusion():
    from personal_agent.agents.health.phone_sharing import sleep_assessment

    periods = [
        {"local_end": "2026-12-03T08:00:00+08:00", "asleep_minutes": 457},
        {"local_end": "2026-12-05T07:00:00+08:00", "asleep_minutes": 269},
    ]
    text = sleep_assessment(periods, ["2026-12-03", "2026-12-05"], ["x"] * 5)
    assert "常见的 7–9 小时区间" in text and "明显偏短" in text
    assert "两晚差异较大" in text and "不能代表整周" in text


def test_background_sync_noise_is_not_sent_to_the_reply_writer():
    from personal_agent.agents.health.service import for_external_reply

    result = HealthAbilityResult(
        sub_function="HEALTH_DATA", safety_level="L0",
        data={"metrics": {"sleepAnalysis": {"samples": [], "count": 0}},
              "available_days": [], "missing_days": ["2026-12-01"],
              "sync_error_kind": "unknown", "sync_error": "同步未完成", "retry_hint": "再试一次"},
        explanation="已读取你手机同步过来的健康记录。",
    )
    view = for_external_reply(result.model_dump(mode="json"), frozenset({"sleepAnalysis"}))
    for key in ("sync_error_kind", "sync_error", "retry_hint"):
        assert key not in view["data"]
    assert "同步指引" in view["explanation"]


def test_contextual_review_is_detected_from_the_user_words():
    from personal_agent.agents.health.service import is_contextual_review

    assert is_contextual_review("这睡眠ok吗 [用户原话：这睡眠ok吗] [上文：user: 前一周我的睡眠质量怎么样]")
    assert not is_contextual_review("前一周我的睡眠质量怎么样")


def test_hard_limits_and_raw_statistics_never_claim_official_total():
    records = [sample(1) for _ in range(1000)]
    view = authorized_measurements("steps", records, 60)
    assert len(view["measurements"]) == 20
    assert view["measurements_omitted"] == 980
    assert view["measurement_statistics"]["raw_sample_sum"] == 1000
    assert view["not_apple_official_total"]
    assert not view["source_deduplication_complete"]
    assert authorized_measurements("steps", records, 0)["measurements"] == []


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), -1, "123"])
def test_invalid_values_not_forwarded(value):
    assert measurement("steps", sample(value)) is None


def test_units_and_timestamps_validated():
    assert measurement("steps", sample(unit="<injection>")) is None
    assert measurement("heartRate", sample()) is None
    for key, value in [("startDate", "unknown"), ("endDate", "2026-11-24T01:00:00"),
                       ("endDate", "2025-01-01T00:00:00Z")]:
        row = sample()
        row[key] = value
        assert measurement("steps", row) is None


def test_sleep_is_category_and_missing_not_zero():
    data = authorized_measurements("sleepAnalysis", [sample(3, "sleepAnalysis", "category")], 60)
    assert "measurement_statistics" not in data
    assert data["measurements"][0]["value"] == 3
    empty = authorized_measurements("steps", [], 60)
    assert "measurement_statistics" not in empty
    assert "不表示" in empty["measurement_note"]


async def test_compose_requires_both_consents_and_scope_intersection():
    model = Model()
    ctx = HealthContext("synthetic", "task", model=model, allow_model_data=True,
                        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"steps", "heartRate"}),
                        phone_metrics=frozenset({"steps"}))
    reply = await HealthService().compose_reply(ctx, "查询步数", result())
    assert reply == "合成回复"
    import json as _json

    payload = _json.loads(model.requests[-1].messages[-1].content)
    # Only the result is checked: the payload also carries the current time, which can
    # contain "78" by coincidence and made this assertion flaky.
    result_text = _json.dumps(payload.get("result"), ensure_ascii=False)
    assert "1234567" in result_text and "PRIVATE" not in result_text
    assert "78" not in result_text
    assert ctx.phone_values_reply_completed
    ctx.allow_phone_values_to_model = False
    await HealthService().compose_reply(ctx, "查询步数", result())
    assert "1234567" not in model.requests[-1].messages[-1].content
    assert not ctx.phone_values_reply_completed
    ctx.allow_model_data = False
    ctx.allow_phone_values_to_model = True
    count = len(model.requests)
    await HealthService().compose_reply(ctx, "查询步数", result())
    assert len(model.requests) == count
    assert not ctx.phone_values_reply_completed


async def test_failed_reply_not_marked_complete():
    ctx = HealthContext("synthetic", "task", model=Model(True), allow_model_data=True,
                        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"steps"}),
                        phone_metrics=frozenset({"steps"}))
    await HealthService().compose_reply(ctx, "查询步数", result())
    assert not ctx.phone_values_reply_completed


def test_all_ten_metrics_fit_projection_budget():
    data = {"data": {"metrics": {metric: {"samples": [sample(1, metric, min(units))] * 20}
                                 for metric, units in UNITS.items()}}}
    view = for_external_reply(data, frozenset(UNITS))
    assert len(view["data"]["metrics"]) == 10
    assert sum(item["measurement_count"] for item in view["data"]["metrics"].values()) == 200
    assert all(item["measurement_count"] == 20 for item in view["data"]["metrics"].values())


async def test_model_answer_is_not_overridden_and_reply_receives_history():
    data = result()
    data.data["metrics"].pop("heartRate")
    data.data["metrics"]["steps"].update(samples=[sample(593)], coverage={date.today().isoformat(): {}}, rangeComplete=True)
    ctx = HealthContext("synthetic", "task", model=Model(), allow_model_data=True,
                        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"steps"}),
                        phone_metrics=frozenset({"steps"}), conversation_history="user: 今天走了多少步？")
    reply = await HealthService().compose_reply(ctx, "步数是多少，还需要补充数据吗？", data)
    assert reply == "合成回复"
    assert ctx.phone_values_reply_completed
    payload = json.loads(ctx.model.requests[-1].messages[-1].content)
    assert payload["conversation_history"] == ctx.conversation_history
    assert payload["user_request"] == "步数是多少，还需要补充数据吗？"
    from datetime import datetime

    assert datetime.fromisoformat(payload["current_local_time"]).utcoffset() is not None


def test_sleep_periods_include_local_dates_across_midnight(monkeypatch):
    import time

    row = sample(3, "sleepAnalysis", "category")
    row.update(startDate="2026-11-23T15:30:00Z", endDate="2026-11-23T22:30:00Z")
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Asia/Shanghai")
            time.tzset()
            period = authorized_measurements("sleepAnalysis", [row], 20)["sleep_summary"]["periods"][0]
            assert period["local_start"] == "2026-11-23T23:30:00+08:00"
            assert period["local_end"] == "2026-11-24T06:30:00+08:00"
            assert period["first_asleep_start"] == "2026-11-23T15:30:00+00:00"
            assert period["last_asleep_end"] == "2026-11-23T22:30:00+00:00"
            assert period["asleep_minutes"] == 420
    finally:
        time.tzset()


def test_sleep_summary_merges_overlap_and_does_not_count_awake_or_in_bed_as_sleep():
    def record(code, start, end):
        row = sample(code, "sleepAnalysis", "category")
        row.update(startDate=start, endDate=end)
        return row

    records = [
        record(0, "2026-11-23T22:00:00Z", "2026-11-24T07:00:00Z"),
        record(1, "2026-11-23T23:00:00Z", "2026-11-24T06:00:00Z"),
        record(3, "2026-11-24T00:00:00Z", "2026-11-24T02:00:00Z"),
        record(4, "2026-11-24T02:00:00Z", "2026-11-24T04:00:00Z"),
        record(2, "2026-11-24T06:00:00Z", "2026-11-24T07:00:00Z"),
    ]
    data = authorized_measurements("sleepAnalysis", records * 10, 20)
    summary = data["sleep_summary"]
    assert len(data["measurements"]) == 20
    assert summary["record_count"] == 50
    assert summary["asleep_minutes"] == 420
    assert summary["stage_minutes"]["卧床"] == 540
    assert summary["stage_minutes"]["清醒"] == 60
    assert summary["stage_minutes"]["深睡"] == 120
    assert "PRIVATE" not in json.dumps(data)
    only_bed = authorized_measurements("sleepAnalysis", records[:1], 20)
    assert "asleep_minutes" not in only_bed["sleep_summary"]
    assert "periods" not in only_bed["sleep_summary"]
    period = summary["periods"][0]
    assert period["first_asleep_start"] == "2026-11-23T23:00:00+00:00"
    assert period["last_asleep_end"] == "2026-11-24T06:00:00+00:00"
    assert period["asleep_minutes"] == 420


def test_sleep_separates_nights_and_naps_with_bounded_periods():
    rows = []
    for day in range(1, 21):
        row = sample(3, "sleepAnalysis", "category")
        row.update(startDate=f"2026-11-{day:02}T00:00:00+08:00",
                   endDate=f"2026-11-{day:02}T07:00:00+08:00")
        rows.append(row)
    nap = sample(3, "sleepAnalysis", "category")
    nap.update(startDate="2026-11-20T13:00:00+08:00", endDate="2026-11-20T14:00:00+08:00")
    summary = authorized_measurements("sleepAnalysis", rows + [nap], 20)["sleep_summary"]
    assert len(summary["periods"]) == 14
    assert summary["periods_omitted"] == 7
    assert summary["periods"][-2]["asleep_minutes"] == 420
    assert summary["periods"][-1]["asleep_minutes"] == 60


@pytest.mark.parametrize("content", ["", "未完成的半句回答"])
async def test_reply_output_limit_not_marked_complete(content):
    class LimitedModel(Model):
        async def complete(self, request):
            assert request.params["max_tokens"] == 6000
            response = await super().complete(request)
            return response.model_copy(update={"content": content, "finish_reason": "length"})

    ctx = HealthContext("synthetic", "task", model=LimitedModel(), allow_model_data=True,
                        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"steps"}),
                        phone_metrics=frozenset({"steps"}))
    reply = await HealthService().compose_reply(ctx, "步数是多少", result())
    assert reply == "这次分析没有完成，请稍后重试。"
    assert not ctx.phone_values_reply_completed
    assert ctx.phone_values_reply_error == "output_limit"


async def test_empty_model_reply_not_marked_as_analysis_complete():
    class EmptyModel(Model):
        async def complete(self, request):
            response = await super().complete(request)
            return response.model_copy(update={"content": ""})

    ctx = HealthContext("synthetic", "task", model=EmptyModel(), allow_model_data=True,
                        allow_phone_values_to_model=True, model_phone_metrics=frozenset({"steps"}),
                        phone_metrics=frozenset({"steps"}))
    reply = await HealthService().compose_reply(ctx, "步数是多少", result())
    assert reply == "这次分析没有完成，请稍后重试。"
    assert not ctx.phone_values_reply_completed
    assert ctx.phone_values_reply_error == "empty_reply"


def test_sleep_duration_is_rounded_once_into_hours_and_minutes():
    from personal_agent.agents.health.phone_sharing import hours_minutes

    assert hours_minutes(479.55) == "8小时0分"
    assert hours_minutes(462.13) == "7小时42分"
