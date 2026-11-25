"""Tool execution for the financial agent: retries, a per-turn call cap and failure logs.

Runtime's ToolExecutor is still a stub, so this is the financial-side executor. It keeps
tool failures out of the agent's control flow (they become ToolResult(ok=False)) and makes
every attempt visible in the trace and in the logger.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from personal_agent.agents.financial.tools.market import TOOLS
from personal_agent.contracts.errors import ErrorCode, Issue
from personal_agent.runtime.models.recording import summarize
from personal_agent.runtime.tools.executor import ToolResult

logger = logging.getLogger(__name__)

# Fault tags align with docs/PRD.md §Verifier attribution (verification.taxonomy).
FAULT_TOOL_EXECUTION = "tool_execution_error"
FAULT_INFRA = "infra_or_api_error"
FAULT_TOOL_ARGUMENT = "tool_argument_error"
FAULT_TOOL_SELECTION = "tool_selection_error"
INFRA_EXCEPTIONS = (ConnectionError, TimeoutError, OSError)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_CALLS = 40
BACKOFF_BASE_S = 0.5
BACKOFF_CAP_S = 4.0

EventSink = Callable[[dict[str, Any]], None]
Sleep = Callable[[float], Awaitable[None]]


class ToolBudgetExceeded(RuntimeError):
    """Raised internally when a turn asks for more tool calls than allowed."""


def classify_fault(exc: BaseException | None, *, empty: bool = False) -> str:
    """Map a tool failure to a Verifier failure tag (PRD attribution taxonomy)."""
    if exc is None:
        return FAULT_TOOL_EXECUTION  # empty payload: upstream returned nothing usable
    if isinstance(exc, INFRA_EXCEPTIONS):
        return FAULT_INFRA
    if isinstance(exc, (TypeError, KeyError)):
        return FAULT_TOOL_ARGUMENT
    return FAULT_TOOL_EXECUTION


def _empty(output: Any) -> bool:
    """A tool may return "no data" instead of raising; treat that as a retryable failure."""
    if output is None or output == {} or output == []:
        return True
    return isinstance(output, dict) and "rows" in output and not output["rows"]


class RetryingToolExecutor:
    """Implements the runtime ToolExecutor protocol over a plain tool dict.

    - retries transient failures (exceptions and empty results) up to `max_attempts`;
    - refuses further calls once `max_calls` is reached for the turn (F7 global ranking
      needs ~30 instrument fetches, so the default is 40);
    - emits `tool_call` / `tool_result` / `tool_retry` events and logs every failure.
    """

    def __init__(
        self,
        tools: dict[str, Any] | None = None,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        max_calls: int = DEFAULT_MAX_CALLS,
        backoff_s: float = BACKOFF_BASE_S,
        retry_on_empty: bool = True,
        sleep: Sleep | None = None,
    ) -> None:
        self.tools = dict(tools if tools is not None else TOOLS)
        self.max_attempts = max(1, max_attempts)
        self.max_calls = max(1, max_calls)
        self.backoff_s = backoff_s
        self.retry_on_empty = retry_on_empty
        self._sleep = sleep or asyncio.sleep
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.calls_this_turn = 0
        self.retries_this_turn = 0
        self.failures_this_turn = 0
        self._sink: EventSink | None = None
        self.audit: list[dict[str, Any]] = []

    # -- turn-scoped wiring -------------------------------------------------

    def bind(self, sink: EventSink | None) -> None:
        """Attach a per-turn event sink (the dev console / tracer)."""
        self._sink = sink

    def reset_turn(self) -> None:
        self.calls_this_turn = 0
        self.retries_this_turn = 0
        self.failures_this_turn = 0
        self.audit = []

    def stats(self) -> dict[str, int]:
        return {
            "calls": self.calls_this_turn,
            "retries": self.retries_this_turn,
            "failures": self.failures_this_turn,
            "max_calls": self.max_calls,
        }

    def _record(self, tool_id: str, attempts: int, fault: str, error: str, retryable: bool) -> None:
        """Structured failure record for the Verifier (in addition to the trace events)."""
        self.audit.append(
            {
                "tool": tool_id,
                "attempts": attempts,
                "fault": fault,
                "error": error,
                "retryable": retryable,
                "at": time.time(),
            }
        )

    def _notify(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._sink is not None:
            try:
                self._sink({"type": "event", "event_type": event_type, "payload": payload, "ts": time.time()})
            except Exception:
                logger.debug("tool event sink failed", exc_info=True)

    # -- execution ----------------------------------------------------------

    async def call(self, tool_id: str, args: dict[str, Any]) -> ToolResult:
        if self.calls_this_turn >= self.max_calls:
            message = f"tool call limit reached ({self.max_calls} per turn)"
            logger.warning("tool %s refused: %s", tool_id, message)
            self._record(tool_id, 0, FAULT_TOOL_EXECUTION, message, False)
            self._notify(
                "tool_result",
                {
                    "tool": tool_id,
                    "attempt": 0,
                    "status": "blocked",
                    "error": message,
                    "error_type": "ToolCallLimit",
                    "fault": FAULT_TOOL_EXECUTION,
                    "retryable": False,
                },
            )
            return ToolResult(ok=False, issue=Issue(code=ErrorCode.TOOL_NOT_PERMITTED, message=message), span_id="tool")

        tool = self.tools.get(tool_id)
        if tool is None:
            message = f"unknown tool: {tool_id}"
            logger.error("tool %s failed: %s", tool_id, message)
            self._record(tool_id, 0, FAULT_TOOL_SELECTION, message, False)
            self._notify(
                "tool_result",
                {
                    "tool": tool_id,
                    "attempt": 0,
                    "status": "failed",
                    "error": message,
                    "error_type": "UnknownTool",
                    "fault": FAULT_TOOL_SELECTION,
                    "retryable": False,
                },
            )
            return ToolResult(ok=False, issue=Issue(code=ErrorCode.TOOL_NOT_PERMITTED, message=message), span_id="tool")

        self.calls_this_turn += 1
        call_index = self.calls_this_turn
        self.calls.append((tool_id, args))
        last_error, last_exc = "no attempt", None
        for attempt in range(1, self.max_attempts + 1):
            self._notify(
                "tool_call",
                {
                    "tool": tool_id,
                    "call_index": call_index,
                    "attempt": attempt,
                    "max_attempts": self.max_attempts,
                    "args": args,
                },
            )
            started = time.perf_counter()
            exc: BaseException | None = None
            try:
                output = await tool(**args) if inspect.iscoroutinefunction(tool) else await asyncio.to_thread(tool, **args)
                error = "empty result" if self.retry_on_empty and _empty(output) else None
            except Exception as caught:  # noqa: BLE001 - retried here, reported to the agent as ok=False
                exc = caught
                output, error = None, f"{type(caught).__name__}: {caught}"
            latency_ms = round((time.perf_counter() - started) * 1000, 1)

            if error is None:
                self._notify(
                    "tool_result",
                    {
                        "tool": tool_id,
                        "call_index": call_index,
                        "attempt": attempt,
                        "status": "ok",
                        "latency_ms": latency_ms,
                        "output": summarize(output),
                    },
                )
                return ToolResult(ok=True, output=output, span_id="tool")

            last_error = error
            last_exc = exc
            fault = classify_fault(exc)
            logger.warning("tool %s attempt %d/%d failed (%s): %s", tool_id, attempt, self.max_attempts, fault, error)
            if attempt < self.max_attempts:
                self.retries_this_turn += 1
                delay = min(self.backoff_s * 2 ** (attempt - 1), BACKOFF_CAP_S)
                self._notify(
                    "tool_retry",
                    {
                        "tool": tool_id,
                        "call_index": call_index,
                        "attempt": attempt,
                        "error": error,
                        "error_type": type(exc).__name__ if exc else "EmptyResult",
                        "fault": fault,
                        "backoff_s": round(delay, 2),
                    },
                )
                await self._sleep(delay)

        self.failures_this_turn += 1
        fault = classify_fault(last_exc)
        self._record(tool_id, self.max_attempts, fault, last_error, True)
        self._notify(
            "tool_result",
            {
                "tool": tool_id,
                "call_index": call_index,
                "attempt": self.max_attempts,
                "max_attempts": self.max_attempts,
                "status": "failed",
                "error": last_error,
                "error_type": type(last_exc).__name__ if last_exc else "EmptyResult",
                "fault": fault,
                "retryable": True,
            },
        )
        logger.error("tool %s gave up after %d attempts: %s", tool_id, self.max_attempts, last_error)
        return ToolResult(
            ok=False,
            issue=Issue(code=ErrorCode.TOOL_EXECUTION_FAILED, message=last_error, retryable=True),
            span_id="tool",
        )
