"""Deterministic checks: schema, numbers, constraints, tool args, required stages, ground truth."""

from typing import Protocol

from personal_agent.contracts.verification import ConstraintViolation


class Rule(Protocol):
    rule_id: str

    def check(self, record: object, case_spec: dict | None) -> list[ConstraintViolation]: ...
