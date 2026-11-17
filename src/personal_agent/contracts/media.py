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
