from pathlib import Path

from personal_agent.contracts.trace import TraceEvent


class JsonlSink:
    """Append-only event log."""

    def __init__(self, path: Path) -> None: ...

    def write(self, event: TraceEvent) -> None:
        raise NotImplementedError
