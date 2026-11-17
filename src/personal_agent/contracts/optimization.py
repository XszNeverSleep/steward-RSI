from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class OptimizationSpec(BaseModel):
    spec_id: str
    rsi_iteration_id: str
    source_reports: list[str]  # VerificationReport refs
    problem_statement: str
    evidence_span_ids: list[str] = Field(default_factory=list)
    target_components: list[str]
    editable_paths: list[str]
    forbidden_paths: list[str]
    non_goals: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str]
    budget: dict[str, Any] = Field(default_factory=dict)  # max files / tokens / wall time
    baseline_version: str  # approved git tag/commit


class GateStatus(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class PatchEvaluation(BaseModel):
    candidate_id: str
    candidate_version: str  # git commit on candidate branch
    baseline_version: str
    changed_paths: list[str]
    scope_violations: list[str] = Field(default_factory=list)
    test_results: dict[str, Any] = Field(default_factory=dict)
    baseline_comparison: dict[str, Any] = Field(default_factory=dict)
    gate_status: GateStatus = GateStatus.PENDING
    review_status: ReviewStatus = ReviewStatus.PENDING
    artifact_refs: list[str] = Field(default_factory=list)
