import json
from pathlib import Path
from typing import Any

from personal_agent.contracts.trace import TraceEvent
from personal_agent.runtime.tracing.redaction import mask_pii

# Identifiers are opaque hex strings; masking them would make traces impossible to join.
ID_KEYS = {
    "event_id",
    "trace_id",
    "span_id",
    "parent_span_id",
    "run_id",
    "task_id",
    "capability_id",
    "media_ids",
    "version_ref",
}


def _safe(value: Any, key: str | None = None) -> Any:
    if key in ID_KEYS:
        return value
    if isinstance(value, dict):
        return {k: _safe(v, k) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_safe(item) for item in value]
    if isinstance(value, str):
        return mask_pii(value)[0]
    return value


class JsonlSink:
    """Append-only event log with the (masked) event payload next to each event."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, event: TraceEvent, payload: Any = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = _safe(event.model_dump(mode="json"))
        if payload is not None:
            data["payload"] = _safe(payload)
        line = json.dumps(data, ensure_ascii=False, default=str)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
