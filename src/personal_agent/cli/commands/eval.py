from typing import Annotated

import typer


def eval_cmd(suite: str, version: Annotated[str, typer.Option("--version")] = "HEAD") -> None:
    """Run a benchmark/regression suite against a git ref."""
    raise NotImplementedError
