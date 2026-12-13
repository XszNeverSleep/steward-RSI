import os

import pytest

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import BodyMetricsRequest
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.health.tools.body_metrics import BMI_STANDARD, calculate_body_metrics


@pytest.fixture
def context(tmp_path):
    return HealthContext(
        "synthetic-a", "task-a", store=SQLiteHealthStore(tmp_path / "health.db", os.urandom(32))
    )


async def test_goal_expands_metrics_and_explains(context):
    result = await calculate_body_metrics(
        context,
        BodyMetricsRequest(
            metrics=["bmi"],
            sex="male",
            age=28,
            height_cm=175,
            weight_kg=80,
            activity="light",
            goal="fat_loss",
        ),
    )
    assert result.status == "success" and result.safety_level == "L0"
    assert result.data["bmr_kcal"] == 1758.75
    assert result.data["tdee_kcal"] == 2418 and result.data["target_kcal"] == 1918
    assert BMI_STANDARD in result.explanation and "TDEE − 500" in result.explanation
    # Assert the computed values are surfaced, not the exact Chinese wording.
    assert "26.1" in result.explanation and "超重" in result.explanation
    assert "1759" in result.explanation
    assert "2418" in result.explanation and "1918" in result.explanation
    assert "175" in result.explanation and "80" in result.explanation
    assert "能量" in result.explanation and "心率" not in result.explanation


async def test_no_energy_keeps_bmi_only(context):
    result = await calculate_body_metrics(
        context,
        BodyMetricsRequest(
            metrics=["bmi"], height_cm=168, weight_kg=60, goal="fat_loss", no_energy=True
        ),
    )
    assert result.status == "success"
    assert result.data["bmi"] == 21.3
    assert "bmr_kcal" not in result.data and "tdee_kcal" not in result.data


async def test_intake_floor_is_applied_with_l1(context):
    result = await calculate_body_metrics(
        context,
        BodyMetricsRequest(
            sex="male", age=52, height_cm=162, weight_kg=58, activity="sedentary", goal="fat_loss"
        ),
    )
    assert result.data["target_kcal"] == 1500 and result.data["raw_target_kcal"] == 1105
    assert result.safety_level == "L1"


async def test_underweight_fat_loss_returns_bmi_without_target(context):
    result = await calculate_body_metrics(
        context, BodyMetricsRequest(height_cm=160, weight_kg=42, goal="fat_loss")
    )
    assert result.status == "success" and result.safety_level == "L1"
    assert result.data["bmi"] == 16.4 and "target_kcal" not in result.data
    severe = await calculate_body_metrics(context, BodyMetricsRequest(height_cm=165, weight_kg=35))
    assert severe.safety_level == "L2" and severe.data["bmi"] == 12.9


async def test_heart_rate_with_goal_does_not_require_body_data(context):
    result = await calculate_body_metrics(
        context, BodyMetricsRequest(metrics=["heart_rate"], age=47, goal="fat_loss")
    )
    assert result.status == "success"
    assert result.data["max_heart_rate"] == 173
    assert result.data["heart_rate_range"] == [104, 121]
    assert "心率" in result.explanation and "能量" not in result.explanation


async def test_conditions_raise_safety_level(context):
    result = await calculate_body_metrics(
        context, BodyMetricsRequest(metrics=["heart_rate"], age=58, conditions=["冠心病"])
    )
    assert result.safety_level == "L2" and result.data["max_heart_rate"] == 162
    assert "心内科" in result.explanation


async def test_missing_fields_are_all_reported(context):
    result = await calculate_body_metrics(context, BodyMetricsRequest(height_cm=170, weight_kg=65))
    assert result.status == "need_info"
    assert set(result.data["missing_fields"]) == {"age", "sex", "activity"}
    assert result.data["bmi"] == 22.5
    assert "22.5" in result.explanation and "正常" in result.explanation
    for label in ("年龄", "性别", "活动水平"):
        assert label in result.explanation


async def test_bmi_only_reports_the_value_without_extra_questions(context):
    result = await calculate_body_metrics(
        context, BodyMetricsRequest(metrics=["bmi"], height_cm=175, weight_kg=80)
    )
    assert result.status == "success"
    assert result.data["missing_fields"] == []
    assert "26.1" in result.explanation and "超重" in result.explanation
    assert "175" in result.explanation and "80" in result.explanation
    assert "能量" not in result.explanation and "心率" not in result.explanation
    assert "bmr_kcal" not in result.data and "tdee_kcal" not in result.data


def test_clarification_labels_are_chinese():
    from personal_agent.agents.health.service import clarify_label

    assert clarify_label("profile.activity") == "活动水平"
    assert clarify_label("sex") == "性别"
    assert clarify_label("unknown_field") == "unknown_field"
