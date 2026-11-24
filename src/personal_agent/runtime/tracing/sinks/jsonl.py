import json
from pathlib import Path

from personal_agent.contracts.trace import TraceEvent
from personal_agent.runtime.tracing.redaction import redact


class JsonlSink:
    """Append-only event log. Values are redacted before they hit disk."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, event: TraceEvent) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(redact(event.model_dump(mode="json")), ensure_ascii=False)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
