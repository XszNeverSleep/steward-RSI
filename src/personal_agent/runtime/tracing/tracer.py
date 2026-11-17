from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from personal_agent.contracts.trace import EventType, TraceEvent


class TraceSink(Protocol):
    def write(self, event: TraceEvent) -> None: ...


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
