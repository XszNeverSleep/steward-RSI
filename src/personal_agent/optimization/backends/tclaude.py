"""tclaude backend: Claude Code (headless, ``tclaude -p``) driven by HY4 edits the candidate worktree.

The agent may only Read/Grep/Glob/Edit/Write inside the worktree: no shell, no network, no MCP,
no subagents. Forbidden scope paths are denied for writing and dataset/artifact/secret paths for
reading. Every model call must be HY4; a run that reports usage from any other model is rejected.
The worktree's git diff, not the agent's claims, is what the guards and tests then judge.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.evaluation.gitops import git
from personal_agent.evaluation.testbench.models import ModelUnavailable
from personal_agent.optimization.backends.base import BackendRun
from personal_agent.runtime.prompts import render_prompt

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"
HY4_MODEL = "claude-hy4[1m]"
ALLOWED_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write"]
DISALLOWED_TOOLS = ["Bash", "WebFetch", "WebSearch", "Task", "NotebookEdit"]
# Never readable by the coding agent, whatever the scope says.
HIDDEN = ["benchmarks/**", "data/**", "artifacts/**", ".env", ".env.*"]
SCRUBBED_PREFIXES = ("TOKENLINK", "HEALTH_", "PA_HELDOUT", "OPENAI")

Runner = Callable[[list[str], str, Path, dict[str, str]], Awaitable[tuple[int, str, str]]]


async def run_process(cmd: list[str], stdin: str, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    # Own process group: `tclaude` is a shell/node wrapper that spawns the real CLI, so killing
    # only the direct child leaves the grandchild holding stdout and communicate() never returns.
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await proc.communicate(stdin.encode())
    except BaseException:  # cancelled by the optimizer's timeout: never leave the agent running
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def parse_json(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if not 0 <= start < end:
        raise ValueError("Optimizer 未返回 JSON")
    payload = json.loads(text[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("Optimizer 返回的不是对象")  # noqa: TRY004 - treated as model output error
    return payload


def permission_settings(spec: OptimizationSpec) -> str:
    deny = [f"{tool}(./{path})" for path in HIDDEN for tool in ("Read", "Grep", "Glob", "Edit", "Write")]
    deny += [f"{tool}(./{path})" for path in spec.forbidden_paths for tool in ("Edit", "Write")]
    return json.dumps({"permissions": {"deny": sorted(set(deny))}})


def agent_env() -> dict[str, str]:
    """No project model keys or health data reach the agent; tclaude uses its own login."""
    return {k: v for k, v in os.environ.items() if not k.startswith(SCRUBBED_PREFIXES)}


class TClaudeBackend:
    name = "tclaude"

    def __init__(self, *, command: str = "tclaude", model: str = HY4_MODEL, runner: Runner = run_process) -> None:
        self.command = command
        self.model = model
        self.runner = runner
        self.last: dict[str, Any] = {}

    def command_line(self, spec: OptimizationSpec) -> list[str]:
        return [
            self.command, "-p", "--model", self.model, "--output-format", "json",
            "--permission-mode", "acceptEdits",
            "--allowedTools", *ALLOWED_TOOLS, "--disallowedTools", *DISALLOWED_TOOLS,
            "--settings", permission_settings(spec),
            "--strict-mcp-config", "--no-session-persistence",
        ]

    def brief(self, spec: OptimizationSpec, evidence: dict, files: list[str]) -> str:
        payload = {"spec": spec.model_dump(exclude={"evidence_span_ids"}), "evidence": evidence,
                   "suggested_files": files}
        return render_prompt(PROMPT_DIR, "tclaude.md") + "\n任务数据（JSON）：\n" + json.dumps(payload, ensure_ascii=False)

    async def apply(
        self, spec: OptimizationSpec, workdir: Path, *, evidence: dict | None = None,
        files: list[str] | None = None, max_input_bytes: int = 48_000,
    ) -> BackendRun:
        brief = self.brief(spec, evidence or {}, list(files or []))
        self.last = {"request_bytes": len(brief.encode()), "model_called": False, "files": list(files or [])}
        if self.last["request_bytes"] > max_input_bytes:
            self.last["errors"] = ["证据包超过输入预算"]
            return BackendRun(ok=False, summary=self.last["errors"][0])
        # A previous attempt may have been cancelled mid-edit; always start from the baseline.
        git(workdir, "reset", "--quiet", "--hard")
        git(workdir, "clean", "--quiet", "-fd")
        started = time.perf_counter()
        self.last["model_called"] = True
        try:
            code, out, err = await self.runner(self.command_line(spec), brief, workdir, agent_env())
        finally:
            self.last["seconds"] = round(time.perf_counter() - started, 2)
        try:
            result = json.loads(out)
        except json.JSONDecodeError:
            raise ModelUnavailable(f"tclaude 退出码 {code}：{(err or out)[-300:]}") from None
        models = sorted(result.get("modelUsage") or {})
        self.last["usage"] = {"cost_usd": result.get("total_cost_usd"), "turns": result.get("num_turns"),
                              "models": models, "denials": len(result.get("permission_denials") or [])}
        if code or result.get("is_error"):
            raise ModelUnavailable(f"tclaude 失败：{str(result.get('result') or err)[-300:]}")
        changed = [p for p in git(workdir, "status", "--porcelain", "--untracked-files=all").splitlines() if p]
        self.last["applied"] = [{"path": line[3:].strip('"')} for line in changed]
        if any(m != self.model for m in models):
            self.last["errors"] = [f"Optimizer 必须只用 HY4，实际用了：{', '.join(models)}"]
            return BackendRun(ok=False, summary=self.last["errors"][0])
        try:
            proposal = parse_json(str(result.get("result") or ""))
        except ValueError:
            proposal = {}
        self.last |= {
            "hypothesis": str(proposal.get("hypothesis", ""))[:600],
            "expected_effect": str(proposal.get("expected_effect", ""))[:400],
            "risks": [str(r)[:200] for r in proposal.get("risks") or []][:10],
            "memory_policy_change": str(proposal.get("memory_policy_change", ""))[:600],
            "claimed_edits": [
                {"path": str(e.get("path", "")), "reason": str(e.get("reason", ""))[:200]}
                for e in proposal.get("claimed_edits") or [] if isinstance(e, dict)
            ][:40],
            "errors": [] if proposal else ["tclaude 最终回复不是约定的 JSON"],
        }
        return BackendRun(
            ok=bool(changed) and bool(proposal),
            summary=self.last["hypothesis"] or ("无可应用的修改" if not changed else ""),
        )
