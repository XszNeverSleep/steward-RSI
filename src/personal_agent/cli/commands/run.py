from pathlib import Path
from typing import Annotated

import typer


def run_cmd(
    agent_id: str,
    goal: str,
    inputs: Annotated[list[Path] | None, typer.Option("--input", "-i", help="Image/PDF files.")] = None,
) -> None:
    """Run a task on financial | health | steward."""
    raise NotImplementedError
