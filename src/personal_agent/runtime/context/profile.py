from typing import Any, Protocol


class UserProfileStore(Protocol):
    """Read-only user preferences/constraints, referenced via AgentRequest.context_ref.

    v0: backed by mock JSON under data/mock/. Write-back is out of scope.
    """

    def get(self, context_ref: str) -> dict[str, Any]: ...
