import json
from datetime import datetime

from personal_agent.contracts.trace import TraceEvent
from personal_agent.runtime.tracing.sinks.jsonl import JsonlSink


def test_jsonl_sink_appends_redacted_events(tmp_path):
    path = tmp_path / "trace.jsonl"
    sink = JsonlSink(path)
    event = TraceEvent(
        event_id="e1",
        trace_id="t",
        span_id="s1",
        event_type="model_response",
        timestamp=datetime.now(),
        model_or_tool="手机号 13812345678",
    )
    sink.write(event, {"note": "手机号 13812345678", "status": "ok"})
    sink.write(event)

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["model_or_tool"] == "手机号 138****5678"
    assert lines[0]["event_type"] == "model_response"
    # identifiers stay intact so a trace can still be joined; payloads are kept and masked
    assert lines[0]["trace_id"] == "t" and lines[0]["event_id"] == "e1"
    assert lines[0]["payload"]["status"] == "ok"
    assert lines[0]["payload"]["note"] == "手机号 138****5678"
    assert "payload" not in lines[1]
