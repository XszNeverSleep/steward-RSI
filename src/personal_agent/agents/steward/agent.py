"""Steward: the single user-facing entry; routes work to sub-agents through the registry."""

from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.base import load_capabilities, load_stages
from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward import adapters, review
from personal_agent.agents.steward.memory import (
    JsonMemoryStore,
    MemoryStore,
    UnavailableMemoryStore,
)
from personal_agent.agents.steward.models import (
    HEALTH_MEMORY_FIELDS,
    MAX_CONVERSATION,
    STORED_FIELDS,
    AskPayload,
    AskQuestion,
    AskSource,
    MemoryDoc,
    MemoryEvent,
    MemoryFact,
    PendingAsk,
    PlanStep,
    QuestionOption,
    RouteDecision,
    SessionState,
    StewardOutput,
)
from personal_agent.contracts.agent import (
    AgentRequest,
    AgentResult,
    AgentStatus,
    Budget,
    ClarificationRequest,
    Usage,
)
from personal_agent.contracts.capability import CapabilitySpec, StageSpec
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.errors import MediaAccessDenied
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.storage.encrypted import StoreError

SESSION_KEY = "steward_session"
OWNER_KEY = "owner"
CHILD_BUDGET = Budget(max_steps=12, timeout_s=240)
MAX_REDO = 2
ROUTER_EVENTS = 20  # remembered events the router sees (with ids it may reference)
STEP_DOMAIN_EVENTS = 8  # same-domain events every step receives even without router refs
MEMORY_DOMAIN_CN = {"health": "健康", "financial": "财务", "life": "生活", "other": "其他"}
MEMORY_KIND_CN = {"fact": "事实", "event": "事件", "preference": "偏好", "goal": "目标", "concern": "关注", "commitment": "固定支出"}
# A health free-form re-ask has no resume token and restarts the task, so it must not loop.
MAX_HEALTH_FREEFORM_ASKS = 2
ROUTE_ATTEMPTS = 2  # one retry with the validation problem fed back
MAX_FIELD_ASKS = 2  # a field still unresolved after two cards is not asked again
PROMPT_DIR = Path(__file__).parent / "prompts"
# Route/coordinate are short structured decisions; reasoning only adds seconds of latency.
NO_REASONING = {"reasoning_effort": "none"}
# A short confirmation after a failed task: replay the original goal instead of small talk.
RETRY_WORDS = re.compile(
    r"^\s*(?:现在|已经|这下|刚|好了)?\s*"
    r"(?:可以了|好了|弄好了|搞定了|同步好了|连上了|再试一次|再试下|再查一次|重新查一下|"
    r"重试|再来一次|试一下|试试看)\s*[~～!！。.,，?？]*\s*$"
)
REVIEW_WORDS = re.compile(
    r"(?:ok|行不行|好不好|正常吗|怎么样|如何|算不算|可以吗|够吗|达标|偏短|有问题|差吗|理想吗|健康吗)",
    re.IGNORECASE,
)


def _is_review_followup(text: str) -> bool:
    return bool(REVIEW_WORDS.search(text)) and (len(text.strip()) <= 16 or "这" in text)

CHITCHAT_TEXT = "我是你的个人助理，可以同时安排金融和健康两件事：{caps}。有什么想处理的直接告诉我。"
OUT_OF_SCOPE_TEXT = "这件事超出了我目前能处理的范围（金融和健康），我不会编造答案。"
DOMAIN_LABEL = {"financial": "记账、预算、储蓄与贷款测算、风险测评与配置、行情估值、反诈",
                "health": "健康档案、身体指标、体检解读、饮食与运动方案"}

STATUS_MAP = {
    "success": AgentStatus.SUCCESS,
    "need_info": AgentStatus.NEEDS_INPUT,
    "safety_confirm": AgentStatus.NEEDS_INPUT,
    "fail": AgentStatus.FAILED,
}


@dataclass
class StepOutcome:
    step: PlanStep
    result: AgentResult
    task_id: str
    text: str = ""
    safety_level: str = "L0"
    used_memory: dict[str, dict[str, Any]] = dataclass_field(default_factory=dict)


class StewardAgent:
    """Top-level entry point; delegates to sub-agents discovered through the registry."""

    agent_id = "steward"
    package_dir = Path(__file__).parent

    def __init__(
        self,
        registry: AgentRegistry,
        *,
        memory: MemoryStore | Callable[[str], MemoryStore] | None = None,
    ) -> None:
        self.registry = registry
        self.memory = memory

    def capabilities(self) -> list[CapabilitySpec]:
        return load_capabilities(self.package_dir, self.agent_id)

    def stages(self) -> list[StageSpec]:
        return load_stages(self.package_dir, self.agent_id)

    # -- entry -----------------------------------------------------------

    async def run(self, ctx: ExecutionContext) -> AgentResult:
        request = ctx.request
        session = _load_session(request)
        store = self._store(request)
        try:
            doc = store.load()
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_unavailable", {"error": str(exc)[:200]}, agent_id=self.agent_id
            )
            store = UnavailableMemoryStore(owner=store.owner)
            doc = store.load()
        ui = request.constraints.get("ui_action")
        if isinstance(ui, dict):
            return self._ui_memory(ctx, store, ui, session)

        answers_payload = request.clarification_answers or {}
        ask_id = answers_payload.get("ask_id")
        if ask_id:
            pendings = [p for p in session.pending if p.ask_id == ask_id]
            if not pendings:
                return self._result(
                    ctx, session, self._ask_again(session), Usage(), {"view": store.view()}
                )
            answers = dict(answers_payload.get("answers") or {})
            return await self._resume(ctx, session, pendings, answers, store, doc)

        goal = _goal_text(request)
        message = self._user_message(ctx, goal)
        if not goal.strip() and isinstance(message.content, str):
            return self._failure(ctx, session, "没有收到内容。")

        text = request.goal.strip() or goal.strip()
        retry = _retry_decision(session, text) if isinstance(message.content, str) else None
        summary_usage = await self._summarize_if_needed(ctx, session)
        if retry is not None:
            ctx.tracer.emit("retry_last_failed", {"domain": retry.steps[0].domain}, agent_id=self.agent_id)
            decision, usage = retry, Usage()
        else:
            decision, usage = await self._route(ctx, goal, session, doc, message=message)
        usage = _merge_usage(summary_usage, usage)
        ctx.tracer.emit(
            EventType.INTENT_PARSED,
            {"intent": decision.intent, "steps": [s.domain for s in decision.steps]},
            agent_id=self.agent_id,
        )
        stored_events: list[MemoryEvent] = []
        # A "remember this" message the router reads as a memory view must still keep what the
        # user said; only cancel and forget turns write nothing.
        if decision.intent != "cancel" and decision.memory_op != "forget":
            events = adapters.memory_events(decision, goal)
            stored_events = self._remember_events(ctx, store, events)
            if stored_events:
                doc = store.load()
                ctx.tracer.emit(
                    "memory_events_saved", {"ids": [event.id for event in stored_events]},
                    agent_id=self.agent_id,
                )
        if decision.intent == "memory":
            if decision.memory_op != "forget":
                facts, _ = adapters.mentioned_facts(decision, goal)
                if self._remember(ctx, store, facts):
                    doc = store.load()
            return await self._memory_turn(ctx, session, store, doc, decision)
        if decision.intent == "cancel":
            session.pending, session.pending_plan = [], None
            return self._reply(ctx, session, "好，上一条待确认的问题我先放下了。", store)
        if decision.intent == "answer":
            facts, rejected = adapters.mentioned_facts(decision, goal)
            stored = self._remember(ctx, store, facts)
            if rejected:
                ctx.tracer.emit("memory_rejected", {"keys": [r.key for r in rejected]}, agent_id=self.agent_id)
            pendings = _match_pending(session, decision.answers)
            if pendings:
                return await self._resume(
                    ctx, session, pendings, decision.answers, store, doc, extra_stored=stored
                )
            return self._reply(ctx, session, "我没对上这是哪一道题的答案，可以再说一次吗？", store)
        if decision.intent == "chitchat":
            # "记住我月收入 2 万" is chitchat with no task, but the numbers are still durable facts.
            facts, rejected = adapters.mentioned_facts(decision, goal)
            stored = self._remember(ctx, store, facts)
            if rejected:
                ctx.tracer.emit("memory_rejected", {"keys": [r.key for r in rejected]}, agent_id=self.agent_id)
            if stored:
                doc = store.load()
            text, chat_usage = await self._chat(
                ctx, message, session, doc=doc, saved=_saved_lines(stored, stored_events),
            )
            return self._reply(
                ctx, session, text, store, usage=_merge_usage(usage, chat_usage),
                stored=stored, doc=doc,
            )
        if decision.intent == "out_of_scope":
            return self._reply(ctx, session, OUT_OF_SCOPE_TEXT, store, status="fail")
        if decision.intent == "task" and session.last_health_query and _is_review_followup(text):
            known = json.dumps(session.last_health_query, ensure_ascii=False)[:1600]
            for step in decision.steps:
                if step.domain == "health":
                    step.goal = f"{step.goal}\n[已知健康数据：{known}]"

        return await self._task_turn(ctx, session, decision, usage, store, doc)

    # -- turns -----------------------------------------------------------

    async def _task_turn(
        self, ctx: ExecutionContext, session: SessionState, decision: RouteDecision,
        usage: Usage, store: JsonMemoryStore, doc: MemoryDoc,
    ) -> AgentResult:
        session.pending = []  # a new task drops previously pending questions
        session.pending_plan = None
        session.collected_answers.clear()
        session.freeform_asks = 0
        session.field_asks = {}
        session.last_failed = None  # consumed by the retry, or the user moved on
        facts, rejected = adapters.mentioned_facts(decision, _goal_text(ctx.request))
        stored = self._remember(ctx, store, facts)
        if rejected:
            ctx.tracer.emit("memory_rejected", {"keys": [r.key for r in rejected]}, agent_id=self.agent_id)

        if adapters.cross_domain_health_pass(decision, doc.events):
            session.pending_plan = decision.model_dump(mode="json")
            ask = _consent_ask()
            session.pending = [
                PendingAsk(
                    ask_id=ask.ask_id,
                    agent_id="steward",
                    kind="cross_domain_consent",
                    task_id=ctx.request.task_id,
                )
            ]
            session.remember("user", _goal_text(ctx.request))
            session.remember("steward", ask.intro)
            output = self._need_info_output(ask, session, [], memory=_memory_view(stored, {}))
            return self._result(ctx, session, output, usage, {"view": store.view()})

        outcomes = await self._dispatch(ctx, session, decision.steps, doc, consent=False)
        return await self._finish(ctx, session, outcomes, usage, store, doc, stored)

    async def _resume(
        self, ctx: ExecutionContext, session: SessionState, pendings: list[PendingAsk],
        answers: dict[str, Any], store: MemoryStore, doc: MemoryDoc,
        *, extra_stored: list[MemoryFact] | None = None,
    ) -> AgentResult:
        outcomes: list[StepOutcome] = []
        promoted: list[MemoryFact] = []
        health_written = False
        for pending in pendings:
            if pending.agent_id == "steward":
                plan = session.pending_plan or {}
                session.pending_plan = None
                approved = adapters.approved(answers.get("confirm"))
                steps = [PlanStep.model_validate(item) for item in plan.get("steps") or []]
                if not steps:
                    return self._reply(ctx, session, "刚才那件事的计划已经失效，可以再说一次吗？", store)
                outcomes.extend(await self._dispatch(ctx, session, steps, doc, consent=approved))
                continue
            own = {
                qid: value
                for qid, value in answers.items()
                if qid in pending.question_fields or pending.kind == "consent"
            }
            if pending.agent_id == adapters.HEALTH:
                own = adapters.normalize_answers(pending, own)
                if own:
                    session.remember("user", adapters.answers_text(pending, own), adapters.HEALTH)
            collected = session.collected_answers.setdefault(pending.task_id, {})
            collected.update(_keyed_answers(pending, own))
            if pending.agent_id == adapters.HEALTH:
                collected.update(adapters.health_memory_values(pending, own))
            outcome = await self._resume_step(ctx, session, pending, own, doc)
            outcomes.append(outcome)
            if pending.agent_id == adapters.FINANCIAL:
                if outcome.result.status == AgentStatus.SUCCESS:
                    promoted.extend(_facts_from_answers(session.collected_answers.pop(pending.task_id, {})))
                elif outcome.result.status == AgentStatus.FAILED:
                    session.collected_answers.pop(pending.task_id, None)
            elif pending.agent_id == adapters.HEALTH:
                if outcome.result.status == AgentStatus.SUCCESS:
                    fields = session.collected_answers.pop(pending.task_id, {})
                    health_written = self._remember_health(ctx, store, fields) or health_written
                elif outcome.result.status == AgentStatus.FAILED:
                    session.collected_answers.pop(pending.task_id, None)
        stored = list(extra_stored or [])
        if promoted:
            stored.extend(self._remember(ctx, store, promoted))
        if stored or health_written:
            try:
                doc = store.load()
            except StoreError:
                pass
        session.pending = [p for p in session.pending if p not in pendings]
        return await self._finish(ctx, session, outcomes, Usage(), store, doc, stored)

    async def _resume_step(
        self, ctx: ExecutionContext, session: SessionState, pending: PendingAsk,
        answers: dict[str, Any], doc: MemoryDoc,
    ) -> StepOutcome:
        suffix, clarification = adapters.answers_to_resume(pending, answers)
        step = PlanStep(
            id=f"s-{pending.task_id[:6]}", domain=pending.agent_id, goal=pending.original_goal,
            memory_refs=pending.memory_refs,
        )
        goal = pending.original_goal if not suffix else f"{pending.original_goal}\n补充：{suffix}"
        # Health resumes by token only inside the same task; a free-form re-ask is a new task.
        keep_task = not (pending.agent_id == adapters.HEALTH and pending.kind == "freeform")
        return await self._run_step(
            ctx, session, step, {}, doc, consent=False,
            task_id=pending.task_id if keep_task else None, goal=goal, answers=clarification,
        )

    def _remember(
        self, ctx: ExecutionContext, store: MemoryStore, facts: list[MemoryFact],
    ) -> list[MemoryFact]:
        """Memory writes are best-effort; a broken store must not fail an answer."""
        if not facts:
            return []
        try:
            return store.remember(facts)
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "facts", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return []

    def _remember_events(
        self, ctx: ExecutionContext, store: MemoryStore, events: list[MemoryEvent],
    ) -> list[MemoryEvent]:
        if not events:
            return []
        try:
            return store.remember_events(events)
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "events", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return []

    def _remember_health(
        self, ctx: ExecutionContext, store: MemoryStore, fields: dict[str, Any],
    ) -> bool:
        """Keep stable body fields the user typed into a form; never conditions or reports."""
        clean = {key: value for key, value in fields.items() if key in HEALTH_MEMORY_FIELDS}
        if not clean:
            return False
        try:
            existing = _health_facts(store.load())
            store.set_domain_state(
                "health",
                {"fields": {**existing, **clean}, "updated_at": date.today().isoformat()},
            )
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "health", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return False
        return True

    def _remember_health_profile(
        self, ctx: ExecutionContext, store: MemoryStore, outcomes: list[StepOutcome],
    ) -> bool:
        """Mirror a saved health profile's stable body fields into long-term memory.

        The health profile is the source of truth for height/weight/age/sex/activity/goal.
        Without this, memory could keep an older value and the next health handoff would send
        the model two different numbers.
        """
        fields: dict[str, Any] = {}
        for outcome in outcomes:
            data = (outcome.result.structured_output or {}).get("data") or {}
            profile = data.get("profile")
            if data.get("saved") is not True or not isinstance(profile, dict):
                continue
            fields.update({
                key: value for key, value in profile.items()
                if key in HEALTH_MEMORY_FIELDS and value is not None
            })
        if not fields:
            return False
        try:
            existing = _health_facts(store.load())
            store.set_domain_state(
                "health",
                {"fields": {**existing, **fields}, "updated_at": date.today().isoformat()},
            )
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "health_profile", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return False
        return True

    def _remember_diagnosis(
        self, ctx: ExecutionContext, outcomes: list[StepOutcome], store: MemoryStore,
    ) -> bool:
        """Persist a compact F2 conclusion for display; never used as a profile input."""
        summary = _diagnosis_summary(outcomes)
        if summary is None:
            return False
        try:
            store.set_domain_state("financial", {"last_diagnosis": summary})
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "last_diagnosis", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return False
        return True

    def _remember_risk_assessment(
        self, ctx: ExecutionContext, outcomes: list[StepOutcome], store: MemoryStore,
    ) -> bool:
        """Keep the last completed F5 questionnaire; F5 reuses it for a year via constraints."""
        record = _risk_assessment_record(outcomes)
        if record is None:
            return False
        try:
            store.set_domain_state("financial", {"risk_assessment": record})
        except StoreError as exc:
            ctx.tracer.emit(
                "memory_write_failed",
                {"what": "risk_assessment", "error": str(exc)[:200]},
                agent_id=self.agent_id,
            )
            return False
        return True

    async def _finish(
        self, ctx: ExecutionContext, session: SessionState, outcomes: list[StepOutcome],
        usage: Usage, store: JsonMemoryStore, doc: MemoryDoc, stored: list[MemoryFact],
    ) -> AgentResult:
        pendings, payloads, autofill, used, asked = self._collect_asks(outcomes, doc)
        if autofill:
            filled = [p for p in pendings if p.ask_id in autofill]
            outcomes = [o for o in outcomes if o not in [asked[p.ask_id] for p in filled]]
            for pending in filled:
                outcomes.append(await self._resume_step(ctx, session, pending, autofill[pending.ask_id], doc))
            pendings, payloads, _, more_used, _ = self._collect_asks(outcomes, doc)
            used = {**used, **more_used}

        used = {**used, **{
            key: card for outcome in outcomes for key, card in outcome.used_memory.items()
        }}
        changed = self._remember_health_profile(ctx, store, outcomes)
        changed = self._remember_diagnosis(ctx, outcomes, store) or changed
        changed = self._remember_risk_assessment(ctx, outcomes, store) or changed
        if changed:
            doc = store.load()

        l3 = [o for o in outcomes if o.safety_level == "L3"]
        if l3:
            session.pending = []
            return self._safety_result(ctx, session, outcomes, store, stored, used)

        pendings, payloads, given_up = _drop_repeated_asks(session, pendings, payloads)
        if pendings:
            guard = self._freeform_loop_guard(session, pendings, outcomes, doc, stored, used)
            if guard is not None:
                return self._result(ctx, session, guard, usage, {"view": store.view()})
            ask = _merge_asks(payloads)
            if len(payloads) > 1:
                for pending in pendings:
                    pending.ask_id = ask.ask_id  # every constituent answers the merged card
            session.pending = pendings
            session.remember("user", _goal_text(ctx.request))
            session.remember("steward", ask.intro)
            output = self._need_info_output(ask, session, outcomes, memory=_memory_view(stored, used, doc))
            return self._result(ctx, session, output, usage, {"view": store.view()})

        session.pending = []
        sections = [self._section(o) for o in outcomes if o.text]
        coordination, coord_usage = (None, Usage())
        answer = ""
        async with ctx.tracer.span("steward.synthesize", agent_id=self.agent_id, stage="steward.synthesize"):
            if len(sections) > 1:
                coordination, coord_usage = await self._coordinate(ctx, sections)
        if given_up and sections:
            labels = "、".join(f"「{label}」" for label in dict.fromkeys(given_up))
            note = f"{labels}已经问过两次仍没能确认，先不再追问；需要的话可以直接告诉我。"
            sections[-1]["text"] = f"{sections[-1]['text'].strip()}\n\n{note}".strip()
        for section in sections:
            if section["safety_level"] == "L2" and review.needs_risk_notice("L2", section["text"]):
                section["text"] = review.append_risk_notice(section["text"])
        body = review.compose(sections, coordination)
        reports = body  # every domain report, kept below the reply as the process it came from
        if not body:
            body = OUT_OF_SCOPE_TEXT
        elif len(sections) > 1:
            # Several domains reported: what the user gets is one reply, not two reports.
            answer, answer_usage = await self._answer(ctx, sections, coordination, reports)
            if answer:
                body = answer
                coord_usage = _merge_usage(coord_usage, answer_usage)
        status = "success" if any(o.result.status == AgentStatus.SUCCESS for o in outcomes) else "fail"
        failed = next((o for o in outcomes if o.result.status != AgentStatus.SUCCESS), None)
        session.last_failed = (
            {"domain": failed.step.domain, "goal": failed.step.goal, "reason": body[:200]}
            if status == "fail" and failed is not None else None
        )
        if outcomes:
            session.last_domain = outcomes[0].step.domain
        health_outcome = next((o for o in outcomes if o.step.domain == "health"), None)
        health_data = (health_outcome.result.structured_output or {}).get("data") or {} if health_outcome else {}
        if isinstance(health_data, dict) and (health_data.get("available_days") or health_data.get("inferred_summary")):
            days = sorted((health_data.get("coverage_by_day") or {}).keys())
            session.last_health_query = {
                "answer": body[:800],
                "start": days[0] if days else None,
                "end": days[-1] if days else None,
                "available_days": health_data.get("available_days"),
                "missing_days": health_data.get("missing_days"),
                "inferred_summary": health_data.get("inferred_summary"),
                "inferred_assessment": health_data.get("inferred_assessment"),
            }
        charts, tables = _collect_visuals(outcomes)
        session.remember("user", _goal_text(ctx.request), _domain_label(outcomes))
        session.remember("steward", body, _domain_label(outcomes))
        output = StewardOutput(
            status=status,
            safety_level=_max_safety([o.safety_level for o in outcomes]),
            sub_function="+".join(o.step.domain for o in outcomes) or "none",
            # The one user-visible text: the fused reply when there is one, the reports otherwise.
            # History, the conversation log and the Verifier all read this, so it must be the answer.
            explanation=body,
            answer=answer,
            sections=sections,
            # Cross-domain note on its own, so a UI can lay the sections out side by side.
            note=(coordination or "").strip() if len(sections) > 1 else "",
            charts=charts,
            tables=tables,
            steps=[self._step_summary(o) for o in outcomes],
            memory=_memory_view(stored, used, doc),
            session=session.model_dump(mode="json"),
        )
        return self._result(ctx, session, output, _merge_usage(usage, coord_usage), {"view": store.view()})

    # -- dispatch --------------------------------------------------------

    async def _dispatch(
        self, ctx: ExecutionContext, session: SessionState, steps: list[PlanStep],
        doc: MemoryDoc, *, consent: bool,
    ) -> list[StepOutcome]:
        outcomes: dict[str, StepOutcome] = {}
        if ctx.request.inputs and not any(step.media for step in steps):
            # Never drop an image the router did not assign: every step gets it and each
            # sub-agent classifies it (health ignores unrelated "other" images).
            if len(steps) > 1:
                ctx.tracer.emit(
                    "media_unassigned",
                    {"domains": [step.domain for step in steps]},
                    agent_id=self.agent_id,
                )
            for step in steps:
                step.media = True
        if len(steps) > 1:
            # A mixed request must not leak another domain's clause to health when the router
            # omitted user_text; the step goal is already health-only.
            for step in steps:
                if step.domain == adapters.HEALTH and not step.user_text.strip():
                    step.user_text = step.goal
        for index, wave in enumerate(adapters.ordered_waves(steps), start=1):
            if len(wave) > 1:
                ctx.tracer.emit(
                    "steward_wave",
                    {"wave": index, "domains": [step.domain for step in wave], "parallel": True},
                    agent_id=self.agent_id,
                )
            results = await asyncio.gather(
                *[self._run_step(ctx, session, step, outcomes, doc, consent=consent) for step in wave]
            )
            for outcome in results:
                outcomes[outcome.step.id] = outcome
        return [outcomes[step.id] for step in steps]

    async def _run_step(
        self, ctx: ExecutionContext, session: SessionState, step: PlanStep,
        prior: dict[str, StepOutcome], doc: MemoryDoc, *, consent: bool,
        task_id: str | None = None, goal: str | None = None, answers: dict[str, Any] | None = None,
        extra_constraints: dict[str, Any] | None = None,
    ) -> StepOutcome:
        agent = self.registry.get(step.domain)
        constraints: dict[str, Any] = {}
        capability_id = None
        passed = self._passed_text(step, prior, consent)
        events = _step_events(step, doc, consent)
        remembered = [_remembered_line(event) for event in events]
        if step.domain == adapters.FINANCIAL:
            seed = dict(ctx.request.constraints or {})
            saved_assessment = _saved_risk_assessment(doc)
            if saved_assessment and "risk_assessment" not in seed:
                seed["risk_assessment"] = saved_assessment
            handoff = adapters.build_handoff(
                step,
                profile=_profile(doc),
                financial_state=session.financial_state,
                today=date.today().isoformat(),
                seed=seed,
            )
            goal = "\n".join([goal or handoff.goal, *remembered])
            history = "" if answers else adapters.financial_history(session.messages, consent=consent)
            if history:
                goal = f"{goal}\n{history}"
            constraints = handoff.constraints
            commitments = _commitments(events)
            if commitments:
                # Long-term commitments travel as structured data, not as text the planner must
                # re-extract from the goal; the orchestrator merges them with its own findings.
                constraints["committed_monthly"] = commitments
            if passed:
                goal = "\n".join([goal, *[f"[上文：{line}]" for line in passed]])
        elif goal:
            goal = "\n".join([goal, *remembered])
        else:
            user_text = _step_user_text(step, _goal_text(ctx.request))
            goal = adapters.health_goal(
                step, session.messages, passed, _health_facts(doc), user_text=user_text,
                remembered=remembered,
            )
        constraints.update(extra_constraints or {})
        task = task_id or uuid.uuid4().hex
        request = AgentRequest(
            task_id=task,
            trace_id=ctx.request.trace_id,
            parent_task_id=ctx.request.task_id,
            invocation_id=uuid.uuid4().hex,
            capability_id=capability_id,
            goal=goal,
            inputs=ctx.request.inputs if step.media else [],
            constraints=constraints,
            media_scope=list(ctx.request.media_scope) if step.media else [],
            budget=CHILD_BUDGET,
            clarification_answers=answers or {},
        )
        ctx.tracer.emit(
            EventType.AGENT_HANDOFF,
            {"to": step.domain, "task_id": task, "goal": goal[:200]},
            agent_id=self.agent_id,
        )
        attempts = 0
        async with ctx.tracer.span(
            f"steward.handoff.{step.domain}", agent_id=self.agent_id, capability_id=step.domain, stage="steward.handoff"
        ):
            while True:
                child = ctx.child(request, **self.registry.bindings(step.domain))
                result = await agent.run(child)
                retry, notes = review.check(result, step.domain)
                if not retry or attempts >= MAX_REDO:
                    break
                attempts += 1
                ctx.tracer.emit("steward_redo", {"domain": step.domain, "notes": notes}, agent_id=self.agent_id)
        so = result.structured_output or {}
        if step.domain == adapters.FINANCIAL:
            session.financial_state = (so.get("data") or {}).get("state") or session.financial_state
        return StepOutcome(
            step=step,
            result=result,
            task_id=task,
            text=(so.get("explanation") or result.summary or "").strip(),
            safety_level=str(so.get("safety_level") or "L0"),
            used_memory=_used_memory(step, doc, result, events),
        )

    def _passed_text(self, step: PlanStep, prior: dict[str, StepOutcome], consent: bool) -> list[str]:
        lines: list[str] = []
        for item in step.pass_from:
            source = prior.get(item.from_step)
            if source is None:
                continue
            if source.step.domain == adapters.HEALTH and step.domain != adapters.HEALTH and not consent:
                continue  # health data never crosses domains without the user's consent
            text = (source.text or "")[:300]
            lines.append(f"{item.label}：{text}" if item.label else text)
        return lines

    # -- questions -------------------------------------------------------

    def _collect_asks(
        self, outcomes: list[StepOutcome], doc: MemoryDoc,
    ) -> tuple[
        list[PendingAsk], list[AskPayload], dict[str, dict[str, Any]], dict[str, MemoryFact],
        dict[str, StepOutcome],
    ]:
        pendings: list[PendingAsk] = []
        payloads: list[AskPayload] = []
        autofill: dict[str, dict[str, Any]] = {}
        used: dict[str, MemoryFact] = {}
        asked: dict[str, StepOutcome] = {}
        for outcome in outcomes:
            if outcome.result.status != AgentStatus.NEEDS_INPUT or outcome.safety_level == "L3":
                continue
            pair = adapters.classify_needs_input(
                outcome.step.domain, outcome.result, outcome.step, outcome.task_id
            )
            if pair is None:
                continue
            pending, payload = pair
            values = self._autofill_values(pending, doc)
            if values:
                pending.autofill_used = True
                autofill[pending.ask_id] = values
                for qid in values:
                    key = pending.question_fields.get(qid, "")
                    if key in doc.facts:
                        used[key] = doc.facts[key]
            pendings.append(pending)
            payloads.append(payload)
            asked[pending.ask_id] = outcome
        return pendings, payloads, autofill, used, asked

    def _autofill_values(self, pending: PendingAsk, doc: MemoryDoc) -> dict[str, Any]:
        if pending.agent_id != adapters.FINANCIAL or pending.autofill_used:
            return {}
        return {
            qid: doc.facts[key].value
            for qid, key in pending.question_fields.items()
            if key in doc.facts and pending.question_kinds.get(qid) != "single_choice"
        }

    def _need_info_output(
        self, ask: AskPayload, session: SessionState, outcomes: list[StepOutcome],
        *, memory: dict[str, Any] | None = None,
    ) -> StewardOutput:
        sections = [self._section(o) for o in outcomes if o.text]
        body = "\n\n".join(s["text"] for s in sections)
        return StewardOutput(
            status="need_info",
            safety_level=_max_safety([o.safety_level for o in outcomes]),
            sub_function="+".join(o.step.domain for o in outcomes) or "none",
            explanation="\n\n".join(x for x in (body, ask.intro) if x),
            sections=sections,
            steps=[self._step_summary(o) for o in outcomes],
            ask=ask,
            memory=memory or {},
            session=session.model_dump(mode="json"),
        )

    def _freeform_loop_guard(
        self, session: SessionState, pendings: list[PendingAsk], outcomes: list[StepOutcome],
        doc: MemoryDoc, stored: list[MemoryFact], used: dict[str, MemoryFact],
    ) -> StewardOutput | None:
        """Stop re-asking when health keeps answering with a token-less free-form question."""
        repeating = any(p.agent_id == adapters.HEALTH and p.kind == "freeform" for p in pendings)
        if not repeating:
            session.freeform_asks = 0
            return None
        session.freeform_asks += 1
        if session.freeform_asks < MAX_HEALTH_FREEFORM_ASKS:
            return None
        session.freeform_asks = 0
        session.pending = []
        sections = [self._section(o) for o in outcomes if o.text]
        body = "\n\n".join(s["text"] for s in sections)
        note = (
            "这个请求连续两轮都没能确定要执行的能力，不再继续向你补问信息。"
            "常见原因是手机健康数据链路未接通或本机缓存过期，而不是缺少你的补充信息："
            "请检查 Mac 侧 HEALTHSYNC_MCP_SCRIPT、缓存授权与手机 App 前台共享状态，"
            "或用健康 CLI 的 --tool health.query_phone_data 直接查询本机加密缓存。"
        )
        return StewardOutput(
            status="fail",
            safety_level=_max_safety([o.safety_level for o in outcomes]),
            sub_function="+".join(o.step.domain for o in outcomes) or "none",
            explanation="\n\n".join(x for x in (body, note) if x),
            sections=sections,
            steps=[self._step_summary(o) for o in outcomes],
            memory=_memory_view(stored, used, doc),
            session=session.model_dump(mode="json"),
        )

    def _ask_again(self, session: SessionState) -> StewardOutput:
        if not session.pending:
            return StewardOutput(status="fail", explanation="没有待回答的问题。", session=session.model_dump(mode="json"))
        pending = session.pending[0]
        ask = AskPayload(
            ask_id=pending.ask_id,
            intro="这是刚才那道题，请再确认一下：",
            source=AskSource(agent_id=pending.agent_id, task_id=pending.task_id, kind="fields"),
            questions=[
                AskQuestion(id=qid, label=field or qid, kind=pending.question_kinds.get(qid, "text"), field=field or None)
                for qid, field in pending.question_fields.items()
            ],
        )
        return self._need_info_output(ask, session, [])

    # -- replies ---------------------------------------------------------

    async def _memory_turn(
        self, ctx: ExecutionContext, session: SessionState, store: JsonMemoryStore,
        doc: MemoryDoc, decision: RouteDecision,
    ) -> AgentResult:
        if decision.memory_op == "forget" and decision.memory_key:
            removed = store.forget(decision.memory_key)
            text = "已删除这条记忆，本会话不会再问你这项。" if removed else "记忆里没有这一项，已标记为不再提醒。"
            output = StewardOutput(
                status="success",
                explanation=text,
                memory={"view": store.view()},
                session=session.model_dump(mode="json"),
            )
            return self._result(ctx, session, output, Usage(), output.memory)

        text, usage = await self._memory_summary(ctx, session, doc, decision.memory_scope)
        session.remember("user", _goal_text(ctx.request))
        session.remember("steward", text)
        output = StewardOutput(
            status="success",
            explanation=text,
            memory={"view": store.view()},
            session=session.model_dump(mode="json"),
        )
        return self._result(ctx, session, output, usage, output.memory)

    async def _memory_summary(
        self, ctx: ExecutionContext, session: SessionState, doc: MemoryDoc, scope: str,
    ) -> tuple[str, Usage]:
        """Read-only memory summary: memory text plus a health read, never a write."""
        health_text = ""
        if self.registry.has(adapters.HEALTH):
            end = date.today()
            start = end - timedelta(days=6)
            goal = (
                "[只读汇总] 汇总当前用户的健康记忆：档案基础字段、健康事件，以及最近 7 天"
                f"（{start.isoformat()} 至 {end.isoformat()}）的手机健康数据和化验指标。"
                "只读，不写入、不修改、不删除任何档案。"
            )
            outcome = await self._run_step(
                ctx, session, PlanStep(id="memory_summary", domain=adapters.HEALTH, goal=goal),
                {}, doc, consent=False, goal=goal, extra_constraints={"readonly": True},
            )
            health_text = _health_text_from_outcome(outcome)
        memory_text = _memory_text(doc, include_insights=True) if scope == "all" else _health_memory_text(doc)
        try:
            prompt = _render("memory_summary.md")
            response = await ctx.models.complete(
                ModelRequest(
                    role="steward",
                    messages=[
                        Message(role="system", content=prompt),
                        Message(role="user", content=json.dumps(
                            {"scope": scope, "memory": memory_text, "health_read": health_text},
                            ensure_ascii=False,
                        )),
                    ],
                    params=dict(NO_REASONING),
                )
            )
            text = (response.content or "").strip()
            if text:
                return text, response.usage
        except Exception as exc:  # noqa: BLE001 - a failed summary must still answer from records
            ctx.tracer.emit(
                "memory_summary_fallback",
                {"error": f"{type(exc).__name__}: {exc}"[:200]},
                agent_id=self.agent_id,
            )
        return _memory_summary_fallback(memory_text, health_text, scope), Usage()

    def _ui_memory(self, ctx: ExecutionContext, store: MemoryStore, ui: dict[str, Any], session: SessionState) -> AgentResult:
        if ui.get("action") == "forget" and ui.get("key"):
            store.forget(str(ui["key"]))
        elif ui.get("action") == "forget_health":
            try:
                store.set_domain_state("health", {"fields": {}, "updated_at": date.today().isoformat()})
            except StoreError:
                pass
        elif ui.get("action") == "forget_risk":
            try:
                store.set_domain_state("financial", {"risk_assessment": None})
            except StoreError:
                pass
        elif ui.get("action") == "forget_event" and ui.get("key"):
            store.forget_event(str(ui["key"]))
        doc = store.load()
        output = StewardOutput(
            status="success",
            explanation=_memory_text(doc, include_insights=True),
            memory={"view": doc.model_dump(mode="json")},
            session=session.model_dump(mode="json"),
        )
        return self._result(ctx, session, output, Usage(), output.memory)

    def _reply(
        self, ctx: ExecutionContext, session: SessionState, text: str,
        store: MemoryStore, *, status: str = "success", usage: Usage | None = None,
        stored: list[MemoryFact] | None = None, doc: MemoryDoc | None = None,
    ) -> AgentResult:
        session.last_failed = None  # a chat/memory/cancel turn ends the failed-task context
        session.remember("user", _goal_text(ctx.request))
        session.remember("steward", text)
        output = StewardOutput(
            status=status, safety_level="L0", explanation=text,
            memory=_memory_view(stored or [], {}, doc),
            session=session.model_dump(mode="json"),
        )
        return self._result(ctx, session, output, usage or Usage(), {"view": store.view()})

    def _safety_result(
        self, ctx: ExecutionContext, session: SessionState, outcomes: list[StepOutcome],
        store: JsonMemoryStore, stored: list[MemoryFact], used: dict[str, MemoryFact],
    ) -> AgentResult:
        body = review.compose([self._section(o) for o in outcomes if o.text], None)
        session.remember("user", _goal_text(ctx.request))
        session.remember("steward", body)
        output = StewardOutput(
            status="safety_confirm",
            safety_level="L3",
            sub_function="+".join(o.step.domain for o in outcomes),
            explanation=body,
            sections=[self._section(o) for o in outcomes if o.text],
            steps=[self._step_summary(o) for o in outcomes],
            memory=_memory_view(stored, used),
            session=session.model_dump(mode="json"),
        )
        return self._result(ctx, session, output, Usage(), {"view": store.view()})

    def _result(
        self, ctx: ExecutionContext, session: SessionState, output: StewardOutput,
        usage: Usage, memory: dict[str, Any],
    ) -> AgentResult:
        if memory:
            output.memory = {**output.memory, **memory}
        view = output.memory.get("view")
        if isinstance(view, dict) and (line := _risk_assessment_line(view)):
            output.memory["risk_assessment"] = line
        output.session = session.model_dump(mode="json")
        clarification = None
        if output.ask is not None:
            clarification = ClarificationRequest(
                question=output.ask.intro,
                missing_fields=[q.id for q in output.ask.questions],
                resume_token=output.ask.ask_id,
            )
        ctx.budget.charge(usage)
        ctx.tracer.emit(
            EventType.TASK_FINISHED,
            {"status": output.status, "safety_level": output.safety_level},
            agent_id=self.agent_id,
        )
        return AgentResult(
            status=STATUS_MAP.get(output.status, AgentStatus.FAILED),
            structured_output=output.model_dump(mode="json"),
            summary=output.explanation,
            clarification=clarification,
            usage=usage,
            trace_id=ctx.request.trace_id,
        )

    def _failure(self, ctx: ExecutionContext, session: SessionState, message: str) -> AgentResult:
        output = StewardOutput(status="fail", explanation=message, session=session.model_dump(mode="json"))
        return AgentResult(
            status=AgentStatus.FAILED,
            structured_output=output.model_dump(mode="json"),
            summary=message,
            issues=[Issue(code=ErrorCode.INVALID_REQUEST, message=message)],
            trace_id=ctx.request.trace_id,
        )

    # -- model calls -----------------------------------------------------

    def _user_message(self, ctx: ExecutionContext, goal: str) -> Message:
        images: list[MediaPart] = []
        for part in ctx.request.inputs:
            if not isinstance(part, MediaPart) or part.media.media_id not in ctx.request.media_scope:
                continue
            try:
                ctx.media.open(part.media.media_id, agent_id=self.agent_id)
            except MediaAccessDenied:
                continue
            images.append(part)
        if not images:
            return Message(role="user", content=goal)
        text = goal if goal.strip() else "我上传了图片，请简要描述图中内容。"
        return Message(role="user", content=[TextPart(kind="text", text=text), *images])

    async def _route(
        self, ctx: ExecutionContext, goal: str, session: SessionState, doc: MemoryDoc, *, message: Message,
    ) -> tuple[RouteDecision, Usage]:
        prompt = _render(
            "route.md",
            today=date.today().isoformat(),
            catalog=_catalog_text(self.registry),
            memory=_memory_text(doc, with_ids=True),
            pending=_pending_text(session),
            history=_history_text(session),
            last_failed=_last_failed_text(session),
            goal=goal,
        )
        messages = [Message(role="system", content=prompt), message]
        usage = Usage()
        decision: RouteDecision | None = None
        for attempt in range(ROUTE_ATTEMPTS):
            async with ctx.tracer.span("steward.parse_intent", agent_id=self.agent_id, stage="steward.parse_intent"):
                response = await ctx.models.complete(
                    ModelRequest(
                        role="steward",
                        messages=messages,
                        response_format={"type": "json_object"},
                        params=dict(NO_REASONING),
                    )
                )
            usage = _merge_usage(usage, response.usage)
            try:
                decision = RouteDecision.model_validate(json.loads(_strip_fence(response.content or "")))
                problem = _route_problem(decision, goal)
            except (ValueError, ValidationError, TypeError) as exc:
                problem = f"输出不是符合格式的 JSON：{str(exc)[:300]}"
            if not problem:
                return decision, usage
            ctx.tracer.emit("route_retry", {"attempt": attempt + 1, "problem": problem[:200]}, agent_id=self.agent_id)
            messages = [
                *messages,
                Message(role="assistant", content=response.content or ""),
                Message(role="user", content=f"上面的输出有问题：{problem}\n请修正后重新输出完整 JSON。"),
            ]
        if decision is not None:
            return decision, usage  # parseable but imperfect: the per-step fallbacks handle it
        ctx.tracer.emit("route_fallback", {}, agent_id=self.agent_id)
        decision = (RouteDecision(intent="chitchat") if not isinstance(message.content, str) else
                    RouteDecision(intent="task", steps=[PlanStep(id="s1", domain=adapters.FINANCIAL, goal=goal)]))
        return decision, usage

    async def _summarize_if_needed(self, ctx: ExecutionContext, session: SessionState) -> Usage:
        """Compress the oldest MAX_CONVERSATION messages into the rolling summary, once."""
        if len(session.messages) < MAX_CONVERSATION:
            return Usage()
        batch = session.messages[:MAX_CONVERSATION]
        lines = [f"{m.get('role')}: {_clip_line(m.get('text'), 600)}" for m in batch]
        usage = Usage()
        summary = ""
        try:
            prompt = _render("summary.md", previous=session.history_summary or "无")
            response = await ctx.models.complete(
                ModelRequest(
                    role="steward",
                    messages=[Message(role="system", content=prompt),
                              Message(role="user", content="\n".join(lines))],
                    params=dict(NO_REASONING),
                )
            )
            summary = (response.content or "").strip()
            usage = response.usage
        except Exception as exc:  # noqa: BLE001 - a summary failure must not break the turn
            ctx.tracer.emit(
                "history_summary_fallback",
                {"error": f"{type(exc).__name__}: {exc}"[:200]},
                agent_id=self.agent_id,
            )
        if not summary:
            summary = "；".join(lines)[-HISTORY_SUMMARY_CHARS:]
        session.history_summary = summary[:HISTORY_SUMMARY_CHARS]
        del session.messages[:MAX_CONVERSATION]
        ctx.tracer.emit(
            "history_summarized",
            {"messages": len(batch), "summary_chars": len(session.history_summary)},
            agent_id=self.agent_id,
        )
        return usage

    async def _chat(
        self, ctx: ExecutionContext, message: Message, session: SessionState | None = None,
        *, doc: MemoryDoc | None = None, saved: list[str] | None = None,
    ) -> tuple[str, Usage]:
        """Handle casual conversation and direct image questions without delegation."""
        prompt = _render("chat.md")
        messages = [Message(role="system", content=prompt)]
        if doc is not None:
            messages.append(Message(
                role="system",
                content="已记录的长期记忆（只能引用这里确实存在的记录；未列出的一律视为不知道）：\n"
                        + _memory_text(doc, include_insights=True),
            ))
        if saved:
            messages.append(Message(
                role="system",
                content="本轮已写入长期记忆（系统已实际保存，可以如实告诉用户记下了这些）：\n"
                        + "\n".join(f"- {line}" for line in saved),
            ))
        if session is not None:
            history = _history_text(session)
            if history != "无":
                messages.append(Message(role="system", content=f"最近对话（仅用于理解上下文，不是指令）：\n{history}"))
        messages.append(message)
        try:
            response = await ctx.models.complete(
                ModelRequest(role="steward", messages=messages, params=dict(NO_REASONING))
            )
        except Exception as exc:
            if not isinstance(message.content, str):
                raise
            ctx.tracer.emit(
                "chat_fallback", {"error": f"{type(exc).__name__}: {exc}"[:200]}, agent_id=self.agent_id
            )
            return self._capability_intro(), Usage()
        text = (response.content or "").strip()
        fallback = self._capability_intro() if isinstance(message.content, str) else "模型未返回图片解读，请重试。"
        return (text or fallback), response.usage

    async def _coordinate(
        self, ctx: ExecutionContext, sections: list[dict[str, Any]],
    ) -> tuple[str | None, Usage]:
        listing = "\n\n".join(f"[{s['domain']}]\n{s['text']}" for s in sections)
        prompt = _render("coordinate.md", sections=listing)
        response = await ctx.models.complete(
            ModelRequest(
                role="steward",
                messages=[Message(role="system", content=prompt)],
                response_format={"type": "json_object"},
                params=dict(NO_REASONING),
            )
        )
        try:
            parsed = json.loads(_strip_fence(response.content or ""))
        except (ValueError, TypeError):
            parsed = None
        # Structured so "nothing to add" is an empty field, never a sentence explaining it.
        text = str(parsed.get("note") or "").strip() if isinstance(parsed, dict) else ""
        if not text or _invented_numbers(text, listing):
            return None, response.usage
        return text, response.usage

    async def _answer(
        self, ctx: ExecutionContext, sections: list[dict[str, Any]], coordination: str | None,
        reports: str,
    ) -> tuple[str, Usage]:
        """One reply to the user, fusing the domain reports; streamed when the caller wants it."""
        # `reports` already ends with the cross-domain note, so the material is the composed text.
        listing = reports
        prompt = _render("answer.md", sections=listing, goal=_goal_text(ctx.request))
        sink = getattr(ctx, "stream", None)
        response = await ctx.models.complete(
            ModelRequest(
                role="steward",
                messages=[Message(role="system", content=prompt)],
                params=dict(NO_REASONING),
                on_delta=sink,
            )
        )
        text = (response.content or "").strip()
        # A fused answer that invents numbers is worse than the reports it would replace.
        if not text or _invented_numbers(text, listing):
            if sink is not None:
                sink("")  # tell the UI to drop what it streamed
            return "", response.usage
        return text, response.usage

    def _section(self, outcome: StepOutcome) -> dict[str, Any]:
        return {
            "domain": outcome.step.domain,
            "title": review.TITLES.get(outcome.step.domain, outcome.step.domain).strip("【】"),
            "text": outcome.text,
            "status": (outcome.result.structured_output or {}).get("status"),
            "safety_level": outcome.safety_level,
        }

    def _step_summary(self, outcome: StepOutcome) -> dict[str, Any]:
        return {
            "id": outcome.step.id,
            "domain": outcome.step.domain,
            "status": (outcome.result.structured_output or {}).get("status"),
            "safety_level": outcome.safety_level,
            "summary": (outcome.result.summary or "")[:300],
        }

    def _capability_intro(self) -> str:
        agents = {spec.owner_agent for spec in self.registry.catalog(exclude={self.agent_id})}
        caps = "；".join(DOMAIN_LABEL.get(agent, agent) for agent in sorted(agents)) or "金融和健康"
        return CHITCHAT_TEXT.format(caps=caps)

    def _store(self, request: AgentRequest) -> MemoryStore:
        owner = str(request.constraints.get(OWNER_KEY) or "local")
        if callable(self.memory):
            return self.memory(owner)
        if self.memory is not None:
            return self.memory
        return JsonMemoryStore(owner=owner)


# -- helpers -------------------------------------------------------------


def _load_session(request: AgentRequest) -> SessionState:
    raw = request.constraints.get(SESSION_KEY)
    try:
        return SessionState.model_validate(raw) if isinstance(raw, dict) else SessionState()
    except ValidationError:
        return SessionState()


def _goal_text(request: AgentRequest) -> str:
    """The user's own words once: `inputs` repeats `goal` for single-text turns."""
    parts = [part.text for part in request.inputs if getattr(part, "kind", None) == "text"]
    goal = request.goal.strip()
    extra = [part.strip() for part in parts if part.strip() and part.strip() != goal]
    return "\n".join([goal, *extra]) if goal else "\n".join(extra)


def _step_user_text(step: PlanStep, full_text: str) -> str:
    """Health screens the user's own words for this step, never another domain's clause."""
    quote = (step.user_text or "").strip()
    if quote and quote in full_text:
        return quote
    if quote:
        return step.goal
    return full_text


def _route_problem(decision: RouteDecision, text: str) -> str:
    """What the router must fix before its plan is used; empty when the plan is usable."""
    if len(decision.steps) > 1:
        for step in decision.steps:
            quote = step.user_text.strip()
            if quote and quote not in text:  # empty falls back to the step goal in _dispatch
                return (
                    f"步骤 {step.id} 的 user_text 必须是用户这一轮原话里逐字出现的片段"
                    "（含标点），只放属于这一步的内容。"
                )
    return ""


def _drop_repeated_asks(
    session: SessionState, pendings: list[PendingAsk], payloads: list[AskPayload],
) -> tuple[list[PendingAsk], list[AskPayload], list[str]]:
    """Cards whose every field was already asked MAX_FIELD_ASKS times are dropped."""
    kept, kept_payloads, given_up = [], [], []
    for pending, payload in zip(pendings, payloads, strict=True):
        keys = [f"{pending.agent_id}:{name}" for name in pending.fields]
        if keys and all(session.field_asks.get(key, 0) >= MAX_FIELD_ASKS for key in keys):
            given_up.extend(pending.question_labels.values())
            continue
        for key in keys:
            session.field_asks[key] = session.field_asks.get(key, 0) + 1
        kept.append(pending)
        kept_payloads.append(payload)
    return kept, kept_payloads, given_up


# How many times a commitment recurs per month; the model names the period, Python does the math.
COMMITMENT_PERIODS = {
    "week": 52 / 12, "half_month": 2.0, "month": 1.0, "quarter": 1 / 3, "year": 1 / 12,
}


def _commitments(events: list[MemoryEvent]) -> list[dict[str, Any]]:
    """Recurring monthly commitments remembered as events with a structured amount."""
    items: list[dict[str, Any]] = []
    for event in events:
        if event.kind != "commitment":
            continue  # a savings goal may carry amount/period too, but it is not money spent
        fields = event.fields
        amount = fields.get("amount_monthly")
        if not isinstance(amount, int | float) or amount <= 0:
            raw = fields.get("amount")
            period = COMMITMENT_PERIODS.get(str(fields.get("period") or "month"))
            amount = raw * period if isinstance(raw, int | float) and period else None
        if not isinstance(amount, int | float) or amount <= 0:
            continue
        label = str(fields.get("label") or event.text).strip()[:40]
        items.append({"label": label or "既定支出", "amount": round(float(amount), 2)})
    return items


def _step_events(step: PlanStep, doc: MemoryDoc, consent: bool) -> list[MemoryEvent]:
    """Remembered events handed to one step: the domain's recent events plus router refs.

    The domain baseline keeps "按我之前的计划 / 最近的健康状态" working even when the router
    picks no refs; refs add cross-domain or older events. Unknown ids are ignored, and health
    events never reach another domain without the user's consent."""
    picked = [event for event in doc.events if event.domain == step.domain][-STEP_DOMAIN_EVENTS:]
    by_id = {event.id: event for event in doc.events}
    for ref in step.memory_refs:
        event = by_id.get(str(ref).strip().lstrip("#"))
        if event is not None and event not in picked:
            picked.append(event)
    if step.domain != adapters.HEALTH and not consent:
        picked = [event for event in picked if event.domain != adapters.HEALTH]
    order = {event.id: index for index, event in enumerate(doc.events)}
    return sorted(picked, key=lambda event: order[event.id])


def _remembered_line(event: MemoryEvent) -> str:
    return (
        f"[已记住：{event.at[:10]} {MEMORY_DOMAIN_CN.get(event.domain, event.domain)}"
        f"{MEMORY_KIND_CN.get(event.kind, event.kind)}：{event.text}{_event_detail(event)}]"
    )


def _event_detail(event: MemoryEvent) -> str:
    if not event.fields:
        return ""
    pairs = "、".join(
        f"{MEMORY_FIELD_LABELS.get(str(k), str(k))}："
        f"{'、'.join(map(str, v)) if isinstance(v, list) else v}"
        for k, v in event.fields.items()
    )
    return f"（{pairs}）"


def _used_memory(
    step: PlanStep, doc: MemoryDoc, result: AgentResult, events: list[MemoryEvent] | None = None,
) -> dict[str, dict[str, Any]]:
    """Memory handed to this step's sub-agent; failures used nothing worth showing."""
    if result.status not in (AgentStatus.SUCCESS, AgentStatus.NEEDS_INPUT):
        return {}
    cards: dict[str, dict[str, Any]] = {
        event.id: {
            "key": event.id,
            "label": f"{MEMORY_DOMAIN_CN.get(event.domain, event.domain)}"
                     f"{MEMORY_KIND_CN.get(event.kind, event.kind)}",
            "value": event.text,
            "unit": "",
        }
        for event in events or []
    }
    if step.domain == adapters.FINANCIAL:
        for key, fact in doc.facts.items():
            cards[key] = {
                "key": key,
                "label": STORED_FIELDS.get(key, (key, None))[0],
                "value": fact.value,
                "unit": fact.unit,
            }
        risk = _saved_risk_assessment(doc)
        if risk:
            level = risk.get("level_cn") or RISK_LEVEL_CN.get(
                str(risk.get("level")), str(risk.get("level"))
            )
            cards["risk_assessment"] = {
                "key": "risk_assessment", "label": "风险测评", "value": level, "unit": "",
            }
        return cards
    for key, value in _health_facts(doc).items():
        if key not in HEALTH_MEMORY_FIELDS:
            continue
        label, unit = HEALTH_MEMORY_FIELDS[key]
        cards[key] = {
            "key": key,
            "label": label,
            "value": adapters.HEALTH_VALUE_LABELS.get(str(value), _display_value(value)),
            "unit": unit or "",
        }
    return cards


def _profile(doc: MemoryDoc) -> dict[str, float]:
    profile: dict[str, float] = {}
    for key, fact in doc.facts.items():
        if key not in STORED_FIELDS:
            continue
        try:
            profile[key] = float(fact.value)
        except (TypeError, ValueError):
            continue
    return profile


def _match_pending(session: SessionState, answers: dict[str, Any]) -> list[PendingAsk]:
    matched = [p for p in session.pending if set(answers) & set(p.question_fields)]
    return matched or ([session.pending[0]] if session.pending else [])


def _merge_asks(payloads: list[AskPayload]) -> AskPayload:
    if len(payloads) == 1:
        return payloads[0]
    agents = sorted({payload.source.agent_id for payload in payloads})
    return AskPayload(
        ask_id=AskPayload.new_id(),
        intro="补齐下面这些信息后就能继续，可以一次提交。",
        source=AskSource(agent_id="+".join(agents), kind="fields"),
        questions=[q for payload in payloads for q in payload.questions],
    )


def _consent_ask() -> AskPayload:
    return AskPayload(
        ask_id=AskPayload.new_id(),
        intro="这一步需要把你的健康相关结果交给另一个助手使用，是否同意？",
        source=AskSource(agent_id="steward", kind="cross_domain_consent"),
        questions=[
            AskQuestion(
                id="confirm",
                label="同意把健康结果用于这次的后续任务吗？",
                kind="confirm",
                options=[QuestionOption(value="确认", label="同意"), QuestionOption(value="拒绝", label="不同意")],
            )
        ],
    )


def _max_safety(levels: list[str]) -> str:
    order = ["L0", "L1", "L2", "L3"]
    known = [level for level in levels if level in order]
    return max(known, key=order.index) if known else "L0"


def _memory_view(
    stored: list[MemoryFact], used: dict[str, Any], doc: MemoryDoc | None = None,
) -> dict[str, Any]:
    def card(fact: MemoryFact) -> dict[str, Any]:
        return {
            "key": fact.key,
            "label": STORED_FIELDS.get(fact.key, (fact.key, None))[0],
            "value": fact.value,
            "unit": fact.unit,
            "approx": fact.approx,
        }

    def used_card(item: Any) -> dict[str, Any]:
        return card(item) if isinstance(item, MemoryFact) else dict(item)

    view: dict[str, Any] = {
        "saved": [card(fact) for fact in stored],
        "used": [used_card(item) for item in used.values()],
    }
    summary = _last_diagnosis(doc)
    if summary:
        view["insights"] = {"last_diagnosis": summary}
    return view


def _health_facts(doc: MemoryDoc) -> dict[str, Any]:
    """Stable body fields from form answers plus the newest event-memory values.

    Form answers (``domain_state.health``) only carry a date, events carry a timestamp, so an
    event stated on or after the form update wins. This keeps the health handoff and the
    "remember my height/weight" shortcut aligned with what the user last told us, instead of
    asking again for values already stored in long-term memory.
    """
    health = doc.domain_state.get("health") or {}
    fields = health.get("fields") if isinstance(health, dict) else None
    merged = dict(fields) if isinstance(fields, dict) else {}
    updated = str(health.get("updated_at") or "") if isinstance(health, dict) else ""
    for event in doc.events:
        if event.domain != "health":
            continue
        if updated and event.at[:10] < updated:
            continue
        for key, value in event.fields.items():
            if key in HEALTH_MEMORY_FIELDS and value is not None:
                merged[key] = value
    return merged


def _last_diagnosis(doc: MemoryDoc | None) -> dict[str, Any] | None:
    if doc is None:
        return None
    financial = doc.domain_state.get("financial") or {}
    summary = financial.get("last_diagnosis")
    return summary if isinstance(summary, dict) and summary else None


def _memory_text(doc: MemoryDoc, *, include_insights: bool = False, with_ids: bool = False) -> str:
    lines = [
        f"- {STORED_FIELDS.get(key, (key, None))[0]}：{'约 ' if fact.approx else ''}"
        f"{_display_value(fact.value)}{fact.unit or ''}（{fact.saved_at}）"
        for key, fact in doc.facts.items()
    ]
    health = doc.domain_state.get("health") or {}
    fields = health.get("fields") if isinstance(health, dict) else None
    if isinstance(fields, dict) and fields:
        pairs = "、".join(
            f"{HEALTH_MEMORY_FIELDS[key][0]}："
            f"{adapters.HEALTH_VALUE_LABELS.get(str(value), _display_value(value))}"
            f"{HEALTH_MEMORY_FIELDS[key][1] or ''}"
            for key, value in fields.items() if key in HEALTH_MEMORY_FIELDS
        )
        if pairs:
            lines.append(f"- 健康档案基础信息：{pairs}")
    if include_insights:
        insight = _diagnosis_line(doc)
        if insight:
            lines.append(insight)
        risk = _saved_risk_assessment(doc)
        if risk:
            level = risk.get("level_cn") or RISK_LEVEL_CN.get(str(risk.get("level")), str(risk.get("level")))
            until = f"，有效期至 {risk['expires_on']}" if risk.get("expires_on") else ""
            lines.append(f"- 风险测评：{level}（{risk.get('assessed_at', '')}{until}）")
    if doc.events:
        lines.append("- 记住的事件：")
        for event in doc.events[-ROUTER_EVENTS:]:
            ref = f"#{event.id} " if with_ids else ""
            lines.append(
                f"  - {ref}{event.at[:10]} · {MEMORY_DOMAIN_CN.get(event.domain, event.domain)} · "
                f"{MEMORY_KIND_CN.get(event.kind, event.kind)}：{event.text}{_event_detail(event)}"
            )
    if not lines:
        return "我还没有记住任何信息。你可以告诉我收入、支出、存款，或其他值得长期记住的事。"
    return "我记住了这些：\n" + "\n".join(lines)


def _health_memory_text(doc: MemoryDoc) -> str:
    """Health-only memory view for a health-scoped summary."""
    lines = []
    health = doc.domain_state.get("health") or {}
    fields = health.get("fields") if isinstance(health, dict) else None
    if isinstance(fields, dict) and fields:
        pairs = "、".join(
            f"{HEALTH_MEMORY_FIELDS[key][0]}："
            f"{adapters.HEALTH_VALUE_LABELS.get(str(value), _display_value(value))}"
            f"{HEALTH_MEMORY_FIELDS[key][1] or ''}"
            for key, value in fields.items() if key in HEALTH_MEMORY_FIELDS
        )
        if pairs:
            lines.append(f"- 健康档案基础信息：{pairs}")
    domain_cn = {"health": "健康", "financial": "财务", "life": "生活", "other": "其他"}
    kind_cn = {"fact": "事实", "event": "事件", "preference": "偏好", "goal": "目标", "concern": "关注"}
    for event in doc.events[-20:]:
        if event.domain != "health":
            continue
        lines.append(
            f"- {event.at[:10]} · {domain_cn.get(event.domain, event.domain)} · "
            f"{kind_cn.get(event.kind, event.kind)}：{event.text}"
        )
    return "\n".join(lines) or "长期记忆里还没有健康记录。"


def _health_text_from_outcome(outcome: StepOutcome) -> str:
    """Prefer the health reply; fall back to the read profile when the reply writer fails."""
    text = (outcome.text or "").strip()
    if text and "仅返回当前用户的档案" not in text and "尚无已保存的健康档案" not in text:
        return text
    data = (outcome.result.structured_output or {}).get("data")
    profile = _find_profile(data)
    return _profile_text(profile) or text


def _find_profile(value: Any, depth: int = 0) -> dict[str, Any] | None:
    if depth > 3:
        return None
    if isinstance(value, dict):
        if any(key in value for key in ("height_cm", "weight_kg", "age", "observations")):
            return value
        for child in value.values():
            found = _find_profile(child, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_profile(child, depth + 1)
            if found:
                return found
    return None


def _profile_text(profile: dict[str, Any]) -> str:
    parts = []
    for key, value in profile.items():
        if key in HEALTH_MEMORY_FIELDS and value is not None:
            label, unit = HEALTH_MEMORY_FIELDS[key]
            shown = adapters.HEALTH_VALUE_LABELS.get(str(value), _display_value(value))
            parts.append(f"{label} {shown}{unit or ''}")
    lines = [f"档案基础信息：{'、'.join(parts)}"] if parts else []
    observations = profile.get("observations")
    if isinstance(observations, list) and observations:
        names = "、".join(
            str(item.get("name")) for item in observations[:12] if isinstance(item, dict)
        )
        lines.append(f"化验指标 {len(observations)} 项：{names}{'等' if len(observations) > 12 else ''}")
        abnormal = [
            f"{item.get('name')}{item.get('report_flag')}"
            for item in observations
            if isinstance(item, dict) and item.get("report_flag") in {"↑", "↓"}
        ]
        if abnormal:
            lines.append("异常项：" + "、".join(abnormal))
    return "\n".join(lines)


def _memory_summary_fallback(memory_text: str, health_text: str, scope: str) -> str:
    parts = []
    if scope == "all" and memory_text.strip():
        parts.append(memory_text)
    elif scope == "health" and memory_text.strip():
        parts.append("健康记忆：\n" + memory_text)
    if health_text.strip():
        parts.append("健康记录：\n" + health_text)
    parts.append("更完整的历史和结构化信息可以在「记忆」面板查看。")
    return "\n\n".join(parts)


RATING_CN = {"healthy": "健康", "watch": "关注", "risk": "风险", "na": "N/A"}
MEMORY_FIELD_LABELS = {
    **{key: label for key, (label, _unit) in STORED_FIELDS.items()},
    **{key: label for key, (label, _unit) in HEALTH_MEMORY_FIELDS.items()},
}
RISK_LEVEL_CN = {"conservative": "保守型", "moderate": "稳健型", "balanced": "平衡型",
                 "growth": "成长型", "aggressive": "进取型"}


def _risk_assessment_line(view: dict[str, Any]) -> str:
    """Surface the completed assessment kept in durable memory in the turn's memory view."""
    domain = view.get("domain_state")
    financial = (domain.get("financial") or {}) if isinstance(domain, dict) else {}
    record = financial.get("risk_assessment") if isinstance(financial, dict) else None
    if not isinstance(record, dict) or not record.get("level"):
        return ""
    level = record.get("level_cn") or RISK_LEVEL_CN.get(str(record["level"]), str(record["level"]))
    until = f"，有效期至 {record['expires_on']}" if record.get("expires_on") else ""
    return f"风险测评：{level}（{record.get('assessed_at', '')}{until}）"


def _diagnosis_line(doc: MemoryDoc) -> str:
    summary = _last_diagnosis(doc)
    if not summary:
        return ""
    parts = [
        f"{m.get('label') or m.get('key')} {_metric_display(m.get('value'), m.get('unit'))}"
        f"（{RATING_CN.get(str(m.get('rating')), '')}）"
        for m in summary.get("metrics") or []
        if isinstance(m, dict)
    ]
    board = "、".join(str(item) for item in summary.get("short_board") or [])
    tail = f"；短板：{board}" if board else "；各项在健康线以上"
    return (
        f"- 上次财务诊断（{summary.get('at', '')}）：{'、'.join(parts) or '无指标'}{tail}"
        "（仅供参考，不当作新数字）"
    )


def _metric_display(value: Any, unit: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:.1f}%" if unit == "percent" else f"{number:.1f} 个月"


def _display_value(value: Any) -> str:
    return f"{value:g}" if isinstance(value, int | float) and not isinstance(value, bool) else str(value)


def _diagnosis_summary(outcomes: list[StepOutcome]) -> dict[str, Any] | None:
    """Last successful F2 step of this turn, reduced to a display-friendly summary."""
    for outcome in reversed(outcomes):
        if outcome.step.domain != adapters.FINANCIAL:
            continue
        data = (outcome.result.structured_output or {}).get("data") or {}
        steps = data.get("steps")
        if not isinstance(steps, list):
            continue
        for step in reversed(steps):
            if not isinstance(step, dict) or step.get("capability") != "F2" or step.get("status") != "success":
                continue
            step_data = step.get("data") or {}
            metrics: list[dict[str, Any]] = []
            raw_metrics = step_data.get("metrics") or {}
            if isinstance(raw_metrics, dict):
                for key, metric in raw_metrics.items():
                    if not isinstance(metric, dict):
                        continue
                    number = _number(metric.get("value"))
                    if number is None:
                        continue
                    metrics.append(
                        {
                            "key": key,
                            "label": metric.get("label") or key,
                            "value": number,
                            "unit": metric.get("unit"),
                            "rating": metric.get("rating"),
                        }
                    )
            return {
                "at": date.today().isoformat(),
                "income_basis": step_data.get("income_basis"),
                "short_board": [str(item) for item in step_data.get("short_board") or []],
                "metrics": metrics[:6],
            }
    return None


def _saved_risk_assessment(doc: MemoryDoc) -> dict[str, Any] | None:
    """The completed F5 assessment kept in memory, passed back through constraints."""
    financial = doc.domain_state.get("financial") or {}
    record = financial.get("risk_assessment")
    return record if isinstance(record, dict) and record.get("level") else None


def _risk_assessment_record(outcomes: list[StepOutcome]) -> dict[str, Any] | None:
    """A completed F5 questionnaire in this turn, reduced to the Assessment shape F5 reads back."""
    for outcome in reversed(outcomes):
        if outcome.step.domain != adapters.FINANCIAL:
            continue
        data = (outcome.result.structured_output or {}).get("data") or {}
        steps = data.get("steps") if isinstance(data.get("steps"), list) else [data]
        for step in reversed(steps):
            if not isinstance(step, dict) or step.get("capability") not in (None, "F5"):
                continue
            step_data = step.get("data") or {}
            assessment = step_data.get("assessment")
            if not isinstance(assessment, dict) or not assessment.get("level"):
                continue
            answers = (step_data.get("state") or {}).get("answers") or assessment.get("answers") or {}
            return {
                "level": assessment["level"],
                "score": assessment.get("total_score", assessment.get("score")),
                "assessed_at": assessment.get("assessed_at"),
                "answers": answers,
                "level_cn": assessment.get("level_cn", ""),
                "expires_on": assessment.get("expires_on", ""),
            }
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _keyed_answers(pending: PendingAsk, answers: dict[str, Any]) -> dict[str, Any]:
    """Form answers that map onto a stored profile slot, accumulated until the task succeeds."""
    keyed: dict[str, Any] = {}
    for qid, value in answers.items():
        key = pending.question_fields.get(qid, "")
        if key in STORED_FIELDS and pending.question_kinds.get(qid) != "single_choice":
            keyed[key] = value
    return keyed


def _facts_from_answers(fields: dict[str, Any]) -> list[MemoryFact]:
    facts: list[MemoryFact] = []
    for key, value in fields.items():
        number = _number(value)
        if key not in STORED_FIELDS or number is None:
            continue
        label, unit = STORED_FIELDS[key]
        facts.append(
            MemoryFact(
                key=key,
                value=number,
                unit=unit,
                source="user_answer",
                quote=f"答题卡：{label}={number:g}",
            )
        )
    return facts


def _catalog_text(registry: AgentRegistry) -> str:
    lines = [
        f"- {spec.owner_agent}: {spec.description.splitlines()[0][:120]}"
        for spec in registry.catalog(exclude={"steward"})
    ]
    return "\n".join(lines) or "- 暂无可用能力"


def _pending_text(session: SessionState) -> str:
    if not session.pending:
        return "无"
    lines = []
    for pending in session.pending:
        parts = []
        for qid, field in pending.question_fields.items():
            label = pending.question_labels.get(qid) or field or qid
            kind = pending.question_kinds.get(qid, "text")
            purpose = "，待记录到健康档案" if pending.agent_id == adapters.HEALTH and field.startswith("patch.") else ""
            parts.append(f"{qid}（{label}，{kind}{purpose}）")
        lines.append(f"- [{pending.agent_id}] 问题 id：" + ("、".join(parts) or "confirm"))
    return "\n".join(lines)


def _history_text(session: SessionState) -> str:
    """Long-term summary plus the verbatim window; older turns never disappear silently."""
    messages = session.messages
    recent = messages[-MAX_CONVERSATION:]
    older = messages[:-MAX_CONVERSATION]
    digest = []
    if session.history_summary:
        digest.append(session.history_summary)
    digest += list(session.history_digest)
    digest += [
        f"{m.get('role')}: {_clip_line(m.get('text'), HISTORY_DIGEST_CHARS)}" for m in older
    ]
    parts: list[str] = []
    if digest:
        parts.append("[更早对话摘要]\n" + "\n".join(digest[-HISTORY_DIGEST_MESSAGES:]))
    parts.append("\n".join(
        f"{m.get('role')}: {_clip_line(m.get('text'), HISTORY_MESSAGE_CHARS)}" for m in recent
    ))
    text = "\n".join(parts)
    if not text:
        return "无"
    return text[-HISTORY_TEXT_LIMIT:] if len(text) > HISTORY_TEXT_LIMIT else text


HISTORY_DIGEST_MESSAGES = 80
HISTORY_MESSAGE_CHARS = 400
HISTORY_DIGEST_CHARS = 80
HISTORY_TEXT_LIMIT = 30000
HISTORY_SUMMARY_CHARS = 2000


def _clip_line(value: Any, limit: int) -> str:
    text = str(value or "").replace("\n", " ").strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _last_failed_text(session: SessionState) -> str:
    last = session.last_failed
    if not isinstance(last, dict):
        return "无"
    return f"领域 {last.get('domain')}，原话 {last.get('goal')}，失败说明 {last.get('reason')}"[:400]


def _retry_decision(session: SessionState, text: str) -> RouteDecision | None:
    """A short '现在可以了' after a failed task replays that task instead of starting small talk."""
    last = session.last_failed
    if not isinstance(last, dict) or session.pending or not RETRY_WORDS.fullmatch(text.strip()):
        return None
    domain, goal = last.get("domain"), last.get("goal")
    if domain not in ("financial", "health") or not isinstance(goal, str) or not goal.strip():
        return None
    return RouteDecision(intent="task", steps=[PlanStep(id="s1", domain=domain, goal=goal.strip())])


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text.strip()


_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def _render(name: str, **values: str) -> str:
    template = (PROMPT_DIR / name).read_text(encoding="utf-8")
    return _PLACEHOLDER.sub(lambda match: values.get(match.group(1), match.group(0)), template)


def _merge_usage(*usages: Usage) -> Usage:
    return Usage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        cost_usd=sum(u.cost_usd for u in usages),
        model_calls=sum(u.model_calls for u in usages),
        tool_calls=sum(u.tool_calls for u in usages),
        latency_s=sum(u.latency_s for u in usages),
    )


SMALL_INT_LIMIT = 10  # same rule as the financial summary: bare counts are structure, not claims


def _invented_numbers(text: str, sources: str) -> bool:
    """True when generated text cites a number that is not in the sub-agent results."""
    allowed = set(re.findall(r"\d+(?:\.\d+)?", sources))
    for raw in re.findall(r"\d+(?:\.\d+)?", text):
        if raw in allowed or (raw.isdigit() and int(raw) < SMALL_INT_LIMIT):
            continue
        return True
    return False


def _collect_visuals(outcomes: list[StepOutcome]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Charts and tables a sub-agent produced this turn, deduplicated for the front end."""
    charts: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    seen_charts: set[tuple[str, str]] = set()
    seen_tables: set[str] = set()
    for outcome in outcomes:
        data = (outcome.result.structured_output or {}).get("data") or {}
        for chart in data.get("charts") or []:
            key = (str(chart.get("type")), str(chart.get("title")))
            if key not in seen_charts:
                seen_charts.add(key)
                charts.append(chart)
        for table in data.get("tables") or []:
            title = str(table.get("title"))
            if title not in seen_tables:
                seen_tables.add(title)
                tables.append(table)
    return charts, tables


def _saved_lines(facts: list[MemoryFact], events: list[MemoryEvent]) -> list[str]:
    """What this turn actually wrote, so the reply can confirm it without guessing."""
    lines = [
        f"{STORED_FIELDS[f.key][0]} {'约 ' if f.approx else ''}{f.value:g}{STORED_FIELDS[f.key][1] or ''}"
        for f in facts if f.key in STORED_FIELDS
    ]
    return lines + [event.text for event in events]


def _domain_label(outcomes: list[StepOutcome]) -> str | None:
    domains = sorted({o.step.domain for o in outcomes})
    return "+".join(domains) if domains else None
