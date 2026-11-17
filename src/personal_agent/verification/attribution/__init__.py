"""Trace root-cause analysis: localization (where) vs attribution (who). Must cite span_ids; may say unknown."""

from typing import Protocol

from personal_agent.contracts.verification import AttributionCandidate


class Attributor(Protocol):
    def attribute(self, record: object, failure_span_ids: list[str]) -> list[AttributionCandidate]: ...
