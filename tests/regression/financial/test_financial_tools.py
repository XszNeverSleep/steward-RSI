"""Tool executor: retries, per-turn call cap and failure logs."""

from __future__ import annotations

import logging

import pytest

from personal_agent.agents.financial.tools.executor import RetryingToolExecutor


class Flaky:
    def __init__(self, fails: int, *, mode: str = "raise") -> None:
        self.fails = fails
        self.mode = mode
        self.calls = 0

    def __call__(self, **_: object) -> dict:
        self.calls += 1
        if self.calls <= self.fails:
            if self.mode == "raise":
                raise ConnectionError("upstream 502")
            return {"rows": []}
        return {"rows": [[1, 2, 3]], "source": "live"}


async def _sleep(_: float) -> None:
    return None


def _executor(tools: dict | None = None, **kwargs: object) -> RetryingToolExecutor:
    kwargs.setdefault("sleep", _sleep)
    return RetryingToolExecutor(tools or {}, **kwargs)  # type: ignore[arg-type]


async def test_retries_transient_error_then_succeeds():
    flaky = Flaky(fails=2)
    executor = _executor({"demo": flaky}, max_attempts=3)
    result = await executor.call("demo", {})
    assert result.ok and result.output["rows"] == [[1, 2, 3]]
    assert flaky.calls == 3
    assert executor.stats() == {"calls": 1, "retries": 2, "failures": 0, "max_calls": 40}


async def test_gives_up_after_max_attempts():
    flaky = Flaky(fails=99)
    executor = _executor({"demo": flaky}, max_attempts=2)
    result = await executor.call("demo", {})
    assert not result.ok
    assert result.issue.code == "tool_execution_failed" and result.issue.retryable
    assert "upstream 502" in result.issue.message
    assert flaky.calls == 2
    assert executor.stats()["failures"] == 1


async def test_empty_result_is_retried():
    flaky = Flaky(fails=1, mode="empty")
    executor = _executor({"demo": flaky}, max_attempts=2)
    assert (await executor.call("demo", {})).ok
    assert flaky.calls == 2


async def test_unknown_tool_is_not_retried():
    executor = _executor()
    result = await executor.call("missing", {})
    assert not result.ok and result.issue.code == "tool_not_permitted"
    assert executor.stats()["calls"] == 0


async def test_per_turn_call_cap():
    executor = _executor({"demo": lambda: {"ok": True}}, max_calls=2)
    assert (await executor.call("demo", {})).ok
    assert (await executor.call("demo", {})).ok
    blocked = await executor.call("demo", {})
    assert not blocked.ok and "tool call limit reached (2 per turn)" in blocked.issue.message
    executor.reset_turn()
    assert (await executor.call("demo", {})).ok


async def test_events_and_logs_cover_every_attempt(caplog):
    events: list[dict] = []
    flaky = Flaky(fails=1)
    executor = _executor({"demo": flaky}, max_attempts=2)
    executor.bind(events.append)
    with caplog.at_level(logging.WARNING, logger="personal_agent.agents.financial.tools.executor"):
        await executor.call("demo", {"instrument_id": "csi300"})

    kinds = [(e["event_type"], e["payload"]["attempt"]) for e in events]
    assert kinds == [("tool_call", 1), ("tool_retry", 1), ("tool_call", 2), ("tool_result", 2)]
    assert events[1]["payload"]["backoff_s"] == 0.5
    assert "attempt 1/2 failed" in caplog.text


async def test_failure_event_is_emitted_when_exhausted():
    events: list[dict] = []
    executor = _executor({"demo": Flaky(fails=9)}, max_attempts=1)
    executor.bind(events.append)
    await executor.call("demo", {})
    assert events[-1]["event_type"] == "tool_result"
    assert events[-1]["payload"]["status"] == "failed"


@pytest.mark.parametrize("attempts", [0, 1])
async def test_max_attempts_floor(attempts):
    flaky = Flaky(fails=0)
    executor = _executor({"demo": flaky}, max_attempts=attempts)
    assert executor.max_attempts >= 1
    assert (await executor.call("demo", {})).ok


@pytest.mark.parametrize(
    ("exc", "empty", "fault"),
    [
        (ConnectionError("502"), False, "infra_or_api_error"),
        (TimeoutError("slow"), False, "infra_or_api_error"),
        (ValueError("bad payload"), False, "tool_execution_error"),
        (KeyError("rows"), False, "tool_argument_error"),
        (None, True, "tool_execution_error"),
    ],
)
def test_classify_fault(exc, empty, fault):
    from personal_agent.agents.financial.tools.executor import classify_fault

    assert classify_fault(exc, empty=empty) == fault


async def test_audit_records_failures_for_verifier():
    executor = _executor({"demo": Flaky(fails=9)}, max_attempts=2)
    await executor.call("demo", {})
    await executor.call("missing", {})
    assert [(a["tool"], a["fault"], a["attempts"], a["retryable"]) for a in executor.audit] == [
        ("demo", "infra_or_api_error", 2, True),
        ("missing", "tool_selection_error", 0, False),
    ]
    executor.reset_turn()
    assert executor.audit == []


async def test_tool_events_carry_fault_fields():
    events: list[dict] = []
    executor = _executor({"demo": Flaky(fails=1)}, max_attempts=2)
    executor.bind(events.append)
    await executor.call("demo", {})
    retry = next(e for e in events if e["event_type"] == "tool_retry")
    assert retry["payload"]["fault"] == "infra_or_api_error"
    assert retry["payload"]["error_type"] == "ConnectionError"
    assert retry["payload"]["call_index"] == 1
