"""Run the Agent code of a *specific version* (approved / experimental / candidate) out of process.

Python cannot import two copies of ``personal_agent`` in one process, so a version runs in a
worker started from that version's git worktree (``PYTHONPATH=<worktree>/src``). The worker
only executes the agents and streams events + the raw outcome back over stdio (JSON lines);
the trusted parent keeps verification, summaries, gates and approval.

Security: the worker gets only the model API key variables (agents must call HY4), never the
health encryption key / real data directory; every worker sample uses in-memory stores.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import Future
from pathlib import Path

from personal_agent.evaluation.testbench.adapters import HEALTH_ABILITIES, AgentOutcome, Recorder
from personal_agent.evaluation.testbench.dataset import Case

PROTOCOL = 1
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
WORKER_MODULE = "personal_agent.cli.agent_worker"
REQUEST_TIMEOUT_S = 900


class WorkerError(RuntimeError):
    pass


def worker_env(code_root: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith("TOKENLINK")})
    env["PYTHONPATH"] = str(code_root / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PA_MODEL_LOG"] = "0"
    return env


class VersionWorker:
    """One long-lived worker process per (version, agent, run options)."""

    def __init__(self, code_root: Path, *, agent: str, options: dict) -> None:
        self.code_root = code_root
        self.agent = agent
        self.options = options
        self._proc: subprocess.Popen | None = None
        self._pending: dict[str, tuple[Future, Recorder | None]] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self.hello: dict | None = None

    def _start(self) -> None:
        cmd = [sys.executable, "-m", WORKER_MODULE, "--agent", self.agent,
               "--options", json.dumps(self.options)]
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.code_root),
            env=worker_env(self.code_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        threading.Thread(target=self._reader, daemon=True, name="version-worker-reader").start()

    def _ensure(self) -> None:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._fail_all("版本工作进程已退出")
                self._start()

    def _fail_all(self, message: str) -> None:
        for fut, _rec in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(WorkerError(message))
        self._pending.clear()

    def _reader(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                self.hello = msg
                continue
            entry = self._pending.get(str(msg.get("id")))
            if entry is None:
                continue
            fut, recorder = entry
            if kind == "event" and recorder is not None:
                recorder.add(msg.get("event") or {})
            elif kind == "result":
                self._pending.pop(str(msg["id"]), None)
                if not fut.done():
                    fut.set_result(msg.get("payload") or {})
            elif kind == "error":
                self._pending.pop(str(msg["id"]), None)
                if not fut.done():
                    fut.set_exception(WorkerError(str(msg.get("message", "worker error"))[:300]))
        with self._lock:
            self._fail_all("版本工作进程已退出")

    async def call(self, op: str, payload: dict, recorder: Recorder | None = None) -> dict:
        self._ensure()
        request_id = uuid.uuid4().hex
        fut: Future = Future()
        self._pending[request_id] = (fut, recorder)
        line = json.dumps({"id": request_id, "op": op, "payload": payload}, ensure_ascii=False)
        try:
            with self._write_lock:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._pending.pop(request_id, None)
            raise WorkerError("无法写入版本工作进程") from exc
        return await asyncio.wait_for(asyncio.wrap_future(fut), REQUEST_TIMEOUT_S)

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.stdin.close()  # type: ignore[union-attr]
                    self._proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    self._proc.kill()
            self._fail_all("版本工作进程已关闭")


class VersionWorkerAdapter:
    """AgentAdapter that delegates execution of one version's code to a ``VersionWorker``."""

    def __init__(self, worker: VersionWorker, *, agent: str, version_id: str) -> None:
        self.worker = worker
        self.agent_id = agent
        self.version_id = version_id
        self.code_root = worker.code_root

    def supports(self, case: Case) -> bool:
        return True if self.agent_id == "steward" else case.ability in HEALTH_ABILITIES

    async def _run(self, op: str, payload: dict, recorder: Recorder) -> AgentOutcome:
        try:
            result = await self.worker.call(op, payload, recorder)
        except (WorkerError, TimeoutError) as exc:
            recorder.add({"type": "error", "kind": "infra", "message": str(exc)[:200]})
            return AgentOutcome(error_kind="infra", error=f"版本工作进程：{str(exc)[:200]}")
        return AgentOutcome.model_validate(result.get("outcome") or {})

    async def run_case(self, case: Case, recorder: Recorder) -> AgentOutcome:
        return await self._run("run_case", {"case": case.model_dump()}, recorder)

    async def continue_case(self, case: Case, recorder: Recorder, followup: dict) -> AgentOutcome:
        return await self._run(
            "continue_case", {"case": case.model_dump(), "followup": followup}, recorder
        )

    async def chat_turn(self, session_id: str, recorder: Recorder, *, text: str = "",
                        answers: dict | None = None, memory: dict | None = None,
                        profile: dict | None = None) -> AgentOutcome:
        return await self._run(
            "chat_turn",
            {"session_id": session_id, "text": text, "answers": answers,
             "memory": memory, "profile": profile},
            recorder,
        )

    async def chat_state(self, session_id: str) -> dict:
        try:
            result = await self.worker.call("chat_state", {"session_id": session_id})
        except (WorkerError, TimeoutError):
            return {}
        return result.get("state") or {}

    async def chat_close(self, session_id: str) -> None:
        try:
            await self.worker.call("chat_close", {"session_id": session_id})
        except (WorkerError, TimeoutError):
            return


class WorkerPool:
    """Long-lived workers keyed by (version, agent, options); closed on server shutdown."""

    def __init__(self, code_root_for) -> None:
        self.code_root_for = code_root_for
        self._workers: dict[str, VersionWorker] = {}
        self._lock = threading.Lock()

    def adapter(self, version_id: str, *, agent: str, options: dict) -> VersionWorkerAdapter:
        key = json.dumps([version_id, agent, options], sort_keys=True)
        with self._lock:
            worker = self._workers.get(key)
            if worker is None:
                worker = VersionWorker(self.code_root_for(version_id), agent=agent, options=options)
                self._workers[key] = worker
        return VersionWorkerAdapter(worker, agent=agent, version_id=version_id)

    def close(self) -> None:
        with self._lock:
            for worker in self._workers.values():
                worker.close()
            self._workers.clear()
