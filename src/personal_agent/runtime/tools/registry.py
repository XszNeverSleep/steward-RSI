from collections.abc import Callable
from typing import Any

from personal_agent.contracts.capability import ToolSpec


class ToolRegistry:
    def register(self, spec: ToolSpec, fn: Callable[..., Any]) -> None: ...

    def discover(self, package: str) -> None:
        """Import <package>.tools and collect @tool-decorated callables."""

    def get(self, tool_id: str) -> ToolSpec: ...

    def list(self, owner_agent: str | None = None) -> list[ToolSpec]: ...
