from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class RunManifest(BaseModel):
    """Pins everything needed to reproduce / compare a run."""

    manifest_id: str
    created_at: datetime
    git_commit: str
    git_dirty: bool
    config_hash: str
    prompt_hashes: dict[str, str] = Field(default_factory=dict)  # prompt path -> hash
    model_roles: dict[str, str] = Field(default_factory=dict)  # role -> provider/model
    model_params: dict[str, Any] = Field(default_factory=dict)
    mock_data_version: str | None = None
    benchmark_suite: str | None = None
    benchmark_version: str | None = None
    evaluator_version: str | None = None
    replay_mode: str = "live"  # live | record | replay
    seed: int | None = None
    rsi_iteration_id: str | None = None
    candidate_id: str | None = None
