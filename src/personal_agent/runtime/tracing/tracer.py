"""Span/event tracer used by the CLI and the Steward console."""

from __future__ import annotations

import contextvars
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from typing import Any, Protocol

from personal_agent.contracts.trace import EventType, TraceEvent


class TraceSink(Protocol):
    def write(self, event: TraceEvent, payload: Any = None) -> None: ...


class Tracer(Protocol):
    def span(
        self,
        name: str,
        *,
        agent_id: str | None = None,
        capability_id: str | None = None,
        stage: str | None = None,
    ) -> AbstractAsyncContextManager[str]:
        """Open a child span; yields span_id."""
        ...

    def emit(self, event_type: EventType | str, payload: Any = None, **fields: Any) -> TraceEvent: ...


# Innermost-first span stack; context-local so concurrent turns do not leak into each other.
_SPANS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("span_stack", default=())


class EventTracer:
    """Tracer protocol implementation: spans become start/end events, everything goes to the sinks.

    `on_event` receives the same TraceEvent; the console uses it to stream the tree to the page.
    """

    def __init__(
        self,
        trace_id: str,
        sinks: list[TraceSink] | None = None,
        *,
        run_id: str | None = None,
        task_id: str | None = None,
        on_event: Callable[[TraceEvent, Any], None] | None = None,
    ) -> None:
        self.trace_id = trace_id
        self.run_id = run_id
        self.task_id = task_id
        self._sinks = list(sinks or [])
        self._on_event = on_event
        self._lock = threading.Lock()
        self._next = 1

    def _next_id(self) -> str:
        with self._lock:
            span_id = f"s{self._next}"
            self._next += 1
            return span_id

    def current_span_id(self) -> str | None:
        stack = _SPANS.get()
        return stack[-1] if stack else None

    def _publish(self, event: TraceEvent, payload: Any = None) -> None:
        for sink in self._sinks:
            sink.write(event, payload)
        if self._on_event is not None:
            self._on_event(event, payload)

    def _make(self, event_type: EventType | str, span_id: str, **fields: Any) -> TraceEvent:
        stack = _SPANS.get()
        return TraceEvent(
            event_id=uuid.uuid4().hex,
            trace_id=self.trace_id,
            span_id=span_id,
            parent_span_id=fields.pop("parent_span_id", None) or (stack[-2] if len(stack) > 1 else None),
            run_id=self.run_id,
            task_id=fields.pop("task_id", None) or self.task_id,
            event_type=event_type,
            timestamp=datetime.now(),
            **fields,
        )

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        agent_id: str | None = None,
        capability_id: str | None = None,
        stage: str | None = None,
    ) -> AsyncIterator[str]:
        span_id = self._next_id()
        started = time.perf_counter()
        self._publish(
            self._make(
                "span_start",
                span_id,
                agent_id=agent_id,
                capability_id=capability_id,
                stage=stage,
                model_or_tool=name,
            )
        )
        token = _SPANS.set((*_SPANS.get(), span_id))
        try:
            yield span_id
        finally:
            _SPANS.reset(token)
            self._publish(
                self._make(
                    "span_end",
                    span_id,
                    agent_id=agent_id,
                    capability_id=capability_id,
                    stage=stage,
                    model_or_tool=name,
                    latency_s=round(time.perf_counter() - started, 4),
                    status="ok",
                )
            )

    def emit(self, event_type: EventType | str, payload: Any = None, **fields: Any) -> TraceEvent:
        stack = _SPANS.get()
        event = self._make(event_type, stack[-1] if stack else "s0", **fields)
        self._publish(event, payload)  # payload stays out of the sink: it may hold user text
        return event
