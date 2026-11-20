"""Tracer that turns spans and trace events into streamable dicts for the dev console."""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

Emitter = Callable[[dict[str, Any]], None]
# Innermost-first span stack; context-local so concurrent turns do not leak into each other.
_SPANS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("dev_span_stack", default=())


class StreamingTracer:
    """Implements the runtime Tracer protocol; every span/event is forwarded to `emit`."""

    def __init__(self, emit: Emitter) -> None:
        self._emit = emit
        self._lock = threading.Lock()
        self._next = 1

    def _next_id(self) -> str:
        with self._lock:
            span_id = f"s{self._next}"
            self._next += 1
            return span_id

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
        self._emit(
            {
                "type": "span",
                "phase": "start",
                "span_id": span_id,
                "name": name,
                "agent_id": agent_id,
                "capability_id": capability_id,
                "stage": stage,
                "ts": time.time(),
            }
        )
        token = _SPANS.set((*_SPANS.get(), span_id))
        try:
            yield span_id
        finally:
            _SPANS.reset(token)
            self._emit(
                {
                    "type": "span",
                    "phase": "end",
                    "span_id": span_id,
                    "name": name,
                    "stage": stage,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "ts": time.time(),
                }
            )

    def emit(self, event_type: Any, payload: Any = None, **fields: Any) -> None:
        stack = _SPANS.get()
        stamp = {"span_id": stack[-1]} if stack else {}
        if len(stack) > 1:
            stamp["parent_span_id"] = stack[-2]
        self._emit(
            {
                "type": "event",
                "event_type": getattr(event_type, "value", event_type),
                "payload": payload,
                **stamp,
                **{key: value for key, value in fields.items() if value is not None},
                "ts": time.time(),
            }
        )
