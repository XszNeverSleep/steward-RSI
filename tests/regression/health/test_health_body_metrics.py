import os

import pytest

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import BodyMetricsRequest
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.health.tools.body_metrics import calculate_body_metrics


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
    assert "中国标准" in result.explanation and "TDEE − 500" in result.explanation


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
