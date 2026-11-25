"""Record full model requests/responses and tool calls for local debugging and the Verifier.

The event trace keeps only metadata (purpose, hashes, token counts). This module writes
the text a model actually saw and returned to `artifacts/traces/<id>.calls.jsonl`, masked
with `mask_pii` (IDs, bank cards, phones) while keeping numbers the Verifier needs.
Files stay local: `artifacts/` is gitignored and nothing here is sent to LangFuse.
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
from pathlib import Path
from typing import Any

from personal_agent.runtime.models.client import ModelClient, ModelRequest, ModelResponse
from personal_agent.runtime.tracing.redaction import mask_pii

ENV_FLAG = "PA_RECORD_MODELS"
MAX_STRING = 64_000
MAX_RECORD = 200_000
SUMMARY_ITEMS = 3
_CURRENT: contextvars.ContextVar[JsonlCallRecorder | None] = contextvars.ContextVar(
    "call_recorder", default=None
)


def logging_enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env or {}).get(ENV_FLAG)
    if raw is None:
        import os

        raw = os.environ.get(ENV_FLAG)
    return str(raw or "1").strip().lower() not in {"0", "false", "no", "off"}


def current_recorder() -> JsonlCallRecorder | None:
    return _CURRENT.get()


def activate(recorder: JsonlCallRecorder | None):
    """Make a recorder visible to anything running in this asyncio task (e.g. health tools)."""
    return _CURRENT.set(recorder)


def deactivate(token) -> None:
    _CURRENT.reset(token)


def summarize(value: Any, *, depth: int = 0) -> Any:
    """Shrink tool output so long series do not blow up the log (counts + head/tail)."""
    if depth > 5:
        return "…"
    if isinstance(value, str):
        return value if len(value) <= 2_000 else value[:2_000] + "…(truncated)"
    if isinstance(value, dict):
        return {str(k): summarize(v, depth=depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, list | tuple):
        if len(value) <= 2 * SUMMARY_ITEMS:
            return [summarize(v, depth=depth + 1) for v in value]
        return {
            "count": len(value),
            "first": [summarize(v, depth=depth + 1) for v in value[:SUMMARY_ITEMS]],
            "last": [summarize(v, depth=depth + 1) for v in value[-SUMMARY_ITEMS:]],
        }
    return value


def _mask(value: Any, key: str | None = None) -> Any:
    if key in {"trace_id", "call_id", "span_id", "task_id"}:
        return value
    if isinstance(value, dict):
        return {k: _mask(v, k) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_mask(item) for item in value]
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            value = value[:MAX_STRING] + "…(truncated)"
        return mask_pii(value)[0]
    return value


def _shrink(entry: dict[str, Any]) -> dict[str, Any]:
    """Hard cap on one record: keep the system prompt and the last message, drop the rest."""
    encoded = json.dumps(entry, ensure_ascii=False, default=str)
    if len(encoded.encode("utf-8")) <= MAX_RECORD:
        return entry
    messages = entry.get("request", {}).get("messages") or []
    kept = [m for m in messages[:1]] + [m for m in messages[-1:]] if messages else []
    if "request" in entry:
        entry["request"]["messages"] = kept
    entry["truncated"] = True
    return entry


class JsonlCallRecorder:
    """Append model calls and tool events to one JSONL file per turn."""

    def __init__(self, path: Path, *, trace_id: str, tracer: Any = None) -> None:
        self.path = path
        self.trace_id = trace_id
        self.tracer = tracer
        self._lock = threading.Lock()
        self._next = 0
        self.counts: dict[str, int] = {}

    def _span_id(self) -> str | None:
        getter = getattr(self.tracer, "current_span_id", None)
        return getter() if callable(getter) else None

    def _write(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.counts[entry["type"]] = self.counts.get(entry["type"], 0) + 1
        entry = _shrink(_mask(entry))
        line = json.dumps(entry, ensure_ascii=False, default=str)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def record_model(
        self,
        request: ModelRequest,
        *,
        response: ModelResponse | None = None,
        latency_ms: float | None = None,
        error: str | None = None,
    ) -> str:
        with self._lock:
            self._next += 1
            call_id = f"c{self._next}"
        entry: dict[str, Any] = {
            "type": "model_call",
            "call_id": call_id,
            "trace_id": self.trace_id,
            "span_id": self._span_id(),
            "role": request.role,
            "request": {
                "messages": [message.model_dump(mode="json") for message in request.messages],
                "tools": request.tools,
                "response_format": request.response_format,
                "params": request.params,
            },
            "response": None,
            "usage": None,
            "latency_ms": latency_ms,
            "error": error,
            "at": time.time(),
        }
        if response is not None:
            entry["model"] = response.model
            entry["response"] = {
                "content": response.content,
                "tool_calls": response.tool_calls,
                "finish_reason": response.finish_reason,
            }
            entry["usage"] = response.usage.model_dump()
        self._write(entry)
        return call_id

    def record_tool(self, event_type: str, payload: dict[str, Any], *, agent: str | None = None) -> None:
        self._write(
            {
                "type": event_type,
                "trace_id": self.trace_id,
                "span_id": self._span_id(),
                "agent": agent,
                "payload": summarize(payload),
                "at": time.time(),
            }
        )


class RecordingModelClient:
    """Wraps a ModelClient and records every request/response; errors are recorded and re-raised."""

    def __init__(self, inner: ModelClient, recorder: JsonlCallRecorder) -> None:
        self.inner = inner
        self.recorder = recorder

    async def complete(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        try:
            response = await self.inner.complete(request)
        except Exception as exc:
            self.recorder.record_model(
                request,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                error=f"{type(exc).__name__}: {exc}"[:1_000],
            )
            raise
        self.recorder.record_model(
            request, response=response, latency_ms=round((time.perf_counter() - started) * 1000, 1)
        )
        return response
