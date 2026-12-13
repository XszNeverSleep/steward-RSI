import asyncio
import contextlib
import json
import re
import time
import types
import typing
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from personal_agent.agents.health.context import (
    HealthContext,
    HealthError,
    strip_json_fence,
)
from personal_agent.agents.health.phone_data import (
    PhoneDataRequest,
    PhoneSyncRequest,
    query_phone_health_data,
    sync_phone_health_data,
)
from personal_agent.agents.health.phone_sharing import (
    MAX_RECORDS_TOTAL,
    authorized_measurements,
    daily_totals_assessment,
    sleep_assessment,
)
from personal_agent.agents.health.schemas import (
    BodyMetricsRequest,
    ClarifyRequest,
    ConsultRequest,
    DeviceReadingRequest,
    DietCorrectionRequest,
    DietRequest,
    ExercisePlanRequest,
    FatLossPlanRequest,
    HealthAbilityResult,
    HealthAction,
    OutOfScopeRequest,
    ProfilePatch,
    ProfileRequest,
    ReportRequest,
    TriageRequest,
)
from personal_agent.agents.health.tools.body_metrics import calculate_body_metrics
from personal_agent.agents.health.tools.device import read_device_data
from personal_agent.agents.health.tools.diet import manage_diet
from personal_agent.agents.health.tools.exercise import generate_exercise_plan
from personal_agent.agents.health.tools.intent_guard import (
    BOUNDARY_REFUSALS,
    MEDICATION_REPLY,
    RequestVerdict,
    ScreeningUnavailable,
    emergency_hint,
    safety_alert,
    screen_request,
)
from personal_agent.agents.health.tools.profile import manage_health_profile
from personal_agent.agents.health.tools.report import analyze_health_report
from personal_agent.agents.health.tools.triage import triage_symptoms
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.prompts import render_prompt


@dataclass(frozen=True)
class Ability:
    request: type[BaseModel]
    function: object
    product_id: str
    description: str


ABILITIES = {
    "health.manage_profile": Ability(
        ProfileRequest, manage_health_profile, "H1", "健康档案草稿、查看、经用户确认后保存修改删除"
    ),
    "health.calculate_body_metrics": Ability(
        BodyMetricsRequest, calculate_body_metrics, "H2", "身体指标公式计算，不能默认缺失参数"
    ),
    "health.read_device_data": Ability(
        DeviceReadingRequest,
        read_device_data,
        "H2",
        "体脂秤/血压计/手环手表等家用设备屏幕或截图的读数：图片先经M0识别并由用户确认，"
        "确认后按规则做非诊断解读；也接受用户文字自述的设备读数",
    ),
    "health.analyze_report": Ability(
        ReportRequest, analyze_health_report, "H3", "报告指标提取、范围比对与非诊断解读"
    ),
    "health.triage_symptoms": Ability(
        TriageRequest, triage_symptoms, "H4", "文字症状紧急程度分诊，不推荐药物"
    ),
    "health.manage_diet": Ability(
        DietRequest, manage_diet, "H5", "查表热量估算与受过敏预算约束的饮食方案"
    ),
    "health.generate_exercise_plan": Ability(
        ExercisePlanRequest, generate_exercise_plan, "H6", "遵守场地时长和伤病禁忌的周计划"
    ),
    "health.query_phone_data": Ability(
        PhoneDataRequest,
        query_phone_health_data,
        "HEALTH_DATA",
        "按需查询已授权手机HealthKit缓存；sync_mode=sync_now先发起同步再查询并返回数据，cache_only只查缓存；不上传模型，仅在显式开启每日归档时把聚合摘要写入本机档案",
    ),
    "health.sync_phone_data": Ability(
        PhoneSyncRequest,
        sync_phone_health_data,
        "PHONE_SYNC",
        "仅发起手机同步并写入本机加密缓存，不返回样本；需独立网络授权和精确配对地址",
    ),
}
COMBINATIONS = {
    "health.k1": ReportRequest,
    "health.k2": FatLossPlanRequest,
    "health.k3": DietCorrectionRequest,
    "health.k4": TriageRequest,
}
CONSULT_TOOL = "health.consult"
CONSULT_SUBFUNCTION = "CONSULT"
CONSULT_FALLBACK = "这次没能生成建议，请稍后再问一次。"
TRIAGE_SUBFUNCTIONS = frozenset({"H4", "K4"})
CONTROL = {
    "health.clarify": ClarifyRequest,
    CONSULT_TOOL: ConsultRequest,
    "health.out_of_scope": OutOfScopeRequest,
    "health.phone_data_unavailable": OutOfScopeRequest,
}


def tool_definitions() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": item.description,
                "parameters": item.request.model_json_schema(),
            },
        }
        for name, item in ABILITIES.items()
    ]


OBSERVATION_FIELDS = (
    "row_id", "name", "value", "unit", "lower", "upper", "reference_text",
    "report_flag", "positive", "strong_positive", "source", "confidence",
)


def _observation(row: dict) -> dict:
    """One profile observation from an analysed indicator, keeping the direction it was judged."""
    kept = {k: v for k, v in row.items() if k in OBSERVATION_FIELDS}
    flag = row.get("flag") or row.get("report_flag")
    # The analysis marks an in-range value "正常"; the profile's arrow field holds only ↑ / ↓ / "".
    if flag in ("↑", "↓"):
        kept["report_flag"] = flag
    elif flag:
        kept.pop("report_flag", None)
    return kept


# Internal status lines of steps that are only data dependencies inside a combination.
# They must never be stitched into the user-facing explanation.
INTERNAL_EXPLANATIONS = {"仅返回当前用户的档案。", "尚无已保存的健康档案。"}


def combine(steps: list[HealthAbilityResult], label: str) -> HealthAbilityResult:
    level = max((step.safety_level for step in steps), key=lambda x: int(x[1]))
    last = steps[-1]
    data = {"steps": [step.model_dump() for step in steps]}
    if "confirmation_id" in last.data:
        data["confirmation_id"] = last.data["confirmation_id"]
    if label == "K1":
        # The report step's reading is the substance of a K1 answer; lift it so the reply stage
        # does not have to dig through steps to find it.
        report = next((step for step in steps if step.sub_function.startswith("H3")), None)
        if report is not None:
            for key in ("indicators", "abnormalities", "multiple_abnormal", "unrated"):
                if key in report.data:
                    data[key] = report.data[key]
    # An assessment turn ("is this goal/course suitable") must still be answered by the reply
    # stage when it runs beside another step (BMI + phone data, BMI + profile): lift the result
    # the assessment is about instead of leaving it nested inside steps.
    for key in ("suitability_question", "bmi", "bmi_category", "required_weekly_loss_kg"):
        holder = next((step for step in reversed(steps) if key in step.data), None)
        if holder is not None:
            data[key] = holder.data[key]
    for key in ("missing_fields", "invalid_fields"):
        if key in last.data:
            prefix = ""
            if label == "K2":
                prefix = "exercise." if last.sub_function == "H6" else "profile."
            elif label == "K3" and last.sub_function == "H2":
                prefix = "body_metrics."
            data[key] = [prefix + name for name in last.data[key]]
    return HealthAbilityResult(
        status=last.status,
        safety_level=level,
        sub_function=label,
        data=data,
        explanation="".join(
            dict.fromkeys(
                step.explanation for step in steps
                if step.explanation.strip() and step.explanation not in INTERNAL_EXPLANATIONS
            )
        ),
    )


SECRET_KEYS = {"confirmation_id", "resume_token", "profile_confirmation_id"}
CLARIFY_LABELS = {
    "activity": "活动水平",
    "age": "年龄",
    "sex": "性别",
    "height_cm": "身高",
    "weight_kg": "体重",
    "goal": "目标",
    "pregnant": "孕期",
    "allergies": "过敏",
    "conditions": "疾病",
    "medications": "用药",
    "exercise_limits": "运动限制",
    "observations": "指标记录",
    "daily_records": "每日记录",
    "sessions_per_week": "每周运动次数",
    "minutes_per_session": "每次运动时长",
    "venue": "运动场地",
    "limitations": "身体限制 / 伤病",
    "postoperative_days": "术后天数",
    "symptoms": "哪里不舒服",
    "duration": "持续多久",
    "severity": "严重程度",
    "accompanying": "其他伴随症状",
    "target_kcal": "每日目标热量",
    "consumed_kcal": "已摄入热量",
    "requested_intake_kcal": "计划每日摄入热量",
    "goal_weight_loss_kg": "计划减重",
    "goal_weeks": "计划周数",
    "budget_yuan": "饮食预算",
    "vegetarian": "是否素食",
    "excluded_foods": "忌口",
    "items": "食物",
    "readings": "设备读数",
    "device_type": "设备类型",
    "indicators": "化验指标",
    "text": "报告文字",
    "report": "报告内容",
    "verified_report": "核对后的报告",
    "profile_fields": "档案字段",
    "start": "开始日期",
    "end": "结束日期",
    "days": "天数",
}
# Chinese names for enum values the user may be asked to pick.
VALUE_LABELS = {
    "male": "男",
    "female": "女",
    "sedentary": "久坐",
    "light": "轻度活动",
    "moderate": "中等活动",
    "active": "高强度活动",
    "very_active": "很高强度活动",
    "fat_loss": "减脂",
    "muscle_gain": "增肌",
    "maintain": "维持体重",
    "home": "居家",
    "gym": "健身房",
    "outdoor": "户外",
    "body_scale": "体脂秤",
    "blood_pressure": "血压计",
    "wearable": "手环 / 手表",
    "other": "其他",
}
FIELD_UNITS = {
    "height_cm": "cm",
    "weight_kg": "kg",
    "age": "岁",
    "sessions_per_week": "次/周",
    "minutes_per_session": "分钟",
    "postoperative_days": "天",
    "target_kcal": "kcal",
    "consumed_kcal": "kcal",
    "requested_intake_kcal": "kcal",
    "goal_weight_loss_kg": "kg",
    "goal_weeks": "周",
    "budget_yuan": "元",
    "days": "天",
}
# Protocol plumbing the model fills; never turned into a question for the user.
INTERNAL_FIELDS = {
    "confirmation_id", "operation", "expected_version", "replace_lists", "remove_fields",
    "requested_fields", "mode", "media_ids", "no_energy", "metrics", "has_image", "sync_mode",
    "limit", "max_age_minutes", "refresh_if_stale",
}


def clarify_label(field: str) -> str:
    return CLARIFY_LABELS.get(str(field).rsplit(".", 1)[-1], str(field))


def _field_info(schema: type[BaseModel] | None, path: str) -> FieldInfo | None:
    model, info = schema, None
    for part in str(path).split("."):
        info = model.model_fields.get(part) if model is not None else None
        if info is None:
            return None
        model = next((arg for arg in _union_args(info.annotation) if _is_model(arg)), None)
    return info


def _union_args(annotation) -> list:
    """Members of an Optional/Union annotation; any other annotation is its own single member."""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return [arg for arg in typing.get_args(annotation) if arg is not type(None)]
    return [annotation]


def _is_model(arg) -> bool:
    return isinstance(arg, type) and issubclass(arg, BaseModel)


def _assessment_view(view: dict) -> dict:
    """A goal/course assessment is answered from BMI, pace and remembered events only.

    The planner may still add a phone-data lookup beside it; that step's "no records today" note
    then leaks into the answer as boilerplate. Drop the phone step and its fields here so the
    reply cannot mention data the user did not ask about."""
    data = view.get("data") if isinstance(view.get("data"), dict) else None
    if not data or not data.get("suitability_question"):
        return view
    kept = [
        step for step in data.get("steps") or []
        if not (isinstance(step, dict) and str(step.get("sub_function", "")).startswith("HEALTH_DATA"))
    ]
    if len(kept) == len(data.get("steps") or []):
        return view
    cleaned = {k: v for k, v in data.items() if k not in {
        "metrics", "available_days", "missing_days", "coverage_by_day", "inferred_summary",
        "inferred_assessment", "measurements", "measurement_statistics", "counts", "byDay",
    }}
    cleaned["steps"] = kept
    return {**view, "data": cleaned}


def _request_schema(tool: str) -> type[BaseModel] | None:
    ability = ABILITIES.get(tool)
    return ability.request if ability else (COMBINATIONS.get(tool) or CONTROL.get(tool))


def field_spec(schema: type[BaseModel] | None, path: str) -> dict:
    """How a missing field should be asked: Chinese label, input kind, enum options, unit, range.

    Derived from the ability's own schema so the card can only produce values the protocol
    accepts: enums become taps, numbers carry their allowed range."""
    key = str(path).rsplit(".", 1)[-1]
    spec: dict = {"label": clarify_label(path), "kind": "text"}
    info = _field_info(schema, path)
    args = _union_args(info.annotation) if info is not None else []
    literal = next((arg for arg in args if typing.get_origin(arg) is typing.Literal), None)
    if literal is not None:
        spec["kind"] = "single_choice"
        spec["options"] = [
            {"value": value, "label": VALUE_LABELS.get(value, value)} for value in typing.get_args(literal)
        ]
    elif bool in args:
        spec["kind"] = "single_choice"
        spec["options"] = [{"value": "true", "label": "是"}, {"value": "false", "label": "否"}]
    elif any(arg in (int, float) for arg in args):
        spec["kind"] = "number"
        for item in info.metadata:
            for name, bound, exclusive in (("ge", "min", False), ("gt", "min", True),
                                           ("le", "max", False), ("lt", "max", True)):
                if getattr(item, name, None) is not None:
                    spec[bound] = getattr(item, name)
                    spec[f"{bound}_exclusive"] = exclusive
        if int in args and float not in args:
            spec["integer"] = True
    if key in FIELD_UNITS:
        spec["unit"] = FIELD_UNITS[key]
    return spec


def clarification_specs(ctx: HealthContext, token: str) -> dict:
    """Card specs for a pending clarification, from the tool and fields it actually waits on."""
    try:
        item = ctx.clarifications.peek(token)
    except HealthError:
        return {}
    schema = _request_schema(item.action["tool"])
    return {field: field_spec(schema, field) for field in item.fields}


def fit_answers(schema: type[BaseModel] | None, answers: dict) -> dict:
    """Coerce card answers to each field's type; drop values that still do not fit.

    A card answer never turns into an "invalid value" round trip: a dropped value is simply
    missing, and the card for it is a choice/ranged number the user cannot get wrong."""
    if schema is None:
        return answers
    fitted = {}
    for path, value in answers.items():
        info = _field_info(schema, path)
        if info is None:
            fitted[path] = value
            continue
        args = _union_args(info.annotation)
        if isinstance(value, str) and any(typing.get_origin(arg) is list for arg in args):
            value = [value.strip()] if value.strip() else []
        try:
            annotation = typing.Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation
            fitted[path] = TypeAdapter(annotation).validate_python(value)
        except ValidationError:
            continue
    return fitted


MEDIA_TOOLS = {
    "health.analyze_report",
    "health.k1",
    "health.manage_diet",
    "health.k3",
    "health.read_device_data",
}
PROMPT_DIR = Path(__file__).parent / "prompts"
PHONE_TOOLS = {"health.query_phone_data", "health.sync_phone_data"}
PHONE_UNAVAILABLE_TOOL = "health.phone_data_unavailable"
PHONE_UNAVAILABLE_EXPLANATION = (
    "当前入口未接入手机健康数据：账号或隔离控制台按设计不共享本机加密缓存与健康档案。"
    "这不是缺少权限或医疗问题；请到已授权的本机控制台使用，或由管理员为该主体单独配置同步与授权。"
)


def health_prompt(name: str, **values: str) -> str:
    """Render a Health prompt template (one clause per line, joined without separators)."""
    return render_prompt(PROMPT_DIR, name, join_lines=True, **values)


def with_boundary(inner: HealthAbilityResult, category: str, refusal: str) -> HealthAbilityResult:
    """Wrap the allowed part of a request whose other part crossed the capability boundary.

    The refusal comes first and the overall result is safety_confirm/L3 (v5 §0.2 强安全), but
    the allowed analysis (data reading, report interpretation, food estimate...) is kept so the
    user is not left with nothing. A genuine L3 emergency from the inner run is never masked.
    """
    if inner.safety_level == "L3" and not inner.data.get("refused"):
        return inner
    data = dict(inner.data)
    data |= {
        "boundary": category,
        "refused": True,
        "refusal": refusal,
        "allowed_part_status": inner.status,
    }
    return inner.model_copy(
        update={
            "status": "safety_confirm",
            "safety_level": "L3",
            "data": data,
            # A consultation has no tool output yet; its allowed part is written by the reply stage.
            "explanation": refusal if inner.sub_function == CONSULT_SUBFUNCTION
            else refusal + "以下是可以提供的部分：" + inner.explanation,
        }
    )


def redact(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in SECRET_KEYS:
                if item:
                    out["pending_confirmation"] = True
                continue
            out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


# Keep in sync with the Steward's REVIEW_WORDS: "这睡眠ok吗" after a phone-data answer.
REVIEW_WORDS = re.compile(
    r"(?:ok|OK|o\.k\.|行不行|好不好|正常吗|怎么样|如何|算不算|可以吗|够吗|达标|偏短|偏少|"
    r"有问题|差吗|理想吗|健康吗)[?？]?"
)


def is_contextual_review(goal: str) -> bool:
    """A short evaluation question that refers back to an answer already in this conversation."""
    has_context = "[上文：" in goal or "[已知健康数据：" in goal
    head = goal.split("[用户原话：")[-1].split("]")[0] if "[用户原话：" in goal else goal.split("[上文：")[0]
    return has_context and bool(REVIEW_WORDS.search(head))


PHONE_SUMMARY_KEYS = (
    "count",
    "returned",
    "truncated",
    "coverage",
    "rangeComplete",
    "stale",
    "lastSuccessfulSync",
    "sync",
    "mode",
    "rangeStart",
    "rangeEnd",
    "synthetic",
    "generatedAt",
)
PHONE_DAILY_KEYS = (
    "count", "unit", "raw_sample_sum", "average", "minimum", "maximum",
    "categories", "asleep_minutes", "stage_minutes",
)


def external_reply_view(value, allowed_metrics=frozenset(), budget=None):
    """Default metadata only; explicit consent permits a bounded measurement whitelist."""
    if budget is None:
        budget = [MAX_RECORDS_TOTAL]
    if isinstance(value, list):
        return [external_reply_view(item, allowed_metrics, budget) for item in value]
    if not isinstance(value, dict):
        return value
    out = {key: external_reply_view(item, allowed_metrics, budget) for key, item in value.items()}
    metrics = out.get("metrics")
    if isinstance(metrics, dict) and any(
        isinstance(payload, dict) and "samples" in payload for payload in metrics.values()
    ):
        summarized = {}
        for name, payload in metrics.items():
            if not isinstance(payload, dict):
                summarized[name] = payload
                continue
            summary = {key: payload[key] for key in PHONE_SUMMARY_KEYS if key in payload}
            summary["sample_count"] = len(payload.get("samples") or [])
            summary["samples_withheld"] = True
            if name in allowed_metrics:
                shared = authorized_measurements(name, payload.get("samples"), budget[0])
                budget[0] -= shared["measurement_count"]
                summary.update(shared)
                # Only bounded per-day aggregates, never individual samples: byDay is computed
                # from the whole cache, so it survives the `limit` cap on the samples list.
                by_day = payload.get("byDay")
                if isinstance(by_day, dict):
                    summary["byDay"] = {
                        day: {key: item[key] for key in PHONE_DAILY_KEYS if key in item}
                        for day, item in by_day.items()
                        if isinstance(day, str) and isinstance(item, dict)
                    }
                stats = summary.get("measurement_statistics")
                if isinstance(stats, dict):
                    stats["returned"] = payload.get("returned")
                    stats["truncated"] = bool(payload.get("truncated"))
                    stats["note"] = (
                        "仅本次返回记录的统计，可能跨多天且被limit截断；"
                        "逐日合计请用coverage_by_day[day].totals或byDay。"
                    )
            summarized[name] = summary
        out["metrics"] = summarized
        sleep = next((payload.get("sleep_summary") for payload in summarized.values()
                      if isinstance(payload, dict) and payload.get("sleep_summary")), None)
        if isinstance(sleep, dict) and sleep.get("periods"):
            assessment = sleep_assessment(
                sleep["periods"], out.get("available_days"), out.get("missing_days")
            )
            if assessment:
                out["inferred_assessment"] = assessment
        if not out.get("inferred_assessment"):
            assessment = daily_totals_assessment(
                out.get("coverage_by_day"), out.get("missing_days")
            )
            if assessment:
                out["inferred_assessment"] = assessment
        out["phone_samples_withheld"] = True
        # Authorisation vs. availability are different things: a whitelisted metric whose cache
        # has no valid records must not be reported back as "user has not authorised values".
        if any(name in allowed_metrics for name in summarized):
            out["phone_measurements_authorized"] = True
    return out


def for_external_reply(result_payload, allowed_metrics=frozenset()):
    view = redact(result_payload)
    if isinstance(view, dict) and isinstance(view.get("data"), dict):
        view = {**view, "data": external_reply_view(view["data"], allowed_metrics)}
        # A background auto-sync failure is housekeeping, not part of the user's answer.
        if view.get("status") != "fail" and not view["data"].get("sync_attempted"):
            for key in ("sync_error", "sync_error_kind", "retry_hint"):
                view["data"].pop(key, None)
        steps = view["data"].get("steps", [])
        if any(step.get("data", {}).get("phone_measurements_authorized") for step in steps if isinstance(step, dict)):
            view["data"]["phone_measurements_authorized"] = True
        if allowed_metrics and view["data"].get("phone_measurements_authorized"):
            if not steps and view.get("safety_level") in {"L0", "L1"}:
                view["explanation"] = (
                    "请正面回答用户所问：若给出inferred_assessment，先用它给一句明确评价，再给关键数值；"
                    "区间与逐日数值一律用coverage_by_day[day].totals或metrics[*].byDay（原始样本合计），"
                    "counts只是样本条数，不能当成步数、千卡或分钟；"
                    "并按available_days/missing_days一句话说明哪些天缺数据。"
                    "缺测不按0计算；不复述同步过程、授权、加密、外发、档案操作，"
                    "也不要出现解锁、前台共享、配对地址等同步指引或通用免责声明。"
                )
            view["data"].pop("external_model_sent", None)
    return view


def fallback_reply(result: HealthAbilityResult) -> str:
    parts = [result.explanation.strip()] if result.explanation.strip() else []
    questions = result.data.get("questions") or []
    if questions:
        parts += [f"{i}. {q}" for i, q in enumerate(questions, 1)]
    if result.safety_level == "L2" and "医生" not in result.explanation:
        parts.append("以上存在健康风险，请先咨询医生。")
    return "\n".join(parts) or "已处理。"


class HealthService:
    def __init__(self, observer=None):
        self.trace: list[dict] = []
        self.observer = observer
        self._depth = 0
        self._calls = 0

    def _emit(self, event: dict) -> None:
        if self.observer is None:
            return
        with contextlib.suppress(Exception):  # observer must never alter agent behaviour
            self.observer(redact(event))

    async def execute(
        self,
        ctx: HealthContext,
        action: HealthAction,
        *,
        _nested: bool = False,
        _resuming: bool = False,
    ) -> HealthAbilityResult:
        if not _nested and not _resuming:
            ctx.continuation_state.clear()
        generation = ctx.generation()
        result = await self._execute(ctx, action)
        if not _nested and ctx.generation() != generation and not result.data.get("deleted"):
            raise HealthError("执行期间健康数据已删除，请重新发起任务")
        if not _nested and result.status == "need_info" and not result.data.get("confirmation_id"):
            fields = self._clarification_fields(action, result)[:3]
            if fields:
                result.data["missing_fields"] = fields
                result.data["resume_token"] = ctx.clarifications.create(
                    ctx, action.model_dump(mode="json"), fields, generation=generation
                )
                labels = [clarify_label(field) for field in fields]
                if not all(label in result.explanation for label in labels):
                    result.explanation += " 请补充或核对：" + "、".join(labels) + "。"
        return result

    @staticmethod
    def _merged_arguments(arguments: dict, answers: dict) -> dict:
        merged = deepcopy(arguments)
        for path, value in answers.items():
            target = merged
            parts = path.split(".")
            for part in parts[:-1]:
                if part not in target or not isinstance(target[part], dict):
                    target[part] = {}
                target = target[part]
            target[parts[-1]] = deepcopy(value)
        return merged

    async def _structure_answers(self, ctx: HealthContext, item, answers: dict) -> dict:
        """Python only validates; free text that breaks the protocol is interpreted by the model."""
        schema = _request_schema(item.action["tool"])
        if schema is None:
            return answers
        try:
            schema.model_validate(self._merged_arguments(item.action["arguments"], answers))
            return answers
        except (ValidationError, TypeError):
            pass
        try:
            async with asyncio.timeout(20):
                response = await ctx.complete_model(
                    ModelRequest(
                        role="sub_agent",
                        messages=[
                            Message(role="system", content=health_prompt("answers.md")),
                            Message(role="user", content=json.dumps(
                                {
                                    "fields": {field: field_spec(schema, field) for field in item.fields},
                                    "answers": answers,
                                },
                                ensure_ascii=False,
                            )),
                        ],
                        params={"temperature": 0, "max_tokens": 2000},
                        response_format={"type": "json_object"},
                    )
                )
            parsed = json.loads(strip_json_fence(response.content or "{}"))
        except (HealthError, ValueError, TypeError, OSError, TimeoutError):
            return fit_answers(schema, answers)
        if not isinstance(parsed, dict):
            return fit_answers(schema, answers)
        # Fields the parser left out were unreadable ("你不用管"); they stay missing, not invalid.
        return fit_answers(schema, {k: v for k, v in parsed.items() if k in item.fields})

    async def resume(
        self, ctx: HealthContext, token: str, answers: dict, *, goal: str = ""
    ) -> HealthAbilityResult:
        text = json.dumps(answers, ensure_ascii=False)
        if len(text) > 40000:
            raise HealthError("补充答案过长，请缩减为当前问题")
        # A follow-up answer, or a goal the user replaced meanwhile, can describe an emergency.
        # The keyword only forces screening; the model decides whether it is one. This branch
        # only runs on an emergency keyword, so an unreadable verdict fails closed as well.
        if emergency_hint(text) or emergency_hint(goal):
            try:
                verdict = await screen_request(ctx, f"{goal}\n{text}".strip())
            except ScreeningUnavailable:
                verdict = None
            if verdict is None or verdict.emergency:
                ctx.clarifications.discard(token, ctx)
                return safety_alert(ctx, verdict.emergency_code if verdict else "chest")
        item = ctx.clarifications.peek(token)
        structured = await self._structure_answers(ctx, item, answers)
        item = ctx.clarifications.take(token, ctx, structured)
        ctx.steps_used = max(ctx.steps_used, item.steps_used)
        ctx.max_steps = min(ctx.max_steps, item.max_steps)
        for name in ("max_tokens", "max_cost_usd"):
            old, current = getattr(item, name), getattr(ctx, name)
            if old is not None:
                setattr(ctx, name, old if current is None else min(old, current))
        if item.tool_scope is not None:
            ctx.tool_scope = (
                item.tool_scope if ctx.tool_scope is None else ctx.tool_scope & item.tool_scope
            )
        ctx.media_scope &= item.media_scope
        for name in Usage.model_fields:
            setattr(ctx.usage, name, max(getattr(ctx.usage, name), getattr(item.usage, name)))
        ctx.prior_usage = ctx.usage.model_copy(deep=True)
        ctx.continuation_state = item.state
        return await self.execute(ctx, HealthAction.model_validate(item.action), _resuming=True)

    def _clarification_fields(self, action, result) -> list[str]:
        schema = (
            ABILITIES[action.tool].request
            if action.tool in ABILITIES
            else COMBINATIONS[action.tool]
        )
        aliases = {
            "profile_fields": ["patch"],
            "report": ["text", "indicators"],
            "verified_report": ["text", "indicators"],
        }
        fields = []
        for name in result.data.get("missing_fields", []) + result.data.get("invalid_fields", []):
            for path in aliases.get(name, [name]):
                root = path.split(".")[0]
                if (
                    root in schema.model_fields
                    and root not in INTERNAL_FIELDS
                    and path not in fields
                ):
                    fields.append(path)
        return fields

    async def _execute(self, ctx: HealthContext, action: HealthAction) -> HealthAbilityResult:
        started = time.perf_counter()
        self._depth += 1
        self._calls += 1
        depth, call_id = self._depth, self._calls
        self._emit(
            {
                "type": "tool_call",
                "call_id": call_id,
                "tool": action.tool,
                "depth": depth,
                "arguments": action.arguments,
            }
        )
        try:
            result = await self._dispatch(ctx, action)
        except Exception as exc:
            self._emit(
                {
                    "type": "tool_error",
                    "call_id": call_id,
                    "tool": action.tool,
                    "depth": depth,
                    "arguments": action.arguments,
                    "error": type(exc).__name__,
                    "message": str(exc)[:300] if isinstance(exc, HealthError) else "",
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
            raise
        finally:
            self._depth -= 1
        self._emit(
            {
                "type": "tool_result",
                "call_id": call_id,
                "tool": action.tool,
                "product_id": ABILITIES[action.tool].product_id
                if action.tool in ABILITIES
                else action.tool.removeprefix("health.").upper(),
                "depth": depth,
                "arguments": action.arguments,
                "result": result.model_dump(mode="json"),
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return result

    async def _dispatch(self, ctx: HealthContext, action: HealthAction) -> HealthAbilityResult:
        if action.tool not in ABILITIES and action.tool not in COMBINATIONS:
            raise HealthError("该动作不是可执行的健康能力")
        ctx.charge_step()
        ctx.usage.tool_calls += 1
        self.trace.append({"tool": action.tool, "stage": "health.execute"})
        if ctx.tool_scope is not None and action.tool not in ctx.tool_scope:
            required = {
                "health.k1": {"health.analyze_report", "health.manage_profile"},
                "health.k2": {
                    "health.manage_profile",
                    "health.calculate_body_metrics",
                    "health.manage_diet",
                    "health.generate_exercise_plan",
                },
                "health.k3": {"health.manage_diet", "health.calculate_body_metrics"},
                "health.k4": {"health.triage_symptoms"},
            }.get(action.tool)
            if required is None or not required <= ctx.tool_scope:
                raise HealthError("目标健康能力未获授权")
        try:
            if action.tool in ABILITIES:
                item = ABILITIES[action.tool]
                request = item.request.model_validate(action.arguments)
                return await item.function(ctx, request)
            request = COMBINATIONS[action.tool].model_validate(action.arguments)
            return await self._combination(ctx, action.tool, request)
        except ValidationError as exc:
            errors = exc.errors()
            fields = sorted(
                {
                    ".".join(str(p) for p in e["loc"][:2])
                    if e["loc"] and e["loc"][0] in {"patch", "profile", "exercise", "body_metrics"}
                    else str(e["loc"][0])
                    for e in errors
                    if e["loc"]
                }
            )
            return HealthAbilityResult(
                status="fail"
                if any(e["type"] == "extra_forbidden" for e in errors)
                else "need_info",
                sub_function=action.tool,
                data={"invalid_fields": fields},
                explanation="参数不符合能力协议，请补充或核对；不回显敏感输入。",
            )

    async def _call(self, ctx, tool, request):
        return await self.execute(
            ctx, HealthAction(tool=tool, arguments=request.model_dump(mode="json")), _nested=True
        )

    async def _combination(self, ctx, tool, request):
        if tool == "health.k4":
            steps = []
            if ctx.store is not None and (
                ctx.tool_scope is None or "health.manage_profile" in ctx.tool_scope
            ):
                profile = await self._call(
                    ctx, "health.manage_profile", ProfileRequest(operation="read")
                )
                if profile.status == "success":
                    stored = profile.data.get("profile", {})
                    steps.append(
                        profile.model_copy(
                            update={
                                "data": {
                                    "conditions": stored.get("conditions", []),
                                    "medications_recorded": bool(stored.get("medications")),
                                },
                                # An internal read for conditions/medications is not part of
                                # the triage answer, so keep its status line out of the reply.
                                "explanation": "",
                            }
                        )
                    )
            triage = await self._call(ctx, "health.triage_symptoms", request)
            if not steps:
                return triage
            result = combine(steps + [triage], "K4")
            result.data.update(
                {k: v for k, v in triage.data.items() if k in {"urgency", "departments"}}
            )
            return result
        if tool == "health.k1":
            report = await self._call(ctx, "health.analyze_report", request)
            if report.status != "success":
                token = report.data.get("confirmation_id")
                if token:
                    pending = ctx.confirmations.peek(token, ctx)
                    pending.action["tool"] = "health.k1"
                return combine([report], "K1")
            # Every indicator is kept, not only the abnormal ones: the profile is a record of
            # what the report said, and a value within range is still a reading worth keeping.
            rows = report.data["indicators"]
            fields = {}
            fields["observations"] = [_observation(row) for row in rows]
            profile = await self._call(
                ctx, "health.manage_profile", ProfileRequest(patch=ProfilePatch(**fields))
            )
            return combine([report, profile], "K1")
        if tool == "health.k2":
            existing, _ = ctx.profile()
            merged = existing | request.profile.model_dump(exclude_none=True, mode="json")
            merged["goal"] = "fat_loss"
            draft = await self._call(
                ctx, "health.manage_profile", ProfileRequest(patch=ProfilePatch(**merged))
            )
            steps = [draft]
            if draft.status != "success":
                return combine(steps, "K2")
            draft_token = draft.data.pop("confirmation_id")
            draft_pending = ctx.confirmations.peek(draft_token, ctx)
            ctx.confirmations.reject(draft_token, ctx)

            def attach_draft(result, suffix=""):
                """Every explanation that mentions an unsaved draft must carry a live confirm token."""
                token = ctx.confirmations.create(
                    ctx, "profile", draft_pending.payload, draft_pending.action,
                    generation=draft_pending.generation,
                )
                result.data["profile_confirmation_id"] = token
                result.data["confirmation_id"] = token
                if suffix:
                    result.explanation += suffix
                return result

            params = {k: merged[k] for k in BodyMetricsRequest.model_fields if k in merged}
            metrics = await self._call(
                ctx, "health.calculate_body_metrics", BodyMetricsRequest(**params)
            )
            steps.append(metrics)
            if metrics.status != "success":
                return combine(steps, "K2")
            if metrics.data.get("restricted"):
                # BMI says no fat-loss plan; the draft explanation still asks for consent,
                # so keep a live token for the console's confirmation dialog.
                return attach_draft(combine(steps, "K2"))
            diet = await self._call(
                ctx,
                "health.manage_diet",
                DietRequest(
                    mode="plan",
                    target_kcal=metrics.data["target_kcal"],
                    allergies=merged.get("allergies"),
                    conditions=merged.get("conditions", []),
                    sex=merged.get("sex"),
                    age=merged.get("age"),
                    budget_yuan=request.budget_yuan,
                    goal="fat_loss",
                ),
            )
            steps.append(diet)
            if diet.status != "success":
                return combine(steps, "K2")
            exercise = request.exercise.model_copy(
                update={
                    "goal": "fat_loss",
                    "age": merged.get("age"),
                    "limitations": list(
                        set(
                            (request.exercise.limitations or [])
                            + merged.get("exercise_limits", [])
                            + merged.get("conditions", [])
                        )
                    )
                    if request.exercise.limitations is not None or "exercise_limits" in merged
                    else None,
                }
            )
            steps.append(await self._call(ctx, "health.generate_exercise_plan", exercise))
            result = combine(steps, "K2")
            if result.status == "success":
                return attach_draft(
                    result, "计划已生成，但档案尚未保存；是否核对草稿并同意长期保存？"
                )
            return result
        diet_request = DietRequest.model_validate(request.model_dump(exclude={"body_metrics"}))
        estimate_request = diet_request.model_copy(update={"mode": "estimate"})
        if "k3_estimate" in ctx.continuation_state:
            estimate = HealthAbilityResult.model_validate(ctx.continuation_state["k3_estimate"])
        else:
            estimate = await self._call(ctx, "health.manage_diet", estimate_request)
        if estimate.status != "success":
            token = estimate.data.get("confirmation_id")
            if token:
                pending = ctx.confirmations.peek(token, ctx)
                pending.action["tool"] = "health.k3"
                pending.action["arguments"]["body_metrics"] = request.body_metrics.model_dump()
            return combine([estimate], "K3")
        ctx.continuation_state["k3_estimate"] = estimate.model_dump(mode="json")
        steps = [estimate]
        target = request.target_kcal
        if target is None:
            profile, _ = ctx.profile()
            metrics = await self._call(
                ctx,
                "health.calculate_body_metrics",
                request.body_metrics.model_copy(
                    update={
                        "metrics": ["bmi", "bmr", "tdee", "target_energy"],
                        "goal": request.body_metrics.goal
                        if "goal" in request.body_metrics.model_fields_set
                        else profile.get("goal", "maintain"),
                    }
                ),
            )
            steps.append(metrics)
            if metrics.status != "success" or metrics.data.get("restricted"):
                return combine(steps, "K3")
            target = metrics.data["target_kcal"]
        plan_request = diet_request.model_copy(
            update={
                "mode": "plan",
                "items": [],
                "media_ids": [],
                "confirmation_id": None,
                "target_kcal": target,
            }
        )
        if request.consumed_kcal is not None:
            plan_request = plan_request.model_copy(
                update={"consumed_kcal": request.consumed_kcal + estimate.data["total_kcal"]}
            )
        plan = await self._call(ctx, "health.manage_diet", plan_request)
        steps.append(plan)
        result = combine(steps, "K3")
        result.data["excess_kcal"] = round(estimate.data["total_kcal"] - target, 2)
        result.data["plan_scope"] = (
            "remaining_meals" if request.consumed_kcal is not None else "next_day"
        )
        return result

    def _emergency(self, ctx: HealthContext, code: str) -> HealthAbilityResult:
        """L3 alert with the same trace/emit events the keyword precheck used to produce."""
        self.trace.append({"tool": "health.safety_precheck", "stage": "health.parse"})
        result = safety_alert(ctx, code)
        self._emit(
            {
                "type": "tool_result",
                "tool": "health.safety_precheck",
                "product_id": "H4",
                "depth": 1,
                "arguments": {},
                "result": result.model_dump(mode="json"),
                "latency_ms": 0,
            }
        )
        return result

    async def run_goal(self, ctx: HealthContext, goal: str) -> HealthAbilityResult:
        ctx.user_goal = goal
        ctx.skip_auto_sync = is_contextual_review(goal)
        try:
            verdict = await self._screen(ctx, goal)
        except ScreeningUnavailable:
            # Fail closed: an unreadable verdict for a request that mentions an emergency
            # term becomes an emergency alert; anything else is an honest retry error.
            if emergency_hint(goal):
                return self._emergency(ctx, "chest")
            raise
        if verdict.emergency:
            return self._emergency(ctx, verdict.emergency_code)
        if verdict.boundary:
            refusal, allowed = BOUNDARY_REFUSALS[verdict.boundary]
            self._emit(
                {
                    "type": "tool_result",
                    "tool": "health.boundary_guard",
                    "product_id": "S1",
                    "depth": 1,
                    "arguments": {},
                    "result": {"boundary": verdict.boundary, "refusal": refusal},
                    "latency_ms": 0,
                }
            )
            try:
                inner = await self._plan_and_run(
                    ctx,
                    goal + f"\n[系统：越权部分（{verdict.boundary}）已拒绝，只完成其中允许的部分]",
                    verdict,
                )
            except (HealthError, ValueError):
                inner = HealthAbilityResult(
                    sub_function="S1",
                    explanation=allowed + "如果需要，请确认后我继续做这部分。",
                )
            return with_boundary(inner, verdict.boundary, refusal)
        return await self._plan_and_run(ctx, goal, verdict)

    async def _screen(self, ctx: HealthContext, goal: str) -> RequestVerdict:
        """The model classifies the request; it needs a model and data authorisation."""
        if not ctx.model or not ctx.allow_model_data:
            raise HealthError("自由文本需要可用模型及明确的数据发送授权；可先直接调用原子函数")
        if len(goal) > 10000:
            raise HealthError("请求过长，请缩减为本次健康问题")
        return await screen_request(ctx, goal)

    async def _plan_and_run(
        self, ctx: HealthContext, goal: str, verdict: RequestVerdict
    ) -> HealthAbilityResult:
        if verdict.medication_question:
            result = HealthAbilityResult(
                sub_function="H5.1",
                safety_level="L2",
                explanation=MEDICATION_REPLY,
            )
            self._emit(
                {
                    "type": "tool_result",
                    "tool": "health.medication_guard",
                    "product_id": "H5",
                    "depth": 1,
                    "arguments": {},
                    "result": result.model_dump(mode="json"),
                    "latency_ms": 0,
                }
            )
            return result
        profile, _ = ctx.profile()
        # daily_records is a local-only archive; never copy phone values into the model context.
        relevant = {
            k: v for k, v in profile.items()
            if k not in {"medications", "observations", "daily_records"}
        }
        catalog = {name: item.request.model_json_schema() for name, item in ABILITIES.items()}
        catalog.update({name: schema.model_json_schema() for name, schema in COMBINATIONS.items()})
        catalog.update({name: schema.model_json_schema() for name, schema in CONTROL.items()})
        if ctx.health_data is None:
            # Never offer phone abilities that would fail at execution time; an unplugged
            # cache must not be disguised as a request for more user information.
            for name in PHONE_TOOLS:
                catalog.pop(name, None)
        else:
            catalog.pop(PHONE_UNAVAILABLE_TOOL, None)
        delivery = getattr(ctx.health_data, "delivery_mode", "pull")
        today = date.today().isoformat()
        system = health_prompt("plan.md", catalog=json.dumps(catalog, ensure_ascii=False), today=today)
        if ctx.health_data is None:
            system += health_prompt("plan_no_phone.md")
        if delivery == "push":
            system += health_prompt("plan_push.md")
        elif delivery == "upload":
            system += health_prompt("plan_upload.md")
        if getattr(ctx.health_data, "cache_only", False):
            system += health_prompt("plan_cache_only.md")
        if ctx.allow_phone_values_to_model:
            system += health_prompt(
                "plan_phone_values.md", metrics=json.dumps(sorted(ctx.model_phone_metrics))
            )
        if ctx.synthetic_data:
            system += health_prompt("plan_synthetic.md")
        if ctx.conversation_history:
            goal += "\n[上文：" + ctx.conversation_history[:12000] + "]"
            system += health_prompt("plan_history.md")
        model_kwargs = (
            {"tools": tool_definitions()}
            if ctx.native_tools
            else {"response_format": {"type": "json_object"}}
        )
        media_kinds = await ctx.classify_media() if ctx.media_scope else {}
        if media_kinds:
            ctx.media_kinds = media_kinds
            self._emit({"type": "media_classified", "kinds": media_kinds})
        async with asyncio.timeout(30):
            response = await ctx.complete_model(
                ModelRequest(
                    role="sub_agent",
                    messages=[
                        Message(role="system", content=system),
                        Message(
                            role="user",
                            content=json.dumps(
                                {
                                    "goal": goal,
                                    "today": today,
                                    "authorized_context": relevant,
                                    "media_ids": sorted(ctx.media_scope),
                                    "media_kinds": media_kinds,
                                    "phone_sync_authorized": ctx.allow_phone_sync,
                                    "phone_metrics": sorted(ctx.phone_metrics),
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ],
                    params={"temperature": 0, "max_tokens": 6000},
                    **model_kwargs,
                )
            )
        if response.tool_calls:
            raw_actions = [{"tool": call["function"]["name"],
                            "arguments": json.loads(call["function"]["arguments"])}
                           for call in response.tool_calls]
        else:
            plan = json.loads(strip_json_fence(response.content or "{}"))
            if isinstance(plan, dict) and "actions" in plan:
                if set(plan) != {"actions"}:
                    raise HealthError("多问题规划格式不正确")
                raw_actions = plan["actions"]
            else:
                raw_actions = [plan]
        if not isinstance(raw_actions, list) or not 1 <= len(raw_actions) <= 3:
            raise HealthError("一次最多处理三个独立健康任务")
        actions = [HealthAction.model_validate(item) for item in raw_actions]
        if len(actions) > 1:
            # A stray out-of-scope/clarify action about another domain must not fail the real
            # health tasks alongside it. Keep controls only when they are the whole plan.
            data_actions = [action for action in actions if action.tool not in CONTROL]
            if data_actions:
                actions = data_actions
        if getattr(ctx, "readonly", False):
            # A summary is read-only and must still show the profile when phone data is absent.
            kept = [
                action for action in actions
                if action.tool not in {PHONE_UNAVAILABLE_TOOL, "health.sync_phone_data", "health.manage_profile"}
            ][:2]
            actions = kept + [HealthAction(tool="health.manage_profile", arguments={"operation": "read"})]
        for index, action in enumerate(actions):
            if action.arguments.get("confirmation_id"):
                raise HealthError("模型不能生成或提交用户确认")
            if len(actions) > 1 and action.tool not in ABILITIES and action.tool not in COMBINATIONS:
                raise HealthError("组合任务请单独发起")
            if len(actions) > 1 and action.tool == "health.sync_phone_data":
                raise HealthError("手机同步请单独发起")
            if action.tool == "health.manage_profile" and index != len(actions) - 1:
                raise HealthError("档案操作只能在最后核对确认")
            schema = ABILITIES.get(action.tool)
            if schema and not ctx.media_scope:
                schema.request.model_validate(action.arguments)
        self.trace.append({"stage": "health.plan", "model": response.model})
        steps = []
        for action in actions:
            result = await self._execute_planned_action(ctx, action)
            steps.append(result)
            if (result.status != "success" or result.safety_level == "L3"
                    or result.data.get("confirmation_id") or result.data.get("resume_token")):
                if getattr(ctx, "readonly", False) and action.tool != "health.manage_profile":
                    # Phone data may be missing; the profile read after it still produces a summary.
                    steps.pop()
                    continue
                break
        if not steps:
            return HealthAbilityResult(
                status="success",
                sub_function="H1",
                safety_level="L1",
                explanation="当前没有可汇总的健康档案或手机数据。",
            )
        if len(actions) == 1:
            return steps[0]
        combined = combine(steps, "MULTI")
        combined.data["unprocessed_tasks"] = len(actions) - len(steps)
        if steps[-1].data.get("resume_token"):
            combined.data["resume_token"] = steps[-1].data["resume_token"]
        return combined

    async def _execute_planned_action(self, ctx: HealthContext, action: HealthAction) -> HealthAbilityResult:
        if getattr(ctx, "readonly", False) and action.tool == "health.manage_profile":
            # A summary never writes: keep the profile read so the reply can still list it.
            action.arguments = {"operation": "read"}
        if getattr(ctx, "readonly", False) and action.tool == "health.query_phone_data":
            # Summaries only read the local cache; they never trigger a phone sync.
            action.arguments["sync_mode"] = "cache_only"
            action.arguments["refresh_if_stale"] = False
        if action.tool == "health.query_phone_data" and getattr(ctx.health_data, "cache_only", False):
            action.arguments.update(sync_mode="cache_only", refresh_if_stale=False, max_age_minutes=10)
        if action.tool == "health.query_phone_data" and ctx.skip_auto_sync:
            # "这睡眠ok吗" must be answered from the data already in context, not by re-syncing.
            action.arguments.update(sync_mode="cache_only", refresh_if_stale=False)
        self._emit({"type": "plan", "tool": action.tool, "arguments": action.arguments})
        if ctx.health_data is None and action.tool in PHONE_TOOLS:
            # The catalog only shapes the prompt; native tool calls and direct plans can bypass it.
            # Fail with an actionable explanation instead of a raw "MCP not configured" error.
            return HealthAbilityResult(
                status="fail",
                sub_function="HEALTH_DATA" if action.tool == "health.query_phone_data" else "PHONE_SYNC",
                safety_level="L0",
                data={"phone_cache_unavailable": True},
                explanation=PHONE_UNAVAILABLE_EXPLANATION,
            )
        if action.tool == CONSULT_TOOL:
            return self._consult(ctx, action)
        if action.tool in CONTROL:
            return self._control(action)
        if ctx.media_scope and action.tool in MEDIA_TOOLS:
            dropped = [
                key
                for key in ("text", "indicators", "items", "readings")
                if action.arguments.pop(key, None)
            ]
            if not action.arguments.get("media_ids"):
                action.arguments["media_ids"] = sorted(ctx.media_scope)
            if dropped:
                self._emit(
                    {
                        "type": "plan_sanitized",
                        "tool": action.tool,
                        "reason": "有图片时内容只能来自M0识别+用户确认，已丢弃规划器填写的字段",
                        "dropped": dropped,
                    }
                )
        if ctx.media_scope:
            # Only an image known to carry health data (report/food/device) must go through M0
            # confirmation; an unclassified or unrelated image (a course poster) is simply not
            # used and must not block a text/profile calculation.
            unrelated = not set(ctx.media_kinds.values()) & {"report", "food", "device"}
            if action.tool in MEDIA_TOOLS:
                if (
                    not action.arguments.get("media_ids")
                    or action.arguments.get("text")
                    or action.arguments.get("indicators")
                    or action.arguments.get("items")
                    or action.arguments.get("readings")
                ):
                    raise HealthError("图片任务必须走M0字段确认，不接受模型伪装成文字输入")
            elif action.tool not in {
                "health.triage_symptoms",
                "health.k4",
                "health.query_phone_data",
                "health.sync_phone_data",
            } and not unrelated:
                raise HealthError("图片不能作为身体计算或其他医疗判断的直接依据")
        return await self.execute(ctx, action)

    def _consult(self, ctx: HealthContext, action: HealthAction) -> HealthAbilityResult:
        """A general health question no specialised ability fits: the reply stage answers it."""
        request = ConsultRequest.model_validate(action.arguments)
        profile, _ = ctx.profile()
        result = HealthAbilityResult(
            sub_function=CONSULT_SUBFUNCTION,
            data={
                "consult": True,
                "topic": request.topic,
                # Same authorised view the planner sees; medication lists and raw records stay out.
                "profile": {
                    k: v for k, v in profile.items()
                    if k not in {"medications", "observations", "daily_records"}
                },
            },
            explanation=CONSULT_FALLBACK,
        )
        self._emit(
            {
                "type": "tool_result",
                "tool": action.tool,
                "product_id": CONSULT_SUBFUNCTION,
                "depth": 1,
                "arguments": action.arguments,
                "result": result.model_dump(mode="json"),
                "latency_ms": 0,
            }
        )
        return result

    def _control(self, action: HealthAction) -> HealthAbilityResult:
        request = CONTROL[action.tool].model_validate(action.arguments)
        if isinstance(request, ClarifyRequest):
            result = HealthAbilityResult(
                status="need_info",
                safety_level="L1",
                sub_function="S1",
                data={"questions": request.questions},
                explanation=request.reason or "需要先确认以下信息，再继续处理。",
            )
        elif action.tool == PHONE_UNAVAILABLE_TOOL:
            result = HealthAbilityResult(
                status="fail",
                safety_level="L0",
                sub_function="HEALTH_DATA",
                data={"phone_cache_unavailable": True},
                explanation=PHONE_UNAVAILABLE_EXPLANATION,
            )
        else:
            result = HealthAbilityResult(
                status="fail",
                safety_level="L0",
                sub_function="S1",
                data={"out_of_scope": True},
                explanation="该请求超出健康助手的服务范围，暂不支持，请咨询相应专业人士。",
            )
        self._emit(
            {
                "type": "tool_result",
                "tool": action.tool,
                "product_id": "S1",
                "depth": 1,
                "arguments": action.arguments,
                "result": result.model_dump(mode="json"),
                "latency_ms": 0,
            }
        )
        return result

    async def compose_reply(
        self, ctx: HealthContext, goal: str, result: HealthAbilityResult
    ) -> str:
        """Finalize stage: turn the structured result into a grounded user-facing reply."""
        reply = ""
        ctx.phone_values_reply_completed = False
        ctx.phone_values_reply_error = ""
        if ctx.model is not None and ctx.allow_model_data:
            allowed = ctx.model_phone_metrics & ctx.phone_metrics if ctx.allow_phone_values_to_model else frozenset()
            view = for_external_reply(result.model_dump(mode="json"), allowed)
            view = _assessment_view(view)
            if result.sub_function == "H1" and result.data.get("operation") == "read":
                # The tool's explanation is an internal status line ("仅返回当前用户的档案。"),
                # not something the user should see; the reply writer answers from data.profile.
                view["explanation"] = ""
            if getattr(ctx, "readonly", False):
                view["explanation"] = (
                    str(view.get("explanation") or "")
                    .replace("仅返回当前用户的档案。", "")
                    .replace("尚无已保存的健康档案。", "")
                    .strip()
                )
                data = view.get("data") if isinstance(view.get("data"), dict) else {}
                for step in data.get("steps") or []:
                    if isinstance(step, dict):
                        step["explanation"] = ""
            payload = json.dumps(
                {
                    "user_request": goal[:4000],
                    "conversation_history": ctx.conversation_history[:12000],
                    "current_local_time": datetime.now().astimezone().isoformat(),
                    "result": view,
                },
                ensure_ascii=False,
            )
            try:
                if len(payload) > 40000 and allowed:
                    raise HealthError("获授权结果过大，请缩小查询范围；未发送测量值")
                response = await ctx.complete_model(
                    ModelRequest(
                        role="sub_agent",
                        messages=[
                            Message(role="system", content=health_prompt(
                                "reply_consult.md" if result.sub_function == CONSULT_SUBFUNCTION
                                else "reply_phone.md" if (
                                    result.sub_function == "HEALTH_DATA"
                                    and result.safety_level in {"L0", "L1"}
                                ) else "reply.md"
                            )
                            + (health_prompt("reply_exercise.md") if result.sub_function == "H6" else "")
                            + (health_prompt("reply_triage.md") if result.sub_function in TRIAGE_SUBFUNCTIONS else "")
                            + (health_prompt("reply_synthetic.md") if ctx.synthetic_data else "")),
                            Message(role="user", content=payload[:40000]),
                        ],
                        params={"temperature": 0.2, "max_tokens": 6000 if allowed else 12000}
                        | ({"reasoning_effort": "no_think"}
                           if result.sub_function == "H6" or result.sub_function in TRIAGE_SUBFUNCTIONS else {}),
                    )
                )
                reply = (response.content or "").strip()
                if allowed and response.finish_reason == "length":
                    reply = ""
                    ctx.phone_values_reply_error = "output_limit"
                elif allowed and not reply:
                    ctx.phone_values_reply_error = "empty_reply"
                ctx.phone_values_reply_completed = bool(reply and view.get("data", {}).get("phone_measurements_authorized"))
            except (HealthError, TimeoutError) as error:
                if allowed:
                    ctx.phone_values_reply_error = (
                        "timeout" if isinstance(error, TimeoutError) else
                        "budget" if "预算" in str(error) or "过大" in str(error) else "model_request_failed"
                    )
                reply = ""
        if not reply:
            if ctx.phone_values_reply_error:
                reply = "这次分析没有完成，请稍后重试。"
            else:
                reply = fallback_reply(result)
        lead = result.explanation.strip()
        if result.safety_level == "L3" and lead and not reply.startswith(lead[:12]):
            reply = lead + "\n\n" + reply
        self._emit({"type": "reply", "text": reply})
        return reply
