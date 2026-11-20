"""Composition root for the local dev console: real model, real tools, streamed trace."""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.devtools.budget import SimpleBudget
from personal_agent.agents.financial.devtools.tracer import StreamingTracer
from personal_agent.agents.financial.orchestrator.registry import ATOMIC
from personal_agent.agents.financial.tools.executor import RetryingToolExecutor
from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.config import Settings
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.openai_compat import OpenAICompatClient
from personal_agent.runtime.models.roles import load_model_roles
from personal_agent.runtime.policies.policy import Policy

REPO_ROOT = Path(__file__).resolve().parents[5]
ROLES_PATH = REPO_ROOT / "configs/models.yaml"
TRACE_DIR = REPO_ROOT / "artifacts/devtools"

STATE_KEY_BY_CAPABILITY = {cap.capability_id: cap.state_key for cap in ATOMIC.values()}


def ensure_api_key() -> str | None:
    """Load TOKENLINK_API_KEY from .env into the environment; return it (or None)."""
    key = os.environ.get("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
        if key:
            os.environ["TOKENLINK_API_KEY"] = key
    return key


SAMPLE_LEDGER = {
    "entries": [
        {"id": "e1", "kind": "income", "category": "工资", "amount": 12000, "date": "2026-11-05"},
        {"id": "e2", "kind": "expense", "category": "住房", "amount": 4000, "date": "2026-11-06"},
        {"id": "e3", "kind": "expense", "category": "餐饮", "amount": 2700, "date": "2026-11-10"},
        {"id": "e4", "kind": "expense", "category": "交通", "amount": 2000, "date": "2026-11-12"},
    ],
    "started_at": "2026-10-01",
    "next_seq": 5,
}


@dataclass
class ChatTurn:
    session_id: str
    text: str
    images: list[tuple[str, bytes]] = field(default_factory=list)
    capability_id: str | None = None
    today: str | None = None
    seed_ledger: bool = False


@dataclass
class DevSession:
    messages: list[dict[str, Any]] = field(default_factory=list)
    constraints: dict[str, Any] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> dict[str, Any]:
        return {"messages": list(self.messages), "has_state": bool(self.constraints)}


def build_media_parts(images: list[tuple[str, bytes]], store: InMemoryMediaStore) -> list[MediaPart]:
    """Store uploaded images and grant the financial agent read access."""
    parts: list[MediaPart] = []
    for mime, data in images:
        ref = store.put(data, mime, source="user")
        store.policy.grant("financial", [ref.media_id])
        parts.append(MediaPart(kind="media", media=ref))
    return parts


class DevRuntime:
    """Holds the model client, media store and tools; one budget/tracer per turn."""

    def __init__(
        self,
        model: Any | None = None,
        agent: Any | None = None,
        *,
        tool_attempts: int = 3,
        max_tool_calls: int = 40,
    ) -> None:
        self.media = InMemoryMediaStore()
        self.tools = RetryingToolExecutor(max_attempts=tool_attempts, max_calls=max_tool_calls)
        self.agent = agent or FinancialAgent()
        self.model = model or self._build_model()
        self.sessions: dict[str, DevSession] = {}
        self.policy = Policy(
            max_steps=20, max_model_retries=2, max_tool_retries=1, default_timeout_s=120, max_cost_usd_per_task=1.0
        )

    def _build_model(self) -> OpenAICompatClient:
        providers, roles = load_model_roles(str(ROLES_PATH))
        return OpenAICompatClient(providers["tokenlink"], roles, media=self.media)

    def session(self, session_id: str) -> DevSession:
        return self.sessions.setdefault(session_id, DevSession())

    def reset(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)

    async def run_turn(self, turn: ChatTurn, emit: Any) -> dict[str, Any]:
        """Run one turn, streaming trace items through `emit`; returns the final payload."""
        session = self.session(turn.session_id)
        tracer = StreamingTracer(emit)
        self.tools.reset_turn()
        # Route tool events through the tracer so they carry span ids for Verifier attribution.
        self.tools.bind(lambda item: tracer.emit(item["event_type"], item.get("payload")))
        budget = SimpleBudget(Budget(max_tokens=400_000, max_cost_usd=1.0, timeout_s=600))
        inputs: list[Any] = []
        if turn.text.strip():
            inputs.append(TextPart(kind="text", text=turn.text))
        media_parts = build_media_parts(turn.images, self.media)
        inputs.extend(media_parts)
        constraints = dict(session.constraints)
        if turn.today:
            constraints["today"] = turn.today
        if turn.seed_ledger and "ledger" not in constraints:
            constraints["ledger"] = SAMPLE_LEDGER
        request = AgentRequest(
            task_id=f"ui-{uuid.uuid4().hex[:8]}",
            trace_id=f"ui-{uuid.uuid4().hex[:8]}",
            invocation_id=f"ui-{uuid.uuid4().hex[:8]}",
            capability_id=turn.capability_id or None,
            goal=turn.text,
            inputs=inputs,
            constraints=constraints,
            media_scope=[part.media.media_id for part in media_parts],
        )
        ctx = ExecutionContext(
            request=request,
            models=self.model,
            tools=self.tools,
            tracer=tracer,
            budget=budget,
            media=self.media,
            profiles=None,
            policy=self.policy,
        )
        started = time.perf_counter()
        try:
            result = await self.agent.run(ctx)
        finally:
            tool_stats = self.tools.stats()
            tool_audit = list(self.tools.audit)
            self.tools.bind(None)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        output = result.structured_output or {}
        self._remember(session, turn, result, output)
        final = {
            "type": "final",
            "request_id": request.invocation_id,
            "task_id": request.task_id,
            "agent_status": result.status.value,
            "latency_ms": latency_ms,
            "product": output,
            "clarification": result.clarification.model_dump(mode="json") if result.clarification else None,
            "issues": [issue.model_dump(mode="json") for issue in result.issues],
            "usage": result.usage.model_dump(mode="json"),
            "state_saved": bool(session.constraints),
            "tool_stats": tool_stats,
            "tool_audit": tool_audit,
        }
        emit(final)
        return final

    def _remember(self, session: DevSession, turn: ChatTurn, result: Any, output: dict[str, Any]) -> None:
        data = output.get("data") if isinstance(output.get("data"), dict) else {}
        if turn.capability_id is None:
            state = data.get("state")
            if isinstance(state, dict):
                session.constraints["orchestrator_state"] = state
        else:
            state_key = STATE_KEY_BY_CAPABILITY.get(turn.capability_id)
            state = data.get("state")
            if state_key and isinstance(state, dict):
                session.constraints[state_key] = state
        session.messages.append({"role": "user", "text": turn.text, "images": len(turn.images)})
        session.messages.append(
            {
                "role": "assistant",
                "status": output.get("status", result.status.value),
                "safety_level": output.get("safety_level"),
                "sub_function": output.get("sub_function"),
                "text": output.get("explanation") or result.summary,
            }
        )
