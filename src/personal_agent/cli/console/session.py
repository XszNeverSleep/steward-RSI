"""One console session: holds the round-tripped Steward state and runs one turn at a time."""

from __future__ import annotations

import sqlite3
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from personal_agent.agents.financial.tools.executor import RetryingToolExecutor
from personal_agent.agents.registry import AgentRegistry
from personal_agent.cli.conversation_log import (
    CONTINUING_INTENTS,
    ChainCollector,
    ConversationLog,
    outcome_of,
    safe_record,
)
from personal_agent.cli.wiring import (
    DEFAULT_OWNER,
    TRACE_DIR,
    build_agent_registry,
    build_context,
    build_health_store,
    build_models,
    migrate_legacy_memory,
)
from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.client import ThinkingModelClient
from personal_agent.runtime.models.recording import (
    JsonlCallRecorder,
    RecordingModelClient,
    activate,
    deactivate,
    logging_enabled,
)
from personal_agent.runtime.storage.encrypted import StoreError
from personal_agent.runtime.tracing.sinks.jsonl import JsonlSink
from personal_agent.runtime.tracing.tracer import EventTracer

TURN_BUDGET = Budget(max_steps=20, timeout_s=300)
# Agents that may read a picture the user uploaded in the console.
MEDIA_READERS = ["steward", "financial", "health"]
# Agent status -> the product status used everywhere else, for turns whose output has none.
STATUS_TEXT = {"needs_input": "need_info", "failed": "fail", "blocked": "fail"}

@dataclass(frozen=True)
class Turn:
    session_id: str
    text: str = ""
    ask_id: str | None = None
    answers: dict[str, Any] = field(default_factory=dict)
    ui_action: dict[str, Any] | None = None
    thinking_enabled: bool = False
    # Uploaded pictures as (mime type, raw bytes); kept in memory only, never written to disk.
    images: tuple[tuple[str, bytes], ...] = ()


@dataclass
class Session:
    session_id: str
    state: dict[str, Any] = field(default_factory=dict)  # Steward's structured_output.session
    messages: list[dict[str, Any]] = field(default_factory=list)
    busy: bool = False
    unit_id: str | None = None  # the logged question the next answer belongs to
    updated_at: str = ""

    def snapshot(self) -> dict[str, Any]:
        return {"session_id": self.session_id, "messages": self.messages,
                "has_state": bool(self.state), "updated_at": self.updated_at}


class ConsoleRuntime:
    def __init__(
        self,
        *,
        owner: str = DEFAULT_OWNER,
        models: Any = None,
        registry: AgentRegistry | None = None,
        store: Any = None,
        record_models: bool | None = None,
        persist_traces: bool = True,
        transcript: ConversationLog | None = None,
        source: str = "console",
        label: str | None = None,
    ):
        self.persist_traces = persist_traces
        self.transcript = transcript
        self.source = source
        self.label = label or owner
        # Account consoles reuse the session id "account" on every login; this keeps them apart.
        self.log_prefix = uuid.uuid4().hex[:6]
        self.record_models = persist_traces and (logging_enabled() if record_models is None else record_models)
        self.models = models if models is not None else build_models()
        self.owner = owner
        self.store = store
        if registry is not None:
            self.registry = registry
        else:
            self.store = self.store if self.store is not None else build_health_store()
            migrate_legacy_memory(self.store, owner=owner)
            self.registry = build_agent_registry(owner=owner, models=self.models, store=self.store)
        self.sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def session(self, session_id: str) -> Session:
        with self._lock:
            session = self.sessions.get(session_id)
        if session is not None:
            return session
        session = self._load_session(session_id)
        with self._lock:
            return self.sessions.setdefault(session_id, session)

    def _load_session(self, session_id: str) -> Session:
        """A restarted console restores the conversation from the encrypted log."""
        if self.transcript is not None:
            try:
                record = self.transcript.session(self.owner, session_id)
            except (StoreError, OSError, ValueError, sqlite3.Error):
                record = None
            if record:
                return Session(
                    session_id=session_id,
                    state=record.get("state") or {},
                    messages=list(record.get("messages") or []),
                    unit_id=record.get("unit_id"),
                    updated_at=str(record.get("updated_at") or ""),
                )
        return Session(session_id=session_id)

    def save_session(self, session: Session) -> None:
        """Persist one conversation; a broken store must never fail the chat."""
        if self.transcript is None:
            return
        record = {
            "session_id": session.session_id,
            "title": _session_title(session.messages),
            "updated_at": session.updated_at or _now(),
            "messages": session.messages,
            "state": session.state,
            "unit_id": session.unit_id,
        }
        try:
            self.transcript.save_session(self.owner, record)
        except (StoreError, OSError, ValueError, sqlite3.Error) as exc:
            print(f"会话保存失败：{type(exc).__name__}", file=sys.stderr)

    def list_sessions(self) -> list[dict]:
        """Sidebar entries: newest first, showing the user's last message."""
        records: dict[str, dict] = {}
        if self.transcript is not None:
            try:
                for record in self.transcript.sessions(self.owner):
                    records[str(record.get("session_id") or "")] = record
            except (StoreError, OSError, ValueError, sqlite3.Error):
                pass
        with self._lock:
            live = [(session_id, session) for session_id, session in self.sessions.items() if session.messages]
        for session_id, session in live:
            records[session_id] = {
                "session_id": session_id,
                "title": _session_title(session.messages),
                "updated_at": session.updated_at,
                "messages": session.messages,
            }
        items = []
        for session_id, record in records.items():
            if not session_id:
                continue
            messages = record.get("messages") or []
            last_user = next(
                (str(m.get("text") or "") for m in reversed(messages)
                 if m.get("role") == "user" and m.get("text")),
                "",
            )
            items.append({
                "session_id": session_id,
                "title": str(record.get("title") or "")[:60],
                "last_user": last_user[:60],
                "messages": len(messages),
                "updated_at": str(record.get("updated_at") or ""),
            })
        return sorted(items, key=lambda item: item["updated_at"], reverse=True)

    def reset(self, session_id: str) -> None:
        with self._lock:
            self.sessions.pop(session_id, None)

    def delete_session(self, session_id: str) -> bool:
        """Drop a conversation from the sidebar (memory and the encrypted log); refuses a busy one."""
        with self._lock:
            live = self.sessions.get(session_id)
            if live is not None and live.busy:
                raise RuntimeError("这个会话正在处理消息，稍后再删除")
            removed = self.sessions.pop(session_id, None) is not None
        if self.transcript is not None:
            try:
                removed = self.transcript.delete_session(self.owner, session_id) or removed
            except (StoreError, OSError, ValueError, sqlite3.Error) as exc:
                raise RuntimeError(f"删除失败：{type(exc).__name__}") from exc
        return removed

    def any_busy(self) -> bool:
        """Whether any conversation is mid-turn; restarting then would cut an answer in half."""
        with self._lock:
            return any(session.busy for session in self.sessions.values())

    async def run_turn(self, turn: Turn, emit) -> dict[str, Any]:
        session = self.session(turn.session_id)
        if turn.ui_action is None and not turn.text.strip() and not turn.ask_id and not turn.images:
            raise ValueError("消息为空")
        trace_id = uuid.uuid4().hex
        constraints: dict[str, Any] = {"steward_session": session.state, "owner": self.owner}
        if turn.ui_action is not None:
            constraints["ui_action"] = turn.ui_action
        answers: dict[str, Any] = {}
        if turn.ask_id:
            answers = {"ask_id": turn.ask_id, "answers": turn.answers}
        media = InMemoryMediaStore()
        inputs: list[TextPart | MediaPart] = []
        parts = [MediaPart(kind="media", media=media.put(data, mime, source="user")) for mime, data in turn.images]
        # Reading a picture needs a grant per agent. The Steward hands the turn to one of the two
        # sub-agents, and each reads pictures under its own name, so all three are granted.
        media_ids = [part.media.media_id for part in parts]
        for reader in MEDIA_READERS:
            media.policy.grant(reader, media_ids)
        if turn.text.strip():
            inputs.append(TextPart(kind="text", text=turn.text))
        inputs.extend(parts)
        request = AgentRequest(
            task_id=uuid.uuid4().hex,
            trace_id=trace_id,
            invocation_id=uuid.uuid4().hex,
            goal=turn.text,
            inputs=inputs,
            media_scope=[part.media.media_id for part in parts],
            constraints=constraints,
            clarification_answers=answers,
            budget=TURN_BUDGET,
        )
        trace_path = TRACE_DIR / f"{trace_id}.jsonl"
        collector = ChainCollector(emit) if self.transcript is not None and turn.ui_action is None else None
        tracer = EventTracer(
            trace_id, [JsonlSink(trace_path)] if self.persist_traces else [],
            task_id=request.task_id, on_event=_trace_emitter(collector or emit)
        )
        calls_path = TRACE_DIR / f"{trace_id}.calls.jsonl"
        bind_media = getattr(self.models, "with_media", None)
        base = bind_media(media) if parts and callable(bind_media) else self.models
        models = base
        # Experience/account modes only disable trace and model-log persistence. Tools must stay
        # wired here too: an empty tool table makes F7 report every instrument as "no data".
        tools = RetryingToolExecutor()
        recorder = None
        if self.record_models:
            recorder = JsonlCallRecorder(calls_path, trace_id=trace_id, tracer=tracer)
            models = RecordingModelClient(models, recorder)
            tools.bind(
                lambda item: recorder.record_tool(
                    item.get("event_type", "tool_event"), item.get("payload") or {}, agent="financial"
                )
            )
        roles = getattr(base, "roles", None)
        models = ThinkingModelClient(
            models, turn.thinking_enabled,
            models_by_role={name: role.model for name, role in roles.items()} if roles is not None else None,
        )
        token = activate(recorder)
        sent = {"any": False}

        def on_delta(chunk: str) -> None:
            # A UI showing the answer as it is written: the process boxes appear first, then the
            # reply streams underneath. The final "result" event still carries the whole text.
            if chunk:
                sent["any"] = True
            emit({"type": "answer_delta", "text": chunk, "reset": not chunk})

        try:
            ctx = build_context(request, models=models, tracer=tracer, tools=tools, media=media,
                                stream=on_delta)
            try:
                result = await self.registry.get("steward").run(ctx)
            except Exception as exc:
                tracer.emit("turn_error", {"type": type(exc).__name__,
                                           "message": str(exc)[:500] if self.persist_traces else "体验请求未完成"})
                if collector is not None:
                    outcome = outcome_of({}, "fail", collector.chain({}), trace_id)
                    self._log(turn, session, collector, outcome | {"error_kind": "infra"})
                raise
        finally:
            deactivate(token)

        output = result.structured_output or {}
        if collector is not None:
            status = STATUS_TEXT.get(result.status.value, result.status.value)
            self._log(turn, session, collector, outcome_of(output, status, collector.chain(output), trace_id))
        if turn.ui_action is None:
            # Drawer requests must not overwrite state or pollute chat history while a turn runs.
            session.state = output.get("session") or session.state
            session.messages.append({"role": "user", "text": turn.text or _answers_text(turn)})
            reply = {"role": "steward", "text": output.get("explanation") or result.summary}
            # Keep the process (one box per domain) so a reload redraws it; several domains also
            # keep the cross-domain note.
            sections = output.get("sections") or []
            if sections:
                reply["sections"] = sections
                reply["note"] = output.get("note") or ""
            # Keep the visuals with the message so a reload can redraw them.
            visuals = {"charts": output.get("charts") or [], "tables": output.get("tables") or []}
            if visuals["charts"] or visuals["tables"]:
                reply["visuals"] = visuals
            session.messages.append(reply)
            session.updated_at = _now()
            self.save_session(session)
        payload = {
            "status": result.status.value,
            "text": output.get("explanation") or result.summary,
            "ask": output.get("ask"),
            "memory": output.get("memory"),
            "sections": output.get("sections"),
            "note": output.get("note") or "",
            "answer": output.get("answer") or "",
            "charts": output.get("charts"),
            "tables": output.get("tables"),
            "steps": output.get("steps"),
            "clarification": result.clarification.model_dump(mode="json") if result.clarification else None,
            "trace_id": trace_id,
            "trace_file": str(trace_path) if self.persist_traces else None,
            "calls_file": str(calls_path) if recorder is not None else None,
            "model_calls": recorder.counts.get("model_call", 0) if recorder else result.usage.model_calls,
            "thinking_enabled": turn.thinking_enabled,
        }
        emit({"type": "result", "payload": payload})
        return payload

    def _log(self, turn: Turn, session: Session, collector: ChainCollector, outcome: dict[str, Any]) -> None:
        """Log the turn; an answer to the pending clarification stays in the same question."""
        continuing = bool(turn.ask_id) or collector.intent in CONTINUING_INTENTS
        session.unit_id = safe_record(
            self.transcript, owner=self.owner, label=self.label, source=self.source,
            session_id=f"{self.log_prefix}-{session.session_id}",
            unit_id=session.unit_id if continuing else None,
            user_text=turn.text or _answers_text(turn), answers=dict(turn.answers), outcome=outcome,
        )


def _answers_text(turn: Turn) -> str:
    return "；".join(f"{key}={value}" for key, value in turn.answers.items())


def _trace_emitter(emit):
    def on_event(event, payload) -> None:
        kind = getattr(event.event_type, "value", str(event.event_type))
        if kind in ("span_start", "span_end"):
            emit(
                {
                    "type": "span",
                    "phase": "start" if kind == "span_start" else "end",
                    "span_id": event.span_id,
                    "parent_span_id": event.parent_span_id,
                    "name": event.model_or_tool,
                    "agent_id": event.agent_id,
                    "capability_id": event.capability_id,
                    "stage": event.stage,
                    "latency_ms": round((event.latency_s or 0) * 1000, 1) if kind == "span_end" else None,
                }
            )
        else:
            emit(
                {
                    "type": "event",
                    "event_type": kind,
                    "payload": payload,
                    "span_id": event.span_id,
                    "agent_id": event.agent_id,
                    "status": event.status,
                }
            )

    return on_event


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _session_title(messages: list[dict[str, Any]]) -> str:
    for message in messages:
        if message.get("role") == "user" and message.get("text"):
            return str(message["text"])[:60]
    return ""
