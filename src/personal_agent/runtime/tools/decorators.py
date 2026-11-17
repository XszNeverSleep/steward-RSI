"""`@tool(...)` declares a domain tool; agents own tools, runtime owns execution."""

from collections.abc import Callable
from typing import Any


def tool(
    tool_id: str,
    *,
    description: str,
    accepts_mime: list[str] | None = None,
    produces_mime: list[str] | None = None,
    side_effects: bool = False,
    timeout_s: float | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]: ...
