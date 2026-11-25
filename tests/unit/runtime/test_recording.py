import json
from pathlib import Path

import pytest

from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse
from personal_agent.runtime.models.recording import (
    JsonlCallRecorder,
    RecordingModelClient,
    deactivate,
    logging_enabled,
    summarize,
)


class EchoClient:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.requests = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return ModelResponse(
            content="给 13812345678 出方案，月收入 20000 元。",
            model="hy4",
            usage=Usage(input_tokens=10, output_tokens=5),
        )


def _request(text: str = "月收入 2 万，电话 13812345678") -> ModelRequest:
    return ModelRequest(
        role="steward",
        messages=[Message(role="system", content="你是助理"), Message(role="user", content=text)],
        response_format={"type": "json_object"},
        params={"temperature": 0.2},
    )


@pytest.mark.asyncio
async def test_recording_wraps_prompt_and_response(tmp_path):
    path = tmp_path / "calls.jsonl"
    recorder = JsonlCallRecorder(path, trace_id="trace")
    client = RecordingModelClient(EchoClient(), recorder)

    await client.complete(_request())
    entry = json.loads(path.read_text().splitlines()[0])

    assert entry["type"] == "model_call" and entry["trace_id"] == "trace"
    assert entry["request"]["messages"][1]["content"] == "月收入 2 万，电话 138****5678"
    assert "月收入 20000 元" in entry["response"]["content"]  # amounts stay for the Verifier
    assert "13812345678" not in path.read_text()
    assert entry["usage"]["input_tokens"] == 10 and entry["latency_ms"] is not None


@pytest.mark.asyncio
async def test_recording_keeps_errors_and_reraises(tmp_path):
    path = tmp_path / "calls.jsonl"
    recorder = JsonlCallRecorder(path, trace_id="trace")
    client = RecordingModelClient(EchoClient(error=RuntimeError("boom")), recorder)

    with pytest.raises(RuntimeError):
        await client.complete(_request())
    entry = json.loads(path.read_text().splitlines()[0])
    assert entry["error"].startswith("RuntimeError: boom")
    assert entry["response"] is None


def test_tool_output_is_summarized_and_masked(tmp_path):
    path = tmp_path / "calls.jsonl"
    recorder = JsonlCallRecorder(path, trace_id="trace")
    rows = [[f"2026-01-{i:02d}", i, i + 1, i - 1] for i in range(1, 21)]
    recorder.record_tool("tool_result", {"tool": "history", "output": {"rows": rows}, "phone": "13812345678"}, agent="financial")

    entry = json.loads(path.read_text().splitlines()[0])
    output = entry["payload"]["output"]["rows"]
    assert output["count"] == 20 and len(output["first"]) == 3 and len(output["last"]) == 3
    assert entry["payload"]["phone"] == "138****5678"
    assert entry["agent"] == "financial"


def test_summarize_handles_scalars_and_short_lists():
    assert summarize("x") == "x"
    assert summarize([1, 2, 3]) == [1, 2, 3]
    assert summarize({"a": 1}) == {"a": 1}


def test_env_flag_controls_recording(monkeypatch):
    monkeypatch.delenv("PA_RECORD_MODELS", raising=False)
    assert logging_enabled()
    monkeypatch.setenv("PA_RECORD_MODELS", "0")
    assert not logging_enabled()
    monkeypatch.setenv("PA_RECORD_MODELS", "yes")
    assert logging_enabled()


def test_contextvar_activation_round_trips(tmp_path):
    from personal_agent.runtime.models.recording import activate, current_recorder

    recorder = JsonlCallRecorder(Path(tmp_path) / "c.jsonl", trace_id="t")
    token = activate(recorder)
    try:
        assert current_recorder() is recorder
    finally:
        deactivate(token)
    assert current_recorder() is None
