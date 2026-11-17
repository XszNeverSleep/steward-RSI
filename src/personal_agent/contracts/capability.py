"""Declarative specs loaded from agents/<agent>/capabilities/*.yaml, stages.yaml and tool decorators."""

from typing import Any

from pydantic import BaseModel, Field


class ToolSpec(BaseModel):
    tool_id: str  # "<agent>.<tool>"
    owner_agent: str
    description: str
    input_schema: dict[str, Any]  # JSON Schema; MediaRef fields allowed
    output_schema: dict[str, Any]
    accepts_mime: list[str] = Field(default_factory=list)
    produces_mime: list[str] = Field(default_factory=list)
    side_effects: bool = False
    timeout_s: float | None = None
    version: str = "0"


class CapabilitySpec(BaseModel):
    capability_id: str  # "<agent>.<capability>"
    owner_agent: str
    owner: str  # responsible developer
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    input_modalities: list[str] = Field(default_factory=lambda: ["text"])
    tools: list[str] = Field(default_factory=list)
    test_ids: list[str] = Field(default_factory=list)
    status: str = "draft"  # draft | active | deprecated
    version: str = "0"


class StageSpec(BaseModel):
    stage_id: str  # "<agent>.<stage>", e.g. financial.plan
    owner_agent: str
    description: str = ""
    test_ids: list[str] = Field(default_factory=list)
