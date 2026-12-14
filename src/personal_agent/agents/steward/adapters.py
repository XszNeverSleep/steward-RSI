"""Domain adapters: how the Steward talks to each sub-agent, keyed only by `agent_id`.

No imports of agents.financial / agents.health — the Steward only knows the protocol and
the two handoff conventions documented in each agent's README.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from personal_agent.agents.steward.models import (
    HEALTH_MEMORY_FIELDS,
    MEMORY_SYSTEM_FIELDS,
    STORED_FIELDS,
    AskPayload,
    AskQuestion,
    AskSource,
    MemoryEvent,
    MemoryFact,
    MentionedFact,
    PendingAsk,
    PlanStep,
    QuestionOption,
    RouteDecision,
)

FINANCIAL = "financial"
HEALTH = "health"

# Caller-owned financial state that travels with every financial handoff (the caller seeds and
# round-trips it, same contract as constraints["profile"]).
SEED_KEYS = ("ledger", "risk_assessment", "valuation_label")

CONSENT_OPTIONS = ("确认", "拒绝")

HEALTH_FIELD_LABELS = {
    "activity": "活动水平",
    "age": "年龄",
    "sex": "性别",
    "height_cm": "身高",
    "weight_kg": "体重",
    "goal": "目标",
    "target_kcal": "每日目标热量",
    "pregnant": "孕期",
    "allergies": "食物过敏",
    "conditions": "疾病",
    "medications": "用药",
    "exercise_limits": "运动限制",
    "limitations": "身体限制 / 伤病",
    "observations": "指标记录",
    "symptoms": "哪里不舒服",
    "duration": "持续多久",
    "severity": "严重程度",
    "accompanying": "其他伴随症状",
}


HEALTH_FIELD_UNITS = {"height_cm": "cm", "weight_kg": "kg", "age": "岁"}
HEALTH_NUMERIC_FIELDS = set(HEALTH_FIELD_UNITS)
HEALTH_VALUE_LABELS = {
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
}
# Fields the user can answer with one tap instead of typing.
HEALTH_FIELD_OPTIONS = {
    "goal": ["fat_loss", "maintain", "muscle_gain"],
    "sex": ["male", "female"],
    "activity": ["sedentary", "light", "moderate", "active", "very_active"],
}
# Fields the user may leave blank (no red *). Allergies: blank = "none declared".
HEALTH_OPTIONAL_FIELDS = {"allergies"}


def _health_question(qid: str, field: str, spec: dict[str, Any] | None = None) -> AskQuestion:
    key = str(field).rsplit(".", 1)[-1]
    required = key not in HEALTH_OPTIONAL_FIELDS
    if spec:
        # Health derives label/kind/options from its own schema; the tables below are a fallback.
        options = [
            QuestionOption(value=str(o.get("value")), label=str(o.get("label") or o.get("value")))
            for o in spec.get("options") or [] if isinstance(o, dict)
        ]
        kind = spec.get("kind") if spec.get("kind") in ("single_choice", "number", "text") else "text"
        return AskQuestion(
            id=qid,
            label=str(spec.get("label") or _health_label(field)),
            kind="single_choice" if options else ("text" if kind == "single_choice" else kind),
            field=str(field),
            options=options,
            unit=spec.get("unit") or HEALTH_FIELD_UNITS.get(key),
            required=required,
            min=spec.get("min"),
            max=spec.get("max"),
            min_exclusive=bool(spec.get("min_exclusive")),
            max_exclusive=bool(spec.get("max_exclusive")),
            integer=bool(spec.get("integer")),
        )
    if key in HEALTH_FIELD_OPTIONS:
        return AskQuestion(
            id=qid,
            label=_health_label(field),
            kind="single_choice",
            field=str(field),
            options=[QuestionOption(value=v, label=HEALTH_VALUE_LABELS.get(v, v)) for v in HEALTH_FIELD_OPTIONS[key]],
            required=required,
        )
    return AskQuestion(
        id=qid,
        label=_health_label(field),
        kind="number" if key in HEALTH_NUMERIC_FIELDS else "text",
        field=str(field),
        unit=HEALTH_FIELD_UNITS.get(key),
        required=required,
    )


def _health_label(field: str) -> str:
    return HEALTH_FIELD_LABELS.get(str(field).rsplit(".", 1)[-1], str(field))


def _coerce_number(value: Any) -> Any:
    """Form answers like "67KG"/"175cm" for numeric health slots become numbers."""
    if isinstance(value, int | float):
        return value
    text = str(value).strip().lower().replace(" ", "")
    for suffix in ("kg", "公斤", "千克", "cm", "厘米", "岁"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    try:
        return float(text)
    except ValueError:
        return value


def _numeric(pending: PendingAsk, qid: str, key: str) -> bool:
    return key in HEALTH_NUMERIC_FIELDS or pending.question_kinds.get(qid) == "number"


def normalize_answers(pending: PendingAsk, answers: dict[str, Any]) -> dict[str, Any]:
    """Coerce numeric health slots before they reach the sub-agent or session history."""
    normalized: dict[str, Any] = {}
    for qid, value in answers.items():
        field_name = pending.question_fields.get(qid, "")
        key = str(field_name).rsplit(".", 1)[-1]
        normalized[qid] = _coerce_number(value) if _numeric(pending, qid, key) else value
    return normalized


def _show(value: Any) -> str:
    return f"{value:g}" if isinstance(value, int | float) and not isinstance(value, bool) else str(value)


def answers_text(pending: PendingAsk, answers: dict[str, Any]) -> str:
    """A short user-history line so later health turns can reuse the submitted values."""
    parts = []
    for qid, value in answers.items():
        label = pending.question_labels.get(qid) or pending.question_fields.get(qid) or qid
        unit = pending.question_units.get(qid) or ""
        parts.append(f"{label} {_show(value)}{unit}".strip())
    return "补充：" + "；".join(parts)


def health_memory_values(pending: PendingAsk, answers: dict[str, Any]) -> dict[str, Any]:
    """Stable body fields from a form answer; symptoms/reports/conditions never enter memory."""
    values: dict[str, Any] = {}
    for qid, value in answers.items():
        key = pending.question_fields.get(qid, "")
        if key not in HEALTH_MEMORY_FIELDS:
            continue
        value = _coerce_number(value) if key in HEALTH_NUMERIC_FIELDS else value
        values[key] = HEALTH_VALUE_LABELS.get(str(value), value)
    return values


@dataclass
class Handoff:
    goal: str
    constraints: dict[str, Any] = field(default_factory=dict)


def build_handoff(
    step: PlanStep,
    *,
    profile: dict[str, float],
    financial_state: dict[str, Any] | None,
    today: str | None = None,
    seed: dict[str, Any] | None = None,
) -> Handoff:
    """A sub-task request body for one plan step."""
    if step.domain == FINANCIAL:
        constraints: dict[str, Any] = {}
        if profile:
            constraints["profile"] = dict(profile)
        if financial_state:
            constraints["orchestrator_state"] = financial_state
        if today:
            constraints["today"] = today
        # Caller-owned seed state (ledger / risk assessment). The caller round-trips these keys,
        # exactly like `profile`; without this the ledger can never reach F1/F3.
        for key in SEED_KEYS:
            if (seed or {}).get(key) is not None:
                constraints[key] = copy.deepcopy(seed[key])
        return Handoff(goal=step.goal, constraints=constraints)
    return Handoff(goal=step.goal)


def health_goal(
    step: PlanStep,
    history: list[dict[str, Any]],
    passed: list[str],
    facts: dict[str, Any] | None = None,
    user_text: str = "",
    remembered: list[str] | None = None,
) -> str:
    """Health reads profile only through this marker; the Steward never copies its store.

    ``[用户原话：…]`` carries what the user actually said. The router's ``step.goal`` is a
    restatement and may soften a boundary request ("给我确诊一下" becomes "说明不能确诊"),
    so the health agent screens the user's words, not the restatement."""
    parts = [step.goal]
    if user_text:
        parts.append(f"[用户原话：{user_text.strip()[:500]}]")
    if facts:
        parts.append("[用户提供：" + "、".join(
            f"{HEALTH_MEMORY_FIELDS[key][0]} {_show(value)}{HEALTH_MEMORY_FIELDS[key][1] or ''}"
            for key, value in facts.items()
            if key in HEALTH_MEMORY_FIELDS
        ) + "]")
    parts.extend(remembered or [])
    lines = [f"{m.get('role')}: {str(m.get('text') or '')[:300]}" for m in history if m.get("domain") == HEALTH][-20:]
    if lines:
        parts.append("[上文：" + "\n".join(lines) + "]")
    if passed:
        parts.append("[上文：" + "；".join(passed) + "]")
    return "\n".join(parts)


FINANCIAL_HISTORY_MESSAGES = 6


def financial_history(history: list[dict[str, Any]], *, consent: bool) -> str:
    """Recent dialogue for a financial step; the router's goal is a restatement and drops numbers.

    Lines from health turns stay out unless the user consented to the cross-domain pass."""
    lines = [
        f"{m.get('role')}: {str(m.get('text') or '')[:300]}"
        for m in history
        if consent or HEALTH not in str(m.get("domain") or "").split("+")
    ][-FINANCIAL_HISTORY_MESSAGES:]
    return "[上文：" + "\n".join(lines) + "]" if lines else ""


def classify_needs_input(agent_id: str, result: Any, step: PlanStep, task_id: str) -> tuple[PendingAsk, AskPayload] | None:
    """Map a sub-agent NEEDS_INPUT into one question card. Returns None when there is nothing to ask."""
    so = result.structured_output or {}
    clarification = result.clarification
    if clarification is None:
        return None
    if so.get("safety_level") == "L3":
        return None  # safety gate goes straight to the user, untouched
    payload_questions = ((so.get("clarification") or {}).get("questions")) or []
    if agent_id == FINANCIAL:
        return _financial_ask(step, task_id, clarification, payload_questions)
    if agent_id == HEALTH:
        return _health_ask(step, task_id, clarification, so)
    return None


def _financial_ask(step: PlanStep, task_id: str, clarification: Any, questions: list[dict]) -> tuple[PendingAsk, AskPayload] | None:
    ask_questions: list[AskQuestion] = []
    for raw in questions:
        ask_questions.append(
            AskQuestion(
                id=str(raw.get("id")),
                label=str(raw.get("label") or raw.get("id")),
                kind=raw.get("kind") or "text",
                field=raw.get("field"),
                options=[QuestionOption(value=o["value"], label=o["label"]) for o in raw.get("options") or []],
                unit=raw.get("unit"),
            )
        )
    if not ask_questions:
        ask_questions = [
            AskQuestion(id=f"f{i}", label=str(name), field=str(name) if name in STORED_FIELDS else None)
            for i, name in enumerate(clarification.missing_fields, start=1)
        ]
    if not ask_questions:
        return None
    kinds = {q.id: q.kind for q in ask_questions}
    kind = "questionnaire" if "single_choice" in kinds.values() else "fields"
    pending = PendingAsk(
        ask_id=AskPayload.new_id(),
        agent_id=FINANCIAL,
        kind=kind,
        task_id=task_id,
        token=clarification.resume_token,
        fields=[q.field for q in ask_questions if q.field],
        question_fields={q.id: q.field or "" for q in ask_questions},
        question_kinds=kinds,
        question_labels={q.id: q.label for q in ask_questions},
        question_units={q.id: q.unit for q in ask_questions},
        original_goal=step.goal,
        memory_refs=list(step.memory_refs),
    )
    payload = AskPayload(
        ask_id=pending.ask_id,
        intro="补齐下面这些信息后就能给你完整结果，可以一次提交。",
        source=AskSource(agent_id=FINANCIAL, task_id=task_id, kind=kind),
        questions=ask_questions,
    )
    return pending, payload


def _health_ask(step: PlanStep, task_id: str, clarification: Any, so: dict) -> tuple[PendingAsk, AskPayload] | None:
    consent = list(clarification.options) == list(CONSENT_OPTIONS)
    data = so.get("data") or {}
    if consent:
        questions = [
            AskQuestion(
                id="confirm",
                label=clarification.question,
                kind="confirm",
                options=[QuestionOption(value=o, label=o) for o in CONSENT_OPTIONS],
            )
        ]
        kind = "consent"
    elif clarification.missing_fields and clarification.resume_token:
        specs = data.get("field_specs") if isinstance(data.get("field_specs"), dict) else {}
        questions = [
            _health_question(f"h{i}", name, specs.get(name))
            for i, name in enumerate(clarification.missing_fields, start=1)
        ]
        kind = "fields"
    else:
        texts = [str(t) for t in (data.get("questions") or []) if t] or [clarification.question]
        questions = [AskQuestion(id=f"h{i}", label=text, kind="text") for i, text in enumerate(texts, start=1)]
        kind = "freeform"
    pending = PendingAsk(
        ask_id=AskPayload.new_id(),
        agent_id=HEALTH,
        kind=kind,
        task_id=task_id,
        token=clarification.resume_token,
        fields=[q.field for q in questions if q.field],
        question_fields={q.id: q.field or "" for q in questions},
        question_kinds={q.id: q.kind for q in questions},
        question_labels={q.id: q.label for q in questions},
        question_units={q.id: q.unit for q in questions},
        original_goal=step.goal,
        memory_refs=list(step.memory_refs),
    )
    payload = AskPayload(
        ask_id=pending.ask_id,
        intro="健康助手需要这些信息：",
        source=AskSource(agent_id=HEALTH, task_id=task_id, kind=kind),
        questions=questions,
    )
    return pending, payload


def answers_to_resume(pending: PendingAsk, answers: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(goal suffix for question-style answers, clarification_answers for the sub-agent)."""
    if pending.agent_id == FINANCIAL:
        suffix: list[str] = []
        clar: dict[str, Any] = {"question_answers": answers}
        for qid, value in answers.items():
            kind = pending.question_kinds.get(qid) or "text"
            field_name = pending.question_fields.get(qid) or ""
            if kind == "single_choice" and field_name.startswith("question_"):
                number = field_name.rsplit("_", 1)[-1]
                suffix.append(f"第 {number} 题 {value}")
            elif field_name in STORED_FIELDS or field_name in {
                "budget_fixed_total", "budget_savings_amount", "budget_savings_percent"
            }:
                clar[field_name] = value
            else:
                suffix.append(f"{pending.question_labels.get(qid) or qid}={value}")
        return "；".join(suffix), clar
    if pending.agent_id == HEALTH:
        if pending.kind == "consent":
            return "", {"confirmation_id": pending.token, "approved": approved(answers.get("confirm"))}
        if pending.kind == "fields":
            clar: dict[str, Any] = {"resume_token": pending.token}
            for qid, value in answers.items():
                field_name = pending.question_fields.get(qid)
                if field_name:
                    key = str(field_name).rsplit(".", 1)[-1]
                    clar[field_name] = _coerce_number(value) if _numeric(pending, qid, key) else value
            # An optional allergy question left blank means "asked, none declared" -> [].
            for field_name in pending.fields:
                if str(field_name).rsplit(".", 1)[-1] == "allergies" and field_name not in clar:
                    clar[field_name] = []
            return "", clar
        return "；".join(f"{qid}={value}" for qid, value in answers.items()), {}
    return "", {}


def approved(value: Any) -> bool:
    return value is True or str(value).strip() in {"确认", "同意", "yes", "true", "Yes"}


def mentioned_facts(decision: RouteDecision, user_text: str) -> tuple[list[MemoryFact], list[MentionedFact]]:
    """Only values the user actually said this turn may enter memory."""
    accepted: list[MemoryFact] = []
    rejected: list[MentionedFact] = []
    for item in decision.mentioned_facts:
        quote = item.quote.strip()
        if item.key not in STORED_FIELDS or not quote or quote not in user_text:
            rejected.append(item)
            continue
        try:
            value = float(item.value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            rejected.append(item)
            continue
        accepted.append(
            MemoryFact(key=item.key, value=value, unit=STORED_FIELDS[item.key][1], quote=quote,
                       approx=bool(item.approx))
        )
    return accepted, rejected


def memory_events(decision: RouteDecision, user_text: str) -> list[MemoryEvent]:
    """Validate model-judged long-term events; drop fabricated quotes and credential-like data."""
    accepted: list[MemoryEvent] = []
    secret_hints = (
        "密码", "验证码", "身份证", "银行卡号", "信用卡号", "cvv", "token", "api key", "密钥", "私钥",
    )
    for item in decision.memories:
        text = item.text.strip()
        quote = item.quote.strip()
        if not text or (quote and quote not in user_text):
            continue
        if not any("一" <= char <= "鿿" for char in text):
            continue  # memory notes are user-facing Chinese; pure English summaries are not kept
        fields: dict[str, Any] = {}
        for key, value in list(item.fields.items())[:8]:
            name = str(key)[:40]
            if any(hint in name.lower() for hint in secret_hints):
                continue
            if (name.isascii() and name not in STORED_FIELDS and name not in HEALTH_MEMORY_FIELDS
                    and name not in MEMORY_SYSTEM_FIELDS):
                continue  # user-facing fields are Chinese; only known system keys may stay English
            if isinstance(value, str):
                if any(hint in value.lower() for hint in secret_hints):
                    continue
                fields[name] = value[:200]
            elif isinstance(value, (int, float, bool)):
                fields[name] = value
            elif isinstance(value, list) and len(value) <= 10 and all(
                isinstance(v, (str, int, float, bool)) for v in value
            ):
                fields[name] = [str(v)[:100] for v in value]
        if any(hint in text.lower() for hint in secret_hints):
            continue
        accepted.append(
            MemoryEvent(
                domain=item.domain, kind=item.kind, text=text[:300], fields=fields,
                quote=quote[:300], confidence=item.confidence, replaces=item.replaces.strip(),
            )
        )
    return accepted


def cross_domain_health_pass(decision: RouteDecision, events: list[MemoryEvent] | None = None) -> bool:
    """Passing health output or remembered health events into another domain needs consent."""
    domains = {step.id: step.domain for step in decision.steps}
    health_events = {event.id for event in events or [] if event.domain == HEALTH}
    return any(
        step.domain != HEALTH
        and (
            any(domains.get(p.from_step) == HEALTH for p in step.pass_from)
            or any(ref in health_events for ref in step.memory_refs)
        )
        for step in decision.steps
    )


def ordered_waves(steps: list[PlanStep]) -> list[list[PlanStep]]:
    """Steps grouped by dependency depth; each group may run concurrently."""
    depth: dict[str, int] = {}
    for step in steps:
        depth[step.id] = max((depth[d] + 1 for d in step.after), default=0)
    waves: list[list[PlanStep]] = []
    for level in range(max(depth.values(), default=0) + 1):
        waves.append([step for step in steps if depth[step.id] == level])
    return waves
