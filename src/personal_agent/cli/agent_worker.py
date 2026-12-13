"""Version worker entry point: executes one version's agents, nothing else.

Started by ``evaluation.testbench.version_worker.VersionWorker`` with this version's code on
``PYTHONPATH``. Protocol: JSON lines on stdin (requests) / stdout (hello, event, result, error).
Verification and gates never run here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from personal_agent.evaluation.testbench.adapters import HealthAdapter, Recorder
from personal_agent.evaluation.testbench.dataset import (
    Case,
    image_references,
    load_cases,
    resolve_dataset,
)

PROTOCOL = 1


class _Out:
    def __init__(self, stream) -> None:
        self.stream = stream

    def send(self, message: dict) -> None:
        self.stream.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
        self.stream.flush()


class StreamingRecorder(Recorder):
    def __init__(self, out: _Out, request_id: str) -> None:
        super().__init__()
        self.out = out
        self.request_id = request_id

    def add(self, event: dict) -> None:
        super().add(event)
        self.out.send({"type": "event", "id": self.request_id, "event": event})


def build_adapter(agent: str, options: dict):
    thinking = bool(options.get("thinking_enabled", True))
    media_mode = str(options.get("media_mode", "simulated"))
    if agent == "steward":
        from personal_agent.cli.testbench_wiring import steward_adapter

        return steward_adapter(thinking_enabled=thinking, media_mode=media_mode,
                               dataset=str(options.get("dataset") or "cases_v4"))
    from personal_agent.agents.health.model_adapter import TokenlinkHealthClient
    from personal_agent.evaluation.testbench.models import RoleModelClient

    root = Path.cwd()
    config = root / "configs" / "models.yaml"
    media_repo = Path(str(options.get("media_repo") or root))
    refs = {}
    if options.get("dataset"):
        refs = image_references(load_cases(resolve_dataset(media_repo, str(options["dataset"]))))
    return HealthAdapter(
        lambda: TokenlinkHealthClient(config, thinking_enabled=thinking),
        media_mode=media_mode,
        repo=media_repo,
        confirm_policy=str(options.get("confirm_policy", "auto")),
        image_refs=refs,
        vision_factory=lambda: RoleModelClient(config, "sub_agent", thinking_enabled=thinking),
    )


async def serve(agent: str, options: dict, out: _Out) -> None:
    adapter = build_adapter(agent, options)
    out.send({"type": "hello", "protocol": PROTOCOL, "agent": agent, "code_root": str(Path.cwd())})
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks: set[asyncio.Task] = set()

    async def handle(message: dict) -> None:
        request_id = str(message.get("id"))
        try:
            payload = message.get("payload") or {}
            op = message.get("op")
            recorder = StreamingRecorder(out, request_id)
            if op in {"chat_turn", "chat_state", "chat_close"}:
                if not hasattr(adapter, "chat_turn"):
                    raise ValueError("该 Agent 不支持对话")
                session_id = str(payload.get("session_id") or "")[:80]
                if op == "chat_turn":
                    outcome = await adapter.chat_turn(
                        session_id, recorder, text=str(payload.get("text") or ""),
                        answers=payload.get("answers") or None,
                        memory=payload.get("memory") or None,
                        profile=payload.get("profile") or None,
                    )
                    result = {"outcome": outcome.model_dump()}
                elif op == "chat_state":
                    result = {"state": await adapter.chat_state(session_id)}
                else:
                    await adapter.chat_close(session_id)
                    result = {}
                out.send({"type": "result", "id": request_id, "payload": result})
                return
            case = Case.model_validate(payload.get("case") or {})
            if op == "continue_case" and hasattr(adapter, "continue_case"):
                outcome = await adapter.continue_case(case, recorder, payload.get("followup") or {})
            elif op in {"run_case", "continue_case"}:
                outcome = await adapter.run_case(case, recorder)
            else:
                raise ValueError("未知操作")
            out.send({"type": "result", "id": request_id, "payload": {"outcome": outcome.model_dump()}})
        except Exception as exc:  # noqa: BLE001 - report to parent, keep serving
            out.send({"type": "error", "id": request_id, "message": f"{type(exc).__name__}: {str(exc)[:200]}"})

    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            message = json.loads(line)
        except ValueError:
            continue
        task = asyncio.create_task(handle(message))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-worker")
    parser.add_argument("--agent", choices=["steward", "health"], required=True)
    parser.add_argument("--options", default="{}")
    args = parser.parse_args(argv)
    out = _Out(sys.stdout)
    sys.stdout = sys.stderr  # stray prints from agent code must not corrupt the protocol
    asyncio.run(serve(args.agent, json.loads(args.options), out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
