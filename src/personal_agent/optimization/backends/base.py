from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from personal_agent.contracts.optimization import OptimizationSpec


class BackendRun(BaseModel):
    ok: bool
    log_ref: str | None = None
    summary: str = ""


class CodingBackend(Protocol):
    """Coding agent that edits a candidate worktree (tclaude on HY4; Codex CLI reserved)."""

    name: str

    async def apply(self, spec: OptimizationSpec, workdir: Path) -> BackendRun: ...
