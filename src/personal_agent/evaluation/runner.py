from typing import Protocol

from pydantic import BaseModel


class SuiteResult(BaseModel):
    suite_id: str
    version: str
    manifest_id: str
    metrics: dict[str, float]
    case_results: list[dict]


class EvaluationRunner(Protocol):
    async def run(self, suite_id: str, version: str) -> SuiteResult:
        """`version` is a git ref/worktree; runs in a process without unrelated secrets."""
        ...
