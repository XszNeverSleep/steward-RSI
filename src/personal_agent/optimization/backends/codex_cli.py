from pathlib import Path

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.optimization.backends.base import BackendRun


class CodexCliBackend:
    """`codex exec` non-interactive. Runs with no project secrets in its environment.

    Not used: the RSI loop is bound to HY4 (see ``hy4_patch.HY4PatchBackend``); a different coding
    model would contradict that decision. Kept as an explicit, disabled extension point.
    """

    name = "codex_cli"

    async def apply(self, spec: OptimizationSpec, workdir: Path) -> BackendRun:
        return BackendRun(ok=False, summary="codex_cli 后端未启用：Optimizer 固定使用 HY4")
