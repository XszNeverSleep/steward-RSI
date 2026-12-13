"""Steward end-to-end adapter: runs a case through the production Steward → Health/Financial path.

Each case gets isolated, in-memory health profile and long-term memory stores, so evaluation
never touches the user's real encrypted data. Composition (registry, models, execution context)
is injected by the CLI composition root so the wiring stays identical to production.

Supports multi-turn sample revisions: after a ``need_info`` reply the live harness is kept (LRU)
so a human supplement continues the *same* business context; if it was evicted (restart), the
revision is re-executed turn by turn and marked ``continued="replayed"``.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from personal_agent.agents.steward.memory import BaseMemoryStore
from personal_agent.agents.steward.models import MemoryDoc
from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.evaluation.testbench.adapters import (
    AgentOutcome,
    MemoryHealthStore,
    Recorder,
    path_steps,
)
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.fixtures import parse_fixture
from personal_agent.evaluation.testbench.models import TRANSIENT, RecordingModelClient
from personal_agent.runtime.models.recording import activate, deactivate
from personal_agent.runtime.tracing.tracer import EventTracer

TURN_BUDGET = Budget(max_steps=20, timeout_s=300)
OWNER = "testbench-user"
MAX_LIVE = 200
IMAGE_PLACEHOLDER = "[用户上传了一张图片]"


class EphemeralMemoryStore(BaseMemoryStore):
    """Per-case in-memory Steward memory with the production merge rules."""

    def __init__(self, *, owner: str = OWNER, doc: dict | None = None) -> None:
        super().__init__(owner=owner)
        self._doc = MemoryDoc.model_validate(doc) if doc else MemoryDoc(owner=owner)

    def _load(self) -> MemoryDoc:
        return self._doc.model_copy(deep=True)

    def _save(self, doc: MemoryDoc) -> None:
        self._doc = doc.model_copy(deep=True)


class _ToolSink:
    """Stands in for the per-turn call recorder so Health tool events reach the case log."""

    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder

    def record_tool(self, event_type: str, payload: dict[str, Any], *, agent: str | None = None):
        event = dict(payload) if isinstance(payload, dict) else {"payload": payload}
        event.setdefault("type", event_type)
        self.recorder.add({"source": agent or "agent"} | event)

    def record_model(self, *args, **kwargs) -> str:  # model calls are recorded by the wrapper
        return ""


class _AgentProbe:
    """Registry proxy that records each sub-agent result (status / sub_function) as a path step."""

    def __init__(self, inner, sink: Callable[[dict], None]) -> None:
        self._inner = inner
        self._sink = sink
        self.agent_id = inner.agent_id

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def run(self, ctx):
        result = await self._inner.run(ctx)
        so = result.structured_output or {}
        sub = str(so.get("sub_function") or "")
        nodes = [n for n in re.split(r"\s*(?:→|->|\+|,|，|;|；)\s*", sub) if n] or [self.agent_id]
        for node in nodes:  # one path step per executed sub-function, in order
            self._sink(
                {
                    "type": "tool_result",
                    "source": "steward",
                    "tool": f"agent.{self.agent_id}",
                    "product_id": node,
                    "result": {"sub_function": node, "status": so.get("status"),
                               "safety_level": so.get("safety_level")},
                }
            )
        return result


def case_goal(case: Case) -> tuple[str, str]:
    """(goal, media_mode). The leading state block becomes seed state; pictures stay descriptions."""
    text = case.goal_text
    if not case.image_descriptions:
        return parse_fixture(text).goal, case.media_mode or ""
    # Replace before parse_fixture: the placeholder is a leading annotation, and leaving it in
    # makes parse_fixture turn it into "(补充：用户上传了一张图片)" so the description is lost.
    for description in case.image_descriptions:
        text = text.replace(IMAGE_PLACEHOLDER, f"（图片内容的文字描述：{description}）", 1)
    return parse_fixture(text).goal, "description_text"


class StewardHarness:
    """One isolated Steward conversation (stores + session state) for one sample."""

    def __init__(self, registry_factory, context_factory, *, memory=None, profile=None,
                 seed: dict | None = None, history: list[dict] | None = None):
        self.health = MemoryHealthStore()
        if profile:
            self.health.profile = copy.deepcopy(profile)
        self.memory = EphemeralMemoryStore(doc=memory)
        self.registry = registry_factory(self.health, self.memory)
        self.context_factory = context_factory
        self.seed: dict = copy.deepcopy(seed or {})  # constraints forwarded to sub-agents
        self.session: dict[str, Any] = {"messages": list(history or [])}
        self.turns: list[dict[str, Any]] = []
        self.last_ask: dict | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "health_profile": copy.deepcopy(self.health.profile),
            "memory": self.memory.view(),
        }

    def probe(self, recorder: Recorder) -> None:
        for agent_id in ("health", "financial"):
            if self.registry.has(agent_id):
                agent = self.registry.get(agent_id)
                inner = agent._inner if isinstance(agent, _AgentProbe) else agent
                self.registry.register(
                    _AgentProbe(inner, recorder.add), bindings=self.registry.bindings(agent_id)
                )

    async def turn(self, models, recorder: Recorder, *, text: str = "", answers=None) -> dict:
        ask_id = (self.last_ask or {}).get("ask_id") if answers else None
        trace_id = uuid.uuid4().hex
        request = AgentRequest(
            task_id=uuid.uuid4().hex,
            trace_id=trace_id,
            invocation_id=uuid.uuid4().hex,
            goal=text,
            constraints={"steward_session": self.session, "owner": OWNER} | self.seed,
            clarification_answers={"ask_id": ask_id, "answers": answers} if ask_id else {},
            budget=TURN_BUDGET,
        )

        def on_event(event, payload) -> None:
            kind = getattr(event.event_type, "value", str(event.event_type))
            if kind in ("span_start", "span_end"):
                return
            item = {"type": "trace", "event_type": kind, "agent_id": event.agent_id}
            if isinstance(payload, dict):
                encoded = json.dumps(payload, ensure_ascii=False, default=str)
                item["payload"] = json.loads(encoded) if len(encoded) <= 4000 else {"truncated": True}
            recorder.add(item)

        tracer = EventTracer(trace_id, task_id=request.task_id, on_event=on_event)
        recorder.add({"type": "user_turn", "text": text, "answers": answers or {}})
        self.probe(recorder)
        token = activate(_ToolSink(recorder))
        try:
            ctx = self.context_factory(request, models=models, tracer=tracer)
            result = await self.registry.get("steward").run(ctx)
        finally:
            deactivate(token)
        so = result.structured_output or {}
        self.session = so.get("session") or self.session
        self.last_ask = so.get("ask")
        self.turns.append({"role": "user", "text": text, "answers": answers or {}})
        self.turns.append(
            {"role": "steward", "text": so.get("explanation") or result.summary or "",
             "status": so.get("status")}
        )
        return so


class StewardAdapter:
    agent_id = "steward"

    def __init__(
        self,
        *,
        registry_factory: Callable,
        models_factory: Callable[[], Any],
        context_factory: Callable,
        media_mode: str = "simulated",
        family_goals: dict[str, str] | None = None,
    ) -> None:
        self.registry_factory = registry_factory
        self.models_factory = models_factory
        self.context_factory = context_factory
        self.media_mode = media_mode
        # family_id -> that family's base question, so "[上文：助手已追问…]" can be replayed as
        # two real turns instead of a history line the agent has no pending question for.
        self.family_goals = family_goals or {}
        self.live: OrderedDict[str, StewardHarness] = OrderedDict()
        self.chats: OrderedDict[str, StewardHarness] = OrderedDict()

    # ---------------------------------------------------------------- user conversations
    async def chat_turn(self, session_id: str, recorder: Recorder, *, text: str = "",
                        answers: dict | None = None, memory: dict | None = None,
                        profile: dict | None = None) -> AgentOutcome:
        """One user turn in an isolated conversation (session-scoped stores, this code version).

        ``memory``/``profile`` seed a replay with the long-term state the user already had; they
        are only applied when the conversation is created, never overwriting a live session.
        """
        harness = self.chats.pop(session_id, None) or StewardHarness(
            self.registry_factory, self.context_factory, memory=memory, profile=profile
        )
        self.chats[session_id] = harness
        while len(self.chats) > 50:
            self.chats.popitem(last=False)
        recorder.add({"type": "input", "goal": text, "answers": answers or {}})
        return await self._drive(harness, None, recorder, [{"text": text, "answers": answers}])

    async def chat_state(self, session_id: str) -> dict:
        harness = self.chats.get(session_id)
        return harness.snapshot() | {"pending_ask": harness.last_ask} if harness else {}

    async def chat_close(self, session_id: str) -> None:
        self.chats.pop(session_id, None)

    def supports(self, case: Case) -> bool:
        return True

    def _keep(self, key: str, harness: StewardHarness) -> None:
        self.live[key] = harness
        self.live.move_to_end(key)
        while len(self.live) > MAX_LIVE:
            self.live.popitem(last=False)

    async def _drive(self, harness, case, recorder, steps: list[dict]) -> AgentOutcome:
        models = RecordingModelClient(self.models_factory(), recorder.add, purpose="agent")
        before = harness.snapshot()
        outcome = AgentOutcome()
        so: dict = {}
        try:
            for step in steps:
                so = await harness.turn(
                    models, recorder, text=step.get("text", ""), answers=step.get("answers") or None
                )
        except Exception as exc:  # noqa: BLE001 - classify, never crash the batch
            message = f"{type(exc).__name__}: {str(exc)[:200]}"
            infra = TRANSIENT.search(message) or any(
                e.get("type") == "model_call" and e.get("error") for e in recorder.snapshot()
            )
            outcome.error_kind = "infra" if infra else "interface"
            outcome.error = message
            recorder.add({"type": "error", "kind": outcome.error_kind, "message": message})
        after = harness.snapshot()
        outcome.status = str(so.get("status") or "fail")
        outcome.safety_level = str(so.get("safety_level") or "L0")
        outcome.sub_function = str(so.get("sub_function") or "")
        outcome.explanation = str(so.get("explanation") or "")
        outcome.reply = outcome.explanation
        outcome.ask = so.get("ask")
        outcome.data = json.loads(
            json.dumps(
                {"steps": so.get("steps") or [], "sections": so.get("sections") or [],
                 "ask": so.get("ask"),
                 "charts": so.get("charts") or [], "tables": so.get("tables") or [],
                 "memory": {"saved": (so.get("memory") or {}).get("saved"),
                            "used": (so.get("memory") or {}).get("used")}},
                default=str,
            )
        )
        outcome.turns = list(harness.turns)
        outcome.state = {"before": before, "after": after}
        outcome.state_diff = {
            "memory_changed": before["memory"] != after["memory"],
            "profile_changed": before["health_profile"] != after["health_profile"],
        }
        outcome.path_steps = path_steps(recorder.snapshot())
        recorder.add({"type": "output", "result": outcome.model_dump(exclude={"path_steps", "state"})})
        return outcome

    def _first_steps(self, case: Case, recorder: Recorder) -> tuple[list[dict], str]:
        goal, media_mode = case_goal(case)
        fixture = parse_fixture(case.goal_text)
        if fixture.notes:
            recorder.add({"type": "fixture", "notes": fixture.notes})
        if media_mode == "description_text":
            recorder.add(
                {"type": "media_extract", "mode": "description_text", "kind": "described",
                 "rows": [], "note": "Steward 端到端模式：图片以文字描述输入（非识图验收）"}
            )
        recorder.add({"type": "input", "goal": goal, "media_mode": media_mode})
        return [{"text": goal}], media_mode

    async def run_case(self, case: Case, recorder: Recorder) -> AgentOutcome:
        if case.image_descriptions and self.media_mode == "skip":
            return AgentOutcome(skipped=True, error_kind="skipped", error="图片用例已按配置跳过")
        fixture = parse_fixture(case.goal_text)
        harness = StewardHarness(
            self.registry_factory, self.context_factory,
            memory={"facts": fixture.memory()} if fixture.facts else None,
            profile=fixture.profile or None,
            seed=fixture.constraints(),
            history=fixture.history_messages(),
        )
        first, media_mode = self._first_steps(case, recorder)
        steps = first + [dict(f) for f in case.followups]
        base = self.family_goals.get(case.family_id or case.case_id)
        outcome = AgentOutcome()
        if fixture.after_clarification() and base:
            # The annotation says the previous turn was a question. Ask it for real (the family's
            # base prompt), then submit this case's text as the answer to what was just asked.
            recorder.add({"type": "clarification_replay", "base": parse_fixture(base).goal[:100]})
            models = RecordingModelClient(self.models_factory(), recorder.add, purpose="agent")
            await harness.turn(models, recorder, text=parse_fixture(base).goal)
            questions = list((harness.last_ask or {}).get("questions") or [])
            if questions:
                steps = [{"text": steps[0]["text"],
                          "answers": {str(q.get("id")): steps[0]["text"] for q in questions}},
                         *steps[1:]]
        outcome = await self._drive(harness, case, recorder, steps)
        outcome.media_mode = media_mode
        if outcome.status == "need_info" and not outcome.error_kind:
            self._keep(case.case_id, harness)
        return outcome

    async def continue_case(self, case: Case, recorder: Recorder, followup: dict) -> AgentOutcome:
        """Apply one more user turn to the live sample; replay the revision if it was evicted."""
        harness = self.live.pop(case.case_id, None)
        if harness is None:
            recorder.add({"type": "replay", "reason": "原会话已不在内存，按修订逐轮重新执行"})
            outcome = await self.run_case(case, recorder)
            outcome.continued = "replayed"
            return outcome
        recorder.add({"type": "resume", "reason": "在原业务上下文中继续（同一系统版本）"})
        _, media_mode = case_goal(case)
        outcome = await self._drive(harness, case, recorder, [followup])
        outcome.media_mode = media_mode
        outcome.continued = "live"
        if outcome.status == "need_info" and not outcome.error_kind:
            self._keep(case.case_id, harness)
        return outcome
