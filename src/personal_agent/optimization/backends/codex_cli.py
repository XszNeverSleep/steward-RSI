from pathlib import Path

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.optimization.backends.base import BackendRun


class CodexCliBackend:
    """`codex exec` non-interactive. Runs with no project secrets in its environment."""

    name = "codex_cli"

    async def apply(self, spec: OptimizationSpec, workdir: Path) -> BackendRun:
        raise NotImplementedError
