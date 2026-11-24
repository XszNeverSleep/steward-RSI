"""Fakes and fixtures for financial regression tests."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

import pytest

from personal_agent.contracts.agent import AgentRequest, Usage
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import ModelRequest, ModelResponse
from personal_agent.runtime.policies.policy import Policy

CAPABILITY_ID = "financial.health_diagnosis"


class FakeTracer:
    def __init__(self) -> None:
        self.spans: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        agent_id: str | None = None,
        capability_id: str | None = None,
        stage: str | None = None,
    ):
        span_id = f"span-{len(self.spans) + 1}"
        self.spans.append(
            {
                "name": name,
                "span_id": span_id,
                "stage": stage,
                "agent_id": agent_id,
                "capability_id": capability_id,
            }
        )
        yield span_id

    def emit(self, event_type: Any, payload: Any = None, **fields: Any) -> None:
        self.events.append(
            {
                "event_type": getattr(event_type, "value", event_type),
                "payload": payload,
                **fields,
            }
        )


class FakeBudget:
    def __init__(self, exhausted: bool = False) -> None:
        self._exhausted = exhausted
        self.charged: list[Usage] = []

    def charge(self, usage: Usage) -> None:
        self.charged.append(usage)

    def remaining(self) -> None:
        return None

    def carve(self, child: Any) -> FakeBudget:
        return self

    def exhausted(self) -> bool:
        return self._exhausted


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool_id: str, args: dict[str, Any]) -> None:
        self.calls.append((tool_id, args))
        raise AssertionError("financial calculation agents must not call tools")


class ScriptedModelClient:
    def __init__(
        self,
        *,
        extract_responses: list[str] | None = None,
        explain_responses: list[str] | None = None,
        raise_on: str | None = None,
    ) -> None:
        self.extract_responses = list(extract_responses or [])
        self.explain_responses = list(explain_responses or [])
        self.raise_on = raise_on
        self.calls: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        is_extract = request.response_format == {"type": "json_object"}
        purpose = "extract" if is_extract else "explain"
        if self.raise_on == purpose:
            raise RuntimeError("scripted model error")
        if is_extract:
            if not self.extract_responses:
                raise AssertionError("unexpected extract call")
            content = self.extract_responses.pop(0)
        else:
            if not self.explain_responses:
                raise AssertionError("unexpected explain call")
            content = self.explain_responses.pop(0)
        return ModelResponse(
            content=content,
            usage=Usage(input_tokens=10, output_tokens=5, model_calls=1),
            model="hy4-flash",
            finish_reason="stop",
        )


def make_request(
    goal: str = "",
    *,
    constraints: dict[str, Any] | None = None,
    capability_id: str | None = CAPABILITY_ID,
    inputs: list[Any] | None = None,
) -> AgentRequest:
    return AgentRequest(
        task_id="task-1",
        trace_id="trace-1",
        invocation_id="inv-1",
        capability_id=capability_id,
        goal=goal,
        constraints=constraints or {},
        inputs=inputs or [],
    )


def make_ctx(
    request: AgentRequest,
    *,
    model: ScriptedModelClient | None = None,
    tracer: FakeTracer | None = None,
    budget: FakeBudget | None = None,
    tools: FakeTools | None = None,
    media: Any = None,
) -> ExecutionContext:
    return ExecutionContext(
        request=request,
        models=model or ScriptedModelClient(),
        tools=tools or FakeTools(),
        tracer=tracer or FakeTracer(),
        budget=budget or FakeBudget(),
        media=media,
        profiles=None,
        policy=Policy(
            max_steps=20,
            max_model_retries=2,
            max_tool_retries=1,
            default_timeout_s=120,
            max_cost_usd_per_task=1.0,
        ),
    )


def extraction_json(
    *,
    intent: str = "data_update",
    set_values: dict[str, float] | None = None,
    add_values: dict[str, float] | None = None,
    income_range: dict[str, float] | None = None,
    no_debt: bool | None = None,
) -> str:
    return json.dumps(
        {
            "intent": intent,
            "set_values": set_values or {},
            "add_values": add_values or {},
            "clear_values": [],
            "income_range": income_range,
            "no_debt": no_debt,
            "notes": [],
        },
        ensure_ascii=False,
    )


@pytest.fixture
def request_factory():
    return make_request


@pytest.fixture
def ctx_factory():
    return make_ctx


@pytest.fixture
def model_factory():
    return ScriptedModelClient


@pytest.fixture
def budget_factory():
    return FakeBudget


@pytest.fixture
def extract_json():
    return extraction_json
