import os
from typing import ClassVar

import pytest

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import (
    DeviceReading,
    DeviceReadingRequest,
    MediaExtraction,
)
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.health.tools.device import DEVICE_NOTES, read_device_data
from personal_agent.contracts.media import MediaRef

SCALE_ROWS = [
    {"metric": "weight_kg", "label": "体重", "value": 107.6, "unit": "公斤", "confidence": 0.95},
    {"metric": "bmi", "label": "BMI", "value": 31.4, "unit": "", "confidence": 0.95},
    {"metric": "body_fat_pct", "label": "体脂率", "value": 30.2, "unit": "%", "confidence": 0.95},
    {
        "metric": "visceral_fat_level",
        "label": "内脏脂肪",
        "value": 16,
        "unit": "",
        "confidence": 0.5,
    },
]


class FakeM0:
    def __init__(self, rows, device_type="body_scale"):
        self.rows, self.device_type, self.calls = rows, device_type, 0

    async def extract(self, refs, kind, agent_id):
        self.calls += 1
        return MediaExtraction(
            kind=kind,
            device_type=self.device_type,
            rows=[{"row_id": f"d{i}", "source": "media"} | r for i, r in enumerate(self.rows, 1)],
        )


def make_ctx(tmp_path, parser):
    ref = MediaRef(
        media_id="img-1", mime_type="image/png", uri="test:1", sha256="0" * 64, source="user"
    )
    return HealthContext(
        "synthetic-a",
        "task-a",
        store=SQLiteHealthStore(tmp_path / "health.db", os.urandom(32)),
        media_parser=parser,
        media={"img-1": ref},
        media_scope=frozenset({"img-1"}),
    )


async def test_image_readings_require_confirmation_before_interpretation(tmp_path):
    ctx = make_ctx(tmp_path, FakeM0(SCALE_ROWS))
    first = await read_device_data(ctx, DeviceReadingRequest(media_ids=["img-1"]))
    assert first.status == "need_info" and first.data["needs_confirmation"]
    assert "readings" not in first.data and first.data["low_confidence_rows"] == ["d4"]
    token = first.data["confirmation_id"]
    with pytest.raises(Exception, match="用户明确确认"):
        ctx.confirmations.take(token, ctx, "device")
    clear = [r for r in ctx.confirmations.peek(token, ctx).payload["rows"] if r["row_id"] != "d4"]
    token = ctx.confirmations.revise_rows(token, ctx, clear)
    ctx.accepted_confirmations = frozenset({token})
    done = await read_device_data(ctx, DeviceReadingRequest(confirmation_id=token))
    assert done.status == "success" and done.safety_level == "L1"
    by_metric = {r["metric"]: r for r in done.data["readings"]}
    assert by_metric["bmi"]["flag"] == "肥胖" and by_metric["weight_kg"]["value"] == 107.6
    assert done.data["unconfirmed"] == ["内脏脂肪"] and done.data["origin"] == "image"
    assert "精度有限" in done.explanation and "不构成医疗诊断" in done.explanation


async def test_model_cannot_confirm_on_behalf_of_user(tmp_path):
    ctx = make_ctx(tmp_path, FakeM0(SCALE_ROWS[:2]))
    first = await read_device_data(ctx, DeviceReadingRequest(media_ids=["img-1"]))
    forged = await read_device_data(
        ctx, DeviceReadingRequest(confirmation_id=first.data["confirmation_id"])
    )
    assert forged.status == "need_info" and "readings" not in forged.data


async def test_text_readings_cannot_claim_media_source(tmp_path):
    ctx = make_ctx(tmp_path, None)
    spoofed = await read_device_data(
        ctx,
        DeviceReadingRequest(
            readings=[DeviceReading(row_id="r1", metric="systolic_mmhg", value=120, source="media")]
        ),
    )
    assert spoofed.status == "need_info"


async def test_blood_pressure_text_and_critical_values(tmp_path):
    ctx = make_ctx(tmp_path, None)
    normal = await read_device_data(
        ctx,
        DeviceReadingRequest(
            readings=[
                DeviceReading(row_id="r1", metric="systolic_mmhg", value=108, unit="mmHg"),
                DeviceReading(row_id="r2", metric="diastolic_mmhg", value=53, unit="mmHg"),
                DeviceReading(row_id="r3", metric="pulse_bpm", value=104, unit="bpm"),
            ]
        ),
    )
    flags = {r["metric"]: r["flag"] for r in normal.data["readings"]}
    assert normal.status == "success" and flags["pulse_bpm"] == "偏快"
    assert flags["diastolic_mmhg"] == "偏低" and DEVICE_NOTES["blood_pressure"] in normal.explanation
    crisis = await read_device_data(
        ctx,
        DeviceReadingRequest(
            readings=[DeviceReading(row_id="r1", metric="systolic_mmhg", value=190, unit="mmHg")]
        ),
    )
    assert crisis.status == "safety_confirm" and crisis.safety_level == "L3"


async def test_unit_conversion_and_implausible_rows_dropped(tmp_path):
    rows = [
        {"metric": "weight_kg", "label": "体重", "value": 150, "unit": "斤", "confidence": 0.95},
        {
            "metric": "bmr_kcal",
            "label": "基础代谢",
            "value": 6700,
            "unit": "kJ",
            "confidence": 0.95,
        },
        {"metric": "spo2_pct", "label": "血氧", "value": 180, "unit": "%", "confidence": 0.95},
    ]
    ctx = make_ctx(tmp_path, FakeM0(rows))
    first = await read_device_data(ctx, DeviceReadingRequest(media_ids=["img-1"]))
    candidates = {c["label"]: c for c in first.data["candidates"]}
    assert candidates["体重"]["value"] == 75 and candidates["体重"]["conversion"] == "斤 ÷ 2"
    assert round(candidates["基础代谢"]["value"]) == 1601
    assert "血氧" not in candidates and first.data["dropped_rows"] == 1


async def test_report_multiple_marked_abnormal_is_l2_and_unitless_rows_allowed(tmp_path):
    from personal_agent.agents.health.schemas import Indicator, ReportRequest
    from personal_agent.agents.health.tools.report import analyze_health_report

    ctx = make_ctx(tmp_path, None)
    rows = [
        Indicator(row_id="1", name="ALT", value=108, lower=0, upper=40),
        Indicator(row_id="2", name="AST", value=80, lower=0, upper=40),
        Indicator(row_id="3", name="GGT", value=76, lower=0, upper=50),
        Indicator(row_id="4", name="总胆红素", value=95.8, report_flag="↑"),
        Indicator(row_id="5", name="白蛋白", value=45),
    ]
    result = await analyze_health_report(ctx, ReportRequest(mode="full", indicators=rows))
    assert result.status == "success" and result.safety_level == "L2"
    flags = {r["name"]: r["flag"] for r in result.data["indicators"]}
    assert flags["总胆红素"] == "↑" and flags["GGT"] == "↑"
    assert result.data["unrated"] == ["白蛋白 45"]
    single = await analyze_health_report(
        ctx, ReportRequest(mode="full", indicators=[rows[0].model_copy(update={"value": 45})])
    )
    assert single.safety_level == "L1"


async def test_report_qualitative_rows(tmp_path):
    from conftest import ScreeningModel

    from personal_agent.agents.health.schemas import Indicator, ReportRequest
    from personal_agent.agents.health.tools.report import analyze_health_report

    # These rows arrive already structured (image layer / direct input): the model judges each
    # qualitative result, since no keyword rule decides positive vs negative any more.
    ctx = make_ctx(tmp_path, None)
    ctx.model, ctx.allow_model_data = ScreeningModel(), True
    rows = [
        Indicator(row_id="1", name="尿蛋白", result_text="2+"),
        Indicator(row_id="2", name="尿潜血", result_text="3+"),
        Indicator(row_id="3", name="尿糖", result_text="阴性"),
        Indicator(row_id="4", name="尿白细胞", value=25, unit="/μL", lower=0, upper=10),
    ]
    result = await analyze_health_report(ctx, ReportRequest(mode="full", indicators=rows))
    flags = {r["name"]: r["flag"] for r in result.data["indicators"]}
    assert flags == {"尿蛋白": "阳性", "尿潜血": "阳性", "尿糖": "正常", "尿白细胞": "↑"}
    assert result.safety_level == "L2"  # two strongly positive rows (2+, 3+)
    with pytest.raises(ValueError):
        Indicator(row_id="5", name="尿酮体")


async def test_nutrition_label_converts_kj_and_flags_high_energy(tmp_path):
    from personal_agent.agents.health.schemas import DietRequest, FoodItem, NutritionLabel
    from personal_agent.agents.health.tools.diet import manage_diet

    ctx = make_ctx(tmp_path, None)
    label = NutritionLabel(energy_kj=2042, protein_g=0.9, fat_g=23.9, carbs_g=51.9, sodium_mg=600)
    result = await manage_diet(
        ctx, DietRequest(mode="estimate", items=[FoodItem(name="薯片", label_per_100g=label)])
    )
    row = result.data["items"][0]
    assert result.status == "success" and row["kcal"] == 488.0
    assert row["per_100g"]["energy_kcal"] == 488.0 and row["conversion"]
    assert set(row["label_flags"]) == {"高能量", "高脂肪", "高钠"}
    assert row["portion_assumption"] is True


async def test_prior_context_values_are_not_reparsed_as_new_results(tmp_path):
    from conftest import ScreeningModel

    from personal_agent.agents.health.schemas import ReportRequest
    from personal_agent.agents.health.tools.report import (
        analyze_health_report,
        strip_leading_context,
    )

    # The leading context block is removed before the model reads the text, so the stale
    # highlighted 61 can never come back as this turn's reading.
    text = '[上文：已标黄"血糖 61 mmol/L"并请用户核对] 血糖 6.1 mmol/L (3.9-6.1)'
    assert strip_leading_context(text).startswith("血糖 6.1")
    assert "61" not in strip_leading_context(text)

    class Reader(ScreeningModel):
        reports: ClassVar[dict] = {
            "血糖 6.1": [{"row_id": "1", "name": "血糖", "value": 6.1, "unit": "mmol/L",
                          "lower": 3.9, "upper": 6.1}]
        }

    ctx = make_ctx(tmp_path, None)
    ctx.model, ctx.allow_model_data = Reader(), True
    result = await analyze_health_report(ctx, ReportRequest(mode="full", text=text))
    assert result.safety_level != "L3"
    assert [r["value"] for r in result.data["indicators"]] == [6.1]
