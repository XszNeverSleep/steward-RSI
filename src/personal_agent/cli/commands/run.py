import asyncio
import json
import uuid
from pathlib import Path
from typing import Annotated

import typer

from personal_agent.cli.wiring import TRACE_DIR, build_agent_registry, build_context, build_models
from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.tracing.sinks.jsonl import JsonlSink
from personal_agent.runtime.tracing.tracer import EventTracer

DEFAULT_BUDGET = Budget(max_steps=20, timeout_s=180)


def run_cmd(
    agent_id: str,
    goal: str,
    inputs: Annotated[list[Path] | None, typer.Option("--input", "-i", help="Image/PDF files.")] = None,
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
    models = build_models(media=media)
    registry = build_agent_registry(models=models)
    trace_file = TRACE_DIR / f"{trace_id}.jsonl"
    tracer = EventTracer(trace_id, [JsonlSink(trace_file)], task_id=task_id)
    ctx = build_context(request, models=models, media=media, tracer=tracer)
    result = asyncio.run(registry.get(agent_id).run(ctx))
    payload = {
        "status": result.status.value,
        "summary": result.summary,
        "clarification": result.clarification.model_dump(mode="json") if result.clarification else None,
        "structured_output": result.structured_output,
    }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    typer.echo(f"trace: {trace_file}", err=True)
