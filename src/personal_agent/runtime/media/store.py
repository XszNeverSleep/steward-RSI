from pathlib import Path
from typing import Protocol

from personal_agent.contracts.media import MediaRef


class MediaStore(Protocol):
    """Content-addressed (sha256) media storage under the artifact dir."""

    def put(self, data: bytes, mime_type: str, *, source: str, derived_from: str | None = None) -> MediaRef: ...

    def put_file(self, path: Path, *, source: str) -> MediaRef: ...

    def open(self, media_id: str, *, agent_id: str) -> bytes:
        """Must enforce MediaAccessPolicy."""
        ...

    def to_model_part(self, ref: MediaRef) -> dict:
        """Resolve to an OpenAI-compatible content part (e.g. image_url data URL)."""
        ...
