class MediaAccessPolicy:
    """Which agent may read which media_id. Steward grants per handoff via AgentRequest.media_scope."""

    def __init__(self) -> None:
        self._grants: dict[str, set[str]] = {}

    def grant(self, agent_id: str, media_ids: list[str]) -> None:
        self._grants.setdefault(agent_id, set()).update(media_ids)

    def check(self, agent_id: str, media_id: str) -> bool:
        return media_id in self._grants.get(agent_id, set())
