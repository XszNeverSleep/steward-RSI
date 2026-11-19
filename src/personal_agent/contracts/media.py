"""Multimodal references. Media is always passed by reference, never inlined."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class MediaRef(BaseModel):
    media_id: str
    mime_type: str
    uri: str  # artifact-store reference, resolved by runtime.media
    sha256: str
    source: Literal["user", "tool", "converter", "benchmark"]
    derived_from: str | None = None  # parent media_id, e.g. PDF page -> PDF
    meta: dict[str, Any] = Field(default_factory=dict)  # width/height/page_count/...


class TextPart(BaseModel):
    kind: Literal["text"] = "text"
    text: str


class MediaPart(BaseModel):
    kind: Literal["media"] = "media"
    media: MediaRef


ContentPart = Annotated[TextPart | MediaPart, Field(discriminator="kind")]


class ExtractedField(BaseModel):
    """One value read from an image by the M0 parsing layer."""

    name: str
    value: str | float | None = None
    unit: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)  # model self-reported
    needs_confirmation: bool = False  # low confidence or key field; ask user before use
    redacted: bool = False  # PII was masked


class ParsedRecord(BaseModel):
    """One row of a multi-row image (bill list, lab report items)."""

    fields: list[ExtractedField] = Field(default_factory=list)


class MediaParseResult(BaseModel):
    """M0 output. Downstream capabilities consume this, never the raw image."""

    media_id: str
    doc_type: str  # one of the caller's template doc_types, or "other"
    status: Literal["success", "need_confirm", "fail"]
    fields: list[ExtractedField] = Field(default_factory=list)
    records: list[ParsedRecord] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
