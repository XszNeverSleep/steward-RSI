"""LangGraph Plan & Execute + ReAct loop over the atomic capabilities.

plan -> act -> (act | reflect | finalize); reflect -> (act | finalize).
The planner and reflector only choose capabilities and write sub-goals; every number
comes from the atomic capabilities themselves.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from personal_agent.agents.financial.models_policy import without_reasoning
from personal_agent.agents.financial.orchestrator import handoff
from personal_agent.agents.financial.orchestrator.models import (
    PlanDecision,
    ProductStatus,
    ReflectDecision,
    StepRecord,
    Todo,
    TodoDraft,
    TodoStatus,
    max_safety,
)
from personal_agent.agents.financial.orchestrator.observability import ObservedTracer, Observer
from personal_agent.agents.financial.orchestrator.registry import (
    ATOMIC,
    Runner,
    render_capabilities,
)
from personal_agent.contracts.agent import AgentStatus, Usage
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse

CAPABILITY_ID = "financial.orchestrator"
MODEL_ROLE = "sub_agent"
PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
PLAN_PROMPT_PATH = PROMPTS_DIR / "orchestrator_plan.md"
REFLECT_PROMPT_PATH = PROMPTS_DIR / "orchestrator_reflect.md"
SUMMARY_PROMPT_PATH = PROMPTS_DIR / "orchestrator_summary.md"

MAX_STEPS = 8
MAX_REFLECTIONS = 3
MAX_CLARIFY_ROUNDS = 2
SUMMARY_MAX_CHARS = 400
SMALL_INT_LIMIT = 10
JSON_FORMAT = {"type": "json_object"}
RESUME_PREFIX = "补充信息："
LANGFUSE_TODO_REASONS = ("plan", "reflect", "final")

STATUS_CN = {
    TodoStatus.IN_PROGRESS: "进行中",
    TodoStatus.DONE: "已完成",
    TodoStatus.PARTIAL: "部分完成，仍缺信息",
    TodoStatus.FAILED: "未能完成",
    TodoStatus.BLOCKED: "需要你补充信息",
    TodoStatus.STOPPED: "已暂停",
    TodoStatus.SKIPPED: "未执行",
    TodoStatus.PENDING: "未执行",
}
_FORBIDDEN = ("建议买入", "建议卖出", "满仓", "保本", "稳赚", "保证收益", "一定能")
# Scans the model's own summary for numbers that do not appear in step explanations.
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*(%|元|万|倍|点)?")
_INTERNAL_ID = re.compile(r"F\d")
# The risk questionnaire / allocation capability; a risk level only exists once it has run.
QUESTIONNAIRE_CODE = "F5"
# "风险等级为 L2", "测评结果为保守型", "等级：平衡型": results of a questionnaire.
_RISK_LEVEL_CLAIM = re.compile(r"(风险等级|测评结果|风险类型|测评等级)\s*(为|是|：|:)")


class BudgetExhausted(RuntimeError):
    pass


class PlanningFailed(RuntimeError):
    pass


class GraphState(TypedDict, total=False):
    todos: list[Todo]
    steps: list[StepRecord]
    context: dict[str, Any]
    reflections: int
    outcome: str  # done | need_info | safety_confirm | blocked | direct
    reply_kind: str | None
    route: str
    summary: str
    summary_fallback: bool
    questions: list[str]
    question_fields: list[str | None]
    missing_fields: list[str]
    pending_request: str | None
    clarify_rounds: int


@dataclass
class Run:
    ctx: ExecutionContext
    runners: dict[str, Runner]
    observer: Observer
    goal: str
    prior_todos: list[Todo]
    prior_pending: str | None = None
    prior_clarify_rounds: int = 0
    question_routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    answers_by_todo: dict[int, str] = field(default_factory=dict)
    prior_pending_steps: list[StepRecord] = field(default_factory=list)
    media_parts: list[Any] = field(default_factory=list)
    usages: list[Usage] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    media_used: bool = False
    started: float = field(default_factory=time.monotonic)

    def timed_out(self) -> bool:
        timeout = self.ctx.request.budget.timeout_s
        return bool(timeout) and time.monotonic() - self.started >= timeout

    def span(self, stage: str):
        return self.ctx.tracer.span(
            stage, agent_id="financial", capability_id=CAPABILITY_ID, stage=f"financial.{stage}"
        )

    def emit(self, event: Any, payload: dict[str, Any], stage: str) -> None:
        self.ctx.tracer.emit(
            event,
            payload,
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            stage=f"financial.{stage}",
            task_id=self.ctx.request.task_id,
        )


# ---------------------------------------------------------------------------
# Model calls
# ---------------------------------------------------------------------------


def _messages_text(messages: list[Message]) -> str:
    return "\n".join(m.content if isinstance(m.content, str) else "" for m in messages)


async def _call_model(
    run: Run, messages: list[Message], *, response_format: dict[str, Any] | None, purpose: str
) -> ModelResponse:
    ctx = run.ctx
    if ctx.budget.exhausted():
        raise BudgetExhausted
    prompt_sha = hashlib.sha256(_messages_text(messages).encode("utf-8")).hexdigest()
    ctx.tracer.emit(
        EventType.MODEL_REQUEST,
        {"purpose": purpose, "prompt_sha256": prompt_sha, "response_format": response_format},
        model_or_tool=MODEL_ROLE,
        status="started",
    )
    generation = run.observer.child(purpose, as_type="generation", metadata={"prompt_sha256": prompt_sha})
    started = time.perf_counter()
    try:
        response = await ctx.models.complete(
            ModelRequest(role=MODEL_ROLE, messages=messages, response_format=response_format, params={"temperature": 0.0})
        )
    except Exception as exc:
        ctx.tracer.emit(
            EventType.MODEL_RESPONSE,
            {"purpose": purpose, "error_type": type(exc).__name__},
            model_or_tool=MODEL_ROLE,
            status="error",
        )
        generation.end(level="ERROR", status_message=type(exc).__name__)
        raise
    latency = time.perf_counter() - started
    ctx.budget.charge(response.usage)
    run.usages.append(
        response.usage.model_copy(
            update={"model_calls": max(response.usage.model_calls, 1), "latency_s": response.usage.latency_s + latency}
        )
    )
    ctx.tracer.emit(
        EventType.MODEL_RESPONSE,
        {
            "purpose": purpose,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "model": response.model,
            "latency_s": latency,
        },
        model_or_tool=response.model,
        status="ok",
    )
    generation.end(
        model=response.model,
        usage_details={"input": response.usage.input_tokens, "output": response.usage.output_tokens},
    )
    return response


def _parse_json(content: str | None) -> dict[str, Any]:
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")  # noqa: TRY004 - caught with parse errors
    return data


async def _decide(run: Run, messages: list[Message], purpose: str, parse: Any) -> Any:
    """JSON call with one corrective retry; raises PlanningFailed on the second failure."""
    response = await _call_model(run, messages, response_format=JSON_FORMAT, purpose=purpose)
    try:
        return parse(_parse_json(response.content))
    except (ValueError, ValidationError) as first:
        correction = Message(
            role="user", content=f"上一次输出不符合要求：{first}。请严格按 schema 只输出 JSON。"[:500]
        )
        response = await _call_model(
            run, [*messages, correction], response_format=JSON_FORMAT, purpose=f"{purpose}_retry"
        )
        try:
            return parse(_parse_json(response.content))
        except (ValueError, ValidationError) as second:
            raise PlanningFailed(type(second).__name__) from second


def _check_codes(drafts: list[TodoDraft]) -> list[TodoDraft]:
    unknown = [d.capability for d in drafts if d.capability not in ATOMIC]
    if unknown:
        raise ValueError(f"unknown capability: {', '.join(unknown)}; use F1–F7 only")
    return drafts


def _todo_view(todos: list[Todo]) -> list[dict[str, Any]]:
    return [{"id": t.id, "capability": t.capability, "goal": t.goal, "core": t.core,
             "ledger_access": t.ledger_access, "status": t.status.value} for t in todos]


def _emit_todos(run: Run, todos: list[Todo], reason: str) -> None:
    """Full checklist snapshot on every change (like a TodoWrite); goals stay out of the trace."""
    if not todos:
        return
    items = [
        {"id": t.id, "capability": t.capability, "title": ATOMIC[t.capability].name, "core": t.core, "status": t.status.value}
        for t in todos
    ]
    run.emit("todo_updated", {"reason": reason, "todos": items}, "todos")
    if reason in LANGFUSE_TODO_REASONS:  # per-step changes are already step observations
        run.observer.child("todo_updated", as_type="event", metadata={"reason": reason, "todos": items}).end()


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


def _open_todos(todos: list[Todo]) -> list[Todo]:
    return [t for t in todos if t.status in (TodoStatus.PENDING, TodoStatus.BLOCKED, TodoStatus.PARTIAL)]


async def _plan(run: Run, state: GraphState) -> GraphState:
    async with run.span("plan") as span:
        run.evidence.append(span)
        open_todos = _open_todos(run.prior_todos)
        prompt = PLAN_PROMPT_PATH.read_text(encoding="utf-8").replace("{capabilities}", render_capabilities())
        payload = {
            "user_input": run.goal,
            "screenshots": len(run.media_parts),
            "unfinished_todos": _todo_view(open_todos),
            "pending_request": run.prior_pending,
            "known_financials": state.get("context", {}).get("financial_state", {}),
            "known_budget_inputs": state.get("context", {}).get("budget_user_inputs", {}),
            "pending_questions": run.question_routes,
            "answers_by_todo": run.answers_by_todo,
            "clarify_rounds": run.prior_clarify_rounds,
        }
        messages = [
            Message(role="system", content=prompt),
            Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
        ]

        def parse(raw: dict[str, Any]) -> PlanDecision:
            decision = PlanDecision.model_validate(raw)
            _check_codes(decision.todos)
            if decision.mode == "resume" and not open_todos:
                raise ValueError("nothing to resume; output mode=new with todos")
            if not set(decision.resume_answers) <= {t.id for t in open_todos}:
                raise ValueError("resume_answers must reference unfinished todo ids")
            asking = [t for t in open_todos if t.status in (TodoStatus.BLOCKED, TodoStatus.PARTIAL)]
            if decision.mode == "resume" and len(asking) > 1 and not run.answers_by_todo and not decision.resume_answers:
                raise ValueError("multiple pending tasks require resume_answers grouped by todo id; never broadcast user_input")
            if decision.mode == "clarify" and run.prior_clarify_rounds >= MAX_CLARIFY_ROUNDS:
                raise ValueError("already asked twice; plan directly or explain what cannot be done")
            return decision

        decision = await _decide(run, messages, "plan", parse)
        handoff.merge_profile(state.get("context", {}), decision.profile)
        handoff.merge_budget_inputs(state.get("context", {}), decision.budget_inputs.model_dump(exclude_none=True))
        handoff.merge_budget_answers(state.get("context", {}), run.ctx.request.clarification_answers)
        if decision.mode == "clarify":
            run.emit(
                EventType.PLAN_CREATED,
                {"mode": "clarify", "todos": [], "questions": len(decision.questions), "reply_kind": None},
                "plan",
            )
            run.observer.child(
                "plan_created", as_type="event", metadata={"mode": "clarify", "questions": len(decision.questions)}
            ).end()
            return {
                "context": state.get("context", {}),
                "todos": [],
                "outcome": "clarify",
                "questions": decision.questions,
                "question_fields": decision.question_fields,
                "missing_fields": decision.missing_fields,
                "pending_request": run.goal,
                "clarify_rounds": run.prior_clarify_rounds + 1,
                "route": "finalize",
            }
        retained_steps: list[StepRecord] = []
        if decision.mode == "direct_reply":
            todos: list[Todo] = []
        elif decision.mode == "resume":
            answers = decision.resume_answers | run.answers_by_todo
            asking = [t for t in open_todos if t.status in (TodoStatus.BLOCKED, TodoStatus.PARTIAL)]
            if not answers and len(asking) == 1:
                answers = {asking[0].id: run.goal}
            retained_steps = [s for s in run.prior_pending_steps if not answers.get(s.todo_id)]
            unanswered = {s.todo_id for s in retained_steps}
            todos = [t.model_copy(update={
                "status": TodoStatus.BLOCKED if t.id in unanswered else TodoStatus.PENDING,
                "goal": f"{t.goal}\n{RESUME_PREFIX}{answers[t.id]}" if answers.get(t.id) else t.goal,
            }) for t in open_todos]
        else:
            todos = [
                Todo(id=i, **d.model_dump())
                for i, d in enumerate(decision.todos, start=1)
            ]
        run.emit(
            EventType.PLAN_CREATED,
            {"mode": decision.mode, "todos": [t.capability for t in todos], "reply_kind": decision.reply_kind},
            "plan",
        )
        run.observer.child(
            "plan_created", as_type="event", metadata={"mode": decision.mode, "todos": [t.capability for t in todos]}
        ).end()
        if decision.mode == "direct_reply":
            return {
                "context": state.get("context", {}),
                "todos": [],
                "outcome": "direct",
                "reply_kind": decision.reply_kind,
                "pending_request": None,
                "clarify_rounds": 0,
                "route": "finalize",
            }
        return {"todos": todos, "steps": retained_steps, "pending_request": None, "clarify_rounds": 0,
                "context": state.get("context", {}),
                "route": "act" if any(t.status == TodoStatus.PENDING for t in todos) else "finalize"}


def _blocked(todos: list[Todo]) -> Todo | None:
    return next((t for t in todos if t.status == TodoStatus.BLOCKED), None)


def _sub_ctx(run: Run, todo: Todo, step_no: int, context: dict[str, Any], obs: Any) -> ExecutionContext:
    cap = ATOMIC[todo.capability]
    request = run.ctx.request
    inputs: list[Any] = []
    if cap.accepts_media and run.media_parts and not run.media_used:
        inputs = list(run.media_parts)
        run.media_used = True
    sub_request = request.model_copy(
        update={
            "capability_id": cap.capability_id,
            "goal": todo.goal,
            "inputs": inputs,
            "constraints": handoff.build_constraints(context) | (
                {"ledger_write_allowed": todo.ledger_access == "write"} if cap.code == "F1" else {}
            ),
            "clarification_answers": {},
            "task_id": f"{request.task_id}.{step_no}",
            "invocation_id": f"{request.invocation_id}.{step_no}",
            "parent_task_id": request.task_id,
        }
    )
    tracer = ObservedTracer(run.ctx.tracer, obs) if run.observer.enabled else run.ctx.tracer
    # Atomic capabilities run without model reasoning; only the backbone plans with it.
    return dataclasses.replace(run.ctx, request=sub_request, models=without_reasoning(run.ctx.models), tracer=tracer)


async def _act(run: Run, state: GraphState) -> GraphState:
    todos, steps, context = state["todos"], state.get("steps", []), state["context"]
    todo = next(t for t in todos if t.status == TodoStatus.PENDING)
    cap = ATOMIC[todo.capability]
    async with run.span("execute") as span:
        run.evidence.append(span)
        if run.ctx.budget.exhausted():
            return {"outcome": "blocked", "route": "finalize"}
        if steps and run.timed_out():
            _skip_pending(todos)
            run.issues.append("timeout")
            return {"route": "finalize"}
        step_no = len(steps) + 1
        todo.status = TodoStatus.IN_PROGRESS
        _emit_todos(run, todos, "start")
        run.emit(EventType.AGENT_HANDOFF, {"step": step_no, "capability": cap.code}, "execute")
        obs = run.observer.child(f"step_{step_no}_{cap.code}", as_type="tool", metadata={"capability": cap.capability_id})
        try:
            result = await run.runners[cap.code](_sub_ctx(run, todo, step_no, context, obs))
        except Exception as exc:  # noqa: BLE001 - a crashing capability becomes a failed step
            result = None
            issue = type(exc).__name__
        else:
            run.usages.append(result.usage)
            run.evidence.extend(result.evidence_refs)
            issue = str(result.issues[0].code) if result.issues else None
        output = result.structured_output if result is not None else None
        if result is not None and result.status == AgentStatus.BLOCKED:
            obs.end(metadata={"capability": cap.capability_id, "status": "blocked"})
            return {"outcome": "blocked", "route": "finalize"}
        signals = handoff.absorb(context, cap, output)
        status = ProductStatus(output["status"]) if output else ProductStatus.FAIL
        if status == ProductStatus.NEED_INFO:
            signals.append("need_info" if handoff.has_result(cap, output) else "need_info_no_result")
        step_data = dict((output or {}).get("data") or {})
        if (output or {}).get("charts") and "charts" not in step_data:
            step_data["charts"] = output["charts"]  # F4 returns charts next to data
        record = StepRecord(
            todo_id=todo.id,
            capability=cap.code,
            capability_id=cap.capability_id,
            status=status,
            safety_level=(output or {}).get("safety_level", "L0"),
            sub_function=(output or {}).get("sub_function"),
            signals=signals,
            issue=issue,
            explanation=(output or {}).get("explanation") or "",
            data=step_data,
            clarification=(output or {}).get("clarification"),
        )
        steps = [*steps, record]
        meta = {"capability": cap.code, "status": status.value, "safety_level": record.safety_level, "signals": signals}
        run.emit("step_finished", meta, "execute")
        obs.end(metadata=meta)

        if status == ProductStatus.SAFETY_CONFIRM:
            todo.status = TodoStatus.STOPPED
            _skip_pending(todos)
            return {"steps": steps, "outcome": "safety_confirm", "route": "finalize"}
        if status == ProductStatus.NEED_INFO:
            # The reflector decides whether later steps can go on without the missing info.
            todo.status = TodoStatus.BLOCKED
            pending = any(t.status == TodoStatus.PENDING for t in todos)
            if pending and state.get("reflections", 0) < MAX_REFLECTIONS:
                return {"steps": steps, "route": "reflect"}
            if not pending and not todo.core and any(t.core and t.status == TodoStatus.DONE for t in todos):
                # Last auxiliary step lacks info but the core answer exists: keep its question in the result.
                todo.status = TodoStatus.PARTIAL
                return {"steps": steps, "route": "finalize"}
            return {"steps": steps, "outcome": "need_info", "route": "finalize"}
        todo.status = TodoStatus.DONE if status == ProductStatus.SUCCESS else TodoStatus.FAILED
        return {"steps": steps, "route": _next_route(run, todos, steps, signals, state.get("reflections", 0))}


def _skip_pending(todos: list[Todo]) -> None:
    for t in todos:
        if t.status == TodoStatus.PENDING:
            t.status = TodoStatus.SKIPPED


def _next_route(run: Run, todos: list[Todo], steps: list[StepRecord], signals: list[str], reflections: int) -> str:
    pending = [t for t in todos if t.status == TodoStatus.PENDING]
    limits = (MAX_STEPS, getattr(run.ctx.policy, "max_steps", None), run.ctx.request.budget.max_steps)
    limit = min(n for n in limits if n)
    if len(steps) >= limit:
        _skip_pending(todos)
        run.issues.append("step_limit")
        return "finalize"
    if pending and run.timed_out():
        _skip_pending(todos)
        run.issues.append("timeout")
        return "finalize"
    planned = {t.capability for t in todos}
    new_handoff = [s for s in signals if s.startswith("handoff:") and s.split(":", 1)[1] not in planned]
    if signals and reflections < MAX_REFLECTIONS and (pending or new_handoff):
        return "reflect"
    return "act" if pending else "finalize"


async def _reflect(run: Run, state: GraphState) -> GraphState:
    todos, steps = state["todos"], state["steps"]
    reflections = state.get("reflections", 0) + 1
    core_ids = {t.id: t.core for t in todos}
    async with run.span("reflect") as span:
        run.evidence.append(span)
        payload = {
            "user_input": run.goal,
            "done_steps": [
                {
                    "capability": s.capability,
                    "core": core_ids.get(s.todo_id, False),
                    "sub_function": s.sub_function,
                    "status": s.status.value,
                    "safety_level": s.safety_level,
                    "signals": s.signals,
                }
                for s in steps
            ],
            "remaining_todos": [
                {"capability": t.capability, "goal": t.goal, "core": t.core}
                for t in todos
                if t.status == TodoStatus.PENDING
            ],
        }
        messages = [
            Message(role="system", content=REFLECT_PROMPT_PATH.read_text(encoding="utf-8")),
            Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
        ]

        def parse(raw: dict[str, Any]) -> ReflectDecision:
            decision = ReflectDecision.model_validate(raw)
            _check_codes(decision.todos)
            if decision.decision == "revise" and not decision.todos:
                raise ValueError("revise needs todos; use finish to stop")
            return decision

        blocked = _blocked(todos)
        try:
            decision = await _decide(run, messages, "reflect", parse)
        except PlanningFailed:
            decision = ReflectDecision(decision="finish" if blocked else "continue")
            run.issues.append("reflect_failed")
        if blocked is not None:
            if decision.decision == "finish":
                meta = {"decision": "ask_user", "remaining": [t.capability for t in todos if t.status == TodoStatus.PENDING]}
                run.emit(EventType.REFLECTION_SUMMARY, meta, "reflect")
                run.observer.child("reflection", as_type="event", metadata=meta).end()
                return {"reflections": reflections, "outcome": "need_info", "route": "finalize"}
            blocked.status = TodoStatus.PARTIAL
        if decision.decision == "revise":
            todos = [t for t in todos if t.status != TodoStatus.PENDING]
            next_id = max((t.id for t in todos), default=0) + 1
            todos += [
                Todo(id=next_id + i, **d.model_dump())
                for i, d in enumerate(decision.todos)
            ]
        elif decision.decision == "finish":
            _skip_pending(todos)
        pending = any(t.status == TodoStatus.PENDING for t in todos)
        meta = {"decision": decision.decision, "remaining": [t.capability for t in todos if t.status == TodoStatus.PENDING]}
        run.emit(EventType.REFLECTION_SUMMARY, meta, "reflect")
        run.observer.child("reflection", as_type="event", metadata=meta).end()
        return {"todos": todos, "reflections": reflections, "route": "act" if pending else "finalize"}


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def validate_summary(text: str, steps: list[StepRecord]) -> list[str]:
    if not text.strip():
        return ["结论为空"]
    errors: list[str] = []
    if len(text) > SUMMARY_MAX_CHARS:
        errors.append(f"结论超过 {SUMMARY_MAX_CHARS} 字")
    source = "".join(s.explanation for s in steps).replace(",", "")
    known = {float(m.group(1)) for m in _NUMBER.finditer(source)}
    for match in _NUMBER.finditer(text.replace(",", "")):
        number, unit = match.group(1), match.group(2)
        small_count = unit is None and number.isdigit() and int(number) < SMALL_INT_LIMIT
        if float(number) not in known and not small_count:
            errors.append(f"出现各步骤结果之外的数值：{number}")
    for word in _FORBIDDEN:
        if word in text:
            errors.append(f"出现禁用表述：{word}")
    if _INTERNAL_ID.search(text):
        errors.append("出现内部编号")
    # A risk level exists only after F5 ran and the user answered the questionnaire. A summary
    # that states one otherwise is describing a result nobody computed.
    assessed = any(
        s.capability == QUESTIONNAIRE_CODE and s.status == ProductStatus.SUCCESS for s in steps
    )
    if not assessed and _RISK_LEVEL_CLAIM.search(text):
        errors.append("声称已得出风险等级或测评结果，但本轮没有完成风险测评")
    if max_safety([s.safety_level for s in steps]) == "L2" and "风险" not in text:
        errors.append("缺少风险提示")
    return errors


def fallback_summary(todos: list[Todo]) -> str:
    items = [f"{i}. {ATOMIC[t.capability].name}（{STATUS_CN[t.status]}）" for i, t in enumerate(todos, start=1)]
    return "我按以下步骤处理了你的问题：" + "；".join(items) + "。各步骤的详细结果如下。"


async def _summarize(run: Run, todos: list[Todo], steps: list[StepRecord]) -> tuple[str, bool]:
    payload = {
        "user_input": run.goal,
        "steps": [
            {
                "name": ATOMIC[s.capability].name,
                "status": s.status.value,
                "safety_level": s.safety_level,
                "explanation": s.explanation,
            }
            for s in steps
        ],
    }
    messages = [
        Message(role="system", content=SUMMARY_PROMPT_PATH.read_text(encoding="utf-8")),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]
    for attempt in range(2):
        try:
            response = await _call_model(run, messages, response_format=None, purpose=f"summary{'_retry' if attempt else ''}")
        except BudgetExhausted:
            raise
        except Exception as exc:  # noqa: BLE001 - summary failures degrade to the template
            run.emit("summary_fallback", {"reason": type(exc).__name__}, "finalize")
            break
        text = (response.content or "").strip()
        errors = validate_summary(text, steps)
        if not errors:
            return text, False
        messages = [
            *messages[:2],
            Message(role="user", content="上一次结论没有满足以下要求：" + "；".join(errors) + "。请重写。"),
        ]
    run.emit("summary_fallback", {"reason": "validation"}, "finalize")
    return fallback_summary(todos), True


async def _finalize(run: Run, state: GraphState) -> GraphState:
    steps = state.get("steps", [])
    async with run.span("finalize") as span:
        run.evidence.append(span)
        # A core step that still lacks information means the user's question is not answered yet.
        unresolved = [t for t in state.get("todos", [])
                      if t.status == TodoStatus.BLOCKED or (t.core and t.status == TodoStatus.PARTIAL)]
        if state.get("outcome") is None and unresolved:
            for t in unresolved:
                t.status = TodoStatus.BLOCKED
            return {"outcome": "need_info", "summary": "", "summary_fallback": False}
        done = [s for s in steps if s.explanation]
        if state.get("outcome") is None and len(done) >= 2:
            summary, fallback = await _summarize(run, state["todos"], steps)
            return {"outcome": "done", "summary": summary, "summary_fallback": fallback}
        return {"outcome": state.get("outcome") or "done", "summary": "", "summary_fallback": False}


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------


def build_graph(run: Run):
    async def plan(state: GraphState) -> GraphState:
        out = await _plan(run, state)
        _emit_todos(run, out.get("todos", []), "plan")
        return out

    async def act(state: GraphState) -> GraphState:
        out = await _act(run, state)
        _emit_todos(run, out.get("todos", state["todos"]), "finish")
        return out

    async def reflect(state: GraphState) -> GraphState:
        out = await _reflect(run, state)
        _emit_todos(run, out.get("todos", state["todos"]), "reflect")
        return out

    async def finalize(state: GraphState) -> GraphState:
        out = await _finalize(run, state)
        _emit_todos(run, state.get("todos", []), "final")
        return out

    def route(state: GraphState) -> str:
        return state["route"]

    graph = StateGraph(GraphState)
    graph.add_node("plan", plan)
    graph.add_node("act", act)
    graph.add_node("reflect", reflect)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", route, {"act": "act", "finalize": "finalize"})
    graph.add_conditional_edges("act", route, {"act": "act", "reflect": "reflect", "finalize": "finalize"})
    graph.add_conditional_edges("reflect", route, {"act": "act", "finalize": "finalize"})
    graph.add_edge("finalize", END)
    return graph.compile()

