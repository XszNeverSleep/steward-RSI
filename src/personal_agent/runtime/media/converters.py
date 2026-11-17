"""PDF/doc -> page images or text. Strategy is an open decision (see ARCHITECTURE.md)."""

from typing import Protocol

from personal_agent.contracts.media import MediaRef


class MediaConverter(Protocol):
    accepts_mime: list[str]
    produces_mime: list[str]

    async def convert(self, ref: MediaRef) -> list[MediaRef]: ...
