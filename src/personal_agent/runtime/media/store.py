import base64
import hashlib
from pathlib import Path
from typing import Protocol

from personal_agent.contracts.media import MediaRef
from personal_agent.runtime.media.access import MediaAccessPolicy
from personal_agent.runtime.media.errors import MediaAccessDenied, ModalityUnsupportedError

IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_SUFFIX_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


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

    def discard(self, media_id: str) -> None:
        """Drop raw bytes once parsed; only structured results are kept (M0-10)."""
        ...


class InMemoryMediaStore:
    """Process-local store: raw images never touch disk. PDF handling is still an open decision."""

    def __init__(self, policy: MediaAccessPolicy | None = None) -> None:
        self.policy = policy or MediaAccessPolicy()
        self._data: dict[str, tuple[bytes, str]] = {}

    def put(self, data: bytes, mime_type: str, *, source: str, derived_from: str | None = None) -> MediaRef:
        if mime_type not in IMAGE_MIME_TYPES:
            raise ModalityUnsupportedError(f"unsupported media type: {mime_type}")
        sha256 = hashlib.sha256(data).hexdigest()
        media_id = f"med_{sha256[:16]}"
        self._data[media_id] = (data, mime_type)
        return MediaRef(
            media_id=media_id,
            mime_type=mime_type,
            uri=f"mem://{media_id}",
            sha256=sha256,
            source=source,
            derived_from=derived_from,
        )

    def put_file(self, path: Path, *, source: str) -> MediaRef:
        mime_type = _SUFFIX_MIME.get(path.suffix.lower())
        if mime_type is None:
            raise ModalityUnsupportedError(f"unsupported media file: {path.suffix}")
        return self.put(path.read_bytes(), mime_type, source=source)

    def open(self, media_id: str, *, agent_id: str) -> bytes:
        if not self.policy.check(agent_id, media_id):
            raise MediaAccessDenied(f"{agent_id} may not read {media_id}")
        if media_id not in self._data:
            raise MediaAccessDenied(f"{media_id} is not available")
        return self._data[media_id][0]

    def to_model_part(self, ref: MediaRef) -> dict:
        if ref.media_id not in self._data:
            raise MediaAccessDenied(f"{ref.media_id} is not available")
        data, mime_type = self._data[ref.media_id]
        encoded = base64.b64encode(data).decode("ascii")
        return {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{encoded}"}}

    def discard(self, media_id: str) -> None:
        self._data.pop(media_id, None)
