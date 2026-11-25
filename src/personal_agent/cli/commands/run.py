import asyncio
import json
import uuid
from pathlib import Path
from typing import Annotated

import typer

from personal_agent.agents.financial.tools.executor import RetryingToolExecutor
from personal_agent.cli.wiring import (
    TRACE_DIR,
    build_agent_registry,
    build_context,
    build_health_store,
    build_models,
    load_local_env,
    migrate_legacy_memory,
)
from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.recording import (
    JsonlCallRecorder,
    RecordingModelClient,
    activate,
    deactivate,
    logging_enabled,
)
from personal_agent.runtime.tracing.sinks.jsonl import JsonlSink
from personal_agent.runtime.tracing.tracer import EventTracer

DEFAULT_BUDGET = Budget(max_steps=20, timeout_s=180)


def run_cmd(
    agent_id: str,
    goal: str,
    inputs: Annotated[list[Path] | None, typer.Option("--input", "-i", help="Image/PDF files.")] = None,
    no_model_log: Annotated[bool, typer.Option("--no-model-log", help="Do not record prompts/responses.")] = False,
) -> None:
    """Run a task on financial | health | steward."""
    media = InMemoryMediaStore()
    parts: list = []
    scope: list[str] = []
    for path in inputs or []:
        ref = media.put_file(path, source="user")
        parts.append(MediaPart(media=ref))
        scope.append(ref.media_id)
    if goal:
        parts.insert(0, TextPart(text=goal))
    trace_id = uuid.uuid4().hex
    task_id = uuid.uuid4().hex
    request = AgentRequest(
        task_id=task_id,
        trace_id=trace_id,
        invocation_id=uuid.uuid4().hex,
        goal=goal,
        inputs=parts,
        media_scope=scope,
        budget=DEFAULT_BUDGET,
    )
    load_local_env()
    models = build_models(media=media)
    store = build_health_store()
    migrate_legacy_memory(store)
    registry = build_agent_registry(models=models, store=store)
    trace_file = TRACE_DIR / f"{trace_id}.jsonl"
    calls_file = TRACE_DIR / f"{trace_id}.calls.jsonl"
    tracer = EventTracer(trace_id, [JsonlSink(trace_file)], task_id=task_id)
    tools = RetryingToolExecutor()
    recorder = None
    if logging_enabled() and not no_model_log:
        recorder = JsonlCallRecorder(calls_file, trace_id=trace_id, tracer=tracer)
        models = RecordingModelClient(models, recorder)
        tools.bind(
            lambda item: recorder.record_tool(
                item.get("event_type", "tool_event"), item.get("payload") or {}, agent="financial"
            )
        )
    token = activate(recorder)
    try:
        ctx = build_context(request, models=models, media=media, tracer=tracer, tools=tools)
        result = asyncio.run(registry.get(agent_id).run(ctx))
    finally:
        deactivate(token)
    payload = {
        "status": result.status.value,
        "summary": result.summary,
        "clarification": result.clarification.model_dump(mode="json") if result.clarification else None,
        "structured_output": result.structured_output,
    }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    typer.echo(f"trace: {trace_file}", err=True)
    if recorder is not None:
        typer.echo(f"calls: {calls_file}", err=True)
