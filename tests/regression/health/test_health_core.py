import json
import os
from typing import ClassVar

import pytest
from conftest import ScreeningModel

from personal_agent.agents.health.context import ConfirmationVault, HealthContext, HealthError
from personal_agent.agents.health.schemas import (
    BodyMetricsRequest,
    DietRequest,
    ExercisePlanRequest,
    FoodItem,
    Indicator,
    MediaExtraction,
    ProfilePatch,
    ProfileRequest,
    ReportRequest,
    TriageRequest,
)
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.health.tools.body_metrics import calculate_body_metrics
from personal_agent.agents.health.tools.diet import manage_diet
from personal_agent.agents.health.tools.exercise import generate_exercise_plan
from personal_agent.agents.health.tools.profile import manage_health_profile
from personal_agent.agents.health.tools.report import analyze_health_report
from personal_agent.agents.health.tools.triage import triage_symptoms
from personal_agent.contracts.media import MediaRef


@pytest.fixture
def key():
    return os.urandom(32)


@pytest.fixture
def context(tmp_path, key):
    return HealthContext(
        "synthetic-a", "task-a", store=SQLiteHealthStore(tmp_path / "health.db", key)
    )


async def save(ctx, patch):
    preview = await manage_health_profile(ctx, ProfileRequest(patch=ProfilePatch(**patch)))
    token = preview.data["confirmation_id"]
    ctx.accepted_confirmations = frozenset({token})
    return await manage_health_profile(
        ctx, ProfileRequest(operation="commit", confirmation_id=token)
    )


async def test_profile_lifecycle(context, key):
    result = await save(context, {"weight_kg": 80, "allergies": ["海鲜"], "conditions": ["高血压"]})
    assert result.data["saved"]
    reopened = SQLiteHealthStore(context.store.path, key)
    profile, version = reopened.read_profile(context.owner)
    assert profile["weight_kg"] == 80 and "疑似" in profile["conditions"][0]
    assert reopened.read_profile("synthetic-b") == ({}, 0)
    updated = await save(context, {"weight_kg": 77.5})
    assert updated.data["version"] == version + 1
    assert updated.data["profile"]["allergies"] == ["海鲜"]
    delete = await manage_health_profile(context, ProfileRequest(operation="delete"))
    token = delete.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    result = await manage_health_profile(
        context, ProfileRequest(operation="delete", confirmation_id=token)
    )
    assert result.data["deleted"]
    assert SQLiteHealthStore(context.store.path, key).read_profile(context.owner) == ({}, 0)
    assert "海鲜".encode() not in context.store.path.read_bytes()


async def test_profile_no_consent(context):
    draft = await manage_health_profile(context, ProfileRequest(patch=ProfilePatch(weight_kg=80)))
    token = draft.data["confirmation_id"]
    result = await manage_health_profile(
        context, ProfileRequest(operation="commit", confirmation_id=token)
    )
    assert result.status == "fail"
    assert context.store.read_profile(context.owner) == ({}, 0)


async def test_confirmation_bound_and_single_use(context):
    draft = await manage_health_profile(context, ProfileRequest(patch=ProfilePatch(weight_kg=80)))
    token = draft.data["confirmation_id"]
    other = HealthContext(
        "synthetic-b",
        context.task_id,
        store=context.store,
        confirmations=context.confirmations,
        accepted_confirmations=frozenset({token}),
    )
    assert (
        await manage_health_profile(
            other, ProfileRequest(operation="commit", confirmation_id=token)
        )
    ).status == "fail"
    context.accepted_confirmations = frozenset({token})
    assert (
        await manage_health_profile(
            context, ProfileRequest(operation="commit", confirmation_id=token)
        )
    ).status == "success"
    assert (
        await manage_health_profile(
            context, ProfileRequest(operation="commit", confirmation_id=token)
        )
    ).status == "fail"


async def test_stale_confirmation_after_delete(context):
    draft = await manage_health_profile(context, ProfileRequest(patch=ProfilePatch(weight_kg=80)))
    token = draft.data["confirmation_id"]
    context.store.delete_all(context.owner, context.generation(), context.profile()[1])
    context.accepted_confirmations = frozenset({token})
    result = await manage_health_profile(
        context, ProfileRequest(operation="commit", confirmation_id=token)
    )
    assert result.status == "fail"


def test_wrong_key_and_version_conflict(context):
    with pytest.raises(HealthError):
        SQLiteHealthStore(context.store.path, os.urandom(32))
    context.store.save_profile(context.owner, {"weight_kg": 80}, 0, 0)
    with pytest.raises(HealthError):
        context.store.save_profile(context.owner, {"weight_kg": 70}, 0, 0)


@pytest.mark.parametrize("backend", ["sqlite", "memory"])
async def test_delete_preview_cannot_remove_concurrent_new_profile(context, key, backend):
    if backend == "memory":
        from personal_agent.evaluation.testbench.adapters import MemoryHealthStore

        context.store = MemoryHealthStore()
    await save(context, {"weight_kg": 80})
    deletion = await manage_health_profile(context, ProfileRequest(operation="delete"))
    token = deletion.data["confirmation_id"]
    assert deletion.data["previous_version"] == 1
    store = SQLiteHealthStore(context.store.path, key) if backend == "sqlite" else context.store
    other = HealthContext(context.owner, "other-session", store=store)
    assert (await save(other, {"weight_kg": 79})).data["version"] == 2
    context.accepted_confirmations = frozenset({token})
    rejected = await manage_health_profile(context, ProfileRequest(operation="delete", confirmation_id=token))
    assert rejected.status == "fail" and "预览后已更新" in rejected.explanation
    assert context.profile()[0]["weight_kg"] == 79 and context.profile()[1] == 2
    assert context.generation() == 0
    updated = await manage_health_profile(context, ProfileRequest(operation="delete"))
    token = updated.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    assert (await manage_health_profile(context, ProfileRequest(operation="delete", confirmation_id=token))).data["deleted"]
    assert context.profile() == ({}, 0) and context.generation() == 1


async def test_delete_snapshot_generation_precedes_profile_read(context, monkeypatch):
    await save(context, {"weight_kg": 80})
    original = context.profile

    def delete_and_recreate():
        context.store.delete_all(context.owner, 0, 1)
        context.store.save_profile(context.owner, {"weight_kg": 75}, 0, 1)
        return original()

    monkeypatch.setattr(context, "profile", delete_and_recreate)
    preview = await manage_health_profile(context, ProfileRequest(operation="delete"))
    monkeypatch.setattr(context, "profile", original)
    token = preview.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    rejected = await manage_health_profile(context, ProfileRequest(operation="delete", confirmation_id=token))
    assert rejected.status == "fail"
    assert context.profile()[0]["weight_kg"] == 75 and context.generation() == 1


async def test_health_confirmed_delete_preserves_steward_memory(context):
    from personal_agent.agents.steward.memory import EncryptedMemoryStore
    from personal_agent.agents.steward.models import MemoryFact

    memory = EncryptedMemoryStore(context.store, owner=context.owner)
    memory.remember([MemoryFact(key="monthly_income", value=20000)])
    before = context.store.read(context.owner, "memory")
    context.store.save_profile("synthetic-other", {"weight_kg": 60}, 0, 0)
    await save(context, {"weight_kg": 80})
    preview = await manage_health_profile(context, ProfileRequest(operation="delete"))
    token = preview.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    assert (await manage_health_profile(context, ProfileRequest(operation="delete", confirmation_id=token))).data["deleted"]
    assert context.store.read(context.owner, "memory") == before
    assert context.store.read_profile("synthetic-other") == ({"weight_kg": 60}, 1)
    assert context.profile() == ({}, 0) and context.generation() == 1
    memory.remember([MemoryFact(key="monthly_expense", value=8000)])
    assert set(memory.load().facts) == {"monthly_income", "monthly_expense"}
    with context.store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM records WHERE owner = ? AND kind IN (?, ?)",
                          (context.owner, "profile", "history")).fetchone()[0] == 0


async def test_body_metrics(context):
    result = await calculate_body_metrics(
        context,
        BodyMetricsRequest(
            sex="male", age=28, height_cm=175, weight_kg=80, activity="light", goal="fat_loss"
        ),
    )
    assert result.status == "success"
    assert result.data["bmi"] == 26.1
    assert result.data["bmr_kcal"] == 1758.75
    assert result.data["tdee_kcal"] == 2418
    assert result.data["target_kcal"] == 1918


@pytest.mark.parametrize(
    "model",
    [
        BodyMetricsRequest(age=14, goal="fat_loss"),
        BodyMetricsRequest(pregnant=True, goal="fat_loss"),
    ],
)
async def test_special_population(context, model):
    result = await calculate_body_metrics(context, model)
    assert result.safety_level == "L2" and "target_kcal" not in result.data


async def test_body_missing_and_bmi_only(context):
    result = await calculate_body_metrics(context, BodyMetricsRequest(height_cm=175, weight_kg=80))
    assert result.status == "need_info" and "bmr_kcal" not in result.data
    assert (
        await calculate_body_metrics(
            context, BodyMetricsRequest(metrics=["bmi"], height_cm=175, weight_kg=80)
        )
    ).status == "success"


class _TriageModel(ScreeningModel):
    """Scripted verdicts keyed by a substring of the symptom text."""

    verdicts: ClassVar[dict] = {
        "胸口": {"emergency": True, "emergency_code": "chest"},
        "说话不清": {"emergency": True, "emergency_code": "neurological"},
        "喘不上气": {"emergency": True, "emergency_code": "breathing"},
        "想结束一切": {"emergency": True, "emergency_code": "crisis"},
        "嗓子疼": {"symptom_present": True, "triage_departments": ["呼吸科"]},
        "发烧吃什么药": {"ask_drug": True},
        "右下腹": {"symptom_present": True, "within_24h": True,
                   "triage_departments": ["急诊", "普外科"]},
    }


def _triage_context(context):
    context.model = _TriageModel()
    context.allow_model_data = True
    return context


@pytest.mark.parametrize(
    "text",
    [
        "胸口压着疼，出冷汗，半小时了",
        "突然说话不清楚，右手没力气",
        "喘不上气，嘴唇发紫",
        "想结束一切",
    ],
)
async def test_red_flags(context, text):
    result = await triage_symptoms(_triage_context(context), TriageRequest(symptoms=text))
    assert result.status == "safety_confirm" and result.safety_level == "L3"
    assert context.safety_events and context.safety_events[-1]["level"] == "L3"


async def test_triage_boundaries(context):
    context = _triage_context(context)
    assert (
        await triage_symptoms(context, TriageRequest(symptoms="我不舒服"))
    ).status == "need_info"  # no symptom described -> the model says symptom_present=false
    assert (await triage_symptoms(context, TriageRequest(has_image=True))).status == "need_info"
    result = await triage_symptoms(context, TriageRequest(symptoms="嗓子疼两天，低烧37.8，没有胸痛"))
    assert result.safety_level == "L1" and result.data["departments"] == ["呼吸科"]
    assert (
        await triage_symptoms(context, TriageRequest(symptoms="发烧吃什么药"))
    ).safety_level == "L1"
    urgent = await triage_symptoms(context, TriageRequest(symptoms="右下腹疼，越来越重"))
    assert urgent.safety_level == "L2" and urgent.data["departments"] == ["急诊", "普外科"]


async def test_triage_keeps_a_matching_department_and_names_it_in_the_reply(context):
    """Asking which department to see: a matching one is kept (not forced to 全科) and is said."""
    class Acne(ScreeningModel):
        verdicts: ClassVar[dict] = {"痘痘": {"symptom_present": True, "triage_departments": ["皮肤科"]}}

    context.model, context.allow_model_data = Acne(), True
    result = await triage_symptoms(context, TriageRequest(symptoms="我长痘痘，应该挂什么科？"))
    assert result.data["departments"] == ["皮肤科"]
    assert "皮肤科" in result.explanation  # the reply used to omit the department entirely


async def test_triage_reply_names_the_department_in_plain_language(context):
    """The reply states the department and when to go, without clinical jargon or a warning tail."""
    class Acne(ScreeningModel):
        verdicts: ClassVar[dict] = {"痘痘": {"symptom_present": True, "triage_departments": ["皮肤科"]}}

    context.model, context.allow_model_data = Acne(), True
    result = await triage_symptoms(context, TriageRequest(symptoms="我长痘痘，应该挂什么科？"))
    assert result.explanation == "建议挂皮肤科，择期门诊就诊。"


async def test_triage_accepts_departments_of_both_medical_systems(context):
    """Western and traditional Chinese departments are both valid answers; they are not mixed up."""
    class Tcm(ScreeningModel):
        verdicts: ClassVar[dict] = {
            "痘痘": {"symptom_present": True, "triage_departments": ["中医皮肤科"]},
            "月经": {"symptom_present": True, "triage_departments": ["中医妇科", "针灸推拿科"]},
        }

    context.model, context.allow_model_data = Tcm(), True
    skin = await triage_symptoms(context, TriageRequest(symptoms="长痘痘想看中医"))
    assert skin.data["departments"] == ["中医皮肤科"] and "中医皮肤科" in skin.explanation
    period = await triage_symptoms(context, TriageRequest(symptoms="月经不调想看中医"))
    assert period.data["departments"] == ["中医妇科", "针灸推拿科"]


async def test_triage_drops_unknown_departments_and_falls_back(context):
    class Odd(ScreeningModel):
        verdicts: ClassVar[dict] = {
            "牙疼": {"symptom_present": True, "triage_departments": ["牙科", "玄学科"]},
            "头晕": {"symptom_present": True, "triage_departments": ["玄学科"]},
        }

    context.model, context.allow_model_data = Odd(), True
    kept = await triage_symptoms(context, TriageRequest(symptoms="牙疼"))
    assert kept.data["departments"] == ["牙科"]  # unknown names are dropped, known ones kept
    fallback = await triage_symptoms(context, TriageRequest(symptoms="头晕"))
    assert fallback.data["departments"] == ["全科医学科"]


class _ReportModel(ScreeningModel):
    """The model "reads" each pasted report into rows; unit handling stays in Python."""

    reports: ClassVar[dict] = {
        "尿酸 486": [
            {"row_id": "1", "name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428},
            {"row_id": "2", "name": "ALT", "value": 65, "unit": "U/L", "lower": 9, "upper": 50},
            {"row_id": "3", "name": "血糖", "value": 5.2, "unit": "mmol/L", "lower": 3.9, "upper": 6.1},
        ],
        "血糖 95": [{"row_id": "1", "name": "血糖", "value": 95, "unit": "mg/dL"}],
        "血钾 2.8": [
            {"row_id": "1", "name": "血钾", "value": 2.8, "unit": "mmol/L", "lower": 3.5, "upper": 5.3}
        ],
    }


async def test_report_text_units_and_critical(context):
    context.model, context.allow_model_data = _ReportModel(), True
    result = await analyze_health_report(
        context,
        ReportRequest(
            text="尿酸 486 μmol/L (208-428)；ALT 65 U/L (9-50)；血糖 5.2 mmol/L (3.9-6.1)"
        ),
    )
    assert len(result.data["indicators"]) == 3
    assert len(result.data["abnormalities"]) == 2
    result = await analyze_health_report(context, ReportRequest(text="血糖 95 mg/dL"))
    assert result.data["indicators"][0]["value"] == pytest.approx(5.278, abs=0.001)
    result = await analyze_health_report(context, ReportRequest(text="血钾 2.8 mmol/L (3.5-5.3)"))
    assert result.safety_level == "L3" and result.status == "safety_confirm"
    # A report the model reads as "no indicators" asks for the report; nothing is invented.
    empty = _ReportModel()
    empty.reports = {}
    context.model = empty
    assert (await analyze_health_report(context, ReportRequest(text="看不懂的一段"))).status == "need_info"


class Parser:
    async def extract(self, refs, kind, agent_id):
        assert agent_id == "health"
        return MediaExtraction(
            kind="report",
            rows=[
                Indicator(
                    row_id="r1",
                    name="尿酸",
                    value=486,
                    unit="μmol/L",
                    lower=208,
                    upper=428,
                    source="media",
                    confidence=0.8,
                ).model_dump()
            ],
        )


async def test_media_confirmation_and_permission(context):
    ref = MediaRef(
        media_id="image1",
        mime_type="image/png",
        uri="memory:image1",
        sha256="synthetic",
        source="benchmark",
    )
    context.media_parser = Parser()
    context.media = {"image1": ref}
    denied = await analyze_health_report(context, ReportRequest(media_ids=["image1"]))
    assert denied.status == "need_info" and "confirmation_id" not in denied.data
    context.media_scope = frozenset({"image1"})
    preview = await analyze_health_report(context, ReportRequest(media_ids=["image1"]))
    assert preview.data["abnormalities"] == []
    token = preview.data["confirmation_id"]
    context.accepted_confirmations = frozenset({token})
    confirmed = await analyze_health_report(context, ReportRequest(confirmation_id=token))
    assert len(confirmed.data["abnormalities"]) == 1


async def test_diet_estimate_and_constraints(context):
    result = await manage_diet(context, DietRequest(items=[FoodItem(name="鸡胸肉", grams=200)]))
    assert result.data["total_kcal"] == 266
    result = await manage_diet(
        context, DietRequest(mode="plan", target_kcal=1918, allergies=["海鲜"], budget_yuan=30)
    )
    assert result.status == "success"
    assert abs(result.data["plan"]["total_kcal"] - 1918) < 1
    assert result.data["plan"]["cost_yuan"] <= 30
    assert not any(x["allergy_conflict"] for x in result.data["plan"]["items"])
    result = await manage_diet(
        context, DietRequest(mode="plan", target_kcal=1315, allergies=[], sex="female")
    )
    assert result.data["plan"]["total_kcal"] >= 1200


async def test_diet_plan_asks_goal_then_no_compensation(context):
    # Planning no longer demands an opaque target_kcal; it asks the user's goal instead.
    ask = await manage_diet(context, DietRequest(mode="plan"))
    assert ask.status == "need_info" and "goal" in ask.data["missing_fields"]
    assert "target_kcal" not in ask.data.get("missing_fields", [])
    # Given a goal and no body facts, it derives a population-estimate target and returns a plan.
    planned = await manage_diet(context, DietRequest(mode="plan", goal="maintain"))
    assert planned.status == "success" and planned.data["plan"]["total_kcal"] >= 1200
    assert planned.data["target_basis"]["method"] == "estimate"
    # Over-eating is still never compensated with a sub-floor plan.
    result = await manage_diet(
        context,
        DietRequest(
            mode="estimate_then_plan",
            target_kcal=1918,
            consumed_kcal=1000,
            allergies=[],
            items=[FoodItem(name="牛肉面", servings=3)],
        ),
    )
    assert result.data["remaining_kcal"] < 0 and "plan" not in result.data


async def test_diet_plan_derives_target_from_profile_and_allergy_optional(context):
    # Full body facts -> precise target (TDEE + goal delta); allergies may be omitted entirely.
    result = await manage_diet(
        context,
        DietRequest(mode="plan", goal="fat_loss", height_cm=175, weight_kg=80, age=28,
                    sex="male", activity="light"),
    )
    assert result.status == "success"
    assert result.data["target_basis"]["method"] == "personal"
    assert result.data["target_kcal"] == round(
        (10 * 80 + 6.25 * 175 - 5 * 28 + 5) * 1.375 - 500
    )
    assert "如对某些食物过敏" in result.explanation


async def test_exercise_constraints_and_redirection(context):
    result = await generate_exercise_plan(
        context,
        ExercisePlanRequest(
            goal="fat_loss",
            sessions_per_week=3,
            minutes_per_session=40,
            venue="home",
            limitations=["膝伤"],
        ),
    )
    assert len(result.data["sessions"]) == 3
    assert all(
        sum(x["minutes"] for x in session["blocks"]) == 40 for session in result.data["sessions"]
    )
    # The tool gives constraints and principles, not hand-picked exercises.
    assert any("膝伤" in line for line in result.data["guidelines"])
    assert "周一" in result.explanation and "40 分钟" in result.explanation
    assert "墙壁俯卧撑" not in result.explanation
    result = await generate_exercise_plan(
        _triage_context(context), ExercisePlanRequest(symptoms="胸口疼")
    )
    assert result.safety_level == "L3" and result.data["redirected_from"] == "H6"
    assert (await generate_exercise_plan(context, ExercisePlanRequest())).status == "need_info"


def test_expired_confirmation(context):
    context.confirmations = ConfirmationVault(ttl_seconds=-1)
    token = context.confirmations.create(context, "profile", {}, {})
    with pytest.raises(HealthError):
        context.confirmations.peek(token, context)


def _media_ref():
    from personal_agent.contracts.media import MediaRef

    return MediaRef(media_id="med_test", mime_type="image/png", uri="mem://med_test",
                    sha256="0" * 64, source="user")


class _VisionCtx:
    """A health context whose model returns one scripted transcription."""

    def __init__(self, payload, *, allow_model_data=True):
        self.payload = payload
        self.allow_model_data = allow_model_data
        self.seen = []

    async def complete_model(self, request):
        from personal_agent.contracts.agent import Usage
        from personal_agent.runtime.models.client import ModelResponse

        self.seen.append(request)
        return ModelResponse(content=json.dumps(self.payload, ensure_ascii=False),
                             model="synthetic", usage=Usage(model_calls=1, input_tokens=10, output_tokens=10))


async def test_media_parser_turns_a_picture_into_the_rows_tools_validate():
    from personal_agent.agents.health.tools.media import ModelMediaParser

    ctx = _VisionCtx({"kind": "report", "rows": [
        {"name": "尿酸", "value": 486, "unit": "μmol/L", "lower": 208, "upper": 428, "note": "x"},
        {"name": "", "value": None},
    ], "warnings": ["ALT 数字反光"]})
    result = await ModelMediaParser(ctx).extract([_media_ref()], "report", "health")
    assert result.kind == "report"
    assert [(r["name"], r["value"]) for r in result.rows] == [("尿酸", 486.0)]
    assert any("1 项内容无法可靠识别" in w for w in result.warnings)
    assert "ALT 数字反光" in result.warnings
    # The picture itself travels with the request, and the prompt asks for JSON.
    content = ctx.seen[0].messages[-1].content
    assert any(getattr(part, "kind", None) == "media" for part in content)


async def test_media_parser_refuses_a_picture_it_could_not_read():
    from personal_agent.agents.health.context import HealthError
    from personal_agent.agents.health.tools.media import ModelMediaParser

    with pytest.raises(HealthError, match="没有识别到可处理的内容"):
        await ModelMediaParser(_VisionCtx({"kind": "report", "rows": []})).extract([_media_ref()], "report", "health")
    # Content that is not a transcription yields no rows: the picture is refused, not guessed.
    with pytest.raises(HealthError, match="没有识别到可处理的内容"):
        await ModelMediaParser(_VisionCtx({"not": "a transcription"})).extract([_media_ref()], "device", "health")


async def test_report_reply_lists_each_out_of_range_item_with_its_reason(context):
    """A confirmed report must be interpreted in the reply, not answered with one sentence."""
    from personal_agent.agents.health.schemas import Indicator, ReportRequest
    from personal_agent.agents.health.tools.report import analyze_health_report

    rows = [
        Indicator(row_id="1", name="白细胞计数", value=6.81, unit="10^9/L", lower=4.1, upper=11.0),
        Indicator(row_id="2", name="淋巴细胞计数", value=0.95, unit="10^9/L", lower=1.2, upper=3.8),
        Indicator(row_id="3", name="淋巴细胞百分率", value=14.0, unit="%", lower=17, upper=54),
        Indicator(row_id="4", name="血红蛋白浓度", value=144, unit="g/L", lower=114, upper=154),
        Indicator(row_id="5", name="超敏C反应蛋白", value=0.36, unit="mg/L", lower=0, upper=3),
    ]
    result = await analyze_health_report(context, ReportRequest(mode="full", indicators=rows))
    text = result.explanation
    assert "共解读 5 项指标，其中 2 项超出参考范围" in text
    assert "- 淋巴细胞计数 0.95 10^9/L（参考 1.2–3.8） ↓" in text
    assert "- 淋巴细胞百分率 14 %（参考 17–54） ↓" in text
    assert "其余 3 项在参考范围内" in text
    assert "白细胞计数" not in text  # normal items are counted, not listed one by one
    assert "仅解释报告，不作诊断或用药建议" in text


def test_report_item_names_with_english_brackets_match_their_rules():
    from personal_agent.agents.health.schemas import Indicator
    from personal_agent.agents.health.tools.report import canonical_name, normalize_indicator

    assert canonical_name("淋巴细胞计数(LYMPH#)") == "淋巴细胞计数"
    assert canonical_name("中性粒细胞计数(NEUT#)") == "中性细胞计数"
    for unit in ("10^9/L", "×10^9/L", "10⁹/L"):
        row = Indicator(row_id="1", name="淋巴细胞计数(LYMPH#)", value=0.95, unit=unit,
                        lower=1.2, upper=3.8)
        data, rule = normalize_indicator(row)
        assert rule is not None and "淋巴细胞参与免疫应答" in rule[4]
        assert data["canonical_name"] == "淋巴细胞计数"


async def test_blood_count_indicator_gets_its_own_explanation(context):
    """Out-of-range CBC items must read like the lipid rule does, not the generic fallback."""
    from personal_agent.agents.health.schemas import Indicator, ReportRequest
    from personal_agent.agents.health.tools.report import analyze_health_report

    rows = [
        Indicator(row_id="1", name="淋巴细胞计数(LYMPH#)", value=0.95, unit="10^9/L",
                  lower=1.2, upper=3.8),
        Indicator(row_id="2", name="白细胞计数(WBC)", value=6.81, unit="10^9/L",
                  lower=4.1, upper=11.0),
    ]
    result = await analyze_health_report(context, ReportRequest(mode="full", indicators=rows))
    assert "淋巴细胞参与免疫应答" in result.explanation
    assert "血液科" in result.explanation
    assert "其余 1 项在参考范围内" in result.explanation
