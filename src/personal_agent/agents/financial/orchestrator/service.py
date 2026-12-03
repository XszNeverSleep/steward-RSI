"""Financial agent backbone: load state, run the LangGraph loop, map to AgentResult."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from personal_agent.agents.financial.orchestrator import handoff
from personal_agent.agents.financial.orchestrator.graph import (
    CAPABILITY_ID,
    BudgetExhausted,
    GraphState,
    PlanningFailed,
    Run,
    build_graph,
)
from personal_agent.agents.financial.orchestrator.models import (
    ClarificationPayload,
    OrchestratorData,
    OrchestratorOutput,
    OrchestratorState,
    ProductStatus,
    StepRecord,
    max_safety,
)
from personal_agent.agents.financial.orchestrator.observability import Observer, client_from_env
from personal_agent.agents.financial.orchestrator.registry import ATOMIC, DEFAULT_RUNNERS, Runner
from personal_agent.agents.financial.questions import (
    FIELD_LABELS,
    QuestionSpec,
    question_for_missing,
)
from personal_agent.contracts.agent import AgentResult, AgentStatus, ClarificationRequest, Usage
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.budget import BudgetExhausted as RuntimeBudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext

STATE_KEY = "orchestrator_state"
RECURSION_LIMIT = 60
CHITCHAT_REPLY = (
    "我是你的金融助手，可以帮你记账和统计收支、做财务健康诊断、生成预算、测算储蓄和贷款、"
    "做风险测评和大类资产配置、识别诈骗风险，以及查询主要市场行情和估值。有什么想算的可以直接告诉我。"
)
OUT_OF_SCOPE_REPLY = "这个问题超出了金融助手目前能处理的范围，我暂时没法回答，也不会编造答案。"
CLARIFY_TAIL = "如果有些数字暂时不确定，可以先给我大概范围，我会按假设测算并注明。"
MERGED_HEAD = "要给你完整的结果，还需要一次补齐下面这些信息："
MERGED_TAIL = "可以在一条消息里全部回答。"
MERGED_TAIL_QUESTIONNAIRE = "上面的数字和问卷答案可以放在一条消息里，一次发给我。"
QUESTIONNAIRE_CODE = "F5"
NO_RESULT = "need_info_no_result"

STATUS_MAP = {
    ProductStatus.SUCCESS: AgentStatus.SUCCESS,
    ProductStatus.NEED_INFO: AgentStatus.NEEDS_INPUT,
    ProductStatus.SAFETY_CONFIRM: AgentStatus.NEEDS_INPUT,
    ProductStatus.FAIL: AgentStatus.FAILED,
}


def _sum_usage(usages: list[Usage]) -> Usage:
    return Usage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        cost_usd=sum(u.cost_usd for u in usages),
        model_calls=sum(u.model_calls for u in usages),
        tool_calls=sum(u.tool_calls for u in usages),
        latency_s=sum(u.latency_s for u in usages),
    )


def _goal_text(request: Any) -> str:
    parts = [part.text for part in request.inputs if getattr(part, "kind", None) == "text"]
    return "\n".join([request.goal, *parts]) if parts else request.goal


def _load_state(request: Any) -> OrchestratorState:
    raw = request.constraints.get(STATE_KEY)
    return OrchestratorState.model_validate(raw) if isinstance(raw, dict) else OrchestratorState()


def _failure(ctx: ExecutionContext, code: ErrorCode, message: str, *, status: AgentStatus, usage: Usage) -> AgentResult:
    return AgentResult(
        status=status,
        summary=message,
        issues=[Issue(code=code, message=message, retryable=False)],
        usage=usage,
        trace_id=ctx.request.trace_id,
    )


def _payload_with_questions(
    payload: ClarificationPayload, *, prefix: str = "", todo_id: int | None = None
) -> ClarificationPayload:
    """Preserve question semantics and bind each answer to its originating todo."""
    specs = payload.questions or [
        question_for_missing(entry, index=i, prefix=prefix)
        for i, entry in enumerate(payload.missing_fields, start=1)
    ]
    specs = [q.model_copy(update={"todo_id": todo_id}) for q in specs]
    return payload.model_copy(update={"questions": specs})


def _merged_need_info(steps: list[StepRecord]) -> tuple[str, ClarificationPayload] | None:
    """One checklist of everything still missing, instead of each step's own preamble and question."""
    asking: dict[str, StepRecord] = {}
    for step in steps:
        if step.status == ProductStatus.NEED_INFO and (step.clarification or {}).get("question"):
            asking[step.capability] = step  # latest question per capability
    if len(asking) < 2:
        return None  # a single step's own explanation already asks exactly what it needs
    sections, missing, questions = [], [], []
    for i, step in enumerate(asking.values(), start=1):
        payload = _payload_with_questions(
            ClarificationPayload.model_validate(step.clarification), prefix=f"{step.todo_id}_", todo_id=step.todo_id
        )
        existing = {q.id for q in questions}
        payload.questions = [q.model_copy(update={"id": f"{step.todo_id}_{q.id}"}) if q.id in existing else q
                             for q in payload.questions]
        sections.append(f"{i}. {ATOMIC[step.capability].name}：\n{payload.question}")
        missing.extend(payload.missing_fields)
        questions.extend(payload.questions)
    tail = MERGED_TAIL_QUESTIONNAIRE if QUESTIONNAIRE_CODE in asking else MERGED_TAIL
    text = "\n\n".join([MERGED_HEAD, *sections, tail])
    return text, ClarificationPayload(
        question=text, missing_fields=list(dict.fromkeys(missing)), questions=questions
    )


def _planner_questions(
    questions: list[str], missing: list[str], fields: list[str | None] | None = None,
) -> list[QuestionSpec]:
    """Planner clarify questions as form items; a matching profile key becomes a number input.

    `fields` is indexed together with `questions`; without it, fall back to the old positional
    guess so stored sessions and older fixtures still render.
    """
    mapped = fields if fields and len(fields) == len(questions) else [
        missing[i] if i < len(missing) else None for i in range(len(questions))
    ]
    specs: list[QuestionSpec] = []
    for i, (text, field) in enumerate(zip(questions, mapped, strict=True)):
        if field in FIELD_LABELS:
            specs.append(QuestionSpec(id=f"p{i + 1}", label=text, kind="number", field=field, unit="元"))
        else:
            specs.append(QuestionSpec(id=f"p{i + 1}", label=text, kind="text", field=field))
    return specs


def _build_output(final: GraphState, context: dict[str, Any], notes: list[str]) -> OrchestratorOutput:
    todos, steps = final.get("todos", []), final.get("steps", [])
    outcome = final.get("outcome")
    charts: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    seen_tables: set[str] = set()
    for step in steps:
        for chart in (step.data or {}).get("charts") or []:
            key = (str(chart.get("type")), str(chart.get("title")))
            if key not in seen:
                seen.add(key)
                charts.append(chart)
        for table in (step.data or {}).get("tables") or []:
            key = str(table.get("title"))
            if key not in seen_tables:
                seen_tables.add(key)
                tables.append(table)
    data = OrchestratorData(
        todos=todos,
        steps=steps,
        charts=charts,
        tables=tables,
        reply_kind=final.get("reply_kind"),
        state=OrchestratorState(
            todos=todos,
            context=context,
            pending_request=final.get("pending_request"),
            clarify_rounds=final.get("clarify_rounds", 0),
        ),
    )
    data.notes = notes
    if outcome == "direct":
        chitchat = final.get("reply_kind") == "chitchat"
        return OrchestratorOutput(
            status=ProductStatus.SUCCESS if chitchat else ProductStatus.FAIL,
            safety_level="L0",
            sub_function="none",
            data=data,
            explanation=CHITCHAT_REPLY if chitchat else OUT_OF_SCOPE_REPLY,
        )
    if outcome == "clarify":
        questions = [q for q in final.get("questions") or [] if q]
        missing = final.get("missing_fields") or []
        question_fields = final.get("question_fields") or []
        text = "为了把这件事一次算清楚，我需要先补齐这些信息：\n" + "\n".join(
            f"{i}. {question}" for i, question in enumerate(questions, start=1)
        ) + f"\n{CLARIFY_TAIL}"
        data.notes.append("先补齐信息，收到回答后再按计划执行。")
        return OrchestratorOutput(
            status=ProductStatus.NEED_INFO,
            safety_level="L0",
            sub_function="none",
            data=data,
            explanation=text,
            # missing_fields are profile keys a caller (Steward) can fill from memory before asking.
            clarification=ClarificationPayload(
                question=text,
                missing_fields=missing,
                questions=_planner_questions(questions, missing, question_fields),
            ),
        )
    if not steps:
        return OrchestratorOutput(
            status=ProductStatus.FAIL, safety_level="L0", sub_function="none", data=data, explanation=OUT_OF_SCOPE_REPLY
        )
    path = "→".join(s.sub_function or s.capability for s in steps)
    safety = max_safety([s.safety_level for s in steps])
    last = steps[-1]
    blocked = next((t for t in todos if t.status == "blocked"), None)
    if outcome == "need_info" and blocked is not None:
        last = next((s for s in reversed(steps) if s.todo_id == blocked.id), last)
    if outcome in ("need_info", "safety_confirm"):
        explanation = last.explanation if outcome == "safety_confirm" else "\n\n".join(
            s.explanation for s in steps if s.explanation
        )
        clarification = ClarificationPayload.model_validate(last.clarification) if last.clarification else None
        if clarification is not None:
            clarification = _payload_with_questions(clarification, prefix=f"{last.todo_id}_", todo_id=last.todo_id)
        merged = _merged_need_info(steps) if outcome == "need_info" else None
        if merged is not None:
            # Keep results already computed; steps with nothing computed contribute only their questions.
            bodies = [s.explanation for s in steps if s.explanation and NO_RESULT not in s.signals]
            explanation = "\n\n".join([*bodies, merged[0]])
            clarification = merged[1]
        if clarification is not None:
            data.state.pending_steps = [s for s in steps if s.status == ProductStatus.NEED_INFO]
            data.state.question_routes = {
                q.id: {"todo_id": q.todo_id, "label": q.label, "field": q.field}
                for q in clarification.questions if q.todo_id is not None
            }
        return OrchestratorOutput(
            status=ProductStatus(outcome),
            safety_level=safety,
            sub_function=path,
            data=data,
            explanation=explanation,
            clarification=clarification,
        )
    if final.get("summary_fallback"):
        data.notes.append("汇总结论使用了确定性模板。")
    bodies = [s.explanation for s in steps if s.explanation]
    explanation = "\n\n".join([final["summary"], *bodies] if final.get("summary") else bodies)
    status = ProductStatus.SUCCESS if any(s.status == ProductStatus.SUCCESS for s in steps) else ProductStatus.FAIL
    return OrchestratorOutput(status=status, safety_level=safety, sub_function=path, data=data, explanation=explanation)


async def _run(ctx: ExecutionContext, run: Run, state: OrchestratorState) -> AgentResult:
    request = ctx.request
    async with run.span("parse") as span:
        run.evidence.append(span)
        run.media_parts = [p for p in request.inputs if getattr(p, "kind", None) == "media"]
        run.emit(
            EventType.INTENT_PARSED,
            {"screenshots": len(run.media_parts), "resumable": len([t for t in state.todos if t.status == "blocked"])},
            "parse",
        )
    async with run.span("retrieve") as span:
        run.evidence.append(span)
        context = handoff.initial_context(request.constraints, state.context)
        # Answers to a previous needs_input (contract path used by Steward / CLI).
        handoff.merge_profile(context, request.clarification_answers)
        handoff.merge_budget_answers(context, request.clarification_answers)
        run.question_routes = state.question_routes
        run.prior_pending_steps = state.pending_steps
        for qid, value in (request.clarification_answers.get("question_answers") or {}).items():
            route = state.question_routes.get(qid)
            if route is None:
                continue
            todo_id = route["todo_id"]
            field = route.get("field") or ""
            label = f"第 {field.rsplit('_', 1)[-1]} 题" if field.startswith("question_") else route["label"]
            text = f"{label}={value}"
            previous = run.answers_by_todo.get(todo_id)
            run.answers_by_todo[todo_id] = f"{previous}；{text}" if previous else text
        run.emit("context_loaded", {"keys": sorted(context)}, "retrieve")

    final: GraphState = await build_graph(run).ainvoke(
        {"todos": [], "steps": [], "context": context, "reflections": 0}, config={"recursion_limit": RECURSION_LIMIT}
    )
    if final.get("outcome") == "blocked":
        raise BudgetExhausted
    notes = [f"主干提示：{issue}" for issue in run.issues]
    output = _build_output(final, final.get("context", context), notes)
    clarification = output.clarification
    result = AgentResult(
        status=STATUS_MAP[output.status],
        structured_output=output.model_dump(mode="json"),
        # Steward synthesizes from the short validated conclusion; explanation keeps the full text.
        summary=final.get("summary") or output.explanation,
        evidence_refs=list(dict.fromkeys(run.evidence)),
        clarification=(
            ClarificationRequest(
                question=clarification.question,
                missing_fields=clarification.missing_fields,
                options=clarification.options,
                resume_token=request.invocation_id,
            )
            if clarification
            else None
        ),
        usage=_sum_usage(run.usages),
        trace_id=request.trace_id,
    )
    run.observer.finish(
        {"status": output.status.value, "safety_level": output.safety_level, "path": output.sub_function}
    )
    return result


async def run_orchestrator(
    ctx: ExecutionContext, *, runners: dict[str, Runner] | None = None, langfuse_client: Any | None = None
) -> AgentResult:
    request = ctx.request
    observer = Observer(langfuse_client if langfuse_client is not None else client_from_env())
    observer.begin(
        "financial.orchestrator",
        {"task_id": request.task_id, "trace_id": request.trace_id},
        trace_id=request.trace_id,
        parent_span_id=request.parent_span_id,
    )
    run = Run(ctx=ctx, runners=runners or DEFAULT_RUNNERS, observer=observer, goal=_goal_text(request), prior_todos=[])
    async with ctx.tracer.span("financial.orchestrator", agent_id="financial", capability_id=CAPABILITY_ID):
        ctx.tracer.emit(
            EventType.AGENT_STARTED,
            {"capability_id": request.capability_id},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        try:
            state = _load_state(request)
            run.prior_todos = state.todos
            run.prior_pending = state.pending_request
            run.prior_clarify_rounds = state.clarify_rounds
            result = await _run(ctx, run, state)
        except (BudgetExhausted, RuntimeBudgetExhausted):
            result = _failure(
                ctx, ErrorCode.BUDGET_EXHAUSTED, "model budget exhausted", status=AgentStatus.BLOCKED, usage=_sum_usage(run.usages)
            )
        except PlanningFailed as exc:
            result = _failure(ctx, ErrorCode.INTERNAL, f"planning failed: {exc}", status=AgentStatus.FAILED, usage=_sum_usage(run.usages))
        except ValidationError:
            result = _failure(
                ctx, ErrorCode.INVALID_REQUEST, "invalid orchestrator state", status=AgentStatus.FAILED, usage=_sum_usage(run.usages)
            )
        except Exception as exc:  # noqa: BLE001 - map runtime failures to AgentResult
            result = _failure(
                ctx,
                ErrorCode.MODEL_API_ERROR,
                f"model call failed: {type(exc).__name__}",
                status=AgentStatus.FAILED,
                usage=_sum_usage(run.usages),
            )
        if result.structured_output is None:
            observer.finish({"status": result.status.value, "issues": [str(i.code) for i in result.issues]})
        ctx.tracer.emit(
            EventType.AGENT_FINISHED,
            {"status": result.status.value, "issues": [str(i.code) for i in result.issues]},
            agent_id="financial",
            capability_id=CAPABILITY_ID,
            task_id=request.task_id,
        )
        return result

