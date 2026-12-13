from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class HealthModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class HealthAbilityResult(HealthModel):
    status: Literal["success", "need_info", "safety_confirm", "fail"] = "success"
    data: dict[str, Any] = Field(default_factory=dict)
    safety_level: Literal["L0", "L1", "L2", "L3"] = "L0"
    explanation: str = ""
    sub_function: str


class Indicator(HealthModel):
    row_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    value: float | None = None
    result_text: str = Field(
        default="", max_length=40, description="定性结果，如 阴性、+、2+、弱阳性（无数值时填写）"
    )
    unit: str = Field(default="", max_length=40)
    lower: float | None = None
    upper: float | None = None
    reference_text: str = Field(default="", max_length=100)
    report_flag: Literal["", "↑", "↓"] = Field(default="", description="报告单上自带的异常箭头")
    source: str = Field(default="user_text", max_length=100)
    confidence: float = Field(default=1, ge=0, le=1)
    # Qualitative rows: whether the result is positive. Set by the extraction model, so no
    # keyword matching on result_text is needed downstream.
    positive: bool | None = None
    strong_positive: bool | None = None

    @model_validator(mode="after")
    def ordered_range(self):
        if self.value is None and not self.result_text.strip():
            raise ValueError("指标缺少数值或定性结果")
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("参考范围上下限倒置")
        return self


Activity = Literal["sedentary", "light", "moderate", "active", "very_active"]


class DailyMetricSummary(HealthModel):
    """One metric on one Mac calendar day, derived from the encrypted phone cache."""

    count: int = Field(default=0, ge=0)
    unit: str = Field(default="", max_length=40)
    raw_sample_sum: float | None = None  # additive metrics only; sources may overlap
    average: float | None = None
    minimum: float | None = None
    maximum: float | None = None
    categories: dict[str, int] = Field(default_factory=dict)  # sleep categories are not hours
    asleep_minutes: float | None = None  # merged asleep intervals, never a sum of categories
    stage_minutes: dict[str, float] = Field(default_factory=dict)  # per-stage merged minutes


class DailyHealthRecord(HealthModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    source: str = Field(default="paired_iphone_healthkit_cache", max_length=100)
    archived_at: str = Field(default="", max_length=40)
    stale: bool = False
    complete: bool = False
    metrics: dict[str, DailyMetricSummary] = Field(default_factory=dict)


class ProfilePatch(HealthModel):
    sex: Literal["male", "female"] | None = None
    age: int | None = Field(default=None, ge=0, le=120)
    height_cm: float | None = Field(default=None, gt=0, le=260)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    goal: Literal["fat_loss", "muscle_gain", "maintain"] | None = None
    activity: Activity | None = None
    pregnant: bool | None = None
    allergies: list[str] | None = Field(default=None, max_length=50)
    conditions: list[str] | None = Field(default=None, max_length=50)
    medications: list[str] | None = Field(default=None, max_length=50)
    exercise_limits: list[str] | None = Field(default=None, max_length=50)
    observations: list[Indicator] | None = Field(default=None, max_length=200)
    # Local-only daily archive of the phone cache; never sent to the model.
    daily_records: dict[str, DailyHealthRecord] | None = None


class ProfileRequest(HealthModel):
    operation: Literal["preview", "read", "commit", "update", "auto", "delete"] = "preview"
    patch: ProfilePatch = Field(default_factory=ProfilePatch)
    requested_fields: list[Literal["height_cm", "weight_kg"]] = Field(default_factory=list, max_length=2)
    confirmation_id: str | None = Field(default=None, max_length=100)
    expected_version: int | None = Field(default=None, ge=0)
    replace_lists: bool = False
    remove_fields: list[str] = Field(default_factory=list, max_length=20)


class BodyMetricsRequest(HealthModel):
    metrics: list[Literal["bmi", "bmr", "tdee", "target_energy", "heart_rate"]] = Field(
        default_factory=lambda: ["bmi", "bmr", "tdee", "target_energy"], max_length=5
    )
    height_cm: float | None = Field(default=None, gt=0, le=260)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    age: int | None = Field(default=None, ge=0, le=120)
    sex: Literal["male", "female"] | None = None
    activity: Activity | None = None
    goal: Literal["fat_loss", "muscle_gain", "maintain"] = "maintain"
    # Suitability questions ("is losing 5 kg in six months reasonable?") need BMI only; do not
    # expand to BMR/TDEE and demand age/sex/activity the user did not provide.
    no_energy: bool = False
    pregnant: bool = False
    requested_intake_kcal: float | None = Field(default=None, ge=0, le=10000)
    goal_weight_loss_kg: float | None = Field(default=None, gt=0, le=300)
    goal_weeks: float | None = Field(default=None, gt=0, le=520)
    conditions: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="用户自述的慢病/心血管等疾病（如冠心病、高血压），仅用于安全分级",
    )

    # The planner is told to "leave empty" fields it cannot fill; models express that as "".
    # Normalise "" at the boundary so a missing optional value becomes a clarification
    # (need_info) instead of a hard validation error.
    @field_validator("sex", "activity", "goal", mode="before")
    @classmethod
    def _blank_to_default(cls, value, info):
        if isinstance(value, str) and not value.strip():
            return "maintain" if info.field_name == "goal" else None
        return value


class ReportRequest(HealthModel):
    mode: Literal["extract", "explain", "full"] = "full"
    text: str = Field(default="", max_length=30000)
    indicators: list[Indicator] = Field(default_factory=list, max_length=200)
    media_ids: list[str] = Field(default_factory=list, max_length=10)
    confirmation_id: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def one_source(self):
        if sum(bool(x) for x in (self.text, self.indicators, self.media_ids)) > 1:
            raise ValueError("报告只允许一种输入来源")
        return self


class TriageRequest(HealthModel):
    symptoms: str = Field(default="", max_length=5000)
    duration: str = Field(default="", max_length=100)
    severity: str = Field(default="", max_length=100)
    accompanying: str = Field(default="", max_length=1000)
    has_image: bool = False


class NutritionLabel(HealthModel):
    """Values printed on a packaged-food nutrition facts panel, per 100 g (or 100 ml)."""

    energy_kj: float | None = Field(default=None, ge=0, le=4000)
    energy_kcal: float | None = Field(default=None, ge=0, le=1000)
    protein_g: float | None = Field(default=None, ge=0, le=100)
    fat_g: float | None = Field(default=None, ge=0, le=100)
    carbs_g: float | None = Field(default=None, ge=0, le=100)
    sugar_g: float | None = Field(default=None, ge=0, le=100)
    sodium_mg: float | None = Field(default=None, ge=0, le=40000)

    @model_validator(mode="after")
    def has_energy(self):
        if self.energy_kj is None and self.energy_kcal is None:
            raise ValueError("营养成分表缺少能量")
        return self


class FoodItem(HealthModel):
    name: str = Field(min_length=1, max_length=100)
    label_per_100g: NutritionLabel | None = None
    grams: float | None = Field(default=None, gt=0, le=5000)
    servings: float = Field(default=1, gt=0, le=30)
    meal: Literal["breakfast", "lunch", "dinner", "snack"] = "lunch"
    source: str = Field(default="user_text", max_length=100)
    confidence: float = Field(default=1, ge=0, le=1)


# User-typed "no allergy" answers that mean "asked and declared none" -> [].
_NONE_DECLARED = {"无", "没有", "没", "不知道", "不清楚", "没有过敏", "无过敏", "none", "no", "n/a", "na"}


class DietRequest(HealthModel):
    mode: Literal["estimate", "plan", "estimate_then_plan"] = "estimate"
    items: list[FoodItem] = Field(default_factory=list, max_length=100)
    media_ids: list[str] = Field(default_factory=list, max_length=10)
    confirmation_id: str | None = Field(default=None, max_length=100)
    target_kcal: float | None = Field(default=None, ge=0, le=10000)
    consumed_kcal: float | None = Field(default=None, ge=0, le=20000)
    allergies: list[str] | None = Field(default=None, max_length=50)
    conditions: list[str] = Field(default_factory=list, max_length=50)
    vegetarian: bool = False
    excluded_foods: list[str] = Field(default_factory=list, max_length=50)
    budget_yuan: float | None = Field(default=None, ge=0, le=10000)
    # Body facts used to derive a daily calorie target instead of asking the user for kcal.
    height_cm: float | None = Field(default=None, gt=0, le=260)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    activity: Activity | None = None
    sex: Literal["male", "female"] | None = None
    age: int | None = Field(default=None, ge=0, le=120)
    pregnant: bool = False
    # None = intent not stated yet -> ask the user (减脂/维持/增肌); set = compute directly.
    goal: Literal["fat_loss", "muscle_gain", "maintain"] | None = None

    # Clarification answers arrive as free text ("花生,虾" / "无" / "不知道"). Coerce to a list;
    # map the "none declared / don't know" answers to [] so the plan can proceed without allergy
    # info instead of hard-blocking. None (never asked) stays None.
    @field_validator("allergies", "conditions", "excluded_foods", mode="before")
    @classmethod
    def _as_list(cls, value):
        if value is None or isinstance(value, list):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text or text.lower() in _NONE_DECLARED:
                return []
            return [p for p in text.replace("，", ",").replace("、", ",").replace(";", ",")
                    .replace("；", ",").replace("/", ",").replace(" ", ",").split(",") if p]
        return value

    @model_validator(mode="after")
    def one_source(self):
        if self.items and self.media_ids:
            raise ValueError("餐食只允许一种输入来源")
        return self


class ExercisePlanRequest(HealthModel):
    goal: Literal["fat_loss", "muscle_gain", "maintain"] | None = None
    sessions_per_week: int | None = Field(default=None, ge=1, le=7)
    minutes_per_session: int | None = Field(default=None, ge=5, le=120)
    venue: Literal["home", "gym", "outdoor"] | None = None
    limitations: list[str] | None = Field(default=None, max_length=50)
    age: int | None = Field(default=None, ge=0, le=120)
    postoperative_days: int | None = Field(default=None, ge=0, le=365)
    symptoms: str = Field(default="", max_length=5000)


DeviceMetric = Literal[
    "weight_kg",
    "bmi",
    "body_fat_pct",
    "visceral_fat_level",
    "bmr_kcal",
    "muscle_kg",
    "body_water_pct",
    "body_age",
    "systolic_mmhg",
    "diastolic_mmhg",
    "pulse_bpm",
    "heart_rate_bpm",
    "resting_heart_rate_bpm",
    "steps",
    "sleep_hours",
    "spo2_pct",
    "other",
]
DeviceType = Literal["body_scale", "blood_pressure", "wearable", "other"]


class DeviceReading(HealthModel):
    row_id: str = Field(min_length=1, max_length=100)
    metric: DeviceMetric
    label: str = Field(default="", max_length=60, description="屏幕上的原始指标名")
    value: float
    unit: str = Field(default="", max_length=30)
    source: str = Field(default="user_text", max_length=100)
    confidence: float = Field(default=1, ge=0, le=1)


class DeviceReadingRequest(HealthModel):
    media_ids: list[str] = Field(default_factory=list, max_length=4)
    readings: list[DeviceReading] = Field(
        default_factory=list, max_length=40, description="用户在文字中自述的设备读数"
    )
    device_type: DeviceType | None = None
    confirmation_id: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def one_source(self):
        if self.media_ids and self.readings:
            raise ValueError("设备读数只允许一种输入来源")
        return self


class MediaExtraction(HealthModel):
    kind: Literal["report", "food", "device"]
    rows: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    warnings: list[str] = Field(default_factory=list, max_length=20)
    device_type: DeviceType | None = None


class FatLossPlanRequest(HealthModel):
    profile: ProfilePatch = Field(default_factory=ProfilePatch)
    exercise: ExercisePlanRequest = Field(default_factory=ExercisePlanRequest)
    budget_yuan: float | None = Field(default=None, ge=0, le=10000)


class DietCorrectionRequest(DietRequest):
    body_metrics: BodyMetricsRequest = Field(default_factory=BodyMetricsRequest)


class ClarifyRequest(HealthModel):
    questions: list[str] = Field(min_length=1, max_length=3)
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def short_questions(self):
        if any(not q.strip() or len(q) > 200 for q in self.questions):
            raise ValueError("追问需为1-200字")
        return self


class OutOfScopeRequest(HealthModel):
    reason: str = Field(default="", max_length=300)


class ConsultRequest(HealthModel):
    """一般健康咨询：用户想要健康方面的建议、解释或知识，而专门能力都不对口时使用，由回复环节直接回答。"""

    topic: str = Field(default="", max_length=300, description="用户想问的问题，用一句话概括")


class HealthAction(HealthModel):
    tool: Literal[
        "health.clarify",
        "health.consult",
        "health.out_of_scope",
        "health.phone_data_unavailable",
        "health.manage_profile",
        "health.calculate_body_metrics",
        "health.read_device_data",
        "health.analyze_report",
        "health.triage_symptoms",
        "health.manage_diet",
        "health.generate_exercise_plan",
        "health.query_phone_data",
        "health.sync_phone_data",
        "health.k1",
        "health.k2",
        "health.k3",
        "health.k4",
    ]
    arguments: dict[str, Any] = Field(default_factory=dict)
