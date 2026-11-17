"""Record/replay (cassette) wrapper for deterministic regression.

Request fingerprint = role + messages (media by sha256) + tools + params.
"""

from enum import StrEnum

from personal_agent.runtime.models.client import ModelClient, ModelRequest, ModelResponse


class ReplayMode(StrEnum):
    LIVE = "live"
    RECORD = "record"
    REPLAY = "replay"


class ReplayModelClient(ModelClient):
    def __init__(self, inner: ModelClient | None, cassette_dir: str, mode: ReplayMode) -> None: ...

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError
