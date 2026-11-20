"""Optional LangFuse export. Only ids / counts / labels are sent, never user text or amounts."""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

ENV_PUBLIC = "LANGFUSE_PUBLIC_KEY"
ENV_SECRET = "LANGFUSE_SECRET_KEY"
ENV_HOSTS = ("LANGFUSE_HOST", "LANGFUSE_BASE_URL")


def client_from_env() -> Any | None:
    public, secret = os.environ.get(ENV_PUBLIC), os.environ.get(ENV_SECRET)
    host = next((os.environ[k] for k in ENV_HOSTS if os.environ.get(k)), None)
    if not (public and secret and host):
        return None
    try:
        from langfuse import Langfuse

        return Langfuse(public_key=public, secret_key=secret, host=host)
    except Exception as exc:  # noqa: BLE001 - observability must never break the agent
        logger.warning("langfuse disabled: %s", type(exc).__name__)
        return None


class _Handle:
    def __init__(self, observer: Observer, raw: Any) -> None:
        self._observer = observer
        self._raw = raw

    def end(self, **fields: Any) -> None:
        if self._raw is None:
            return
        self._observer.guard(lambda: (self._raw.update(**fields) if fields else None, self._raw.end()))


class Observer:
    """Thin, failure-proof wrapper: a LangFuse trace with one root and flat child observations."""

    def __init__(self, client: Any | None) -> None:
        self._client = client
        self._root: Any = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def guard(self, fn: Any) -> Any:
        if self._client is None:
            return None
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - disable on first SDK error
            logger.warning("langfuse disabled: %s", type(exc).__name__)
            self._client = None
            return None

    def begin(self, name: str, metadata: dict[str, Any]) -> None:
        self._root = self.guard(lambda: self._client.start_observation(name=name, as_type="agent", metadata=metadata))

    def child(self, name: str, *, as_type: str = "span", **fields: Any) -> _Handle:
        if self._root is None:
            return _Handle(self, None)
        return _Handle(self, self.guard(lambda: self._root.start_observation(name=name, as_type=as_type, **fields)))

    def finish(self, output: dict[str, Any]) -> None:
        if self._root is not None:
            _Handle(self, self._root).end(output=output)
        self.guard(lambda: self._client.flush())
