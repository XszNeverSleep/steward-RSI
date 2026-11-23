"""Optional LangFuse export. Only ids / counts / labels are sent, never user text or amounts."""

from __future__ import annotations

import logging
import os
import string
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from personal_agent.contracts.trace import EventType

logger = logging.getLogger(__name__)

ENV_PUBLIC = "LANGFUSE_PUBLIC_KEY"
ENV_SECRET = "LANGFUSE_SECRET_KEY"
ENV_HOSTS = ("LANGFUSE_HOST", "LANGFUSE_BASE_URL")


def client_from_env() -> Any | None:
    public, secret = os.environ.get(ENV_PUBLIC), os.environ.get(ENV_SECRET)
    host = next((os.environ[k] for k in ENV_HOSTS if os.environ.get(k)), None)
    if not (public and secret and host):
        return None
    try:
        from langfuse import Langfuse

        return Langfuse(public_key=public, secret_key=secret, host=host)
    except Exception as exc:  # noqa: BLE001 - observability must never break the agent
        logger.warning("langfuse disabled: %s", type(exc).__name__)
        return None


class _Handle:
    def __init__(self, observer: Observer, raw: Any) -> None:
        self._observer = observer
        self._raw = raw

    def end(self, **fields: Any) -> None:
        if self._raw is None:
            return
        self._observer.guard(lambda: (self._raw.update(**fields) if fields else None, self._raw.end()))

    def child(self, name: str, *, as_type: str = "span", **fields: Any) -> _Handle:
        if self._raw is None:
            return _Handle(self._observer, None)
        return _Handle(self._observer, self._observer.guard(lambda: self._raw.start_observation(name=name, as_type=as_type, **fields)))


def langfuse_trace_id(seed: str) -> str:
    """Deterministic LangFuse trace id for an external trace_id (same as Langfuse.create_trace_id)."""
    from langfuse import Langfuse

    return Langfuse.create_trace_id(seed=seed)


def _is_hex(value: str | None, length: int) -> bool:
    return bool(value) and len(value) == length and all(c in string.hexdigits for c in value)


class ObservedTracer:
    """Tracer wrapper for one step: capability model calls also become LangFuse generations."""

    def __init__(self, inner: Any, step: _Handle) -> None:
        self._inner = inner
        self._step = step

    @asynccontextmanager
    async def span(self, name: str, **fields: Any) -> AsyncIterator[str]:
        async with self._inner.span(name, **fields) as span_id:
            yield span_id

    def emit(self, event_type: Any, payload: Any = None, **fields: Any) -> None:
        self._inner.emit(event_type, payload, **fields)
        if event_type == EventType.MODEL_RESPONSE and isinstance(payload, dict) and fields.get("status") == "ok":
            self._step.child(
                str(payload.get("purpose") or "model"),
                as_type="generation",
                model=payload.get("model"),
                usage_details={"input": payload.get("input_tokens", 0), "output": payload.get("output_tokens", 0)},
                metadata={"latency_s": payload.get("latency_s")},
            ).end()


class Observer:
    """Thin, failure-proof wrapper: a LangFuse trace with one root and flat child observations."""

    def __init__(self, client: Any | None) -> None:
        self._client = client
        self._root: Any = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def guard(self, fn: Any) -> Any:
        if self._client is None:
            return None
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - disable on first SDK error
            logger.warning("langfuse disabled: %s", type(exc).__name__)
            self._client = None
            return None

    def begin(self, name: str, metadata: dict[str, Any], *, trace_id: str | None = None, parent_span_id: str | None = None) -> None:
        """Join the caller's LangFuse trace: the same trace_id seed (e.g. from Steward) gives the same trace."""

        def start() -> Any:
            context: dict[str, str] = {}
            if trace_id:
                context["trace_id"] = trace_id if _is_hex(trace_id, 32) else langfuse_trace_id(trace_id)
            if context and _is_hex(parent_span_id, 16):
                context["parent_span_id"] = parent_span_id
            extra = {"trace_context": context} if context else {}
            return self._client.start_observation(name=name, as_type="agent", metadata=metadata, **extra)

        self._root = self.guard(start)

    def child(self, name: str, *, as_type: str = "span", **fields: Any) -> _Handle:
        if self._root is None:
            return _Handle(self, None)
        return _Handle(self, self.guard(lambda: self._root.start_observation(name=name, as_type=as_type, **fields)))

    def finish(self, output: dict[str, Any]) -> None:
        if self._root is not None:
            _Handle(self, self._root).end(output=output)
        self.guard(lambda: self._client.flush())
