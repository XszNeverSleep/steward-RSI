from enum import StrEnum

from pydantic import BaseModel, Field


class Verdict(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class ConstraintViolation(BaseModel):
    constraint: str
    detail: str
    hard: bool = True
    evidence_span_ids: list[str] = Field(default_factory=list)


class AttributionCandidate(BaseModel):
    failure_tag: str  # see verification.taxonomy
    suspected_owner: str  # component id, or "unknown"
    confidence: float
    evidence_span_ids: list[str] = Field(default_factory=list)
    rationale: str = ""


class VerificationReport(BaseModel):
    case_id: str | None = None
    run_id: str
    trace_id: str
    verdict: Verdict
    passed: bool
    scores: dict[str, float] = Field(default_factory=dict)
    constraint_violations: list[ConstraintViolation] = Field(default_factory=list)
    # Localization: where it went wrong
    failure_span_ids: list[str] = Field(default_factory=list)
    # Attribution: who is likely responsible (multi-candidate, may be "unknown")
    attributions: list[AttributionCandidate] = Field(default_factory=list)
    failure_tags: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    optimization_targets: list[str] = Field(default_factory=list)
    evaluator_version: str
