"""LLM Judge (model role `judge`). Rubrics live in judge/rubrics/*.yaml and may require raw media."""

from typing import Protocol


class Judge(Protocol):
    async def score(self, record: object, rubric_id: str) -> dict[str, float]: ...
